#!/usr/bin/env bash
# Run on the authenticated Mac workstation. Only edge configuration is changed.
set -Eeuo pipefail
umask 077
SUB=e70463a7-4016-4cf5-9291-b640b0f0f5cb
RG=desifaces_rg
NIC=desifaces-gpu-non-prod67
NSG=desifaces-gpu-non-prod-nsg
RULE=desifaces-production-web-ingress
PIP=52.252.188.211
PRIVATE_IP=10.0.0.8
HOST=desifaces-gpu
EMAIL=admin@desifaces.ai
STAMP=$(date -u +%Y%m%dT%H%M%SZ)-$$
REMOTE_ATTEMPTED=0
RULE_ATTEMPTED=0
RULE_DESCRIPTION="desifaces ingress recovery $STAMP; isolation retained"
fail(){ echo "STOP: $*" >&2; exit 1; }
[[ "${DF_PROD_INGRESS_APPROVED:-}" == confirmed ]] || fail "explicit production ingress approval required"
for x in az ssh curl dig python3; do command -v "$x" >/dev/null || fail "missing $x"; done

remote(){
  ssh -o BatchMode=yes -o ConnectTimeout=12 "$HOST"     "sudo -n bash -s -- $1 $STAMP $EMAIL" <<'REMOTE'
set -Eeuo pipefail
umask 077
PHASE=$1; STAMP=$2; EMAIL=$3
[[ "$(hostname -s)" == desifaces-clean-os-20261110 ]]
ip -o -4 addr show | grep -q '10\.0\.0\.8/'
BACKUP=/var/backups/desifaces-ingress-$STAMP
SITE=/etc/nginx/sites-enabled/desifaces-production-ingress.conf
DEFAULT=/etc/nginx/sites-enabled/default
ACME=/var/www/desifaces-acme
CERT=/etc/letsencrypt/live/desifaces-production-ingress
snapshot(){ docker ps --no-trunc --format '{{.ID}} {{.Names}} {{.Image}}' | sort; }
check_code(){
  local url=$1 expected=$2
  local code
  code=$(curl --noproxy '*' -sS --connect-timeout 5 --max-time 20 -o /dev/null -w '%{http_code}' "$url")
  [[ "$code" == "$expected" ]] || { echo "BAD_HEALTH:$url:$code"; return 1; }
}

case "$PHASE" in
prepare)
  systemctl is-active --quiet nginx
  nginx -t
  [[ -L "$DEFAULT" && "$(readlink -f "$DEFAULT")" == /etc/nginx/sites-available/default ]]
  [[ "$(find /etc/nginx/sites-enabled -mindepth 1 -maxdepth 1 | wc -l)" -eq 1 ]]
  [[ -z "$(find /etc/nginx/conf.d -maxdepth 1 -name '*.conf' -print)" ]]
  [[ ! -e "$SITE" && ! -e "$BACKUP" ]]
  # Confirm the exact current upstreams and loopback-only container bindings.
  python3 - <<'PY'
import json, subprocess
ports={
 "df-web-prod":13006, "df-core-credit-live-test":18016,
 "df-face-generation-test":18113,"df-audio-rebuild-test":18104,
 "df-fusion-rebuild-test":18102,"df-fusion-extension-rebuild-test":18106,
 "df-dashboard-rebuild-test":18105,"df-director-rebuild-test":18111,
 "df-assistant-rebuild-test":18112,"df-pricing-bootstrap-once":18119,
 "df-commerce-rebuild-test":18108,"df-music-rebuild-test":18107,
 "df-marketing-rebuild-test":18110,
 "df-pg-recovery-stage":None,"df-redis-recovery-stage":None}
