# คู่มือดูแลระบบ

[English](OPERATIONS.md) · **ไทย**

การดูแล Glimmer AI Gateway ที่ติดตั้งด้วย [`install.sh`](INSTALL.th.md) ในแต่ละวัน path ในคู่มือนี้ถือว่า
ติดตั้งที่ `/opt/glimmer`

## บริการ

| Unit | คืออะไร |
|---|---|
| `glimmer-gateway.socket` | ถือพอร์ต 8443 และส่งการเชื่อมต่อให้ทั้งสอง instance |
| `glimmer-gateway@1`, `@2` | gateway สอง process ใช้ socket และฐานข้อมูลร่วมกัน ตัวไหนก็ตอบคำขอใดก็ได้ |
| `glimmer-gateway.target` | เปิดและปิดทั้งสอง instance กับ redirect พร้อมกัน |
| `glimmer-gateway-redirect` | พอร์ต 8088: พาเบราว์เซอร์ไป HTTPS และปฏิเสธ API ผ่าน HTTP |
| `glimmer-embed`, `glimmer-aux` | บริการเสริมบน CPU: embeddings; rerank, ถอดเสียง, สังเคราะห์เสียง |
| `glimmer-backup.timer` | backup เข้ารหัสและทดสอบกู้คืนทุกวัน 02:30 ตามเวลาเครื่อง |
| `glimmer-model-*`, `glimmer-dl-*` | โมเดลที่เปิดจากคลังโมเดลและงานดาวน์โหลด (unit ชั่วคราว gateway เปิดโมเดลให้ใหม่หลัง reboot) |

```bash
systemctl status 'glimmer-*'
journalctl -u glimmer-gateway@1 -f
```

## อัปเดต

```bash
cd /opt/glimmer
git pull
sudo ./install.sh --no-start        # แพ็กเกจ Python และ unit ใหม่ โดยคง config, key และข้อมูลเดิม
sudo scripts/deploy.sh              # ทดสอบ ตรวจ config แล้ว restart instance 1 รอ แล้วจึง instance 2
```

`deploy.sh` restart ทีละ instance แต่ละตัวหยุดรับการเชื่อมต่อใหม่ ทำคำขอที่ค้างให้เสร็จ แล้วจึงเริ่มใหม่
ผู้ใช้จึงไม่เห็น downtime คำขอ streaming ที่ยาวมากอาจถูกตัดตอนที่ instance ของมัน restart แอปควร retry

## แก้การตั้งค่า

`config.yaml` ไม่มี secret หลังแก้:

```bash
.venv/bin/python -m gateway.cli check-config
sudo systemctl kill -s HUP glimmer-gateway@1 glimmer-gateway@2      # หรือกด "โหลด config ใหม่" ในหน้าเว็บ
```

config ที่ตรวจไม่ผ่านจะถูกปฏิเสธและใช้ตัวเดิมต่อ การตั้งค่าที่ใช้ประจำ (API key, ทีมและโควตา, feature flag,
alias, โมเดลในคลัง) แก้ในหน้าเว็บและเก็บในฐานข้อมูล ไม่ได้อยู่ในไฟล์นี้

กฎการเข้าถึง ("policy as code") อยู่ใน `policies.yaml` พร้อมชุดทดสอบของตัวเอง:

```bash
.venv/bin/python -m gateway.cli policy-test
```

## Secret

secret ทุกตัวอยู่นอก repository:

| Secret | ตำแหน่ง |
|---|---|
| กุญแจเข้ารหัสเนื้อหา (log, บทสนทนา) AES-256 | `/etc/glimmer/secrets/log-key` |
| key ของบริการ embeddings และ aux | `/etc/glimmer/embed.env`, `/etc/glimmer/aux.env` |
| API key ของปลายทางที่คุณเพิ่ม | `/etc/glimmer/secrets/<ชื่อ>` (หรือ Vault) |
| กุญแจเข้ารหัส backup | `/etc/glimmer/backup.key` (สร้างโดย backup ครั้งแรก) |
| CA และใบรับรอง TLS | `/etc/glimmer/tls/` |
| รหัสผ่านผู้ดูแล secret ของ TOTP และ hash ของ API key | ฐานข้อมูล (`data/gateway.db`) แบบ hash หรือเข้ารหัส |

ใน `config.yaml` อ้างถึง secret เท่านั้น ไม่เขียนค่าลงไป:

```yaml
api_key: {source: file, path: /etc/glimmer/secrets/my-key}         # ไฟล์ที่ root อ่านได้คนเดียว
api_key: {source: envfile, path: /etc/glimmer/my.env, name: MY_KEY} # ไฟล์แบบ KEY=value
api_key: {source: env, name: MY_KEY}                               # ตัวแปรสภาพแวดล้อม
api_key: {source: vault, path: gateway/my, field: api_key}          # HashiCorp Vault KV v2
```

