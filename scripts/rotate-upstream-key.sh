#!/bin/bash
# Rotates the vLLM API key. Vault is the source of truth; /etc/glimmer/vllm.env is only a rendered
# copy because vLLM reads its key at start-up. vLLM restarts (about 1 minute); the gateway does
# NOT restart - it re-reads the key from Vault on the next 401 or within its refresh interval.
set -euo pipefail
export VAULT_ADDR=https://127.0.0.1:8200 VAULT_CACERT=/etc/glimmer/tls/ca.crt
export VAULT_TOKEN=${VAULT_TOKEN:-$(cat /etc/glimmer/vault/root-token)}
umask 077
NEW="sk-vllm-$(openssl rand -hex 24)"
vault kv put secret/gateway/vllm api_key="$NEW" >/dev/null
printf '# Rendered from Vault (secret/gateway/vllm) by rotate-upstream-key.sh - do not edit.\nVLLM_API_KEY=%s\n' "$NEW" > /etc/glimmer/vllm.env.new
mv /etc/glimmer/vllm.env.new /etc/glimmer/vllm.env
systemctl restart glimmer-vllm
echo "new key stored in Vault (version $(vault kv metadata get -format=json secret/gateway/vllm | python3 -c 'import json,sys;print(json.load(sys.stdin)["data"]["current_version"])')), fingerprint $(printf %s "$NEW" | sha256sum | cut -c1-8)"
echo "waiting for vLLM..."
curl -s -o /dev/null -w 'vLLM health: %{http_code}\n' --retry 100 --retry-delay 5 --retry-max-time 900 --retry-connrefused --cacert $VAULT_CACERT https://127.0.0.1:8000/health
