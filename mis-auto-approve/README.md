# MIS 料号自动承认（Docker + 公司 OpenVPN）

企业微信邮件触发或 Web 手工提交 → 应用共享 OpenVPN 容器的网络 → 访问公司内网 CusMade MIS（`192.168.9.9`）。支持无桌面的 Linux 小主机，全部通过命令行部署。

---

## 核心功能

- **公司 OpenVPN 接入**：只读挂载管理员原始配置，用独立的域账号文件登录
- **分流**：只有 `192.168.9.0/24` 经 VPN，邮箱和其他互联网流量保留普通 Docker 出口
- **Web 管理控制台**：可视化配置 MIS 账号、企业邮箱、网络路由，查看任务记录
- **邮件自动承认**：IMAP 轮询企业微信邮件，解析料号后自动提交
- **手工快速承认**：Web 输入料号 → 二次确认 → 后台队列执行
- **幂等处理**：已承认料号跳过重复提交
- **验证码 OCR**：按 MIS 登录页实际配置识别图形验证码（基于 ddddocr）
- **Playwright 会话复用**：登录后保持 Cookie，单会话批量承认，空闲 15 分钟自动回收

---

## 快速部署（推荐：Docker）

### 前置要求

- **部署机**：Linux Docker Engine + Compose v2.20 或更高，宿主机具有 `/dev/net/tun`，允许容器使用 `NET_ADMIN`
- **VPN**：管理员发放的 `CusMade.ovpn`，账号已加入域安全组 `OpenVPN`，使用账号本身及域密码
- **MIS**：MIS AD 账号密码、企业邮箱 IMAP 授权码（可选）

### 步骤 1：拉取代码

```bash
cd /path/to/your/projects
git clone <repo-url> mis-auto-approve
cd mis-auto-approve
```

### 步骤 2：准备配置文件

```bash
# 复制配置模板
cp config.example.yaml config.yaml
cp .env.example .env
mkdir -p vpn
```

将管理员发放的 `CusMade.ovpn` 复制为 `vpn/CusMade.ovpn`，保持文件内容不变。不要将配置文件外发或提交到 Git。此前已在聊天中发出的私钥应先由管理员吊销并换发。

在 `vpn/auth.txt` 写入两行，第一行为域账号本身（例如 `Smart.Gao`，不带 `CusMade\`），第二行为该账号的域密码。密码含特殊字符时可以用编辑器填写，不要放进 shell 命令参数、日志或聊天中。该文件通过 Compose secret 只读挂载给 VPN 容器，宿主机上仍是明文文件，应限制权限并保护备份。

```bash
nano vpn/auth.txt
chmod 600 vpn/CusMade.ovpn vpn/auth.txt
```

VPN 配置与账号文件已经被 Git 和 Docker 构建上下文排除。应用容器没有挂载这些文件。VPN 通过启动参数读取账号，并只为公司公布的 `192.168.9.0/24` 建立路由，未修改管理员配置文件。小主机原有 Mihomo 可以继续运行，应用不再要求设置 `MIS_HTTP_PROXY`。若 Mihomo 在宿主机上使用 TUN/透明代理，需要让公司 VPN 的远端 UDP 1194 流量遵循本机适当的直连规则，并在实际主机验证两者的路由互不干扰。

公司说明计划于 **2026 年 12 月 31 日**关闭公网 `www.cusmade.xyz:8088`，项目旧配置曾使用 `:8008`，两者不同。当前 Docker 部署固定走内网，不依赖这些公网端口。

**编辑 `.env`**：

```dotenv
# === MIS AD 账号（电脑登录账号）===
MIS_USERNAME=你的AD用户名
MIS_PASSWORD=你的AD密码

# === 企业邮箱（可选，首次可留空，后续在 Web 控制台启用）===
MAIL_USERNAME=
MAIL_PASSWORD=

# === 运行模式 ===
DEPLOY_MODE=internal

# === Web 控制台端口 ===
WEB_PORT=3011

# === Web 管理员密码（至少 10 位）===
WEB_ADMIN_PASSWORD=change-this-to-strong-password

