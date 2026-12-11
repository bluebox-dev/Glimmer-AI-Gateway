# Operations guide

**English** · [ไทย](OPERATIONS.th.md)

Day-to-day running of a Glimmer AI Gateway installed with [`install.sh`](INSTALL.md). Paths assume
`/opt/glimmer`.

## Services

| Unit | What it is |
|---|---|
| `glimmer-gateway.socket` | Holds port 8443 and hands connections to both instances |
| `glimmer-gateway@1`, `@2` | Two gateway processes sharing the socket and the database; either can serve any request |
| `glimmer-gateway.target` | Starts and stops both instances and the redirect together |
| `glimmer-gateway-redirect` | Port 8088: sends browsers to HTTPS, refuses API calls over plain HTTP |
| `glimmer-embed`, `glimmer-aux` | Optional CPU services: embeddings; rerank, speech-to-text, text-to-speech |
| `glimmer-backup.timer` | Daily encrypted backup and restore test at 02:30 local time |
| `glimmer-model-*`, `glimmer-dl-*` | Models started from the model library, and their downloads (transient units; the gateway starts the models again after a reboot) |

```bash
systemctl status 'glimmer-*'
journalctl -u glimmer-gateway@1 -f
```

## Updating

```bash
cd /opt/glimmer
git pull
sudo ./install.sh --no-start        # new Python packages and unit files; keeps config, keys and data
sudo scripts/deploy.sh              # tests, config check, then restarts instance 1, waits, then instance 2
```

`deploy.sh` restarts one instance at a time. Each one stops taking new connections, finishes the
requests in progress and starts again, so clients see no downtime. Very long streaming requests
may be cut when their instance restarts; clients should retry.

## Configuration changes

`config.yaml` holds no secrets. After editing:

```bash
.venv/bin/python -m gateway.cli check-config
sudo systemctl kill -s HUP glimmer-gateway@1 glimmer-gateway@2      # or "Reload config" in the console
```

A config that fails validation is rejected and the running one stays. Most day-to-day settings
(API keys, teams and quotas, feature flags, aliases, models in the library) are changed in the
console and stored in the database, not in this file.

Access rules ("policy as code") live in `policies.yaml`, with their own tests:

```bash
.venv/bin/python -m gateway.cli policy-test
```

## Secrets

Every secret lives outside the repository:

| Secret | Location |
|---|---|
| Content encryption key (logs, conversations), AES-256 | `/etc/glimmer/secrets/log-key` |
| Embeddings and aux service keys | `/etc/glimmer/embed.env`, `/etc/glimmer/aux.env` |
| Upstream API keys you add | `/etc/glimmer/secrets/<name>` (or Vault) |
| Backup encryption key | `/etc/glimmer/backup.key` (created by the first backup) |
| TLS CA and certificates | `/etc/glimmer/tls/` |
| Administrator passwords, TOTP secrets, API key hashes | the database (`data/gateway.db`), hashed or encrypted |

In `config.yaml` a secret is referenced, never written:

```yaml
api_key: {source: file, path: /etc/glimmer/secrets/my-key}         # a root-only file
api_key: {source: envfile, path: /etc/glimmer/my.env, name: MY_KEY} # KEY=value file
api_key: {source: env, name: MY_KEY}                               # environment variable
api_key: {source: vault, path: gateway/my, field: api_key}          # HashiCorp Vault KV v2
```

The gateway re-reads secrets every `secrets.refresh_seconds` and right after an upstream answers
401, so a rotated upstream key is picked up without a restart.

**Keep a copy of `/etc/glimmer/backup.key` and `/etc/glimmer/secrets/log-key` somewhere else.**
Without the first, backups cannot be opened; without the second, stored conversations cannot be read.

### Optional: HashiCorp Vault

For sites that already run Vault, or want secrets in one audited place:

1. Install Vault and run it on `https://127.0.0.1:8200` with a certificate from
   `scripts/make-certs.sh vault`. Example units are in `deploy/systemd/vault.service` and
   `vault-unseal.service` (`scripts/vault-unseal.sh` unseals after a reboot from a root-only key file;
   move that key off the machine for stricter security).
2. Create an AppRole that can read `secret/gateway/*` and save its ids to
   `/etc/glimmer/vault/gateway-role-id` and `gateway-secret-id`.
3. Uncomment `secrets.vault` in `config.yaml` and change references to `{source: vault, ...}`.

`scripts/rotate-upstream-key.sh` shows a key rotation for a self-run vLLM whose key is kept in Vault.

## Backup and restore

The timer runs `python -m gateway.backup run` daily. Each backup holds a consistent copy of the
database, `config.yaml`, `policies.yaml`, the git history and `/etc/glimmer` (except `backup.key`),
encrypted with `/etc/glimmer/backup.key`. Right after writing it, the job restores it into a scratch
folder and checks that the database opens and the row counts match; the result is on the
**System & Data** page and in `backups/status.json`. `backup.keep` sets how many are kept.

