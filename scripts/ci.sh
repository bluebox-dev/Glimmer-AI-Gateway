#!/bin/bash
# CI: static checks, config validation, and every test that does not need the real model.
set -euo pipefail
cd "$(dirname "$0")/.."
echo "== lint";            .venv/bin/python -m pyflakes gateway tests/*.py scripts/*.py
echo "== config";          GATEWAY_CONFIG=${GATEWAY_CONFIG:-$([ -f config.yaml ] && echo config.yaml || echo config.example.yaml)} .venv/bin/python -m gateway.cli check-config
echo "== policies";        GATEWAY_CONFIG=${GATEWAY_CONFIG:-$([ -f config.yaml ] && echo config.yaml || echo config.example.yaml)} .venv/bin/python -m gateway.cli policy-test
echo "== tests (no GPU)";  .venv/bin/python -m pytest tests --ignore=tests/ui -q -k "not live" -p no:cacheprovider