# === 加密密钥（生成命令见下方）===
# python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
WEB_CONFIG_KEY=

# python3 -c "import secrets; print(secrets.token_hex(32))"
WEB_SESSION_SECRET=

# === HTTPS 开关（反向代理 TLS 终结时设 true）===
WEB_COOKIE_SECURE=false
```

**生成密钥**：

```bash
# 生成 WEB_CONFIG_KEY（用于加密保存的 MIS/邮箱密码）
python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"

# 生成 WEB_SESSION_SECRET（用于 Flask session 签名）
python3 -c "import secrets; print(secrets.token_hex(32))"
```

将生成的两行密钥分别填入 `.env` 的 `WEB_CONFIG_KEY` 和 `WEB_SESSION_SECRET`。

**编辑 `config.yaml`**（可选，首次可不改，Web 控制台可改）：

```yaml
deploy_mode: "internal"

profiles:
  internal:
    base_url: "http://192.168.9.9"
    captcha: false  # 内网通常无验证码

mail:
  enabled: false  # 首次部署先关闭，登录 Web 控制台后再启用
  imap_host: "imap.exmail.qq.com"
  imap_port: 993
  folder: "INBOX"
  poll_interval_sec: 60
```

### 步骤 3：一键启动

```bash
chmod +x docker-deploy.sh
./docker-deploy.sh
```

脚本检查配置与账号文件后，构建两个镜像并等待服务健康，最多等待 180 秒。VPN 内网路由和 MIS 登录页均可达后才启动应用。Web 端口发布在 VPN 容器上，访问方式仍为部署机 `3011` 端口。健康检查只验证登录页可达，不会提交承认任务。

查看 VPN 状态及路由：

```bash
docker compose ps
docker compose logs --tail=100 openvpn
docker compose exec openvpn ip route get 192.168.9.9
docker compose exec openvpn ip route get 1.1.1.1
docker compose exec openvpn /usr/local/bin/vpn-healthcheck
```

公司地址应显示 `dev tun0`，互联网目标应保留普通 Docker 网卡。VPN 短暂断线由 OpenVPN 重连，公司网段在非隧道网卡上的出站流量会被拒绝。Compose 健康检查变为不健康不会自动暂停应用或重试失败任务，需在控制台确认任务结果后再决定是否重新提交。更新或重建 VPN 容器时应通过 `./docker-deploy.sh` 一起更新应用，避免应用保留旧网络命名空间。

**输出示例**：

```
管理页面: http://当前服务器:3011
部署完成，查看日志: docker compose logs -f --tail=200
```

### 步骤 4：登录 Web 控制台

浏览器打开：`http://<服务器IP>:3011`

- **用户名**：无（直接输密码）
- **密码**：`.env` 里设置的 `WEB_ADMIN_PASSWORD`

登录后可看到四个页面：

1. **运行总览**：当前内网 MIS 状态、邮箱监听状态
2. **手工承认**：输入料号 → 二次确认 → 后台执行
3. **任务记录**：查看所有承认任务（Web 手工 / 邮件触发）
4. **运行配置**：修改 MIS 账号、邮箱和管理密码。网络模式保持 `internal`

### 步骤 5：测试手工承认

在 **手工承认** 页面输入一个测试料号（如 `WH-A029-CN234`），系统会：

1. 弹出二次确认对话框
2. 点击「确认执行」后提交到后台队列
3. 自动登录 MIS → 打开承认页 → 提交表单
4. 在 **任务记录** 页面查看执行结果

### 步骤 6：启用邮件自动承认（可选）

1. 登录 Web 控制台 → **运行配置** → **企业邮箱**
2. 勾选「启用邮件自动承认」
3. 填写 IMAP 配置（企业微信邮箱通常是 `imap.exmail.qq.com:993`）
4. 填写邮箱账号与客户端授权码（不是邮箱登录密码）
5. 点击「保存全部配置」

系统会每 60 秒（可调）轮询企业邮箱 INBOX，匹配标题/正文包含「需要承认」或「料号承认」的邮件，解析物料代码后自动提交承认任务。

