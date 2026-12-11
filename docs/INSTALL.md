# Installation guide

**English** · [ไทย](INSTALL.th.md)

From an empty Ubuntu server to the first chat request through the gateway.

## 1. Requirements

| | Minimum | Notes |
|---|---|---|
| OS | Ubuntu 22.04 or 24.04 LTS, with systemd | Other systemd distributions work with their own package names |
| CPU / RAM | 4 cores, 8 GB | 16 GB or more with `--with-aux` (rerank, speech) |
| Disk | 20 GB | plus the size of the models you download (a 30B model in BF16 is about 60 GB) |
| GPU | optional | NVIDIA GPU with driver 550 or newer to run models from the model library |
| Network | Internet during installation | a static address for clients; ports 8443 (HTTPS) and 8088 (redirect) |

The gateway itself needs no GPU. Without one you can still point it at any OpenAI-compatible
server (vLLM, llama.cpp, Ollama, a cloud API) as an upstream.

## 2. Install

```bash
sudo mkdir -p /opt/glimmer && sudo chown "$USER" /opt/glimmer
git clone https://github.com/bluebox-dev/Glimmer-AI-Gateway.git /opt/glimmer
cd /opt/glimmer
sudo ./install.sh
```

Options:

| Option | Effect |
|---|---|
| `--with-vllm` | Installs vLLM into `.venv-vllm` so the **Model library & GPUs** page can run models on your GPUs |
| `--with-aux` | Installs rerank (`/v1/rerank`), speech-to-text (`/v1/audio/transcriptions`) and Thai text-to-speech (`/v1/audio/speech`) on the CPU, about 4 GB of models |
| `--no-embed` | Skips the CPU embeddings service (`/v1/embeddings`, used by the semantic cache) |
| `--ip ADDRESS` | The address clients use. Default: the machine's first address |
| `--admin NAME` | Name of the first administrator. Default: `admin` |
| `--no-start` | Install everything but do not start the services |

What the script does, in order:

1. Installs the system packages (`curl`, `openssl`, `git`, `sqlite3`, plus `ffmpeg` for `--with-aux`).
2. Installs [uv](https://github.com/astral-sh/uv) and creates a Python 3.12 environment in `.venv`.
3. Creates an internal certificate authority and server certificates in `/etc/glimmer/tls`
   (`scripts/make-certs.sh`) and random keys in `/etc/glimmer` (root only).
4. Writes `config.yaml` from `config.example.yaml` with your paths and address, then validates it.
5. Installs the optional services and downloads their models.
6. Installs and enables the systemd units from `deploy/systemd/`.
7. Creates the first administrator and saves the generated password to `/etc/glimmer/gateway-admin.txt` (root only).
8. Starts everything and waits until `https://127.0.0.1:8443/readyz` answers.

Running it again is safe: an existing `config.yaml`, keys, certificates, data and administrators are
never overwritten. Run it again with a new option (for example `--with-aux`) to add that part later.

## 3. First sign-in

```bash
sudo cat /etc/glimmer/gateway-admin.txt
```

Open `https://<server address>:8443` in a browser. The certificate is issued by the gateway's own
CA, so the browser warns until you trust it (step 5). Sign in with the user name and password,
then scan the QR code with an authenticator app (Google Authenticator, Microsoft Authenticator,
1Password, …). Every later sign-in asks for the 6-digit code. Save the recovery codes it shows.

Then set a password of your own and delete the file (a password typed on the command line stays in
your shell history, so the command reads it from the prompt):

```bash
cd /opt/glimmer
read -rsp "New password: " PW && echo && sudo .venv/bin/python -m gateway.cli set-admin-password admin "$PW" >/dev/null; unset PW
sudo rm /etc/glimmer/gateway-admin.txt
```

More administrators are added on the **Administrators** page; each one gets a starting password
and sets up the authenticator at the first sign-in.

## 4. Add a model

There are two ways.

**A. Model library (GPU server, installed with `--with-vllm`).** Open **Model library & GPUs**,
paste a Hugging Face model id (for example `Qwen/Qwen3-8B`), and press **Download**. When it is on
disk, pick the GPUs and press **Start**. The gateway runs vLLM in a systemd unit, waits for it, and
adds the model under a short name that apps can call at once. GGUF files run with llama.cpp if
`hub.llama_server` points at a `llama-server` binary. Gated models need a Hugging Face token,
entered on the same page.

**B. Your own server.** Any OpenAI-compatible endpoint. Put its key in a root-only file and add it
to `config.yaml`:

```bash
sudo sh -c 'umask 077; echo "sk-your-key" > /etc/glimmer/secrets/my-vllm-key'
```

```yaml
upstreams:
  my-vllm:
    base_url: http://10.0.0.5:8000          # https:// with ca_file: for TLS
    location: local                          # local | external (external gets PII masking)
    api_key: {source: file, path: /etc/glimmer/secrets/my-vllm-key}
    health_path: /health

models:
  my-model:                                  # the name apps send
    upstream: my-vllm
    target: Qwen/Qwen3-8B                    # the name the upstream knows
    context_length: 32768
    max_tokens_cap: 8192
```

Check and apply without a restart:

```bash
cd /opt/glimmer && .venv/bin/python -m gateway.cli check-config
sudo systemctl kill -s HUP glimmer-gateway@1 glimmer-gateway@2
```

(or press **Reload config** on the **System & data** page).

## 5. Trust the certificate on clients

Clients must trust `/etc/glimmer/tls/ca.crt`. It can also be downloaded from
`https://<server>:8443/ca.crt`.

| Client | How |
|---|---|
| Ubuntu / Debian | `sudo cp ca.crt /usr/local/share/ca-certificates/glimmer.crt && sudo update-ca-certificates` |
| Windows | double-click `ca.crt` → Install → Local Machine → *Trusted Root Certification Authorities* |
| macOS | `sudo security add-trusted-cert -d -r trustRoot -k /Library/Keychains/System.keychain ca.crt` |
| Python (`openai`, `httpx`) | `export SSL_CERT_FILE=/path/ca.crt` |
| Node.js (Claude Code, …) | `export NODE_EXTRA_CA_CERTS=/path/ca.crt` |

If you have a real domain and certificate, replace `/etc/glimmer/tls/gateway.crt` and `gateway.key`
with them and restart the gateway.

## 6. Create an API key and call the gateway

On the **API Keys** page press **Create key**, choose which models it may use, and copy the key
(it is shown once).

```bash
curl https://<server>:8443/v1/chat/completions --cacert ca.crt \
  -H "Authorization: Bearer $GATEWAY_KEY" -H "Content-Type: application/json" \
  -d '{"model": "my-model", "messages": [{"role": "user", "content": "Hello"}]}'
```

OpenAI SDK:

```python
from openai import OpenAI
client = OpenAI(base_url="https://<server>:8443/v1", api_key="<key>")
print(client.chat.completions.create(model="my-model", messages=[{"role": "user", "content": "Hello"}]).choices[0].message.content)
```

Anthropic-format clients such as Claude Code: map the `claude-*` names to one of your models under
`anthropic.model_map` in `config.yaml`, then

```bash
export ANTHROPIC_BASE_URL=https://<server>:8443
export ANTHROPIC_API_KEY=<key>
export NODE_EXTRA_CA_CERTS=/path/ca.crt
```

The **Developer portal** (`https://<server>:8443/portal`) shows ready-made examples for each key.

## 7. Check that everything works

```bash
cd /opt/glimmer
curl -s --cacert /etc/glimmer/tls/ca.crt https://127.0.0.1:8443/readyz
sudo .venv/bin/python scripts/smoke.py https://127.0.0.1:8443     # a real chat request, needs a model
systemctl status 'glimmer-*'
```

Tests (no GPU needed):

```bash
.venv/bin/python -m pip install -r requirements-dev.txt   # or: uv pip install -p .venv -r requirements-dev.txt
scripts/ci.sh
```

## Ports

| Port | Service | Reachable from |
|---|---|---|
| 8443 | Gateway (console and API), HTTPS | the network |
| 8088 | Redirects browsers to 8443; refuses API calls over plain HTTP | the network |
| 8451, 8452 | Gateway instances 1 and 2, health and admin | loopback |
| 8001, 8002 | Embeddings and rerank/speech services | loopback |
| 8100–8149 | Models started from the model library | loopback |

## Uninstall

```bash
sudo systemctl disable --now glimmer-gateway.socket glimmer-gateway.target glimmer-gateway-redirect \
  glimmer-backup.timer glimmer-embed glimmer-aux 2>/dev/null
sudo rm -f /etc/systemd/system/glimmer-* && sudo systemctl daemon-reload
sudo rm -rf /opt/glimmer /etc/glimmer      # deletes all data, keys and backups
```

Next: [Operations guide](OPERATIONS.md).