def execute(*args): return subprocess.check_output(args,text=True)
ids=execute("docker","ps","-q").split()
for c in json.loads(execute("docker","inspect",*ids)):
    name=c["Name"].lstrip("/")
    bindings=[b for bs in (c["NetworkSettings"]["Ports"] or {}).values() if bs for b in bs]
    if c["HostConfig"]["NetworkMode"]=="host":
        raise SystemExit("UNEXPECTED_HOST_NETWORK:"+name)
    if any(b["HostIp"] not in ("127.0.0.1","::1") for b in bindings):
        raise SystemExit("UNEXPECTED_PUBLIC_DOCKER_BINDING:"+name)
    if name in ports:
        port=ports.pop(name)
        if port is not None and not any(b["HostIp"]=="127.0.0.1" and b["HostPort"]==str(port) for b in bindings):
            raise SystemExit("UPSTREAM_BINDING_CHANGED:"+name)
if ports: raise SystemExit("MISSING_CURRENT_SERVICE:"+",".join(ports))
print("CURRENT_CONTAINER_BINDINGS=PASS")
PY
  check_code http://127.0.0.1:13006/auth/login 200
  for port in 18016 18113 18104 18102 18106 18105 18111 18119 18107 18108 18110 18112; do
    check_code "http://127.0.0.1:$port/api/health" 200
  done
  install -d -m 700 "$BACKUP"
  cp -a /etc/nginx "$BACKUP/nginx"
  snapshot > "$BACKUP/containers.before"
  echo "NGINX_BACKUP=$BACKUP"
  # The first run installed Certbot. Never trigger apt/needrestart again.
  command -v certbot >/dev/null || { echo "CERTBOT_NOT_INSTALLED"; exit 1; }
  install -d -m 755 "$ACME" "$ACME/.well-known" "$ACME/.well-known/acme-challenge"
  printf '%s' "$STAMP" > "$ACME/.well-known/acme-challenge/$STAMP"
  chmod 644 "$ACME/.well-known/acme-challenge/$STAMP"
  cat > "$BACKUP/http-stage.conf" <<'NGINX'
server {
    listen 80 default_server;
    listen [::]:80 default_server;
    server_name _;
    return 444;
}
server {
    listen 80;
    listen [::]:80;
    server_name web.desifaces.ai api.desifaces.ai;
    location ^~ /.well-known/acme-challenge/ {
        root /var/www/desifaces-acme;
        try_files $uri =404;
    }
    location / { return 503; }
}
NGINX
  # Marker is created before the first nginx mutation, for rollback after partial failure.
  touch "$BACKUP/nginx-mutation-started"
  install -m 644 "$BACKUP/http-stage.conf" "$SITE"
  rm "$DEFAULT"
  nginx -t
  systemctl reload nginx
  # Reload is asynchronous: allow existing workers to drain and the new
  # named virtual hosts to take effect. Do not open the NSG until both pass.
  for domain in web.desifaces.ai api.desifaces.ai; do
    ready=0
    for attempt in $(seq 1 30); do
      value=$(curl --noproxy '*' -fsS --connect-timeout 2 --max-time 5 \
        -H "Host: $domain" "http://127.0.0.1/.well-known/acme-challenge/$STAMP" 2>/dev/null || true)
      if [[ "$value" == "$STAMP" ]]; then ready=1; break; fi
      sleep 1
    done
    if [[ "$ready" != 1 ]]; then
      echo "LOCAL_ACME_ROUTE_FAILED=$domain"
      echo "CERTBOT_CHALLENGE_PATH_PERMISSIONS"
      namei -l "$ACME/.well-known/acme-challenge/$STAMP"
      # Print only non-secret route directives for the effective configuration.
      nginx -T 2>/dev/null | grep -E '^[[:space:]]*(listen|server_name|location|root|try_files)[[:space:]]' || true
      exit 1
    fi
    echo "LOCAL_ACME_ROUTE=$domain:PASS"
  done
  echo "ACME_ONLY_HTTP_STAGE=PASS"
  ;;
activate)
  [[ -f "$BACKUP/nginx-mutation-started" ]]
  certbot certonly --webroot --webroot-path "$ACME" --cert-name desifaces-production-ingress \
    --non-interactive --agree-tos --email "$EMAIL" --keep-until-expiring \
    -d web.desifaces.ai -d api.desifaces.ai
  test -s "$CERT/fullchain.pem"; test -s "$CERT/privkey.pem"
  openssl x509 -in "$CERT/fullchain.pem" -noout -checkend 86400
  python3 - "$BACKUP/final.conf" <<'PY'