---

## Docker 管理命令

```bash
# 查看容器状态
docker compose ps

# 查看实时日志
docker compose logs -f --tail=200

# 重启容器
docker compose restart

# 停止容器
docker compose stop

# 启动容器
docker compose start

# 重新构建并启动
docker compose up -d --build

# 停止并删除容器（data 卷数据保留）
docker compose down
```

---

## 本地开发（非 Docker）

### 前置要求

- Python 3.10+
- Node.js / npm（可选，静态资源已预编译）

### 安装依赖

```bash
cd mis-auto-approve
pip install -r requirements-dev.txt   # 包含 pytest
playwright install chromium

# 若缺系统库（Linux）：
python -m playwright install-deps chromium
```

### 探测网络

```bash
python src/main.py --probe
```

会输出配置档案的连通性。在 Docker + VPN 部署中，MIS 应用固定使用内网档案。

### 测试登录

```bash
# Docker + 公司 VPN 部署使用内网模式
python src/main.py --mode internal --test-login
```

登录成功后会生成：

- `data/login_ok.png` - 登录后首页截图
- `data/home_links.json` - 首页所有链接（可搜「承认」定位承认页 URL）

### 单料号承认（调试）

```bash
python src/main.py --mode auto --code WH-A029-CN234
```

### 邮件轮询模式

```bash
# 在 config.yaml 启用 mail.enabled=true 后：
python src/main.py --mode auto --loop
```

按 `Ctrl+C` 停止。

### 启动 Web 控制台（本地）

```bash
# 先设置环境变量
export $(grep -v '^#' .env | xargs)
export PYTHONPATH=src

# 启动 gunicorn
gunicorn --bind 0.0.0.0:3011 --workers 1 --threads 4 --timeout 180 wsgi:app
```

浏览器打开 `http://localhost:3011`。

### 运行测试

```bash
pytest -v
```

---

## 配置说明

### `config.yaml`

```yaml
deploy_mode: "internal"  # 公司 OpenVPN 内网模式

profiles:
  internal:
    base_url: "http://192.168.9.9"
    login_path: "/MIS/Public/Default.aspx"
    home_path: "/MIS/User/Default.aspx"
    approve_page_url: "/MIS/Manager/ERP/ComponentManageAccept.aspx"
    captcha: false
    headless: true
    timeout_ms: 30000
    login_retries: 2

credentials:
  # 账号密码优先读环境变量 MIS_USERNAME / MIS_PASSWORD
  username: ""
  password: ""

mail:
  enabled: false
  imap_host: "imap.exmail.qq.com"
  imap_port: 993
  username: ""
  password: ""
  folder: "INBOX"
  subject_keywords:
    - "需要承认"
    - "料号承认"
  material_code_regex: "物料代码[：:]\\s*([A-Z0-9\\-]+)"
  processed_file: "data/processed_uids.txt"
  poll_interval_sec: 60

selectors:
  approve_button_text: "承认"
  approve_remark: "邮件料号自动承认"

notify:
  log_file: "data/run.log"
```

### `.env`

| 变量 | 说明 | 必填 |
|------|------|------|
| `MIS_USERNAME` | AD 账号（电脑登录账号） | ✅ 首次启动必填 |
| `MIS_PASSWORD` | AD 密码 | ✅ 首次启动必填 |
| `MAIL_USERNAME` | 企业邮箱完整地址 | ❌ 可在 Web 控制台配置 |
| `MAIL_PASSWORD` | 邮箱客户端授权码 | ❌ 可在 Web 控制台配置 |
| `DEPLOY_MODE` | Docker + OpenVPN 部署固定为 `internal` | ✅ |
| `WEB_PORT` | Web 控制台端口 | ✅ 默认 3011 |
| `WEB_ADMIN_PASSWORD` | 管理员密码（≥10 位） | ✅ |
| `WEB_CONFIG_KEY` | Fernet 加密密钥 | ✅ |
| `WEB_SESSION_SECRET` | Flask session 密钥 | ✅ |
| `WEB_COOKIE_SECURE` | HTTPS 开关（反向代理 TLS 时设 `true`） | ❌ 默认 false |

