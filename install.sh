#!/bin/bash
# Glimmer AI Gateway - one-command installation for Ubuntu 22.04 / 24.04.
#
#   sudo ./install.sh [--with-aux] [--no-embed] [--with-vllm] [--ip ADDRESS] [--admin NAME] [--no-start]
#
#   --with-aux    rerank, speech-to-text and Thai text-to-speech on the CPU (downloads about 4 GB of models)
#   --no-embed    skip the CPU embeddings service (/v1/embeddings, needed for the semantic cache)
#   --with-vllm   install vLLM for the model library (NVIDIA GPU and driver required)
#   --ip          the address clients use (default: the machine's first address)
#   --admin       name of the first administrator (default: admin)
#   --no-start    install everything but do not start the services
#
# Safe to run again: existing config.yaml, keys, certificates, data and administrators are never overwritten.
set -euo pipefail

ROOT=$(cd "$(dirname "$0")" && pwd)
WITH_AUX=0 WITH_EMBED=1 WITH_VLLM=0 START=1 ADMIN=admin
IP=$(hostname -I 2>/dev/null | awk '{print $1}')
while [ $# -gt 0 ]; do
  case $1 in
    --with-aux) WITH_AUX=1 ;;
    --no-embed) WITH_EMBED=0 ;;
    --with-vllm) WITH_VLLM=1 ;;
    --no-start) START=0 ;;
    --ip) IP=$2; shift ;;
    --admin) ADMIN=$2; shift ;;
    -h|--help) sed -n '2,14p' "$0"; exit 0 ;;
    *) echo "unknown option: $1 (see --help)" >&2; exit 1 ;;
  esac
  shift
done

