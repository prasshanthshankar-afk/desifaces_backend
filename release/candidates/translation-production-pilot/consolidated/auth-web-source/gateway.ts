import { NextRequest, NextResponse } from "next/server";
import { cookieNames, serviceBase } from "@/lib/server-services";
import { endpoints, type ServiceName } from "@/lib/contracts";

const allowed = new Set<ServiceName>([
  "core","dashboard","face","audio","fusion","director","fusion-extension","pricing","commerce","media","notification","assistant"
]);

// GLOBAL_PRICING_COUNTRY_PROPAGATION_V3
const pricingCountryAwareServices = new Set<ServiceName>([
  "face",
  "audio",
  "fusion",
  "fusion-extension",
  "director"
]);

type RefreshResult = { accessToken: string; refreshToken: string; expiresIn: number };
type PricingIdentity = { userId: string; countryCode: string };
type PricingIdentityResult = { status: 200; identity: PricingIdentity } | { status: 401 | 403 | 503 };

function firstString(...values: unknown[]): string {
  for (const value of values) {
    const text = String(value ?? "").trim();
    if (text) return text;
  }
  return "";
}

function normalizePricingCountry(value: string): string {
  const cc = String(value || "").trim().toUpperCase();

  if (!/^[A-Z]{2}$/.test(cc)) return "";
  if (cc === "XX" || cc === "T1") return "";

  return cc;
}

function resolveTrustedPricingCountry(req: NextRequest): string {
  // DEV deterministic override. Production uses trusted edge geography.
  const qa = normalizePricingCountry(
    process.env.DF_QA_COUNTRY_OVERRIDE || ""
  );

  if (qa) return qa;

  return normalizePricingCountry(
    req.headers.get("cf-ipcountry") || ""
  );
}

async function resolvePricingIdentity(accessToken: string, requestedCountry: string): Promise<PricingIdentityResult> {
  try {
    const response = await fetch(`${serviceBase("core")}${endpoints.core.auth.me}`, {
      method: "GET",
      headers: { authorization: `Bearer ${accessToken}` },
      cache: "no-store"
    });
    if (response.status === 401 || response.status === 404) return { status: 401 };
    if (response.status === 403) return { status: 403 };
    if (!response.ok) return { status: 503 };
    const me = await response.json();
    const userId = firstString(me?.id, me?.user_id, me?.userId, me?.sub);
    if (me?.is_active === false) return { status: 403 };
    if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(userId)) return { status: 503 };
    const identityCountry = firstString(
      me?.country_code,
      me?.countryCode,
      me?.profile?.country_code,
      me?.profile?.countryCode
    ).toUpperCase();
    const requested = requestedCountry.toUpperCase();
    const countryCode = /^[A-Z]{2}$/.test(identityCountry)
      ? identityCountry
      : (/^[A-Z]{2}$/.test(requested) ? requested : "");
    return { status: 200, identity: { userId, countryCode } };
  } catch {
    return { status: 503 };
  }
}

async function applyPricingIdentityHeaders(
  headers: Headers,
  accessToken: string,
  requestedCountry: string,
  pricingCountry: string
): Promise<200 | 401 | 403 | 503> {
  // Discard any previous identity before a refresh or authentication retry.
  headers.delete("x-user-id");
  headers.delete("x-country-code");
  headers.delete("x-pricing-country-code");
  headers.delete("authorization");
  const result = await resolvePricingIdentity(accessToken, requestedCountry);
  if (result.status !== 200) return result.status;

  headers.set("authorization", `Bearer ${accessToken}`);
  headers.set("x-user-id", result.identity.userId);
  if (result.identity.countryCode) {
    headers.set("x-country-code", result.identity.countryCode);
  }
  if (pricingCountry) {
    headers.set("x-pricing-country-code", pricingCountry);
  }
  return 200;
}

function pricingIdentityFailure(status: 401 | 403 | 503): Response {
  const detail = status === 503 ? "pricing_identity_unavailable"
    : status === 403 ? "account_access_denied" : "unauthorized";
  return new Response(JSON.stringify({ detail }), {
    status, headers: {"content-type":"application/json"}
  });
}

async function refreshSession(req: NextRequest): Promise<RefreshResult | null> {
  const token = req.cookies.get(cookieNames.refresh)?.value;
  if (!token) return null;
  const response = await fetch(`${serviceBase("core")}${endpoints.core.auth.refresh}`, {
    method: "POST",
    headers: {"Content-Type":"application/json"},
    body: JSON.stringify({refresh_token: token}),
    cache: "no-store"
  });
  if (!response.ok) return null;
  const data = await response.json();
  if (!data.access_token || !data.refresh_token) return null;
  return {
    accessToken: String(data.access_token),
    refreshToken: String(data.refresh_token),
    expiresIn: Math.max(60, Number(data.expires_in || 1800))
  };
}

