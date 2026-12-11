<div align="center">

[English](README.md) · **ไทย**

# Glimmer AI Gateway

**ประตูเดียวที่ปลอดภัย พูดภาษา OpenAI และ Anthropic ได้ สู่โมเดล AI ที่คุณรันเอง**

[![License: AGPL v3](https://img.shields.io/badge/license-AGPL%20v3-blue.svg)](LICENSE)
![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![Server: Ubuntu 24.04](https://img.shields.io/badge/server-Ubuntu%2024.04-E95420?logo=ubuntu&logoColor=white)
![Models: vLLM · llama.cpp](https://img.shields.io/badge/models-vLLM%20%C2%B7%20llama.cpp-30A2FF)
![API: OpenAI · Anthropic · MCP](https://img.shields.io/badge/API-OpenAI%20%C2%B7%20Anthropic%20%C2%B7%20MCP-555)
![Tests: 200+](https://img.shields.io/badge/tests-200%2B-2ea44f)

[เริ่มต้นใช้งาน](#เริ่มต้นใช้งาน) · [มีอะไรใหม่](#มีอะไรใหม่) · [สถาปัตยกรรม](#สถาปัตยกรรม) · [คู่มือติดตั้ง](docs/INSTALL.th.md) · [คู่มือดูแลระบบ](docs/OPERATIONS.th.md)

</div>

Glimmer AI Gateway อยู่ระหว่างแอปของคุณกับโมเดลภาษา แอปเรียกด้วย API ของ OpenAI หรือ Anthropic
ที่ใช้อยู่แล้ว โดยมี API key ของตัวเองแอปละหนึ่งอัน gateway เป็นผู้เลือกว่าโมเดลไหนตอบ ตรวจทุกคำขอตามกฎ
ที่คุณตั้ง เก็บข้อมูลอ่อนไหวไว้ในเครื่องของคุณเอง และบันทึกว่าใครใช้อะไร โมเดลรันบน GPU ของคุณจาก
คลังโมเดลในตัว (vLLM หรือ llama.cpp) หรือจากที่ใดก็ได้ที่รองรับ OpenAI API ผู้ดูแลจัดการทั้งหมดผ่าน
หน้าเว็บสองภาษา ไทย/อังกฤษ

![หน้าภาพรวมของ console](docs/images/overview.png)

## สารบัญ

- [มีอะไรใหม่](#มีอะไรใหม่)
- [ความสามารถ](#ความสามารถ)
- [ภาพหน้าจอ](#ภาพหน้าจอ)
- [สถาปัตยกรรม](#สถาปัตยกรรม)
  - [ส่วนประกอบ](#ส่วนประกอบ)
  - [เส้นทางของคำขอ](#เส้นทางของคำขอ)
  - [คลังโมเดล](#คลังโมเดล)
  - [ความเชื่อถือและความปลอดภัย](#ความเชื่อถือและความปลอดภัย)
- [เริ่มต้นใช้งาน](#เริ่มต้นใช้งาน)
- [เรียกใช้จากแอป](#เรียกใช้จากแอป)
- [โครงสร้าง repository](#โครงสร้าง-repository)
- [สิ่งที่ไม่อยู่ใน repository นี้](#สิ่งที่ไม่อยู่ใน-repository-นี้)
- [เอกสาร](#เอกสาร)
- [สัญญาอนุญาต](#สัญญาอนุญาต)

## มีอะไรใหม่

ธันวาคม 2026:

- **คลังโมเดลและ GPU** ดาวน์โหลดโมเดลจาก Hugging Face เลือก GPU แล้วกดเริ่มจากหน้าเว็บ gateway รันด้วย
  vLLM (หรือ llama.cpp สำหรับไฟล์ GGUF) ใส่ค่าที่โมเดลนั้นต้องใช้ให้เอง (parser ของ tool call และ reasoning,
  multi-token prediction, ค่า cache ของ Mamba) แล้วให้แอปเรียกได้ทันทีด้วยชื่อสั้น ๆ โมเดลที่ต้องใช้ vLLM
  รุ่นใหม่กว่าที่ติดตั้งไว้ รันจาก Docker image ของ vLLM ได้
- **context ตามที่ GPU รับได้** โมเดลเริ่มด้วย context ยาวที่สุดที่หน่วยความจำ GPU รับได้ ไม่เกินขีดของ
  โมเดลเอง (1M token ในโมเดล long-context ปัจจุบัน) แทนตัวเลขตายตัว
- **Anthropic Messages API** `POST /v1/messages` รองรับ streaming, tools, รูปภาพ และนับ token
  Claude Code และแอปที่ใช้ Anthropic SDK จึงทำงานกับโมเดลของคุณเองได้
- **พักโมเดล** โมเดลหลักที่ถอดออกจาก GPU โดยตั้งใจจะตอบ `503 model_resting` และไม่แจ้งเตือนว่าล่ม
  จนกว่าจะใส่กลับ
- **ติดตั้งด้วยคำสั่งเดียว** บน Ubuntu เครื่องใหม่ พร้อมบริการเสริมบน CPU: embeddings, rerank,
  ถอดเสียง และสังเคราะห์เสียงภาษาไทย

## ความสามารถ

- **API ที่เข้ากันได้** OpenAI chat และ completions, embeddings, rerank, ถอดเสียง, สังเคราะห์เสียง และ
  batch; Anthropic Messages API; และ MCP gateway สำหรับ tools SDK และเครื่องมือเดิมใช้ได้โดยเปลี่ยนแค่
  base URL กับ key
- **คลังโมเดลและ GPU** ดาวน์โหลด เริ่ม หยุด ย้ายการ์ด และลบโมเดลจากหน้าเว็บ เห็นหน่วยความจำและการใช้งาน
  ของ GPU แต่ละใบ โมเดลกลับมาเองหลัง reboot
- **Key ทีม และโควตา** API key แอปละอัน กำหนดได้ว่าใช้โมเดลไหน มี rate limit งบ token หรือค่าใช้จ่าย
  รายเดือนต่อ key และต่อทีม และ analytics ราย key
- **ข้อมูลอยู่ในที่ที่ควรอยู่** ทุกคำขอมีระดับความลับ ตั้งแต่ `confidential` ขึ้นไปไปได้เฉพาะโมเดลในเครื่อง
  ข้อมูลส่วนบุคคล (เลขบัตรประชาชน เบอร์โทร อีเมล เลขบัตร ฯลฯ) ถูกปิดบังก่อนส่งไปโมเดลภายนอก และใส่คืน
  ในคำตอบ
- **Guardrails** ตรวจ prompt injection ปิดบัง secret ในคำตอบ คำต้องห้าม จำกัดรูปและสื่อ ป้องกัน SSRF
  เวลาดึงรูปจาก URL และ structured output ตาม JSON schema พร้อมให้โมเดลแก้หนึ่งรอบ
- **ความปลอดภัยของ agent** ตรวจและซ่อม tool call จำกัดจำนวนขั้น token และเวลาต่องาน ตรวจการวนซ้ำ และ
  ให้คนอนุมัติ tool ที่เลือกไว้ผ่าน Slack, LINE หรืออีเมล
- **Policy as code** กฎการเข้าถึงใน `policies.yaml` (ตามทีม โมเดล เวลา IP ระดับความลับ) พร้อมชุดทดสอบ
  ของตัวเอง ตรวจก่อน deploy ทุกครั้ง
- **ทนทานตั้งแต่ต้น** health check, retry พร้อม backoff, circuit breaker, คิวและ backpressure,
  idempotency key, fallback ระหว่างปลายทาง, pool กระจายโหลดพร้อม prefix affinity และ gateway สองตัวบน
  socket เดียว อัปเดตได้โดยไม่มี downtime
- **คุมค่าใช้จ่าย** ราคาต่อโมเดล งบและการแจ้งเตือน ช่วงเวลา batch นอกเวลางาน semantic cache รายแอป และ
  model cascade ที่ลองโมเดลเล็กก่อน
- **มองเห็นทุกอย่าง** ภาพรวมแบบสด log คำขอ Prometheus metrics รายงาน SLO และแจ้งเตือนเมื่อ error สูง
  ตอบช้า คิวยาว ใบรับรองใกล้หมดอายุ หรือ key ถูกใช้ผิดปกติ
- **ตรวจสอบย้อนหลังได้** บันทึกบทสนทนาแบบเข้ารหัส (เลือกเปิด) audit log ทุกการกระทำของผู้ดูแลแบบ
  hash chain กำหนดระยะเก็บแต่ละประเภท และ export / ลบข้อมูลรายบุคคลตาม PDPA
- **ผู้ดูแลเข้าระบบอย่างปลอดภัย** รหัสผ่าน + แอป Authenticator (TOTP) พร้อมรหัสกู้คืน, SSO แบบ
  OpenID Connect และบัญชีดูอย่างเดียว
- **ระบบไม่หาย** backup เข้ารหัสทุกวัน และทดสอบกู้คืนให้อัตโนมัติ
- **หน้าเว็บสองภาษา** ไทยและอังกฤษ ธีมมืดและสว่าง มี Playground และ developer portal ที่มีตัวอย่าง
  โค้ดพร้อมคัดลอกสำหรับแต่ละ key

## ภาพหน้าจอ

ถ่ายจากการติดตั้งใหม่ด้วย `install.sh` ชื่อและตัวเลขเป็นค่าตัวอย่าง

| | |
|---|---|
| **เข้าสู่ระบบ** ด้วยรหัสผ่านและรหัสจาก Authenticator | **ภาพรวม** ปริมาณใช้งาน โมเดล และการแจ้งเตือน |
| ![หน้าเข้าสู่ระบบ](docs/images/login.png) | ![หน้าภาพรวม](docs/images/overview.png) |
| **คลังโมเดลและ GPU** ดาวน์โหลดและรันโมเดล | **API Keys** กำหนดโมเดลและขีดจำกัดราย key |
| ![คลังโมเดล](docs/images/models.png) | ![หน้า API keys](docs/images/keys.png) |
| **Developer portal** พร้อมตัวอย่างโค้ด | **ระบบและข้อมูล** backup, ระยะเก็บข้อมูล, feature flag |
| ![Developer portal](docs/images/portal.png) | ![หน้าระบบ](docs/images/system.png) |

## สถาปัตยกรรม

### ส่วนประกอบ

ทุกอย่างอยู่บนเครื่องเดียว เปิดสู่เครือข่ายเพียงพอร์ต 8443 (HTTPS) และ 8088 (พาไป HTTPS) บริการภายใน
ทั้งหมดฟังบน loopback และใช้ TLS จาก CA ของ gateway เอง

```mermaid
flowchart LR
    apps["แอป<br/>(OpenAI / Anthropic SDK,<br/>Claude Code, MCP client)"]
    admin["ผู้ดูแล<br/>(เบราว์เซอร์)"]

    subgraph server["เครื่อง Glimmer · Ubuntu 24.04"]
        sock["glimmer-gateway.socket<br/>:8443 TLS"]
        gw1["gateway @1"]
        gw2["gateway @2"]
        db[("SQLite<br/>key, log, audit,<br/>โควตา, การตั้งค่า")]
        hub["คลังโมเดล<br/>systemd unit ต่อโมเดล"]
        vllm["vLLM / llama.cpp<br/>:8100-8149"]
        embed["embed service<br/>:8001 (CPU)"]
        aux["aux service<br/>rerank · STT · TTS<br/>:8002 (CPU)"]
        secrets[("/etc/glimmer<br/>key, TLS, secret")]
        backup["backup รายวัน<br/>+ ทดสอบกู้คืน"]
    end

    ext["API โมเดลภายนอก<br/>(ถ้ามี)"]
    notify["Slack · LINE · อีเมล<br/>(ถ้ามี)"]
    hf["Hugging Face"]

    apps -- "HTTPS 8443<br/>API key" --> sock
    admin -- "HTTPS 8443<br/>รหัสผ่าน + TOTP" --> sock
    sock --> gw1
    sock --> gw2
    gw1 --> db
    gw2 --> db
    gw1 -- "TLS, loopback" --> vllm
    gw1 --> embed
    gw1 --> aux
    gw1 -. "ปิดบัง PII" .-> ext
    gw1 -. "แจ้งเตือน, ขออนุมัติ" .-> notify
    gw1 --> hub
    hub -- "เริ่ม" --> vllm
    hub -. "ดาวน์โหลด" .-> hf
    gw1 --> secrets
    backup --> db
```

| บริการ | หน้าที่ | เครือข่าย |
|---|---|---|
| `glimmer-gateway@1`, `@2` | หน้าเว็บ admin API และ model API สอง process ใช้ socket และฐานข้อมูลร่วมกัน | `0.0.0.0:8443` (socket ร่วม), admin `127.0.0.1:8451/8452` |
| `glimmer-gateway-redirect` | พาเบราว์เซอร์ไป HTTPS และปฏิเสธการเรียก API ผ่าน HTTP | `0.0.0.0:8088` |
| `glimmer-model-*` | vLLM หรือ llama.cpp หนึ่งตัวต่อโมเดลที่เปิดจากคลังโมเดล | `127.0.0.1:8100-8149` |
| `glimmer-embed` (เสริม) | embeddings หลายภาษาบน CPU | `127.0.0.1:8001` |
| `glimmer-aux` (เสริม) | rerank, ถอดเสียง Whisper และสังเคราะห์เสียงไทย Kokoro บน CPU | `127.0.0.1:8002` |
| `glimmer-backup.timer` | backup เข้ารหัสรายวัน แล้วทดสอบกู้คืน | — |

### เส้นทางของคำขอ

ทุกคำขอผ่านขั้นตอนเดียวกันตามลำดับนี้ ถ้าไม่ผ่านขั้นไหนจะถูกปฏิเสธทันที พร้อมข้อความที่บอกชื่อกฎ

```mermaid
flowchart LR
    req["คำขอ"] --> auth["API key<br/>+ โมเดลที่อนุญาต"]
    auth --> pol["Policy<br/>(policies.yaml)"]
    pol --> quota["Rate limit<br/>+ งบ"]
    quota --> cls{"ระดับความลับ"}
    cls -- "confidential ขึ้นไป" --> local["เฉพาะโมเดลในเครื่อง"]
    cls -- "ต่ำกว่า" --> any["ปลายทางที่อนุญาต"]
    local --> guard["Guardrails<br/>PII, injection,<br/>สื่อ, SSRF"]
    any --> guard
    guard --> route["เลือกเส้นทาง<br/>alias, pool, fallback,<br/>circuit breaker, คิว"]
    route --> up["โมเดลปลายทาง"]
    up --> out["ตรวจคำตอบ<br/>secret, คำต้องห้าม,<br/>tool call, JSON schema"]
    out --> log["log, metrics,<br/>บันทึกเข้ารหัส"]
    log --> resp["คำตอบ<br/>(stream หรือ JSON)"]
```

### คลังโมเดล

```mermaid
sequenceDiagram
    autonumber
    actor A as ผู้ดูแล
    participant G as Gateway
    participant S as systemd
    participant V as vLLM

    A->>G: ดาวน์โหลด "org/model" (ใส่ token ของ Hugging Face ได้)
    G->>S: unit ชั่วคราว: hf download ลง models/hub/
    S-->>G: เสร็จ บันทึกขนาดและไลเซนส์
    A->>G: เริ่มบน GPU 0,1
    G->>G: อ่าน config.json: สถาปัตยกรรม ค่าที่ต้องใส่ tensor parallel
    G->>S: unit ชั่วคราว: vllm serve บนพอร์ตว่าง TLS และ key ของตัวเอง
    S->>V: เริ่ม
    G->>V: รอ /health
    G->>G: เพิ่ม upstream และ alias แล้วโหลด config ใหม่ทุก instance
    A->>G: แอปเรียกชื่อนั้นได้ทันที
```

### ความเชื่อถือและความปลอดภัย

| ชั้น | การป้องกัน |
|---|---|
| การส่งข้อมูล | TLS ทั้งพอร์ตสาธารณะและทุกการเชื่อมต่อภายใน จาก CA ภายใน และ HSTS บนหน้าเว็บ |
| แอป | เก็บ API key เป็น hash เท่านั้น แต่ละ key ใช้ได้เฉพาะโมเดลที่เลือก มี rate limit และงบ หมุนหรือยกเลิกได้ทุกเมื่อ |
| ผู้ดูแล | รหัสผ่าน + TOTP พร้อมรหัสกู้คืน หรือ SSO แบบ OpenID Connect มีสิทธิ์ admin และดูอย่างเดียว เข้าผิดซ้ำจาก IP เดียวจะถูกชะลอ |
| หน้าเว็บ | Content-Security-Policy ห้ามเว็บอื่นฝัง cookie แบบ HttpOnly `SameSite=Strict` |
| ข้อมูล | ระดับความลับบังคับให้ข้อมูลลับอยู่กับโมเดลในเครื่อง ปิดบัง PII ก่อนส่งออกภายนอกแบบใส่คืนได้ กัน SSRF |
| Secret | ไม่อยู่ใน `config.yaml` หรือ Git: ไฟล์ที่ root อ่านได้คนเดียวใน `/etc/glimmer`, env file หรือ HashiCorp Vault อ่านใหม่ได้โดยไม่ restart |
| การจัดเก็บ | บทสนทนาและ field อ่อนไหวใน log เข้ารหัส AES-256-GCM, backup เข้ารหัสด้วยกุญแจของตัวเอง |
| Audit | ทุกการกระทำของผู้ดูแลอยู่ใน log แบบ hash chain ที่หน้าเว็บตรวจได้ |
| Process | gateway รันใต้ systemd sandbox (`ProtectSystem=strict` เขียนได้เฉพาะโฟลเดอร์ข้อมูล) โมเดลฟังบน loopback และมี key ของตัวเอง |

## เริ่มต้นใช้งาน

ต้องการ: Ubuntu 22.04 หรือ 24.04 ที่มี systemd, CPU 4 คอร์, RAM 8 GB, ดิสก์ว่าง 20 GB บวกขนาดโมเดล
และอินเทอร์เน็ตระหว่างติดตั้ง ต้องมี GPU NVIDIA เฉพาะเมื่อจะรันโมเดลบนเครื่องนี้

```bash
sudo mkdir -p /opt/glimmer && sudo chown "$USER" /opt/glimmer
git clone https://github.com/bluebox-dev/Glimmer-AI-Gateway.git /opt/glimmer
cd /opt/glimmer
sudo ./install.sh                      # เครื่องที่มี GPU เพิ่ม --with-vllm, ต้องการ rerank และเสียงเพิ่ม --with-aux
```

สคริปต์ติดตั้ง Python 3.12 ด้วย [uv](https://github.com/astral-sh/uv) สร้างใบรับรอง TLS และ key สุ่ม
ใน `/etc/glimmer` เขียน `config.yaml` ติดตั้งและเปิดบริการ systemd และสร้างผู้ดูแลคนแรก โดยเก็บรหัสผ่าน
ไว้ที่ `/etc/glimmer/gateway-admin.txt` รันซ้ำได้อย่างปลอดภัย ไม่เขียนทับ key, config หรือข้อมูลเดิม
จากนั้นเปิด `https://<เครื่อง>:8443` เข้าสู่ระบบ และตั้งค่าแอป Authenticator

ขั้นตอนเต็ม รวมถึงการเพิ่มโมเดลและให้เครื่องลูกเชื่อถือใบรับรอง อยู่ใน [docs/INSTALL.th.md](docs/INSTALL.th.md)

## เรียกใช้จากแอป

สร้าง key ที่หน้า **API Keys** แล้ว:

```python
from openai import OpenAI
client = OpenAI(base_url="https://<เครื่อง>:8443/v1", api_key="<key>")
reply = client.chat.completions.create(model="my-model", messages=[{"role": "user", "content": "สวัสดีครับ"}])
print(reply.choices[0].message.content)
```

```bash
# Claude Code หรือแอปที่ใช้ Anthropic SDK (กำหนด claude-* ให้เป็นโมเดลของคุณใน anthropic.model_map)
export ANTHROPIC_BASE_URL=https://<เครื่อง>:8443
export ANTHROPIC_API_KEY=<key>
export NODE_EXTRA_CA_CERTS=/path/to/ca.crt
```

| Endpoint | ใช้ทำอะไร |
|---|---|
| `POST /v1/chat/completions`, `/v1/completions` | สนทนาและเติมข้อความ: streaming, tools, รูปภาพ |
| `POST /v1/messages`, `/v1/messages/count_tokens` | Anthropic Messages API |
| `POST /v1/embeddings`, `/v1/rerank` | embeddings และจัดอันดับ |
| `POST /v1/audio/transcriptions`, `/v1/audio/speech` | ถอดเสียงและสังเคราะห์เสียง |
| `POST /v1/batches` | งาน batch ที่รันในช่วงนอกเวลางาน |
| `GET /v1/models`, `GET /v1/me` | โมเดลที่ key นี้ใช้ได้ และการใช้งานกับขีดจำกัดของตัวเอง |
| `POST /mcp/<server>` | MCP tools ที่ผู้ดูแลลงทะเบียน พร้อมสิทธิ์ราย key และการอนุมัติ |

## โครงสร้าง repository

```text
.
├── gateway/                 ตัว gateway (Python, Starlette + uvicorn)
│   ├── main.py              ASGI app: model API, admin API, หน้าเว็บ, งานเบื้องหลัง
│   ├── proxy.py             เส้นทางคำขอ: auth, ระดับความลับ, routing, streaming, log
│   ├── anthropic.py         Anthropic Messages API บนเส้นทางเดียวกับ OpenAI
│   ├── modelhub.py          คลังโมเดล: ดาวน์โหลด, unit ของ vLLM / llama.cpp, GPU
│   ├── guardrails.py        ปิดบัง PII, ตรวจ prompt injection, กรองคำตอบ
│   ├── policy.py            policy as code
│   ├── agent.py             ตรวจและซ่อม tool call, ตรวจการวนซ้ำ
│   ├── mcp.py               MCP gateway
│   ├── resilience.py        health check, retry, circuit breaker, backpressure
│   ├── quota.py, cache.py   งบและ rate limit, semantic cache
│   ├── batch.py             งาน batch นอกเวลางาน
│   ├── alerts.py, notify.py แจ้งเตือนและช่องทาง Slack / LINE / อีเมล
│   ├── store.py, crypto.py  ฐานข้อมูล SQLite, เข้ารหัส field ด้วย AES-256-GCM
│   ├── secretstore.py       อ่าน secret จากไฟล์ env หรือ Vault
│   ├── totp.py, sso.py      ยืนยันตัวตนสองชั้นของผู้ดูแลและ OpenID Connect
│   ├── backup.py            backup เข้ารหัสและทดสอบกู้คืน
│   └── cli.py               check-config, policy-test, set-admin-password, create-key
├── web/                     หน้าเว็บผู้ดูแลและ developer portal: HTML, CSS, JavaScript ล้วน ไม่ต้อง build
├── services/
│   ├── embed/               บริการ embeddings บน CPU (fastembed)
│   └── aux/                 rerank, ถอดเสียง และสังเคราะห์เสียงไทย บน CPU
├── deploy/systemd/          แม่แบบ unit ที่ install.sh ติดตั้ง
├── scripts/                 ใบรับรอง, CI, deploy ทีละ instance, smoke test, ตรวจหลัง reboot, Vault
├── tests/                   ชุดทดสอบกว่า 200 รายการที่ไม่ต้องใช้ GPU และการตรวจหน้าเว็บด้วยเบราว์เซอร์
├── docs/                    คู่มือติดตั้งและดูแลระบบ, high availability, ภาพหน้าจอ
├── config.example.yaml      ตัวอย่างการตั้งค่าพร้อมคำอธิบาย install.sh แปลงเป็น config.yaml
├── policies.yaml            ตัวอย่าง policy พร้อมชุดทดสอบ
├── install.sh               ติดตั้งด้วยคำสั่งเดียวบน Ubuntu
├── LICENSE                  GNU AGPL v3
└── NOTICE                   ลิขสิทธิ์และประกาศของบุคคลที่สาม
```

| ส่วนประกอบ | ภาษา | รันบน | หน้าที่ |
|---|---|---|---|
| `gateway` | Python 3.12 | เซิร์ฟเวอร์ (systemd) | API, routing, ความปลอดภัย, หลังบ้านของหน้าเว็บ |
| `web` | HTML/CSS/JS | เบราว์เซอร์ | หน้าเว็บผู้ดูแลและ developer portal |
| `services/embed`, `services/aux` | Python | CPU ของเซิร์ฟเวอร์ (เสริม) | embeddings, rerank, เสียง |
| model server | vLLM / llama.cpp | GPU ของเซิร์ฟเวอร์ (เสริม) | ตัวโมเดล |

## สิ่งที่ไม่อยู่ใน repository นี้

secret ทุกตัวสร้างบนเครื่องตอนติดตั้ง หรือกรอกในหน้าเว็บ และไม่เคยเก็บใน Git

| สิ่งที่ไม่มี | ตำแหน่งบนเครื่อง | สร้างโดย |
|---|---|---|
| `config.yaml` (โมเดล ปลายทาง และที่อยู่ของคุณ) | `/opt/glimmer/config.yaml` | `install.sh` จาก `config.example.yaml` |
| CA ใบรับรอง และ private key ของ TLS | `/etc/glimmer/tls/` | `scripts/make-certs.sh` |
| กุญแจเข้ารหัสเนื้อหา key ของบริการ key ของปลายทาง | `/etc/glimmer/secrets/`, `/etc/glimmer/*.env` | `install.sh` หรือคุณ |
| กุญแจเข้ารหัส backup | `/etc/glimmer/backup.key` | backup ครั้งแรก |
| รหัสผ่านผู้ดูแลคนแรก | `/etc/glimmer/gateway-admin.txt` (ลบหลังเข้าครั้งแรก) | `install.sh` |
| ฐานข้อมูล: API key (hash), log, audit, การตั้งค่า | `/opt/glimmer/data/` | การใช้งานปกติ |
| โมเดล | `/opt/glimmer/models/` | คลังโมเดล หรือ `install.sh` สำหรับบริการ CPU |
| Backup | `/opt/glimmer/backups/` | `glimmer-backup.timer` |

โมเดลดาวน์โหลดจากผู้เผยแพร่แต่ละราย ภายใต้ไลเซนส์ของตัวเอง หน้าเว็บแสดงไลเซนส์ของแต่ละโมเดล

## เอกสาร

| เอกสาร | ภาษา |
|---|---|
| [คู่มือติดตั้ง](docs/INSTALL.th.md): จากเครื่องเปล่าถึงคำขอแรก | [English](docs/INSTALL.md) · ไทย |
| [คู่มือดูแลระบบ](docs/OPERATIONS.th.md): อัปเดต, secret, Vault, backup และกู้คืน, คลังโมเดล, แจ้งเตือน, ความเป็นส่วนตัว, แก้ปัญหา | [English](docs/OPERATIONS.md) · ไทย |
| [High availability](docs/high-availability.md): สอง instance ครอบคลุมอะไร และการเพิ่มเครื่องที่สอง | English |
| [config.example.yaml](config.example.yaml): การตั้งค่าทุกตัวพร้อมคำอธิบาย | ไทย |

## สัญญาอนุญาต

Copyright (C) 2026 Thanakorn Kriangudom

ออกแบบและพัฒนาโดย Thanakorn Kriangudom โดยมี Claude (Anthropic) ช่วยเขียนโค้ด ตรวจความปลอดภัย และ
ทำเอกสาร

เผยแพร่ภายใต้ [GNU Affero General Public License v3.0](LICENSE) (AGPL-3.0-or-later) ดูประกาศลิขสิทธิ์ใน
[NOTICE](NOTICE) โดยสรุป: คุณใช้ แก้ไข และเผยแพร่ต่อ Glimmer AI Gateway ได้ แต่ถ้านำฉบับที่แก้ไขไปให้ผู้อื่น
ใช้ผ่านเครือข่าย ต้องเปิดซอร์สโค้ดของฉบับนั้นให้ผู้ใช้ภายใต้สัญญาอนุญาตเดียวกัน ข้อความที่มีผลผูกพันคือไฟล์
`LICENSE`

ฟอนต์ IBM Plex และ Inter ใน `web/fonts/` ใช้ภายใต้ SIL Open Font License 1.1
"OpenAI", "Claude" และ "Anthropic" เป็นเครื่องหมายการค้าของเจ้าของ โครงการนี้ไม่มีส่วนเกี่ยวข้องกับบริษัท
เหล่านั้น เพียงรองรับรูปแบบ API สาธารณะของพวกเขา
