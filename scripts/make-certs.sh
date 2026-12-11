#!/bin/bash
# Creates the internal CA (once) and issues server certificates for the gateway and vLLM.
# usage: make-certs.sh [gateway|vllm|vault|embed|aux ...]   issue/renew the named server certs (default: all)
#        The CA is created only if missing. Restart the matching service after renewing its cert.
# Files land in /etc/glimmer/tls; private keys are root-only.
set -euo pipefail
DIR=${TLS_DIR:-/etc/glimmer/tls}
LAN_IP=${LAN_IP:-$(hostname -I | awk '{print $1}')}
HOST=$(hostname)
DAYS=${DAYS:-825}
umask 077
mkdir -p "$DIR"
cd "$DIR"

if [ ! -f ca.key ]; then
  openssl genrsa -out ca.key 4096 2>/dev/null
  # Explicit config: OpenSSL 1.1.1's default adds its own basicConstraints, which would duplicate ours.
  printf "[req]\ndistinguished_name=dn\nx509_extensions=v3\nprompt=no\n[dn]\nO=Glimmer\nCN=Glimmer Gateway Internal CA\n[v3]\nbasicConstraints=critical,CA:TRUE,pathlen:0\nkeyUsage=critical,keyCertSign,cRLSign\nsubjectKeyIdentifier=hash\n" > ca.cnf
  openssl req -x509 -new -key ca.key -sha256 -days 3650 -out ca.crt -config ca.cnf
  rm -f ca.cnf
  echo "created CA: $DIR/ca.crt"
fi

issue() {  # name, common name, subjectAltName
  openssl genrsa -out "$1.key.new" 2048 2>/dev/null
  openssl req -new -key "$1.key.new" -subj "/O=Glimmer/CN=$2" -out "$1.csr"
  printf "basicConstraints=CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\nsubjectAltName=%s\n" "$3" > "$1.ext"
  openssl x509 -req -in "$1.csr" -CA ca.crt -CAkey ca.key -CAcreateserial -sha256 -days "$DAYS" -extfile "$1.ext" -out "$1.crt.new" 2>/dev/null
  mv "$1.key.new" "$1.key"; mv "$1.crt.new" "$1.crt"; rm -f "$1.csr" "$1.ext"
  echo "issued $1.crt (expires $(openssl x509 -in "$1.crt" -noout -enddate | cut -d= -f2))"
}
WANT=${*:-gateway vllm vault embed aux}
for name in $WANT; do
  case $name in
    gateway) issue gateway "$HOST" "IP:$LAN_IP,IP:127.0.0.1,DNS:$HOST,DNS:localhost" ;;
    vllm)    issue vllm "vllm.local" "IP:127.0.0.1,DNS:localhost" ;;
    vault)   issue vault "vault.local" "IP:127.0.0.1,DNS:localhost"
             id vault >/dev/null 2>&1 && chown vault vault.key ;;
    embed)   issue embed "embed.local" "IP:127.0.0.1,DNS:localhost" ;;
    aux)     issue aux "aux.local" "IP:127.0.0.1,DNS:localhost" ;;
    *) echo "unknown certificate: $name" >&2; exit 1 ;;
  esac
  chmod 644 "$name.crt"; chmod 600 "$name.key"
done
chmod 644 ca.crt; chmod 600 ca.key