gateway อ่าน secret ใหม่ทุก `secrets.refresh_seconds` และทันทีที่ปลายทางตอบ 401 การหมุน key ของปลายทาง
จึงไม่ต้อง restart

**เก็บสำเนา `/etc/glimmer/backup.key` และ `/etc/glimmer/secrets/log-key` ไว้ที่อื่นด้วย** ถ้าไม่มีตัวแรก
จะเปิด backup ไม่ได้ ถ้าไม่มีตัวที่สองจะอ่านบทสนทนาที่บันทึกไว้ไม่ได้

### เสริม: HashiCorp Vault

สำหรับองค์กรที่มี Vault อยู่แล้ว หรือต้องการเก็บ secret ไว้ที่เดียวพร้อม audit:

1. ติดตั้ง Vault ให้ฟังที่ `https://127.0.0.1:8200` ด้วยใบรับรองจาก `scripts/make-certs.sh vault`
   ตัวอย่าง unit อยู่ที่ `deploy/systemd/vault.service` และ `vault-unseal.service`
   (`scripts/vault-unseal.sh` unseal หลัง reboot จากไฟล์ key ที่ root อ่านได้คนเดียว ถ้าต้องการความปลอดภัย
   สูงขึ้นให้ย้าย key นั้นออกจากเครื่อง)
2. สร้าง AppRole ที่อ่าน `secret/gateway/*` ได้ แล้วเก็บ id ไว้ที่ `/etc/glimmer/vault/gateway-role-id`
   และ `gateway-secret-id`
3. เอา comment ออกจาก `secrets.vault` ใน `config.yaml` แล้วเปลี่ยนการอ้างถึงเป็น `{source: vault, ...}`

`scripts/rotate-upstream-key.sh` เป็นตัวอย่างการหมุน key ของ vLLM ที่รันเองโดยเก็บ key ใน Vault

## Backup และกู้คืน

timer รัน `python -m gateway.backup run` ทุกวัน backup แต่ละชุดมีสำเนาฐานข้อมูลที่สอดคล้องกัน,
`config.yaml`, `policies.yaml`, ประวัติ git และ `/etc/glimmer` (ยกเว้น `backup.key`) เข้ารหัสด้วย
`/etc/glimmer/backup.key` ทันทีหลังเขียน งานจะกู้คืนลงโฟลเดอร์ชั่วคราวและตรวจว่าเปิดฐานข้อมูลได้และจำนวนแถว
ตรงกัน ผลแสดงที่หน้า **ระบบและข้อมูล** และใน `backups/status.json` ส่วน `backup.keep` กำหนดจำนวนชุดที่เก็บ

```bash
sudo systemctl start glimmer-backup         # สั่ง backup ตอนนี้
sudo .venv/bin/python -m gateway.backup verify
```

กู้คืนบนเครื่องใหม่:

```bash
# 1. ติดตั้งรุ่นเดียวกันด้วย install.sh --no-start แล้วใส่กุญแจกลับ
sudo install -m 600 backup.key /etc/glimmer/backup.key
# 2. ถอดรหัสและแตกไฟล์
openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass file:/etc/glimmer/backup.key \
  -in glimmer-YYYYmmdd-HHMMSS.tar.gz.enc -out restore.tar.gz
mkdir restore && tar -xzf restore.tar.gz -C restore
# 3. ใส่กลับ
sudo cp restore/gateway.db /opt/glimmer/data/gateway.db
sudo cp restore/config.yaml restore/policies.yaml /opt/glimmer/
sudo cp -a restore/etc-glimmer/. /etc/glimmer/
sudo systemctl start glimmer-gateway.socket glimmer-gateway.target
```

## คลังโมเดลและ GPU

หน้า **คลังโมเดลและ GPU** ดาวน์โหลดโมเดลจาก Hugging Face ลง `models/hub/` และรันแต่ละตัวด้วย vLLM (หรือ
llama.cpp สำหรับ GGUF) เป็น systemd unit บน GPU ที่เลือก ใช้พอร์ตว่างระหว่าง 8100–8149 gateway เพิ่มชื่อสั้น
ให้ทันทีที่โมเดลตอบ และเปิดโมเดลที่เคยรันอยู่ให้ใหม่หลัง reboot

- ค่าที่โมเดลต้องใช้ตามสูตรของผู้ทำโมเดล (parser ของ tool call และ reasoning, speculative decoding, ค่า
  cache ของ Mamba ฯลฯ) ใส่ให้อัตโนมัติสำหรับสถาปัตยกรรมที่รู้จัก และเพิ่มค่าเองรายโมเดลได้ในหน้าเดียวกัน
- โมเดลที่ vLLM ที่ติดตั้งไว้ยังไม่รู้จักสถาปัตยกรรม รันจาก Docker image ของ vLLM ได้ โดยใส่ image ไว้ที่
  `hub.vllm_images` ใน `config.yaml`
- โมเดลหลักที่คุณรันเอง (ดู `deploy/systemd/glimmer-vllm.service.example`) ใส่ไว้ที่ `hub.builtin_units`
  เพื่อให้หน้านี้ย้ายการ์ดให้ได้