step() { printf '\n\033[1;34m== %s\033[0m\n' "$*"; }
ok() { printf '   \033[32m✓\033[0m %s\n' "$*"; }
die() { printf '\033[31m✗ %s\033[0m\n' "$*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || die "run as root: sudo ./install.sh"
[ -r /etc/os-release ] && . /etc/os-release
[ "${ID:-}" = ubuntu ] || echo "warning: tested on Ubuntu 22.04 and 24.04; this is ${PRETTY_NAME:-an unknown system}"
command -v systemctl >/dev/null || die "systemd is required"
[ -n "$IP" ] || die "could not find this machine's address; pass --ip ADDRESS"
ETC=/etc/glimmer
umask 022

step "System packages"
export DEBIAN_FRONTEND=noninteractive
PKGS="ca-certificates curl openssl git sqlite3"
[ $WITH_AUX = 1 ] && PKGS="$PKGS ffmpeg libsndfile1"
[ $WITH_VLLM = 1 ] && PKGS="$PKGS build-essential"
apt-get update -qq && apt-get install -y -qq $PKGS >/dev/null
ok "$PKGS"
if [ $WITH_VLLM = 1 ] && ! command -v g++-10 >/dev/null; then  # torch compiles some CPU code with -std=c++20
  apt-get install -y -qq g++-10 >/dev/null 2>&1 && ok "g++-10" || echo "   g++-10 not available; models that compile video preprocessing may not start"
fi

step "Python 3.12 (uv)"
UV=$(command -v uv || true)
[ -z "$UV" ] && [ -x /root/.local/bin/uv ] && UV=/root/.local/bin/uv
if [ -z "$UV" ]; then
  curl -LsSf --retry 5 --retry-all-errors --connect-timeout 15 --max-time 300 -o /tmp/uv-install.sh https://astral.sh/uv/install.sh
  env UV_INSTALL_DIR=/usr/local/bin INSTALLER_NO_MODIFY_PATH=1 sh /tmp/uv-install.sh >/dev/null && rm -f /tmp/uv-install.sh
  UV=/usr/local/bin/uv
fi
ok "$($UV --version)"
venv() {  # dir, requirements file, [extra pip args]
  [ -x "$1/bin/python" ] || $UV venv -q --python 3.12 "$1"
  $UV pip install -q -p "$1" -r "$2" "${@:3}"
}

step "Gateway"
venv "$ROOT/.venv" "$ROOT/requirements.txt"
mkdir -p "$ROOT/data" "$ROOT/backups" "$ROOT/models/hub" "$ROOT/logs"
chmod 700 "$ROOT/data" "$ROOT/backups"
ok "Python environment in $ROOT/.venv"

step "Certificates and keys ($ETC)"
mkdir -p "$ETC/secrets" && chmod 700 "$ETC/secrets"
WANT=""
for c in gateway vllm embed aux; do [ -f "$ETC/tls/$c.crt" ] || WANT="$WANT $c"; done
if [ -n "$WANT" ]; then LAN_IP=$IP "$ROOT/scripts/make-certs.sh" $WANT; else ok "certificates already present"; fi
newkey() {  # file, content
  [ -s "$1" ] && return 0
  (umask 077; printf '%s\n' "$2" > "$1"); ok "created $1"
}
newkey "$ETC/secrets/log-key" "$(openssl rand -base64 32)"
newkey "$ETC/embed.env" "EMBED_API_KEY=sk-embed-$(openssl rand -hex 24)"
newkey "$ETC/aux.env" "AUX_API_KEY=sk-aux-$(openssl rand -hex 24)"

step "Configuration"
if [ -f "$ROOT/config.yaml" ]; then
  ok "config.yaml exists, left as it is"
else
  "$ROOT/.venv/bin/python" - "$ROOT" "$IP" "$WITH_EMBED" "$WITH_AUX" <<'PY'
import re, sys, yaml
root, ip, embed, aux = sys.argv[1], sys.argv[2], sys.argv[3] == "1", sys.argv[4] == "1"
s = open(f"{root}/config.example.yaml", encoding="utf-8").read()
for name, keep in (("embed", embed), ("aux", aux)):
    pat = re.compile(rf"\n[ \t]*# @{name}-begin\n(.*?)\n[ \t]*# @{name}-end", re.S)
    s = pat.sub((lambda m: "\n" + m.group(1)) if keep else "", s)
s = s.replace("/opt/glimmer/", root.rstrip("/") + "/").replace("https://gateway.example.com:8443", f"https://{ip}:8443")
cfg = yaml.safe_load(s)
for sec in ("upstreams", "models"):
    if cfg.get(sec) is None:
        s = re.sub(rf"^{sec}:( *#.*)?$", lambda m: f"{sec}: {{}}{m.group(1) or ''}", s, count=1, flags=re.M)
if not embed:
    s = s.replace("  embedding_model: embed", "  embedding_model: \"\"")
open(f"{root}/config.yaml", "w", encoding="utf-8").write(s)
PY
  ok "config.yaml written (address https://$IP:8443)"
fi
GATEWAY_CONFIG="$ROOT/config.yaml" "$ROOT/.venv/bin/python" -m gateway.cli check-config

if [ $WITH_EMBED = 1 ]; then
  step "Embeddings service (CPU)"
  venv "$ROOT/services/embed/.venv" "$ROOT/services/embed/requirements.txt"
  mkdir -p "$ROOT/models/embedding"
  "$ROOT/services/embed/.venv/bin/python" -c "
from fastembed import TextEmbedding
TextEmbedding('sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2', cache_dir='$ROOT/models/embedding')" >/dev/null
  ok "model sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
fi

if [ $WITH_AUX = 1 ]; then
  step "Rerank, speech-to-text and text-to-speech (CPU)"
  venv "$ROOT/services/aux/.venv" "$ROOT/services/aux/requirements.txt" --extra-index-url https://download.pytorch.org/whl/cpu --index-strategy unsafe-best-match
  HF="$ROOT/services/aux/.venv/bin/hf"
  [ -f "$ROOT/models/rerank/bge-reranker-v2-m3/config.json" ] || $HF download BAAI/bge-reranker-v2-m3 --local-dir "$ROOT/models/rerank/bge-reranker-v2-m3" >/dev/null
  ok "BAAI/bge-reranker-v2-m3 (Apache-2.0)"
  [ -f "$ROOT/models/stt/faster-whisper-large-v3-turbo/model.bin" ] || $HF download deepdml/faster-whisper-large-v3-turbo-ct2 --local-dir "$ROOT/models/stt/faster-whisper-large-v3-turbo" >/dev/null
  ok "deepdml/faster-whisper-large-v3-turbo-ct2 (MIT)"
  T="$ROOT/models/tts/kokoro-thai"; mkdir -p "$T"
  for f in kokoro_thai.onnx thai_som.npy config.json; do
    [ -s "$T/$f" ] || curl -fsSL --retry 5 --retry-all-errors --connect-timeout 15 -o "$T/$f" "https://github.com/awslabs/FastThaiG2P/releases/download/v0.3.0/$f"
  done
  ok "awslabs/FastThaiG2P v0.3.0 Kokoro Thai (Apache-2.0)"
fi

if [ $WITH_VLLM = 1 ]; then
  step "vLLM for the model library"
  command -v nvidia-smi >/dev/null || echo "   warning: nvidia-smi not found - install the NVIDIA driver before starting models"
  [ -x "$ROOT/.venv-vllm/bin/python" ] || $UV venv -q --python 3.12 "$ROOT/.venv-vllm"
  $UV pip install -q -p "$ROOT/.venv-vllm" vllm
  ok "$("$ROOT/.venv-vllm/bin/vllm" --version 2>/dev/null | tail -1)"
fi

step "Services (systemd)"
for f in "$ROOT"/deploy/systemd/*; do
  name=$(basename "$f")
  case $name in
    vault*.service|glimmer-boot-check.service) continue ;;  # optional, see docs/OPERATIONS.md
    glimmer-embed.service) [ $WITH_EMBED = 1 ] || continue ;;
    glimmer-aux.service) [ $WITH_AUX = 1 ] || continue ;;
  esac
  sed "s|@ROOT@|$ROOT|g" "$f" > "/etc/systemd/system/$name"
done
systemctl daemon-reload
UNITS="glimmer-gateway.socket glimmer-gateway.target glimmer-gateway-redirect.service glimmer-backup.timer"
[ $WITH_EMBED = 1 ] && UNITS="$UNITS glimmer-embed.service"
[ $WITH_AUX = 1 ] && UNITS="$UNITS glimmer-aux.service"
systemctl enable -q $UNITS
ok "enabled: $UNITS"

if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
  ufw allow 8443/tcp >/dev/null && ufw allow 8088/tcp >/dev/null && ok "firewall: opened 8443 (HTTPS) and 8088 (redirect)"
fi

step "Administrator"
PWFILE="$ETC/gateway-admin.txt"
if [ -s "$PWFILE" ]; then
  ok "an administrator was created before (see $PWFILE)"
else
  PW=$(GATEWAY_CONFIG="$ROOT/config.yaml" "$ROOT/.venv/bin/python" -m gateway.cli set-admin-password "$ADMIN" | tail -1)
  (umask 077; printf 'user: %s\npassword: %s\n# Change it after the first sign-in, then delete this file.\n' "$ADMIN" "$PW" > "$PWFILE")
  ok "administrator '$ADMIN' created; password saved to $PWFILE (root only)"
fi

if [ $START = 1 ]; then
  step "Starting"
  [ $WITH_EMBED = 1 ] && systemctl restart glimmer-embed
  [ $WITH_AUX = 1 ] && systemctl restart glimmer-aux
  systemctl restart glimmer-gateway.socket glimmer-gateway.target
  for i in $(seq 1 60); do
    curl -sf -o /dev/null --cacert "$ETC/tls/ca.crt" https://127.0.0.1:8443/readyz && break
    read -r -t 2 _ < /dev/zero 2>/dev/null || true
  done
  curl -s --cacert "$ETC/tls/ca.crt" https://127.0.0.1:8443/readyz && echo
fi

cat <<EOF

$(printf '\033[1;32m')Glimmer AI Gateway is installed.$(printf '\033[0m')

  Console   https://$IP:8443          (sign in as '$ADMIN', password in $PWFILE)
            Set up the authenticator app at the first sign-in, then set your own password (docs/INSTALL.md, step 3).
  API       https://$IP:8443/v1       (OpenAI and Anthropic compatible; create keys on the "API Keys" page)
  CA        $ETC/tls/ca.crt  - give this to clients so they trust the gateway

  Next: open "Model library & GPUs" to download and start a model, or add your own upstream in config.yaml.
  Guide: $ROOT/docs/INSTALL.md
EOF