import sys
from pathlib import Path
# Historical production security policy (CSP remains report-only).
security = """    server_tokens off;
    proxy_hide_header X-Powered-By;
    add_header Strict-Transport-Security "max-age=31536000" always;
    add_header X-Content-Type-Options "nosniff" always;
    add_header X-Frame-Options "DENY" always;
    add_header Referrer-Policy "strict-origin-when-cross-origin" always;
    add_header Permissions-Policy "geolocation=(), accelerometer=(), gyroscope=(), magnetometer=(), usb=()" always;
    add_header Content-Security-Policy-Report-Only "default-src 'self' https: data: blob:; base-uri 'self'; object-src 'none'; frame-ancestors 'none'; img-src 'self' https: data: blob:; media-src 'self' https: blob:; connect-src 'self' https: wss:; script-src 'self' 'unsafe-inline' 'unsafe-eval' https:; style-src 'self' 'unsafe-inline' https:; font-src 'self' https: data:; form-action 'self' https:" always;
"""
tls = """    listen 443 ssl;
    listen [::]:443 ssl;
    ssl_certificate /etc/letsencrypt/live/desifaces-production-ingress/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/desifaces-production-ingress/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    client_max_body_size 100m;
"""
headers = """        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Host $host;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $df_ingress_connection;
        proxy_read_timeout 300s;
        proxy_send_timeout 300s;
"""
out = """map $http_upgrade $df_ingress_connection {
    default upgrade;
    '' close;
}
server {
    listen 80 default_server;
    listen [::]:80 default_server;
    server_name _;
    return 444;
}
server {
    listen 80;
    listen [::]:80;
    server_name web.desifaces.ai api.desifaces.ai;
    location ^~ /.well-known/acme-challenge/ {
        root /var/www/desifaces-acme;
        try_files $uri =404;
    }
    location / { return 301 https://$host$request_uri; }
}
server {
    listen 443 ssl default_server;
    listen [::]:443 ssl default_server;
    server_name _;
    ssl_certificate /etc/letsencrypt/live/desifaces-production-ingress/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/desifaces-production-ingress/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    return 444;
}
"""
def route(path,port,strip):
    return f"    location ^~ {path} {{\n        proxy_pass http://127.0.0.1:{port}{'/' if strip else ''};\n{headers}    }}\n"
out += "server {\n    server_name web.desifaces.ai;\n"+tls+security+route("/",13006,False)+"}\n"
out += "server {\n    server_name api.desifaces.ai;\n"+tls+security
# Path stripping matches the recovered production gateway. Assistant was
# documented as a public production prefix in the September 8 Git release.
for path,port in [("/core/",18016),("/video/",18102),("/face/",18113),
                  ("/audio/",18104),("/dashboard/",18105),
                  ("/fusion-extension/",18106),("/pricing/",18119),
                  ("/director/",18111),("/assistant/",18112)]:
    out += route(path,port,True)
# Never broaden direct public access for unqualified recovery routes.
for path in ["/music/","/commerce/","/marketing/"]:
    out += f"    location ^~ {path} {{ return 503; }}\n"
out += "    location / { return 404; }\n}\n"
Path(sys.argv[1]).write_text(out)
PY
  install -m 644 "$BACKUP/final.conf" "$SITE"
  nginx -t
  systemctl reload nginx
  # Renew automatically, validating configuration before any future reload.
  install -d -m 755 /etc/letsencrypt/renewal-hooks/deploy
  HOOK=/etc/letsencrypt/renewal-hooks/deploy/desifaces-production-nginx-reload
  if [[ ! -e "$HOOK" ]]; then
    printf '#!/bin/sh\n/usr/sbin/nginx -t && /usr/bin/systemctl reload nginx\n' > "$HOOK"
    chmod 755 "$HOOK"
    touch "$BACKUP/renewal-hook-created"
  fi
  systemctl enable --now certbot.timer
  systemctl is-active --quiet certbot.timer
  rm -f "$ACME/.well-known/acme-challenge/$STAMP"
  echo "TLS_AND_NGINX=PASS"
  ;;
