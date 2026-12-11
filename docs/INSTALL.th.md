# คู่มือติดตั้ง

[English](INSTALL.md) · **ไทย**

จาก Ubuntu เครื่องเปล่า จนถึงคำขอแรกที่ผ่าน gateway

## 1. สิ่งที่ต้องมี

| | ขั้นต่ำ | หมายเหตุ |
|---|---|---|
| ระบบปฏิบัติการ | Ubuntu 22.04 หรือ 24.04 LTS ที่มี systemd | distribution อื่นที่ใช้ systemd ใช้ได้ โดยเปลี่ยนชื่อแพ็กเกจ |
| CPU / RAM | 4 คอร์, 8 GB | 16 GB ขึ้นไปถ้าใช้ `--with-aux` (rerank, เสียง) |
| ดิสก์ | 20 GB | บวกขนาดโมเดลที่ดาวน์โหลด (โมเดล 30B แบบ BF16 ประมาณ 60 GB) |
| GPU | ไม่บังคับ | GPU NVIDIA พร้อม driver 550 ขึ้นไป เพื่อรันโมเดลจากคลังโมเดล |
| เครือข่าย | อินเทอร์เน็ตระหว่างติดตั้ง | IP คงที่สำหรับเครื่องลูก เปิดพอร์ต 8443 (HTTPS) และ 8088 (redirect) |

ตัว gateway ไม่ต้องใช้ GPU ถ้าไม่มี GPU ยังชี้ไปเซิร์ฟเวอร์ที่รองรับ OpenAI API ได้ (vLLM, llama.cpp,
Ollama, cloud API) โดยตั้งเป็น upstream

## 2. ติดตั้ง

```bash
sudo mkdir -p /opt/glimmer && sudo chown "$USER" /opt/glimmer
git clone https://github.com/bluebox-dev/Glimmer-AI-Gateway.git /opt/glimmer
cd /opt/glimmer
sudo ./install.sh
```

ตัวเลือก:

| ตัวเลือก | ผล |
|---|---|
| `--with-vllm` | ติดตั้ง vLLM ไว้ที่ `.venv-vllm` เพื่อให้หน้า **คลังโมเดลและ GPU** รันโมเดลบน GPU ได้ |
| `--with-aux` | ติดตั้ง rerank (`/v1/rerank`), ถอดเสียง (`/v1/audio/transcriptions`) และสังเคราะห์เสียงไทย (`/v1/audio/speech`) บน CPU โมเดลรวมประมาณ 4 GB |
| `--no-embed` | ไม่ติดตั้งบริการ embeddings บน CPU (`/v1/embeddings` ซึ่ง semantic cache ใช้) |
| `--ip ADDRESS` | ที่อยู่ที่เครื่องลูกใช้เรียก ค่าเริ่มต้นคือที่อยู่แรกของเครื่อง |
| `--admin NAME` | ชื่อผู้ดูแลคนแรก ค่าเริ่มต้น `admin` |
| `--no-start` | ติดตั้งทุกอย่างแต่ยังไม่เปิดบริการ |

สิ่งที่สคริปต์ทำตามลำดับ:

1. ติดตั้งแพ็กเกจระบบ (`curl`, `openssl`, `git`, `sqlite3` และ `ffmpeg` เมื่อใช้ `--with-aux`)
2. ติดตั้ง [uv](https://github.com/astral-sh/uv) และสร้าง Python 3.12 ที่ `.venv`
3. สร้าง CA ภายในและใบรับรองของแต่ละบริการใน `/etc/glimmer/tls` (`scripts/make-certs.sh`) และ key สุ่มใน
   `/etc/glimmer` (root อ่านได้คนเดียว)
4. เขียน `config.yaml` จาก `config.example.yaml` พร้อม path และที่อยู่ของเครื่อง แล้วตรวจความถูกต้อง
5. ติดตั้งบริการเสริมและดาวน์โหลดโมเดลของบริการนั้น
6. ติดตั้งและเปิดใช้ systemd unit จาก `deploy/systemd/`
7. สร้างผู้ดูแลคนแรก และเก็บรหัสผ่านที่สุ่มได้ไว้ที่ `/etc/glimmer/gateway-admin.txt` (root อ่านได้คนเดียว)
8. เปิดบริการทั้งหมดและรอจน `https://127.0.0.1:8443/readyz` ตอบ

รันซ้ำได้อย่างปลอดภัย: `config.yaml`, key, ใบรับรอง, ข้อมูล และผู้ดูแลที่มีอยู่จะไม่ถูกเขียนทับ ถ้าต้องการ
ส่วนเสริมภายหลัง (เช่น `--with-aux`) ให้รันซ้ำพร้อมตัวเลือกนั้น

## 3. เข้าสู่ระบบครั้งแรก

```bash
sudo cat /etc/glimmer/gateway-admin.txt
```

เปิด `https://<ที่อยู่เครื่อง>:8443` ในเบราว์เซอร์ ใบรับรองออกโดย CA ของ gateway เอง เบราว์เซอร์จึงเตือน
จนกว่าจะเชื่อถือ CA (ข้อ 5) เข้าด้วยชื่อผู้ใช้และรหัสผ่าน แล้วสแกน QR ด้วยแอป Authenticator (Google
Authenticator, Microsoft Authenticator, 1Password ฯลฯ) ครั้งต่อไปจะถามรหัส 6 หลักทุกครั้ง เก็บรหัสกู้คืน
ที่แสดงไว้ให้ดี

จากนั้นตั้งรหัสผ่านของคุณเอง แล้วลบไฟล์ (รหัสผ่านที่พิมพ์ในบรรทัดคำสั่งจะค้างใน history คำสั่งด้านล่าง
จึงให้พิมพ์ที่ prompt):

```bash
cd /opt/glimmer
read -rsp "New password: " PW && echo && sudo .venv/bin/python -m gateway.cli set-admin-password admin "$PW" >/dev/null; unset PW
sudo rm /etc/glimmer/gateway-admin.txt
```

ผู้ดูแลคนอื่นเพิ่มได้ที่หน้า **ผู้ดูแลระบบ** แต่ละคนได้รหัสผ่านเริ่มต้นและตั้ง Authenticator เองตอนเข้าครั้งแรก

## 4. เพิ่มโมเดล

ทำได้สองแบบ

**ก. คลังโมเดล (เครื่องที่มี GPU และติดตั้งด้วย `--with-vllm`)** เปิดหน้า **คลังโมเดลและ GPU** วาง id ของ
โมเดลบน Hugging Face (เช่น `Qwen/Qwen3-8B`) แล้วกด **ดาวน์โหลด** เมื่อโมเดลอยู่บนดิสก์แล้ว เลือก GPU แล้วกด
**เริ่ม** gateway จะรัน vLLM เป็น systemd unit รอจนพร้อม แล้วเพิ่มชื่อสั้น ๆ ที่แอปเรียกได้ทันที ไฟล์ GGUF
รันด้วย llama.cpp ได้ถ้า `hub.llama_server` ชี้ไปที่ `llama-server` โมเดลที่ต้องขอสิทธิ์ใช้ token ของ
Hugging Face ซึ่งกรอกได้ในหน้าเดียวกัน

**ข. เซิร์ฟเวอร์ของคุณเอง** endpoint ใดก็ได้ที่รองรับ OpenAI API เก็บ key ในไฟล์ที่ root อ่านได้คนเดียว
แล้วเพิ่มใน `config.yaml`:

```bash
sudo sh -c 'umask 077; echo "sk-your-key" > /etc/glimmer/secrets/my-vllm-key'
```

```yaml
upstreams:
  my-vllm:
    base_url: http://10.0.0.5:8000          # ใช้ https:// พร้อม ca_file: ถ้าเป็น TLS
    location: local                          # local | external (external จะปิดบัง PII ก่อนส่ง)
    api_key: {source: file, path: /etc/glimmer/secrets/my-vllm-key}
    health_path: /health

models:
  my-model:                                  # ชื่อที่แอปส่งมา
    upstream: my-vllm
    target: Qwen/Qwen3-8B                    # ชื่อที่ปลายทางรู้จัก
    context_length: 32768
    max_tokens_cap: 8192
```

ตรวจและใช้งานโดยไม่ต้อง restart:

```bash
cd /opt/glimmer && .venv/bin/python -m gateway.cli check-config
sudo systemctl kill -s HUP glimmer-gateway@1 glimmer-gateway@2
```

(หรือกด **โหลด config ใหม่** ที่หน้า **ระบบและข้อมูล**)

## 5. ให้เครื่องลูกเชื่อถือใบรับรอง

เครื่องลูกต้องเชื่อถือ `/etc/glimmer/tls/ca.crt` ซึ่งดาวน์โหลดได้จาก `https://<เครื่อง>:8443/ca.crt` ด้วย

| เครื่องลูก | วิธี |
|---|---|
| Ubuntu / Debian | `sudo cp ca.crt /usr/local/share/ca-certificates/glimmer.crt && sudo update-ca-certificates` |
| Windows | ดับเบิลคลิก `ca.crt` → Install → Local Machine → *Trusted Root Certification Authorities* |
| macOS | `sudo security add-trusted-cert -d -r trustRoot -k /Library/Keychains/System.keychain ca.crt` |
| Python (`openai`, `httpx`) | `export SSL_CERT_FILE=/path/ca.crt` |
| Node.js (Claude Code ฯลฯ) | `export NODE_EXTRA_CA_CERTS=/path/ca.crt` |

ถ้ามีโดเมนและใบรับรองจริง ให้แทนที่ `/etc/glimmer/tls/gateway.crt` และ `gateway.key` แล้ว restart gateway

## 6. สร้าง API key และเรียก gateway

ที่หน้า **API Keys** กด **สร้าง key** เลือกโมเดลที่ใช้ได้ แล้วคัดลอก key (แสดงครั้งเดียว)

```bash
curl https://<เครื่อง>:8443/v1/chat/completions --cacert ca.crt \
  -H "Authorization: Bearer $GATEWAY_KEY" -H "Content-Type: application/json" \
  -d '{"model": "my-model", "messages": [{"role": "user", "content": "สวัสดีครับ"}]}'
```

OpenAI SDK:

```python
from openai import OpenAI
client = OpenAI(base_url="https://<เครื่อง>:8443/v1", api_key="<key>")
print(client.chat.completions.create(model="my-model", messages=[{"role": "user", "content": "สวัสดีครับ"}]).choices[0].message.content)
```

แอปแบบ Anthropic เช่น Claude Code: กำหนดชื่อ `claude-*` ให้เป็นโมเดลของคุณที่ `anthropic.model_map`
ใน `config.yaml` แล้ว

```bash
export ANTHROPIC_BASE_URL=https://<เครื่อง>:8443
export ANTHROPIC_API_KEY=<key>
export NODE_EXTRA_CA_CERTS=/path/ca.crt
```

**Developer portal** (`https://<เครื่อง>:8443/portal`) มีตัวอย่างพร้อมใช้สำหรับแต่ละ key

## 7. ตรวจว่าทุกอย่างทำงาน

```bash
cd /opt/glimmer
curl -s --cacert /etc/glimmer/tls/ca.crt https://127.0.0.1:8443/readyz
sudo .venv/bin/python scripts/smoke.py https://127.0.0.1:8443     # คำขอสนทนาจริง ต้องมีโมเดล
systemctl status 'glimmer-*'
```

ชุดทดสอบ (ไม่ต้องใช้ GPU):

```bash
uv pip install -p .venv -r requirements-dev.txt
scripts/ci.sh
```

## พอร์ต

| พอร์ต | บริการ | เข้าถึงจาก |
|---|---|---|
| 8443 | Gateway (หน้าเว็บและ API) HTTPS | เครือข่าย |
| 8088 | พาเบราว์เซอร์ไป 8443 และปฏิเสธ API ผ่าน HTTP | เครือข่าย |
| 8451, 8452 | gateway instance 1 และ 2 (health, admin) | loopback |
| 8001, 8002 | บริการ embeddings และ rerank/เสียง | loopback |
| 8100–8149 | โมเดลที่เปิดจากคลังโมเดล | loopback |

## ถอนการติดตั้ง

```bash
sudo systemctl disable --now glimmer-gateway.socket glimmer-gateway.target glimmer-gateway-redirect \
  glimmer-backup.timer glimmer-embed glimmer-aux 2>/dev/null
sudo rm -f /etc/systemd/system/glimmer-* && sudo systemctl daemon-reload
sudo rm -rf /opt/glimmer /etc/glimmer      # ลบข้อมูล key และ backup ทั้งหมด
```

ต่อไป: [คู่มือดูแลระบบ](OPERATIONS.th.md)
