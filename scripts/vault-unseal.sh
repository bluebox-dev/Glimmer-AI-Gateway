#!/bin/bash
# Unseals Vault after a (re)start using the key kept in a root-only file.
# Trade-off: this keeps the service self-starting after a reboot. For stricter security, move
# /etc/glimmer/vault/unseal.key off this machine and unseal by hand (`vault operator unseal`).
set -u
export VAULT_ADDR=https://127.0.0.1:8200 VAULT_CACERT=/etc/glimmer/tls/ca.crt
KEY=/etc/glimmer/vault/unseal.key
[ -s "$KEY" ] || { echo "no unseal key at $KEY - unseal manually"; exit 0; }
for i in $(seq 1 30); do
  out=$(vault status -format=json 2>/dev/null); rc=$?
  if [ $rc -eq 0 ]; then echo "vault is unsealed"; exit 0; fi
  if [ $rc -eq 2 ] && [ -n "$out" ]; then
    vault operator unseal "$(cat "$KEY")" >/dev/null && { echo "vault unsealed"; exit 0; }
  fi
  read -r -t 1 _ < /dev/zero 2>/dev/null || true   # wait 1s without spawning sleep
done
echo "vault did not become ready"; exit 1