verify)
  snapshot > "$BACKUP/containers.after"
  cmp "$BACKUP/containers.before" "$BACKUP/containers.after"
  echo "LIVE_CONTAINER_IDENTITIES_UNCHANGED=PASS"
  echo "NGINX_BACKUP=$BACKUP"
  ;;
rollback)
  if [[ -f "$BACKUP/nginx-mutation-started" ]]; then
    rm -f "$SITE"
    if [[ ! -e "$DEFAULT" && ! -L "$DEFAULT" ]]; then
      cp -a "$BACKUP/nginx/sites-enabled/default" "$DEFAULT"
    fi
    nginx -t
    systemctl reload nginx
    if [[ -f "$BACKUP/renewal-hook-created" ]]; then
      rm -f /etc/letsencrypt/renewal-hooks/deploy/desifaces-production-nginx-reload
    fi
    rm -f "$ACME/.well-known/acme-challenge/$STAMP"
    echo "NGINX_ROLLBACK=PASS"
    if [[ -f "$BACKUP/containers.before" ]]; then
      snapshot > "$BACKUP/containers.rollback"
      if cmp -s "$BACKUP/containers.before" "$BACKUP/containers.rollback"; then
        echo "ROLLBACK_CONTAINER_IDENTITIES_UNCHANGED=PASS"
      else
        echo "ROLLBACK_CONTAINER_IDENTITIES_REVIEW_REQUIRED" >&2
      fi
    fi
  elif [[ -d "$BACKUP" ]]; then
    echo "NGINX_NOT_MODIFIED"
  fi
  ;;
*) exit 2 ;;
esac
REMOTE
}

rollback(){
  local rc=$?
  trap - EXIT
  if [[ "$rc" != 0 ]]; then
    echo "INGRESS_RECOVERY=FAIL (attempting guarded rollback)" >&2
    if [[ "$RULE_ATTEMPTED" == 1 ]]; then
      rule_owner=$(az network nsg rule show --subscription "$SUB" -g "$RG" --nsg-name "$NSG" -n "$RULE" --query description -o tsv 2>/dev/null || true)
      if [[ "$rule_owner" == "$RULE_DESCRIPTION" ]]; then
        if az network nsg rule delete --subscription "$SUB" -g "$RG" --nsg-name "$NSG" -n "$RULE" --only-show-errors; then
          echo "NEW_INGRESS_RULE_REMOVED=PASS"
        else
          echo "AZURE_RULE_ROLLBACK_REQUIRES_REVIEW=$RULE" >&2
        fi
      else
        echo "NEW_RULE_OWNERSHIP_UNCONFIRMED_REVIEW=$RULE" >&2
      fi
    fi
    if [[ "$REMOTE_ATTEMPTED" == 1 ]]; then
      remote rollback || echo "NGINX_ROLLBACK_REQUIRES_REVIEW=$STAMP" >&2
    fi
  fi
  exit "$rc"
}
trap rollback EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

