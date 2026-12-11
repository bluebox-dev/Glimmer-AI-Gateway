<div align="center">

**English** · [ไทย](README.th.md)

# Glimmer AI Gateway

**One secure, OpenAI- and Anthropic-compatible door to the AI models you run yourself.**

[![License: AGPL v3](https://img.shields.io/badge/license-AGPL%20v3-blue.svg)](LICENSE)
![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![Server: Ubuntu 24.04](https://img.shields.io/badge/server-Ubuntu%2024.04-E95420?logo=ubuntu&logoColor=white)
![Models: vLLM · llama.cpp](https://img.shields.io/badge/models-vLLM%20%C2%B7%20llama.cpp-30A2FF)
![API: OpenAI · Anthropic · MCP](https://img.shields.io/badge/API-OpenAI%20%C2%B7%20Anthropic%20%C2%B7%20MCP-555)
![Tests: 200+](https://img.shields.io/badge/tests-200%2B-2ea44f)

[Quick start](#quick-start) · [What's new](#whats-new) · [Architecture](#architecture) · [Installation guide](docs/INSTALL.md) · [Operations guide](docs/OPERATIONS.md)

</div>

Glimmer AI Gateway sits between your applications and your language models. Apps call it with the
OpenAI or Anthropic API they already speak, each with its own API key; the gateway decides which
model answers, checks every request against your rules, keeps sensitive data on your own machines,
and records who used what. Models run on your GPUs from a built-in model library (vLLM or
llama.cpp), or anywhere else that speaks the OpenAI API. Administrators run everything from a
bilingual Thai/English web console.

![Overview page of the console](docs/images/overview.png)

## Contents

- [What's new](#whats-new)
- [Features](#features)
- [Screenshots](#screenshots)
- [Architecture](#architecture)
  - [Components](#components)
  - [Request pipeline](#request-pipeline)
  - [Model library](#model-library)
  - [Trust and security model](#trust-and-security-model)
- [Quick start](#quick-start)
- [Using it from applications](#using-it-from-applications)
- [Repository layout](#repository-layout)
- [What is not in this repository](#what-is-not-in-this-repository)
- [Documentation](#documentation)
- [License](#license)

## What's new

December 2026:

- **Model library & GPUs.** Download a model from Hugging Face, choose its GPUs and start it from the
  console. The gateway runs it with vLLM (or llama.cpp for GGUF), applies the model's own serving
  recipe (tool-call and reasoning parsers, multi-token prediction, Mamba cache settings), and makes it
  callable at once under a short name. Models whose architecture needs a newer vLLM run from a vLLM
  Docker image instead.
- **Context sized by vLLM.** Models start with the largest context their GPUs can hold, up to the
  model's own limit (1M tokens on current long-context models), instead of a fixed number.
- **Anthropic Messages API.** `POST /v1/messages` with streaming, tools, images and token counting, so
  Claude Code and other Anthropic SDK apps can work against your own models.
- **Resting models.** A main model taken off its GPUs on purpose answers `503 model_resting` and stops
  raising outage alerts until it is put back.
- **One-command installation** for a fresh Ubuntu server, with optional CPU services for embeddings,
  rerank, speech-to-text and Thai text-to-speech.

## Features

- **Compatible APIs.** OpenAI chat and completions, embeddings, rerank, speech-to-text,
  text-to-speech and batches; the Anthropic Messages API; and an MCP gateway for tools. Existing
  SDKs and tools work by changing only the base URL and key.
- **Model library & GPUs.** Download, start, stop, move between GPUs and delete models from the
  console, with memory and utilisation per GPU. Models come back by themselves after a reboot.
- **Keys, teams and quotas.** One API key per application, each limited to chosen models, with
  rate limits, monthly token or cost budgets per key and team, and usage analytics per key.
- **Data stays where it belongs.** Every request has a classification level; from `confidential` up
  it may only reach models on your own machines. Personal data (Thai national ID numbers, phone
  numbers, e-mail, card numbers, …) is masked before anything leaves for an external model and
  restored in the answer.
- **Guardrails.** Prompt-injection detection, secret redaction in answers, blocked terms, image and
  media limits, SSRF protection for remote images, and JSON-schema structured output with one repair round.
- **Agent safety.** Tool-call validation and repair, per-session step, token and time limits, loop
  detection, and human approval for chosen tools through Slack, LINE or e-mail.
- **Policy as code.** Access rules in `policies.yaml` (by team, model, time, IP, classification) with
  their own tests, checked before every deploy.
- **Reliable by default.** Health checks, retries with backoff, circuit breakers, queues with
  backpressure, idempotency keys, fallbacks between upstreams, load-balanced pools with prefix
  affinity, and two gateway instances behind one socket for rolling, zero-downtime updates.
- **Cost control.** Per-model prices, budgets and alerts, an off-peak batch window, a semantic cache
  per application, and model cascades that try a small model first.
- **See everything.** Live overview, request logs, Prometheus metrics, SLO reports, and alerts on
  error rate, latency, queue length, certificate expiry and unusual use of a key.
- **Accountable.** Encrypted conversation records (optional), a hash-chained audit log of every
  administrator action, retention per record type, and per-person export and erase for PDPA / GDPR.
- **Secure administration.** Password plus authenticator app (TOTP) with recovery codes, optional
  OpenID Connect single sign-on, and read-only viewer accounts.
- **Keep it running.** Daily encrypted backups that are restored and checked automatically.
- **Bilingual console** in Thai and English with dark and light themes, a Playground, and a
  developer portal with ready-to-copy examples for each key.

## Screenshots

Taken from a fresh installation made with `install.sh`; names and numbers are sample values.

| | |
|---|---|
| **Sign-in** with password and authenticator code | **Overview** of traffic, models and alerts |
| ![Sign-in page](docs/images/login.png) | ![Overview page](docs/images/overview.png) |
| **Model library & GPUs**: download and run models | **API keys** with per-key models and limits |
| ![Model library](docs/images/models.png) | ![API keys page](docs/images/keys.png) |
| **Developer portal** with ready-made examples | **System & Data**: backups, retention, feature flags |
| ![Developer portal](docs/images/portal.png) | ![System page](docs/images/system.png) |

## Architecture

### Components

One server runs everything. Only ports 8443 (HTTPS) and 8088 (redirect to HTTPS) are open to the
network; every internal service listens on loopback with TLS from the gateway's own certificate authority.

```mermaid
flowchart LR
    apps["Applications<br/>(OpenAI / Anthropic SDKs,<br/>Claude Code, MCP clients)"]
    admin["Administrator<br/>(browser)"]

    subgraph server["Glimmer server · Ubuntu 24.04"]
        sock["glimmer-gateway.socket<br/>:8443 TLS"]
        gw1["gateway @1"]
        gw2["gateway @2"]
        db[("SQLite<br/>keys, logs, audit,<br/>quotas, settings")]
        hub["Model library<br/>one systemd unit per model"]
        vllm["vLLM / llama.cpp<br/>:8100-8149"]
        embed["embed service<br/>:8001 (CPU)"]
        aux["aux service<br/>rerank · STT · TTS<br/>:8002 (CPU)"]
        secrets[("/etc/glimmer<br/>keys, TLS, secrets")]
        backup["daily backup<br/>+ restore test"]
    end

    ext["External model APIs<br/>(optional)"]
    notify["Slack · LINE · e-mail<br/>(optional)"]
    hf["Hugging Face"]

    apps -- "HTTPS 8443<br/>API key" --> sock
    admin -- "HTTPS 8443<br/>password + TOTP" --> sock
    sock --> gw1
    sock --> gw2
    gw1 --> db
    gw2 --> db
    gw1 -- "TLS, loopback" --> vllm
    gw1 --> embed
    gw1 --> aux
    gw1 -. "PII masked" .-> ext
    gw1 -. "alerts, approvals" .-> notify
    gw1 --> hub
    hub -- "starts" --> vllm
    hub -. "downloads" .-> hf
    gw1 --> secrets
    backup --> db
```

| Service | Role | Network |
|---|---|---|
| `glimmer-gateway@1`, `@2` | Console, admin API and model API; two processes share one socket and one database | `0.0.0.0:8443` (shared socket), admin `127.0.0.1:8451/8452` |
| `glimmer-gateway-redirect` | Sends browsers to HTTPS; refuses API calls over plain HTTP | `0.0.0.0:8088` |
| `glimmer-model-*` | One vLLM or llama.cpp server per running model, started by the model library | `127.0.0.1:8100-8149` |
| `glimmer-embed` (optional) | Multilingual embeddings on the CPU | `127.0.0.1:8001` |
| `glimmer-aux` (optional) | Rerank, Whisper speech-to-text and Thai Kokoro text-to-speech on the CPU | `127.0.0.1:8002` |
| `glimmer-backup.timer` | Encrypted daily backup, then a restore test | — |

### Request pipeline

Every request goes through the same steps, in this order. It is refused at the first step it
fails, with an error that names the rule.

```mermaid
flowchart LR
    req["Request"] --> auth["API key<br/>+ allowed models"]
    auth --> pol["Policies<br/>(policies.yaml)"]
    pol --> quota["Rate limit<br/>+ budget"]
    quota --> cls{"Classification"}
    cls -- "confidential and up" --> local["local models only"]
    cls -- "lower" --> any["any allowed upstream"]
    local --> guard["Guardrails<br/>PII, injection,<br/>media, SSRF"]
    any --> guard
    guard --> route["Route<br/>alias, pool, fallback,<br/>circuit breaker, queue"]
    route --> up["Upstream model"]
    up --> out["Output checks<br/>secrets, blocked terms,<br/>tool calls, JSON schema"]
    out --> log["Log, metrics,<br/>encrypted record"]
    log --> resp["Response<br/>(stream or JSON)"]
```

### Model library

```mermaid
sequenceDiagram
    autonumber
    actor A as Administrator
    participant G as Gateway
    participant S as systemd
    participant V as vLLM

    A->>G: Download "org/model" (optional Hugging Face token)
    G->>S: transient unit: hf download into models/hub/
    S-->>G: done; size and licence recorded
    A->>G: Start on GPUs 0,1
    G->>G: read config.json: architecture, recipe arguments, tensor parallel size
    G->>S: transient unit: vllm serve on a free port, TLS, its own API key
    S->>V: start
    G->>V: wait for /health
    G->>G: add upstream and alias, reload config on every instance
    A->>G: apps call the alias right away
```

### Trust and security model

| Layer | Protection |
|---|---|
| Transport | TLS on the public port and on every internal hop, from an internal CA; HSTS on the console |
| Applications | API keys stored only as hashes, each limited to chosen models, with rate limits and budgets; rotate or revoke at any time |
| Administrators | Password plus TOTP with recovery codes, or OpenID Connect SSO; admin and read-only roles; repeated failed sign-ins from one address are throttled |
| Console | Content-Security-Policy, no framing by other sites, HttpOnly `SameSite=Strict` session cookies |
| Data | Classification routing keeps confidential data on local models; reversible PII masking for external models; SSRF guard on remote media |
| Secrets | Never in `config.yaml` or Git: root-only files under `/etc/glimmer`, environment files, or HashiCorp Vault; re-read without a restart |
| Storage | Conversation records and sensitive log fields encrypted with AES-256-GCM; backups encrypted with their own key |
| Audit | Every administrator action in a hash-chained log the console can verify |
| Process | Gateway units run under systemd sandboxing (`ProtectSystem=strict`, only the data folder writable); model servers listen on loopback with their own keys |

## Quick start

Requirements: Ubuntu 22.04 or 24.04 with systemd, 4 CPU cores, 8 GB RAM, 20 GB of free disk plus
your models, and Internet access during installation. An NVIDIA GPU is needed only to run models
on this machine.

```bash
sudo mkdir -p /opt/glimmer && sudo chown "$USER" /opt/glimmer
git clone https://github.com/bluebox-dev/Glimmer-AI-Gateway.git /opt/glimmer
cd /opt/glimmer
sudo ./install.sh                      # add --with-vllm on a GPU server, --with-aux for rerank and speech
```

The script installs Python 3.12 with [uv](https://github.com/astral-sh/uv), creates the TLS
certificates and random keys under `/etc/glimmer`, writes `config.yaml`, installs and starts the
systemd services, and creates the first administrator, whose password it saves to
`/etc/glimmer/gateway-admin.txt`. It is safe to run again and never overwrites existing keys,
configuration or data. Then open `https://<server>:8443`, sign in, and set up the authenticator app.

The full walkthrough, including adding a model and trusting the certificate on clients, is in
[docs/INSTALL.md](docs/INSTALL.md).

## Using it from applications

Create a key on the **API Keys** page, then:

```python
from openai import OpenAI
client = OpenAI(base_url="https://<server>:8443/v1", api_key="<key>")
reply = client.chat.completions.create(model="my-model", messages=[{"role": "user", "content": "สวัสดีครับ"}])
print(reply.choices[0].message.content)
```

```bash
# Claude Code or any Anthropic SDK app (map claude-* to your model under anthropic.model_map)
export ANTHROPIC_BASE_URL=https://<server>:8443
export ANTHROPIC_API_KEY=<key>
export NODE_EXTRA_CA_CERTS=/path/to/ca.crt
```

| Endpoint | Purpose |
|---|---|
| `POST /v1/chat/completions`, `/v1/completions` | Chat and text completion: streaming, tools, images |
| `POST /v1/messages`, `/v1/messages/count_tokens` | Anthropic Messages API |
| `POST /v1/embeddings`, `/v1/rerank` | Embeddings and reranking |
| `POST /v1/audio/transcriptions`, `/v1/audio/speech` | Speech-to-text and text-to-speech |
| `POST /v1/batches` | Batch jobs run in the off-peak window |
| `GET /v1/models`, `GET /v1/me` | The models this key may use, and its own usage and limits |
| `POST /mcp/<server>` | MCP tools registered by the administrator, with per-key permissions and approvals |

## Repository layout

```text
.
├── gateway/                 The gateway (Python, Starlette + uvicorn)
│   ├── main.py              ASGI app: model API, admin API, console, background jobs
│   ├── proxy.py             Request pipeline: auth, classification, routing, streaming, logging
│   ├── anthropic.py         Anthropic Messages API on top of the OpenAI pipeline
│   ├── modelhub.py          Model library: downloads, vLLM / llama.cpp units, GPUs
│   ├── guardrails.py        PII masking, prompt-injection heuristics, output filters
│   ├── policy.py            Policy-as-code engine
│   ├── agent.py             Tool-call validation and repair, loop detection
│   ├── mcp.py               MCP gateway
│   ├── resilience.py        Health checks, retries, circuit breaker, backpressure
│   ├── quota.py, cache.py   Budgets and rate limits, semantic cache
│   ├── batch.py             Off-peak batch jobs
│   ├── alerts.py, notify.py Alerts and Slack / LINE / e-mail channels
│   ├── store.py, crypto.py  SQLite store, AES-256-GCM field encryption
│   ├── secretstore.py       Secrets from files, environment, or Vault
│   ├── totp.py, sso.py      Administrator two-factor sign-in and OpenID Connect
│   ├── backup.py            Encrypted backup and restore test
│   └── cli.py               check-config, policy-test, set-admin-password, create-key
├── web/                     Console and developer portal: plain HTML, CSS and JavaScript, no build step
├── services/
│   ├── embed/               CPU embeddings service (fastembed)
│   └── aux/                 CPU rerank, speech-to-text and Thai text-to-speech
├── deploy/systemd/          Unit templates installed by install.sh
├── scripts/                 Certificates, CI, rolling deploy, smoke test, boot check, Vault helpers
├── tests/                   200+ tests that need no GPU, plus browser checks of the console
├── docs/                    Installation and operations guides, high availability, screenshots
├── config.example.yaml      Annotated configuration; install.sh turns it into config.yaml
├── policies.yaml            Example access policies with their tests
├── install.sh               One-command installation for Ubuntu
├── LICENSE                  GNU AGPL v3
└── NOTICE                   Copyright and third-party notices
```

| Component | Language | Runs on | Purpose |
|---|---|---|---|
| `gateway` | Python 3.12 | Server (systemd) | API, routing, security, console back end |
| `web` | HTML/CSS/JS | Browser | Administrator console and developer portal |
| `services/embed`, `services/aux` | Python | Server CPU (optional) | Embeddings, rerank, speech |
| model servers | vLLM / llama.cpp | Server GPU (optional) | The models themselves |

## What is not in this repository

Every secret is generated on the server at install time or entered in the console, and never stored in Git.

| Not included | Location on the server | Created by |
|---|---|---|
| `config.yaml` (your models, upstreams, address) | `/opt/glimmer/config.yaml` | `install.sh`, from `config.example.yaml` |
| TLS CA, certificates and private keys | `/etc/glimmer/tls/` | `scripts/make-certs.sh` |
| Content encryption key, service keys, upstream keys | `/etc/glimmer/secrets/`, `/etc/glimmer/*.env` | `install.sh`, or you |
| Backup encryption key | `/etc/glimmer/backup.key` | the first backup |
| First administrator's password | `/etc/glimmer/gateway-admin.txt` (delete after the first sign-in) | `install.sh` |
| Database: API keys (hashed), logs, audit, settings | `/opt/glimmer/data/` | normal use |
| Models | `/opt/glimmer/models/` | the model library, or `install.sh` for the CPU services |
| Backups | `/opt/glimmer/backups/` | `glimmer-backup.timer` |

Models are downloaded from their publishers under their own licences; the console shows each
model's licence.

## Documentation

| Document | Language |
|---|---|
| [Installation guide](docs/INSTALL.md): from an empty server to the first request | English · [ไทย](docs/INSTALL.th.md) |
| [Operations guide](docs/OPERATIONS.md): updates, secrets, Vault, backup and restore, model library, alerts, privacy, troubleshooting | English · [ไทย](docs/OPERATIONS.th.md) |
| [High availability](docs/high-availability.md): what two instances cover, and adding a second host | English |
| [config.example.yaml](config.example.yaml): every setting, with comments | Thai comments |

## License

Copyright (C) 2026 Thanakorn Kriangudom

Designed and developed by Thanakorn Kriangudom, with Claude (Anthropic) assisting with code,
security review and documentation.

Released under the [GNU Affero General Public License v3.0](LICENSE) (AGPL-3.0-or-later). See
[NOTICE](NOTICE) for the copyright notice. In short: you may use, modify and redistribute Glimmer AI
Gateway, but if you run a modified version for others over a network, you must offer them the
source of that version under the same licence. The `LICENSE` file is the binding text.

The IBM Plex and Inter typefaces in `web/fonts/` are used under the SIL Open Font License 1.1.
"OpenAI", "Claude" and "Anthropic" are trademarks of their owners; this project is not affiliated
with them and only implements their public API formats.