async function isAuthentication403(response: Response): Promise<boolean> {
  if (response.status !== 403) return false;
  try {
    const text = (await response.clone().text()).toLowerCase();
    return text.includes("not authenticated") || text.includes("missing bearer token") || text.includes("authentication required");
  } catch {
    return false;
  }
}

async function proxy(req: NextRequest, ctx: {params: Promise<{service:string; path:string[]}>}) {
  const {service, path} = await ctx.params;
  if (!allowed.has(service as ServiceName)) return NextResponse.json({detail:"Unknown service"},{status:404});

  const suffix = `/${(path || []).map(encodeURIComponent).join("/")}${req.nextUrl.search}`;

  // PRICING_BACKED_PAYMENT_GATEWAY_V1
  // The web contract historically enters payment endpoints through
  // service=commerce, while /api/payments/* is owned by svc-pricing.
  const pricingBackedPaymentRoute =
    service === "commerce" &&
    suffix.startsWith("/api/payments/");

  const effectiveService: ServiceName =
    pricingBackedPaymentRoute
      ? "pricing"
      : (service as ServiceName);

  let base: string;

  try {
    base = serviceBase(effectiveService);
  } catch {
    return NextResponse.json(
      {
        detail:
          `${effectiveService} service is not configured in this review runtime`
      },
      { status: 503 }
    );
  }

  const target = `${base}${suffix}`;
  const body = req.method === "GET" || req.method === "HEAD" ? undefined : await req.arrayBuffer();
  const headers = new Headers();
  const contentType = req.headers.get("content-type");
  if (contentType) headers.set("content-type", contentType);

  const requestedCountry = String(
    req.headers.get("x-country-code") || ""
  ).trim();

  const pricingCountry =
    resolveTrustedPricingCountry(req);

  // Current trusted location is pricing geography only.
  // Studio content geography never determines billing currency.
  if (
    pricingCountry &&
    pricingCountryAwareServices.has(effectiveService)
  ) {
    headers.set(
      "x-pricing-country-code",
      pricingCountry
    );
  }

  const access = req.cookies.get(cookieNames.access)?.value;
  let rotated: RefreshResult | null = null;
  let pricingIdentityStatus: 200 | 401 | 403 | 503 = 401;

  async function setAccess(token: string) {
    if (effectiveService === "pricing") {
      pricingIdentityStatus = await applyPricingIdentityHeaders(headers, token, requestedCountry, pricingCountry);
    } else {
      headers.set("authorization", `Bearer ${token}`);
    }
  }

  if (access) {
    await setAccess(access);
  } else if (req.cookies.get(cookieNames.refresh)?.value) {
    // Preserve proactive refresh for sessions whose access cookie expired.
    rotated = await refreshSession(req);
    if (rotated) await setAccess(rotated.accessToken);
  }

  async function forward(): Promise<Response> {
    // Core identity must have been successfully verified. A Core outage is a
    // 503, not a logout; do not send an unverified request to pricing.
    if (effectiveService === "pricing" && pricingIdentityStatus !== 200) {
      return pricingIdentityFailure(pricingIdentityStatus);
    }
    return fetch(target, {method:req.method, headers, body, cache:"no-store", redirect:"manual"});
  }

  let upstream = await forward();
  const retryAuth = upstream.status === 401 || await isAuthentication403(upstream);
  if (retryAuth && !rotated) {
    rotated = await refreshSession(req);
    if (rotated) {
      await setAccess(rotated.accessToken);
      upstream = await forward();
    }
  }

  const responseBody = await upstream.arrayBuffer();
  const res = new NextResponse(responseBody, {
    status: upstream.status,
    headers: {"content-type": upstream.headers.get("content-type") || "application/json"}
  });
  const secure = process.env.COOKIE_SECURE !== "false";

  if (rotated) {
    res.cookies.set(cookieNames.access, rotated.accessToken, {
      httpOnly:true, secure, sameSite:"lax", path:"/", maxAge:rotated.expiresIn
    });
    res.cookies.set(cookieNames.refresh, rotated.refreshToken, {
      httpOnly:true, secure, sameSite:"lax", path:"/", maxAge:60*60*24*30
    });
  }
  if (upstream.status === 401 && !rotated) {
    res.cookies.set(cookieNames.access, "", {httpOnly:true, secure, sameSite:"lax", path:"/", maxAge:0});
    res.cookies.set(cookieNames.refresh, "", {httpOnly:true, secure, sameSite:"lax", path:"/", maxAge:0});
  }
  return res;
}

export const GET = proxy;
export const POST = proxy;
export const PUT = proxy;
export const PATCH = proxy;
export const DELETE = proxy;
