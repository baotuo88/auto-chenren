# MIS Web 管理控制台技术设计

Feature Name: mis-web-console
Updated: 2026-07-20

## Description

在现有 Python Playwright 自动承认程序外增加 Flask 管理控制台。控制台负责身份验证、加密配置、任务排队、邮件轮询和运行状态展示。

## Architecture

```mermaid
flowchart LR
    A["管理员浏览器"] --> B["Flask Web 控制台"]
    B --> C["加密配置存储"]
    B --> D["承认任务队列"]
    E["企业邮箱 IMAP"] --> F["邮件轮询器"]
    F --> D
    D --> G["Playwright MIS 客户端"]
    G --> H["内网或外网 MIS"]
    D --> I["SQLite 任务历史"]
```

Flask、任务队列和邮件轮询器运行在同一个 Gunicorn 单 Worker 进程中。承认任务由单一后台线程串行执行，避免并发浏览器会话相互影响。

## Components and Interfaces

- `web_app.py`：Flask 应用、登录、配置、手工承认和状态接口。
- `settings_store.py`：Fernet 加密配置与管理员密码哈希。
- `task_service.py`：SQLite 任务历史、内存队列和串行任务执行器。
- `mail_worker.py`：按间隔读取最新配置并拉取待处理邮件。
- `mis_approve.py`：复用现有登录和承认逻辑。

## Data Models

### Encrypted Settings

- `deploy_mode`
- `profiles.internal` / `profiles.public`
- `credentials.username` / `credentials.password`
- `mail.enabled` / IMAP 连接与凭据
- `admin_password_hash`

### Approval Task

- `id`：UUID
- `material_code`：物料代码
- `source`：`web` 或 `mail`
- `mail_uid`：可空邮件 UID
- `status`：`queued`、`running`、`success`、`failed`
- `message`：执行结果
- `created_at` / `updated_at`

## Correctness Properties

- 同一执行器同时只运行一个 Playwright 承认任务。
- 任务提交前校验业务页料号与请求料号一致。
- 已承认料号返回成功结果且不重复提交。
- 邮件 UID 仅在承认任务成功后写入已处理文件。
- Web 页面不回显已保存密码。

## Error Handling

- 配置校验错误返回字段级提示。
- Playwright、验证码和 MIS 错误写入任务结果。
- 邮箱连接失败写入运行状态，下一轮继续尝试。
- 加密密钥缺失时应用拒绝启动并输出明确错误。

## Test Strategy

- 单元测试：料号格式、配置加密往返、密码验证、任务状态转换。
- Flask 测试客户端：登录保护、CSRF、配置保存、手工任务提交。
- 集成测试：使用已承认料号验证外网登录和幂等结果。
- Docker 验证：镜像构建、健康检查、配置卷和数据卷。

## References

- Flask 3.1 官方文档：会话 Cookie、Secret Key 和生产部署。
- `mis-auto-approve/src/mis_approve.py`：现有 MIS 自动承认逻辑。
- `mis-auto-approve/src/mail_parser.py`：现有企业邮箱解析逻辑。