```bash
sudo systemctl start glimmer-backup         # run one now
sudo .venv/bin/python -m gateway.backup verify
```

Restoring on a fresh machine:

```bash
# 1. install the same version with install.sh --no-start, then put back the key
sudo install -m 600 backup.key /etc/glimmer/backup.key
# 2. decrypt and unpack
openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass file:/etc/glimmer/backup.key \
  -in glimmer-YYYYmmdd-HHMMSS.tar.gz.enc -out restore.tar.gz
mkdir restore && tar -xzf restore.tar.gz -C restore
# 3. put the pieces back
sudo cp restore/gateway.db /opt/glimmer/data/gateway.db
sudo cp restore/config.yaml restore/policies.yaml /opt/glimmer/
sudo cp -a restore/etc-glimmer/. /etc/glimmer/
sudo systemctl start glimmer-gateway.socket glimmer-gateway.target
```

## Model library and GPUs

The **Model library & GPUs** page downloads models from Hugging Face into `models/hub/`, and runs
each one with vLLM (or llama.cpp for GGUF) as a systemd unit on the GPUs you choose, on a free port
between 8100 and 8149. The gateway adds the model under a short alias as soon as it answers, and
starts the models that were running again after a reboot.

- vLLM arguments that a model's own recipe needs (tool-call and reasoning parsers, speculative
  decoding, Mamba cache settings, …) are added automatically for known architectures; extra
  arguments can be given per model on the page.
- A model whose architecture the installed vLLM does not know can run from a vLLM Docker image:
  list the image under `hub.vllm_images` in `config.yaml`.
- A main model you run yourself (see `deploy/systemd/glimmer-vllm.service.example`) can be listed
  under `hub.builtin_units` so the page can move it between cards too.
- Paths (`hub.vllm`, `hub.llama_server`, `hub.hf`, `hub.dir`) can be changed under `hub:`.

A main model taken off its cards on purpose "rests": its names answer `503 model_resting` and no
outage alert is raised until it is put back.

## Monitoring and alerts

- `GET /healthz` (process alive) and `GET /readyz` (has a usable upstream) for load balancers.
- `GET /metrics` in Prometheus format, for this machine and signed-in administrators; set
  `metrics.token` to scrape from elsewhere.
- Alerts (error rate, time to first token, queue, certificate expiry, unusual use per key) go to the
  channels under `notify.channels`: Slack, LINE Messaging API, or e-mail. Test them from the
  **Alerts** page.
- `scripts/boot-check.sh` checks after a reboot that every installed unit came back by itself and
  writes the result to `logs/reboot-test.txt` (enable `glimmer-boot-check.service` and touch
  `/etc/glimmer/reboot-test-pending` before rebooting).

## Logs, privacy and retention

- Request metadata (who, which model, tokens, latency, status) is logged for every call.
- Conversation content is recorded only when `conversations.enabled` is on, encrypted with the
  log key, and readable only by administrators; every view is written to the audit log.
- The audit log of administrator actions is hash-chained; the console can verify the chain.
- `retention` sets how many days each kind of record is kept; old rows are purged daily.
- **System & Data** has export and erase per data subject (PDPA / GDPR requests).

Tell your users that conversations are recorded if you turn that on.

## Certificates

Certificates from `scripts/make-certs.sh` last 825 days; an alert fires 30 days before expiry.

```bash
sudo LAN_IP=192.0.2.10 scripts/make-certs.sh gateway      # renew (the CA is kept)
sudo systemctl restart glimmer-gateway@1 && sudo systemctl restart glimmer-gateway@2
```

## Single sign-on

Administrators can sign in with OpenID Connect (Keycloak, Entra ID, Google Workspace, …). Fill in
the `sso:` section of `config.yaml` (issuer, client id, a reference to the client secret, and the
`admins` / `viewers` e-mail patterns) and reload. The redirect URI is `https://<server>:8443/admin/sso/callback`.

## High availability

Two instances on one machine survive a process crash and allow rolling updates. For losing the
whole machine, see [high-availability.md](high-availability.md).

## Troubleshooting

| Symptom | Look at |
|---|---|
| `readyz` says `not_ready` | the **Overview** page, then `journalctl -u glimmer-gateway@1`; usually no upstream answers its health check |
| A model from the library does not start | `journalctl -u glimmer-model-<name>` (or the log button on the page); often not enough GPU memory or an unknown architecture |
| Clients get certificate errors | they do not trust `/etc/glimmer/tls/ca.crt` (see [INSTALL.md](INSTALL.md#5-trust-the-certificate-on-clients)) |
| `401 missing_api_key` | send `Authorization: Bearer <key>` or `x-api-key: <key>` |
| Locked out of the console | `sudo .venv/bin/python -m gateway.cli set-admin-password admin`; lost phone: `gateway.cli reset-2fa admin` |
