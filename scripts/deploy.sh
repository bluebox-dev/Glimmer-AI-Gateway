#!/bin/bash
# Deploy without downtime:  CI -> staging -> smoke test -> production one instance at a time -> smoke test.
# Production is not touched unless every earlier step passed.   usage: deploy.sh [--skip-ci]
set -euo pipefail
cd "$(dirname "$0")/.."
CA=/etc/glimmer/tls/ca.crt
PY=.venv/bin/python
wait_ready() {  # port
  curl -sf -o /dev/null --retry 40 --retry-delay 1 --retry-connrefused --cacert $CA "https://127.0.0.1:$1/healthz"
}
[ "${1:-}" = "--skip-ci" ] || scripts/ci.sh
$PY -m gateway.cli check-config
if [ -f config.staging.yaml ] && systemctl cat glimmer-gateway-staging >/dev/null 2>&1; then  # optional, see docs/OPERATIONS.md
  echo "== staging"
  systemctl restart glimmer-gateway-staging
  wait_ready 9451
  GATEWAY_OVERLAY=$PWD/config.staging.yaml $PY scripts/smoke.py https://127.0.0.1:9443
fi
echo "== production (rolling)"
for i in 1 2; do
  systemctl restart "glimmer-gateway@$i"     # stops taking connections, finishes requests in progress, then restarts
  wait_ready "845$i"
  echo "  instance $i is back: $(curl -s --cacert $CA https://127.0.0.1:845$i/healthz)"
done
$PY scripts/smoke.py https://127.0.0.1:8443
if git rev-parse --git-dir >/dev/null 2>&1; then
  tag="deploy-$(date +%Y%m%d-%H%M%S)"; git tag "$tag" && echo "tagged $tag ($(git rev-parse --short HEAD))"
fi
echo "== deployed"