**说明**：

- 首次启动时，`MIS_USERNAME` / `MIS_PASSWORD` 必填（用于初始化加密配置）
- 一旦 `data/settings.enc` 存在，账号密码以 Web 控制台保存的为准，可以清空 `.env` 里的明文凭据
- `WEB_CONFIG_KEY` 和 `WEB_SESSION_SECRET` 每个部署环境生成一次即可，不要共享

---

## 故障排查

### 1. 容器启动失败：`缺少 MIS_USERNAME 或 MIS_PASSWORD`

**原因**：`.env` 未填写或未正确加载。

**解决**：

```bash
# 检查 .env 是否存在且有内容
cat .env | grep MIS_USERNAME

# 确保 docker-deploy.sh 能读取到环境变量
source .env
echo $MIS_USERNAME

# 重新启动
./docker-deploy.sh
```

### MIS 无法访问

先执行 `docker compose logs --tail=100 openvpn`。如果出现 `AUTH_FAILED`，先停止 VPN 容器以免错误密码反复重试，再确认用户名没有域名前缀、密码是域密码，并请管理员检查账号是否在域安全组 `OpenVPN` 中。

```bash
docker compose stop openvpn
# 用编辑器修正 vpn/auth.txt，或请管理员核查权限
./docker-deploy.sh
```

连接成功但无法访问 MIS 时，检查 `docker compose exec openvpn ip route get 192.168.9.9` 是否经过 `tun0`，确认 `192.168.9.9` 仍为当前 MIS 地址。若宿主机或 Docker 网桥本身占用了 `192.168.9.0/24`，需调整本地网段以避免重叠。

若设备映射报错，检查部署主机的 `/dev/net/tun` 和容器 `NET_ADMIN` 支持。此部署面向 Linux Docker Engine，尚未验证 macOS、rootless Docker 或 LXC 内嵌 Docker 的 TUN 权限。

### 2. 无法写入 `/app/data`：`Permission denied`

**原因**：Docker 容器内以 `uid=1000` 运行，宿主机 `./data` 目录属主不匹配。

**解决**：

```bash
sudo chown -R 1000:1000 ./data
docker compose restart
```

### 3. 登录失败：`仍停留在登录页`

**可能原因**：

- MIS 账号密码错误
- 外网验证码识别失败（重试 5 次后仍失败）
- 网络不可达

**排查步骤**：

```bash
# 1. 探测网络
docker compose exec mis-auto-approve python3 src/main.py --probe

# 2. 查看登录失败截图
ls -lh data/login_fail_*.png

# 3. 查看实时日志
docker compose logs -f --tail=50

# 4. 手工测试登录
docker compose exec mis-auto-approve python3 src/main.py --test-login
```

### 4. 邮件轮询不工作

**排查**：

1. 登录 Web 控制台 → **运行总览**，查看「邮箱监听」状态
2. 确认 `config.yaml` 或 Web 配置里 `mail.enabled=true`
3. 检查 IMAP 账号密码（企业微信邮箱需要「客户端授权码」而非登录密码）
4. 查看日志是否有 IMAP 连接错误：

```bash
docker compose logs -f | grep -i imap
```

### 5. 任务卡在「排队中」或「执行中」

**原因**：后台 worker 线程卡住或 Playwright 浏览器异常。

**解决**：

```bash
# 重启容器会自动恢复所有 queued/running 任务为 failed
docker compose restart
docker compose logs -f --tail=100
```

### 6. Web 控制台无法登录

**排查**：

- 确认 `.env` 里 `WEB_ADMIN_PASSWORD` 长度 ≥ 10
- 首次启动后密码会加密保存到 `data/settings.enc`，后续修改 `.env` 不生效，需在 Web 控制台「运行配置 > 控制台安全」修改
- 清空 Cookie 或换无痕窗口重试

---

## 安全建议

