import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import * as nodeModule from "node:module";
import test from "node:test";

const source = readFileSync(process.argv[2] || new URL("../app/api/gateway/[service]/[...path]/route.ts", import.meta.url), "utf8");
const strip = nodeModule.stripTypeScriptTypes || (text => nodeModule.createRequire(import.meta.url)("typescript").transpileModule(text,{compilerOptions:{target:99,module:99}}).outputText);
const script = strip(source).replace(/^import .*;$/gm,"").replace(/^export const /gm,"const ") + "\n;globalThis.handler=GET;";
const uid="5bd32720-6720-420d-be4e-224daba8188e";
const spoof="2fca8e21-aae5-4bc1-b3f8-7a9dc7100fff";
class NextResponse extends Response {
  constructor(body, opts) { super(body,opts); this.cookies={values:[],set(...args){this.values.push(args)}}; }
  static json(value,opts) { return new NextResponse(JSON.stringify(value),opts); }
}
function fixture({access="valid", refresh, meStatus=200, active=true, refreshStatus=200, rotatedMeStatus=200, service="pricing", path=["api","credits","balance"], pricingStatus=200}={}) {
  const calls=[];
  const context=vm.createContext({
    NextResponse, Response, Headers, URL, process:{env:{}},
    cookieNames:{access:"access",refresh:"refresh"}, serviceBase:s=>"http://"+s,
    endpoints:{core:{auth:{me:"/api/auth/me",refresh:"/api/auth/refresh"}}},
    fetch: async (url,opts)=>{
      const h=new Headers(opts.headers);
      calls.push({url,auth:h.get("authorization"),uid:h.get("x-user-id"),country:h.get("x-country-code"),pricing:h.get("x-pricing-country-code")});
      if(url.endsWith("/api/auth/me")){
        const status=h.get("authorization")==="Bearer rotated"?rotatedMeStatus:meStatus;
        return Response.json(status===200?{id:uid,country_code:"US",is_active:active}:{detail:"invalid_token"},{status});
      }
      if(url.endsWith("/api/auth/refresh"))return Response.json(refreshStatus===200?{access_token:"rotated",refresh_token:"rotated-refresh",expires_in:1800}:{detail:"invalid"},{status:refreshStatus});
      return Response.json({ok:true},{status:pricingStatus});
    }
  });
  vm.runInContext(script,context);
  const req={method:"GET",nextUrl:{search:""},headers:new Headers({"x-user-id":spoof,"x-country-code":"IN","cf-ipcountry":"IN"}),cookies:{get(k){const val=k==="access"?access:refresh; return val?{value:val}:undefined}}};
  return {calls, run:()=>context.handler(req,{params:Promise.resolve({service,path})})};
}
const pricingCalls=f=>f.calls.filter(c=>c.url.startsWith("http://pricing/"));
test("forged access never reaches pricing",async()=>{const f=fixture({access:"forged",meStatus:401}); assert.equal((await f.run()).status,401);assert.equal(pricingCalls(f).length,0)});
test("missing access never reaches pricing",async()=>{const f=fixture({access:null}); assert.equal((await f.run()).status,401);assert.equal(pricingCalls(f).length,0)});
test("verified customer and pricing geography; spoofed ID discarded",async()=>{const f=fixture();assert.equal((await f.run()).status,200);assert.deepEqual(pricingCalls(f)[0],{url:"http://pricing/api/credits/balance",auth:"Bearer valid",uid,country:"US",pricing:"IN"})});
test("expired access refreshes session and retries verified request",async()=>{const f=fixture({meStatus:401,refresh:"valid-refresh"});const res=await f.run();assert.equal(res.status,200);assert.equal(pricingCalls(f).length,1);assert.equal(pricingCalls(f)[0].auth,"Bearer rotated");assert.equal(res.cookies.values[1][1],"rotated-refresh")});
test("failed core identity is unavailable, not logout",async()=>{const f=fixture({meStatus:503,refresh:"valid-refresh"});const res=await f.run();assert.equal(res.status,503);assert.equal(pricingCalls(f).length,0);assert.equal(res.cookies.values.length,0)});
test("inactive account cannot access billing",async()=>{const f=fixture({active:false});assert.equal((await f.run()).status,403);assert.equal(pricingCalls(f).length,0)});
test("commerce payment alias is gated identically",async()=>{const f=fixture({service:"commerce",path:["api","payments","subscription"],meStatus:401});assert.equal((await f.run()).status,401);assert.equal(pricingCalls(f).length,0)});
test("nonpricing service forwarding is preserved",async()=>{const f=fixture({service:"audio",path:["api","audio","health"]});assert.equal((await f.run()).status,200);assert.equal(f.calls.length,1);assert.equal(f.calls[0].auth,"Bearer valid");assert.equal(f.calls[0].pricing,"IN")});