- path ต่าง ๆ (`hub.vllm`, `hub.llama_server`, `hub.hf`, `hub.dir`) เปลี่ยนได้ใต้ `hub:`

โมเดลหลักที่ถอดออกจากการ์ดโดยตั้งใจจะ "พัก": ชื่อของมันตอบ `503 model_resting` และไม่มีการแจ้งเตือนว่าล่ม
จนกว่าจะใส่กลับ

## เฝ้าระวังและแจ้งเตือน

- `GET /healthz` (process ยังอยู่) และ `GET /readyz` (มีปลายทางที่ใช้ได้) สำหรับ load balancer
- `GET /metrics` แบบ Prometheus สำหรับเครื่องนี้และผู้ดูแลที่ login อยู่ ตั้ง `metrics.token` ถ้าจะ scrape
  จากเครื่องอื่น
- การแจ้งเตือน (error rate, เวลาถึง token แรก, คิว, ใบรับรองใกล้หมดอายุ, การใช้ key ผิดปกติ) ส่งไปช่องทางใน
  `notify.channels`: Slack, LINE Messaging API หรืออีเมล ทดสอบได้ที่หน้า **การแจ้งเตือน**
- `scripts/boot-check.sh` ตรวจหลัง reboot ว่าทุก unit ที่ติดตั้งกลับมาเอง และเขียนผลที่ `logs/reboot-test.txt`
  (เปิด `glimmer-boot-check.service` และสร้างไฟล์ `/etc/glimmer/reboot-test-pending` ก่อน reboot)

## Log ความเป็นส่วนตัว และระยะเก็บข้อมูล

- บันทึก metadata ของทุกคำขอ (ใคร โมเดลไหน token เวลา สถานะ)
- เนื้อหาบทสนทนาบันทึกเฉพาะเมื่อเปิด `conversations.enabled` เข้ารหัสด้วย log key และเปิดดูได้เฉพาะผู้ดูแล
  ทุกครั้งที่เปิดดูจะลง audit log
- audit log ของการกระทำของผู้ดูแลเป็น hash chain หน้าเว็บตรวจลูกโซ่ได้
- `retention` กำหนดจำนวนวันที่เก็บข้อมูลแต่ละประเภท แถวที่เก่ากว่าถูกลบทุกวัน
- หน้า **ระบบและข้อมูล** มี export และลบข้อมูลรายบุคคล (คำขอตาม PDPA)

ถ้าเปิดบันทึกบทสนทนา ต้องแจ้งผู้ใช้ให้ทราบ

## ใบรับรอง

ใบรับรองจาก `scripts/make-certs.sh` มีอายุ 825 วัน และจะแจ้งเตือนก่อนหมดอายุ 30 วัน

```bash
sudo LAN_IP=192.0.2.10 scripts/make-certs.sh gateway      # ต่ออายุ (CA เดิม)
sudo systemctl restart glimmer-gateway@1 && sudo systemctl restart glimmer-gateway@2
```

## Single sign-on

ผู้ดูแลเข้าด้วย OpenID Connect ได้ (Keycloak, Entra ID, Google Workspace ฯลฯ) กรอกส่วน `sso:` ใน
`config.yaml` (issuer, client id, การอ้างถึง client secret และรูปแบบอีเมลของ `admins` / `viewers`) แล้ว
reload ใช้ redirect URI `https://<เครื่อง>:8443/admin/sso/callback`

## High availability

สอง instance บนเครื่องเดียวรอดเมื่อ process ล่มและ deploy แบบไม่มี downtime ได้ ถ้าต้องรับมือกับเครื่องเสียทั้ง
เครื่อง ดู [high-availability.md](high-availability.md)

## แก้ปัญหา

| อาการ | ดูที่ |
|---|---|
| `readyz` ตอบ `not_ready` | หน้า **ภาพรวม** แล้ว `journalctl -u glimmer-gateway@1` ส่วนใหญ่เพราะไม่มีปลายทางที่ผ่าน health check |
| โมเดลจากคลังไม่ขึ้น | `journalctl -u glimmer-model-<ชื่อ>` (หรือปุ่ม log ในหน้า) มักเป็นหน่วยความจำ GPU ไม่พอหรือสถาปัตยกรรมที่ vLLM ไม่รู้จัก |
| เครื่องลูกเจอ certificate error | ยังไม่เชื่อถือ `/etc/glimmer/tls/ca.crt` (ดู [INSTALL.th.md](INSTALL.th.md#5-ให้เครื่องลูกเชื่อถือใบรับรอง)) |
| `401 missing_api_key` | ส่ง `Authorization: Bearer <key>` หรือ `x-api-key: <key>` |
| เข้าหน้าเว็บไม่ได้ | `sudo .venv/bin/python -m gateway.cli set-admin-password admin` ถ้าโทรศัพท์หาย: `gateway.cli reset-2fa admin` |