echo "===== VERIFY EXACT AZURE RESOURCE AND ISOLATION ====="
[[ "$(az account show --query id -o tsv)" == "$SUB" ]] || fail "wrong Azure subscription"
BASE="/subscriptions/$SUB/resourceGroups/$RG/providers"
NIC_ID="$BASE/Microsoft.Network/networkInterfaces/$NIC"
NSG_ID="$BASE/Microsoft.Network/networkSecurityGroups/$NSG"
VM_ID="$BASE/Microsoft.Compute/virtualMachines/desifaces-gpu-non-prod"
[[ "$(az network public-ip show -g "$RG" -n desifaces-gpu-non-prod-ip --query ipAddress -o tsv)" == "$PIP" ]]
[[ "$(az network public-ip show -g "$RG" -n desifaces-gpu-non-prod-ip --query ipConfiguration.id -o tsv)" == "$NIC_ID/ipConfigurations/ipconfig1" ]]
[[ "$(az network nic show -g "$RG" -n "$NIC" --query virtualMachine.id -o tsv)" == "$VM_ID" ]]
[[ "$(az network nic show -g "$RG" -n "$NIC" --query networkSecurityGroup.id -o tsv)" == "$NSG_ID" ]]
[[ "$(az network nic show -g "$RG" -n "$NIC" --query 'ipConfigurations[0].privateIPAddress' -o tsv)" == "$PRIVATE_IP" ]]
[[ "$(az network nsg rule show -g "$RG" --nsg-name "$NSG" -n desifaces-recovery-isolation --query '[access,priority,direction]' -o tsv)" == $'Deny\t200\tInbound' ]]
[[ "$(az network nsg rule list -g "$RG" --nsg-name "$NSG" --query "length([?priority==\`190\` || name=='$RULE'])" -o tsv)" == 0 ]]
for domain in web.desifaces.ai api.desifaces.ai; do
  [[ "$(dig +short "$domain" A)" == "$PIP" ]] || fail "DNS mismatch: $domain"
  [[ -z "$(dig +short "$domain" AAAA)" ]] || fail "unexpected IPv6 DNS: $domain"
done

echo "===== PREPARE ACME-ONLY HTTP, KEEP APPLICATION PRIVATE ====="
REMOTE_ATTEMPTED=1
remote prepare

echo "===== ADD ONLY TCP 80/443 EXCEPTION ====="
RULE_ATTEMPTED=1
az network nsg rule create --subscription "$SUB" -g "$RG" --nsg-name "$NSG" -n "$RULE" \
  --priority 190 --direction Inbound --access Allow --protocol Tcp \
  --source-address-prefixes 0.0.0.0/0 --source-port-ranges '*' \
  --destination-address-prefixes "$PRIVATE_IP" --destination-port-ranges 80 443 \
  --description "$RULE_DESCRIPTION" \
  --only-show-errors -o none

echo "===== EXTERNAL ACME PATH CHECK ====="
for domain in web.desifaces.ai api.desifaces.ai; do
  ready=0
  for attempt in $(seq 1 18); do
    value=$(curl --noproxy '*' -fsS --connect-timeout 5 --max-time 10 "http://$domain/.well-known/acme-challenge/$STAMP" 2>/dev/null || true)
    if [[ "$value" == "$STAMP" ]]; then ready=1; break; fi
    sleep 5
  done
  [[ "$ready" == 1 ]] || fail "public ACME path not reachable: $domain"
  echo "PUBLIC_ACME_PATH=$domain:PASS"
done

echo "===== TRUSTED TLS AND FINAL ROUTING ====="
remote activate
status(){
  local url=$1 expected=$2 value
  for attempt in $(seq 1 12); do
    value=$(curl --noproxy '*' -sS --connect-timeout 5 --max-time 20 -o /dev/null -w '%{http_code}' "$url" 2>/dev/null || true)
    if [[ "$value" == "$expected" ]]; then
      echo "$url HTTP=$value"
      return 0
    fi
    sleep 2
  done
  echo "$url HTTP=$value"
  fail "unexpected HTTP status for $url"
}
status http://web.desifaces.ai/auth/login 301
status https://web.desifaces.ai/auth/login 200
for route in core video face audio dashboard fusion-extension pricing director assistant; do
  status "https://api.desifaces.ai/$route/api/health" 200
done
for route in music commerce marketing; do
  status "https://api.desifaces.ai/$route/api/health" 503
done
status https://api.desifaces.ai/ 404
remote verify
echo "PRODUCTION_INGRESS_RESTORED=PASS"
echo "PRODUCTION_APPLICATION_DEPLOYMENT=NOT_STARTED"
echo "DATABASE_MODIFIED=NO"
echo "NEW_DOCKER_CONTAINERS_CREATED=0"

