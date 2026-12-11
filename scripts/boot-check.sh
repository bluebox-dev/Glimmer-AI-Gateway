#!/bin/bash
# Runs once after a reboot (only when /etc/glimmer/reboot-test-pending exists): waits for every service to
# come back on its own, runs the smoke test, and writes what happened to <repo>/logs/reboot-test.txt.
ROOT=$(cd "$(dirname "$0")/.." && pwd)
CA=/etc/glimmer/tls/ca.crt
mkdir -p "$ROOT/logs"
OUT=$ROOT/logs/reboot-test.txt
installed() { systemctl cat "$1" >/dev/null 2>&1; }
T0=$(date +%s)
BOOT=$(uptime -s)
say() { echo "$(date +%T) (+$(( $(date +%s) - T0 ))s) $*" >> "$OUT"; }
wait_http() {  # name url max_seconds
  for i in $(seq 1 "$3"); do
    if curl -sf -o /dev/null -m 3 --cacert $CA "$2"; then say "OK   $1"; return 0; fi
    read -r -t 1 _ < /dev/zero 2>/dev/null || true
  done
  say "FAIL $1 did not answer within $3 s"; return 1
}
{ echo "=== reboot test: machine booted at $BOOT, check started $(date '+%F %T') ==="; } > "$OUT"
FAILED=0
if installed vault; then
  export VAULT_ADDR=https://127.0.0.1:8200 VAULT_CACERT=$CA
  for i in $(seq 1 120); do vault status >/dev/null 2>&1 && break; read -r -t 1 _ < /dev/zero 2>/dev/null || true; done
  if vault status >/dev/null 2>&1; then say "OK   Vault is unsealed (by itself)"; else say "FAIL Vault is still sealed"; FAILED=1; fi
fi
installed glimmer-embed && { wait_http "embeddings service"    https://127.0.0.1:8001/health 180 || FAILED=1; }
installed glimmer-aux   && { wait_http "rerank/speech service" https://127.0.0.1:8002/health 180 || FAILED=1; }
wait_http "gateway instance 1"        https://127.0.0.1:8451/healthz 180 || FAILED=1
wait_http "gateway instance 2"        https://127.0.0.1:8452/healthz 180 || FAILED=1
installed glimmer-gateway-staging && { wait_http "gateway staging" https://127.0.0.1:9451/healthz 180 || FAILED=1; }
installed glimmer-vllm  && { wait_http "model server (vLLM)"   https://127.0.0.1:8000/health 900 || FAILED=1; }
code=$(curl -s -o /dev/null -w '%{http_code}' -m 5 http://127.0.0.1:8088/); [ "$code" = 308 ] && say "OK   HTTP redirect listener" || { say "FAIL HTTP redirect listener ($code)"; FAILED=1; }
for i in $(seq 1 60); do
  r=$(curl -s -m 5 --cacert $CA https://127.0.0.1:8443/readyz); echo "$r" | grep -q '"status":"ready"' && break
  read -r -t 1 _ < /dev/zero 2>/dev/null || true
done
say "readyz: $r"
command -v nvidia-smi >/dev/null && nvidia-smi --query-gpu=index,memory.used --format=csv,noheader | tr '\n' ';' | { read -r g; say "GPU memory: $g"; }
cd "$ROOT"
if .venv/bin/python scripts/smoke.py https://127.0.0.1:8443 >> "$OUT" 2>&1; then say "OK   smoke test (real chat request through the gateway)"; else say "FAIL smoke test"; FAILED=1; fi
for u in nvidia-persistenced vault vault-unseal glimmer-vllm glimmer-embed glimmer-aux glimmer-gateway.socket glimmer-gateway@1 glimmer-gateway@2 glimmer-gateway-redirect glimmer-gateway-staging glimmer-backup.timer; do
  installed "$u" || continue
  st=$(systemctl is-active $u); [ "$st" = active ] || { say "FAIL unit $u is $st"; FAILED=1; }
done
[ $FAILED = 0 ] && say "RESULT: PASS - everything came back without any manual step" || say "RESULT: FAIL - see lines above"
rm -f /etc/glimmer/reboot-test-pending