1. **不要把真实密码写进 `config.yaml`**，使用 `.env` 或 Web 控制台配置
2. **`.env` 和 `data/settings.enc` 不要提交到 Git**（已配置 `.gitignore`）
3. **生产环境建议修改默认端口**（`.env` 的 `WEB_PORT`）并配置反向代理（Nginx + HTTPS）
4. **定期轮换 MIS 密码和邮箱授权码**
5. **首次部署后立即在 Web 控制台修改管理员密码**
6. **容器内以非 root 用户（pwuser, uid=1000）运行**，宿主机 `./data` 目录权限需对应

---

## 技术栈

- **后端**：Python 3.11 + Flask + Gunicorn
- **浏览器自动化**：Playwright (Chromium headless)
- **验证码识别**：ddddocr
- **数据持久化**：SQLite（任务队列）、加密文件（Fernet）
- **邮件**：IMAPClient
- **容器**：Docker + Compose（基于 `mcr.microsoft.com/playwright/python:v1.58.0-noble`）

---

## 项目结构

```
mis-auto-approve/
├── src/
│   ├── main.py              # 命令行入口
│   ├── web_app.py           # Flask Web 控制台
│   ├── mis_approve.py       # MIS 登录与承认逻辑（Playwright）
│   ├── mail_worker.py       # 邮件轮询后台线程
│   ├── mail_parser.py       # IMAP 邮件解析
│   ├── task_service.py      # 任务队列与执行器
│   ├── settings_store.py    # 加密配置读写
│   ├── config.py            # 配置加载与网络探测
│   └── wsgi.py              # Gunicorn 入口
├── templates/               # Jinja2 模板（Web 控制台页面）
├── static/                  # CSS/JS 静态资源
├── tests/                   # pytest 测试用例
├── data/                    # 运行时数据（日志、截图、SQLite、加密配置）
├── config.example.yaml      # 配置模板
├── .env.example             # 环境变量模板
├── requirements.txt         # 生产依赖
├── requirements-dev.txt     # 开发依赖（含 pytest）
├── pyproject.toml           # pytest 配置
├── Dockerfile               # Docker 镜像
├── compose.yaml             # Docker Compose 配置
├── docker-entrypoint.sh     # 容器启动脚本
├── docker-deploy.sh         # 一键部署脚本
└── README.md                # 本文档
```

---

## 常见问题 FAQ

### Q1：为什么要用 Playwright 而不是 requests？

MIS 系统是老式 ASP.NET WebForms，登录后用 iframe 嵌套子页面，表单回发依赖 ViewState 和事件验证隐藏字段。纯 HTTP 模拟需要维护大量 ASP.NET 会话状态，成本高且脆弱。Playwright 渲染真实浏览器，代码简单稳定。

### Q2：验证码识别准确率如何？

验证码识别效果取决于 MIS 当前登录页面。若连续登录失败，请先确认内网登录页是否启用了验证码及配置是否匹配，再检查 `data/login_fail_*.png` 截图。

### Q3：可以同时跑多个实例吗？

可以，但需要注意：

- **邮件轮询**：多实例会抢同一 IMAP 账号，建议只在一个实例启用 `mail.enabled=true`
- **端口**：每个实例修改 `.env` 的 `WEB_PORT` 避免冲突
- **数据库**：每个实例独立 `data/tasks.db` 和 `data/settings.enc`

### Q4：如何定制承认页 URL？

登录 Web 控制台 → **运行配置** → **网络路由**，或直接修改 `config.yaml`：

```yaml
profiles:
  internal:
    approve_page_url: "/MIS/Manager/ERP/YourCustomPage.aspx"
```

也可用命令 `python src/main.py --test-login` 导出首页所有链接，搜「承认」找到正确 URL。

### Q5：容器重启后任务会丢失吗？

不会。任务队列持久化在 `data/tasks.db`（SQLite），容器重启后会自动恢复。正在执行的任务（`queued` / `running`）会标记为 `failed`，可在 Web 控制台重新提交。

---

## 开发贡献

欢迎提 Issue 和 PR。开发前请：

```bash
pip install -r requirements-dev.txt
pytest -v                    # 运行测试
python -m ruff check src/    # 代码风格检查（可选）
```

---

## License

MIT
