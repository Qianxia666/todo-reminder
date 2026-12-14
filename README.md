<p align="right"><a href="#简体中文">简体中文</a> | <a href="#english">English</a></p>

# todo-reminder

> 自托管待办清单 + 飞书机器人定时提醒：SQLite 单文件存储，单进程调度，`docker compose up -d` 即可运行。

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12-blue)](requirements.txt)
[![Docker](https://img.shields.io/badge/Docker-compose-2496ED?logo=docker&logoColor=white)](docker-compose.yml)
[![CI](https://github.com/Qianxia666/todo-reminder/actions/workflows/ci.yml/badge.svg)](https://github.com/Qianxia666/todo-reminder/actions/workflows/ci.yml)

<a id="简体中文"></a>

## 简体中文

### 项目简介

一个面向个人与小团队的自托管提醒服务：把待办写进网页，后台线程每 30 秒扫描一次 SQLite，到期后通过飞书自定义机器人 Webhook 推送纯文本消息。没有账号体系，也不需要自备云服务器；任务与设置都保存在一个 SQLite 文件里，默认只监听 `127.0.0.1:8000`。

### 核心特性

- **三类提醒** — 任务开始时提醒、截止前 N 分钟提醒（`1`–`10080`，默认 `30`）、任务有效期内每天固定时间提醒（默认 `09:00`），三类互相独立。
- **轮询 + 认领去重** — 后台线程每 30 秒执行一轮；发送前在 `reminder_claims` 表按 `(task_id, type, key)` 原子认领，带 UUID token 与默认 90 秒 TTL，避免同一提醒被重复推送。
- **有界重试与熔断** — 单条推送按 `5s → 10s → 20s …` 指数退避（上限 60 秒、最多 5 次尝试、等待总预算 60 秒），且被认领 TTL 二次收紧；连续 3 条彻底失败后静默 900 秒，期间只写本地日志。
- **飞书签名校验** — 配置 `TODO_FEISHU_WEBHOOK_SECRET` 后，每条推送在发送时生成 `timestamp` 与 HMAC-SHA256 `sign`，签名时间戳不复用任务计划时间。
- **Webhook 出网白名单** — 默认仅允许 HTTPS 与 `open.feishu.cn` / `open.larksuite.com`，官方域名还要求 `/open-apis/bot/v2/hook/` 路径；拒绝内网/环回/保留 IP 字面量、URL 内嵌凭据与 fragment，不跟随重定向，响应体最多读 64 KiB。
- **两种鉴权模式** — `TODO_API_TOKEN` 为空时使用同源 CSRF 双提交（`todo_csrf` cookie + `X-CSRF-Token` 头）；有值时全部 `/api/*` 必须携带 `Authorization: Bearer` 或 `X-API-Token`，比较走 `hmac.compare_digest`。
- **统一北京时间** — 存储、调度、比较与前端展示统一使用 `Asia/Shanghai`；无时区的输入按北京时间解释，全天任务归一为 `00:00` / `23:59`，与宿主机时区无关。
- **零构建前端** — `static/` 下是原生 HTML / CSS / ES Module，无打包步骤；`/` 为任务管理工作台，`/tasks` 为按开始时间排序的时间线。
- **Docker 与自动迁移** — 镜像基于 `python:3.11-slim`，以 uid 10001 非 root 运行，数据卷挂在 `/app/app/data`；SQLite 启动时按 `SCHEMA_VERSION = 3` 自动补列、补索引，不丢旧数据。

### 工作原理

```mermaid
flowchart LR
    A["创建 / 修改任务<br/>POST 或 PUT /api/tasks"] --> B["SQLite：tasks 表"]
    B --> C["提醒线程每 30s 开始一轮<br/>expire_stale_notifications()"]
    C --> D["list_tasks_for_reminders()"]
    D --> E{"已到期且未发送?"}
    E -->|"否"| C
    E -->|"是"| F["claim_notification_with_token()<br/>写入 reminder_claims，TTL 90s"]
    F --> G["组装 text 消息<br/>可选 HMAC-SHA256 签名"]
    G --> H["POST 白名单 Webhook<br/>不跟随重定向，64 KiB 上限"]
    H --> I{"HTTP 小于 400<br/>且业务码为 0?"}
    I -->|"是"| J["complete_notification()<br/>置位 notified 标志"]
    I -->|"否"| K{"仍在重试预算内?"}
    K -->|"是"| H
    K -->|"否"| L["release_notification_claim()<br/>连续失败达阈值则熔断静默"]
    J --> C
    L --> C
```

每轮调度先退休过期提醒，再读取候选任务：

| 类型 | 触发条件 | 次数 |
| --- | --- | --- |
| 开始提醒 | `start_all_day = 0`，`now >= start_at` 且 `start_notified = 0` | 每任务 1 次 |
| 截止提醒 | 存在 `end_at`，`now >= end_at - 提前分钟数`，且 `end_notified = 0` | 每任务 1 次 |
| 每日提醒 | 开启 `daily_reminder`，已过 `start_at`，未超过 `end_at`，已到当日设定时间，且 `last_daily_notified` 不是今天 | 每天 1 次 |

几个实现细节：

- 开始/截止提醒若已错过超过 `TODO_STALE_REMINDER_WINDOW_SECONDS`（默认 3600 秒），会被标记为已处理而不是补发，避免停机后集中轰炸；这类提醒同时写入 `start_skipped` / `end_skipped`，任务列表显示「已过期未发送」而不是「已推送」。每日提醒本身以截止时间为上界，不做额外过期处理。全天任务不发开始提醒。
- 修改开始或截止时间会重置对应标志（含跳过标记）并清理该类提醒的旧认领；只有切换每日提醒开关才重置 `last_daily_notified`，改期不重置（每日认领 key 绑定当时的日程快照，改期后旧 key 自然失效）。
- 失败时释放认领，下一轮可再次尝试；发送成功但进程在写回标志前崩溃，认领过期后仍可能重发一次，因此语义是 at-least-once。

### 快速开始

#### Docker（推荐）

```bash
git clone https://github.com/Qianxia666/todo-reminder.git
cd todo-reminder
cp .env.example .env          # 可选：填写 TODO_API_TOKEN 等
docker compose up -d --build
```

访问 <http://127.0.0.1:8000>。数据保存在命名卷 `todo_data`，`docker compose down` 不会删除。

#### 本地运行

需要 Python 3.11 或 3.12：

```bash
python3.11 -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

#### 第一次配置

1. 在飞书群中添加「自定义机器人」，复制 `https://open.feishu.cn/open-apis/bot/v2/hook/...` 地址。
2. 打开页面右侧「提醒设置」，粘贴 Webhook，设置提前分钟数与每日时间，保存后点「测试推送」。
3. 若部署在局域网或公网，先生成令牌并写入环境变量，再重启服务：

   ```bash
   python -c "import secrets; print(secrets.token_urlsafe(32))"
   ```

   ```bash
   export TODO_API_TOKEN="<生成的令牌>"   # PowerShell: $env:TODO_API_TOKEN = "..."
   ```

### 配置项

应用本身不加载 `.env`（没有 `python-dotenv`）。`docker compose` 会用同目录 `.env` 做 `${VAR}` 替换，但只把 `docker-compose.yml` 里列出的变量传入容器；直接跑 Python 时需要用 `export` 显式导入。数值变量在非法输入（非数字、`NaN`、低于下限）时回退默认值。

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `TODO_API_TOKEN` | 空 | 空 = 本地模式（同源 CSRF 双提交）；有值 = 令牌模式，`/api/*` 必须携带 Bearer 或 `X-API-Token`。 |
| `TODO_ALLOWED_ORIGINS` | 空 | 反向代理改写 `Host` 时必须在这里配置对外域名（逗号分隔，支持 `https://todo.example.com` 或纯 host）；留空则只认 `Host` 与回环地址。服务端不采信 `X-Forwarded-Host`。 |
| `TODO_FEISHU_WEBHOOK_SECRET` | 空 | 飞书机器人「签名校验」密钥；配置后每条推送附带 `timestamp` + `sign`，只从环境变量读取。 |
| `TODO_ALLOWED_WEBHOOK_HOSTS` | 空 | 追加允许的 Webhook 域名，逗号分隔，支持 `*.example.com` 通配。 |
| `TODO_ALLOW_PRIVATE_WEBHOOK_HOSTS` | 关闭 | 设为 `1`/`true`/`yes`/`on` 才允许 Webhook 指向内网、环回或保留 IP 字面量。 |
| `TODO_ALLOW_INSECURE_WEBHOOK_HTTP` | 关闭 | 同上取值，允许 `http://` Webhook，仅限可信网络。 |
| `TODO_DB_PATH` | `app/data/reminder.db` | SQLite 文件路径；相对路径按项目根目录解析。 |
| `TODO_SQLITE_TIMEOUT_SECONDS` | `30` | SQLite 连接超时（秒），最小 `0.1`。 |
| `TODO_SQLITE_BUSY_TIMEOUT_MS` | `30000` | SQLite `busy_timeout`（毫秒），最小 `0`。 |
| `TZ` | `Asia/Shanghai` | 影响容器/进程的本地时区显示；提醒计算始终使用北京时间。 |
| `TODO_WEBHOOK_TIMEOUT_SECONDS` | `5` | 单次 Webhook 请求超时（秒），最小 `0.1`。 |
| `TODO_NOTIFICATION_CLAIM_TTL_SECONDS` | `90` | 提醒认领有效期（秒），实际值不低于 `ceil(Webhook 超时) + 5`。 |
| `TODO_STALE_REMINDER_WINDOW_SECONDS` | `3600` | 开始/截止提醒错过超过此时长后不再补发（秒），最小 `1`。 |
| `TODO_WEBHOOK_RETRY_BASE_SECONDS` | `5` | 退避基数（秒）；`0` 表示失败后不等待直接重试。 |
| `TODO_WEBHOOK_RETRY_FACTOR` | `2` | 退避倍数，最小 `1`；`1` 表示固定间隔。 |
| `TODO_WEBHOOK_RETRY_MAX_DELAY_SECONDS` | `60` | 单次重试等待上限（秒），最小 `0`。 |
| `TODO_WEBHOOK_RETRY_MAX_ATTEMPTS` | `5` | 单条推送最多尝试次数（含首次），最小 `1`。 |
| `TODO_WEBHOOK_RETRY_BUDGET_SECONDS` | `60` | 单条推送的等待总预算（秒），超出即停止重试。 |
| `TODO_WEBHOOK_FAILURE_THRESHOLD` | `3` | 连续多少条推送彻底失败后触发熔断，最小 `1`。 |
| `TODO_WEBHOOK_QUIET_WINDOW_SECONDS` | `900` | 熔断后的静默时长（秒）；`0` 表示不静默。 |

`docker-compose.yml` 已显式传递 `.env.example` 中的运行期变量（鉴权、来源白名单、Webhook 白名单/开关、重试与存储超时）；`TODO_DB_PATH` 由命名卷 `todo_data` 覆盖，不在透传之列。需要新增自定义变量时，仍要补进 compose 的 `environment`：

```yaml
environment:
  - TZ=Asia/Shanghai
  - TODO_API_TOKEN=${TODO_API_TOKEN:-}
  - TODO_WEBHOOK_TIMEOUT_SECONDS=10
  - TODO_WEBHOOK_RETRY_MAX_ATTEMPTS=3
```

### 使用指南

**任务管理页 `/`**：新建、编辑、删除任务；开始时间必填，截止时间可选；两者都可选「具体时间」或「全天」；「每日提醒」开关控制是否按设定时间长期推送。顶部概览显示任务总数、待开始、待截止与飞书通知状态。

**时间线页 `/tasks`**：按开始时间从早到晚排列，圆点表示开始、短横表示截止，可手动刷新。

**Webhook 掩码**：`GET /api/settings` 只返回 `https://open.feishu.cn/.../****abcd` 形式的掩码与 `webhook_configured` 布尔值，明文不出服务端。前端输入框留空表示沿用已保存地址；把掩码原样回传时，服务端会解引用库里的真实地址，不会把掩码写回数据库。需要真正清除地址时，提交 `clear_webhook: true` 与空 `webhook_url`（设置页对应「清除 Webhook」勾选）；已保存地址却只提交空 `webhook_url`（未带 `clear_webhook`）会返回 `400` 并提示使用该开关，两者同时提交也返回 `400`。

**令牌模式**：页面加载时若接口返回 401/403，会弹出令牌输入框；令牌只写入 `sessionStorage`，关闭标签页即失效，不写 Cookie 或 `localStorage`。轮换令牌 = 改 `TODO_API_TOKEN` 并重启。

**时区与精度**：所有时间按 `Asia/Shanghai` 解释与展示。不带时区的 `2026-12-14T09:00` 视为北京时间 09:00；全天开始归一为 `00:00`、全天截止归一为 `23:59`；比较精度为分钟，轮询在 `17:00:30` 到达仍会处理 17:00 的提醒。

**改期与补发**：只改标题不会重置提醒状态；改开始或截止时间只重置受影响的那一类。每日提醒的「今天已推送」不会被改期清掉（每日 claim key 自带日程快照，旧快照自然失效），只有「每日提醒」开关翻转才会重置，因此改期不会在当天重复推送。服务停机期间错过的开始/截止提醒，在 1 小时窗口内仍会补发，更早的会被跳过。

### API

页面与静态资源匿名可读；所有 `/api/*` 都经过鉴权中间件，鉴权方式由 `TODO_API_TOKEN` 决定。

| 方法 | 路径 | 鉴权 | 说明 |
| --- | --- | --- | --- |
| `GET` | `/` | 无 | 任务管理页面，同时下发 `todo_csrf` cookie |
| `GET` | `/tasks` | 无 | 时间线页面 |
| `GET` | `/api/tasks` | 令牌 / CSRF | 返回全部任务，按开始时间、截止时间、id 排序 |
| `POST` | `/api/tasks` | 令牌 / CSRF | 新建任务，成功返回 `201` 与任务对象 |
| `PUT` | `/api/tasks/{id}` | 令牌 / CSRF | 部分字段更新，未提供字段保持不变；不存在返回 `404` |
| `DELETE` | `/api/tasks/{id}` | 令牌 / CSRF | 删除任务，成功返回 `204` |
| `GET` | `/api/settings` | 令牌 / CSRF | 读取提醒设置，Webhook 为掩码 |
| `POST` | `/api/settings` | 令牌 / CSRF | 保存 Webhook、提前分钟数、每日时间；三个字段均必填 |
| `POST` | `/api/settings/test` | 令牌 / CSRF | 发送一条测试消息：配置或飞书业务码错误返回 `400`，传输超时 `504`，连接/上游失败 `502` |
| `GET` | `/static/*` | 无 | 静态资源，响应带 `Cache-Control: no-store` |

请求体字段见 `app/models.py`：任务包含 `title`（1–200 字）、`description`（≤2000 字）、`start_at`、`start_all_day`、`end_at`、`end_all_day`、`daily_reminder`；设置包含 `webhook_url`、`deadline_notice_minutes`（`1`–`10080`）、`daily_reminder_time`（`HH:MM`）。

接口文档不对外提供：`docs_url`、`redoc_url`、`openapi_url` 均为 `None`，`/docs`、`/redoc`、`/openapi.json` 返回 404。需要机器可读契约时在本地导出：

```bash
python -c "import json; from app.main import app; print(json.dumps(app.openapi(), ensure_ascii=False, indent=2))" > openapi.local.json
```

### 安全设计

- **Webhook SSRF 收口**：只允许 HTTPS（显式开关可放行 HTTP）；主机名必须在 `open.feishu.cn`、`open.larksuite.com` 或 `TODO_ALLOWED_WEBHOOK_HOSTS` 中；官方域名强制 `/open-apis/bot/v2/hook/` 前缀；拒绝 URL 内嵌用户名/密码与 fragment；IP 字面量若不属于公网路由段（含环回、私网、链路本地、云元数据地址）直接拒绝，除非设置 `TODO_ALLOW_PRIVATE_WEBHOOK_HOSTS`。
- **出网行为**：Webhook 客户端禁用自动重定向，响应体最多读取 64 KiB，传输层异常只写服务端日志，对外返回固定文案，避免泄漏代理、DNS 等内部拓扑。
- **发送成功判定**：除了要求 HTTP 状态码小于 400，还要求响应是 JSON 对象且 `code`（或 `StatusCode`）为 `0`；HTTP 200 但业务失败不会被标记为已发送。
- **凭据比较**：API Token 与 CSRF token 都用 `hmac.compare_digest` 做常量时间比较；缺失返回 401（令牌模式附 `WWW-Authenticate: Bearer`），不匹配返回 403。
- **本地模式的边界**：CSRF 双提交只证明请求来自能读取本站 cookie 的客户端，不识别用户；任何能连到端口的客户端都可以先取 cookie 再读写任务与设置。需要真正的访问控制时请设置 `TODO_API_TOKEN`。
- **跨站拦截**：`Origin` 存在时，其 hostname 必须等于 `Host`、属于 `127.0.0.1` / `localhost` / `::1`，或命中 `TODO_ALLOWED_ORIGINS`；`Origin: null` 一律拒绝。反代改写 `Host` 时请配置 `TODO_ALLOWED_ORIGINS`——`X-Forwarded-Host` 由客户端提供，服务端不采信。
- **响应头**：全站统一 `X-Content-Type-Options: nosniff`、`X-Frame-Options: DENY`、`Referrer-Policy: no-referrer`、`Cache-Control: no-store`，以及不含 `unsafe-inline` / `unsafe-eval` / 第三方源的 CSP。
- **敏感数据**：`GET/POST /api/settings` 只返回掩码 Webhook，`TODO_FEISHU_WEBHOOK_SECRET` 不落库、不出现在响应里；日志不打印完整 Webhook URL。
- **明确没有的能力**：没有多用户、角色、会话登录，也没有内置限流；Webhook 以明文存于 SQLite；重试熔断计数器在进程内存中，多 worker 部署时各进程独立计数。需要限流或多租户请在反向代理层实现。

### 项目结构

<details>
<summary>展开目录树</summary>

```text
todo-reminder/
├── app/
│   ├── main.py              # FastAPI 应用、路由、安全头与 CSP
│   ├── api_auth.py          # 令牌模式 / 同源 CSRF 双提交中间件
│   ├── database.py          # SQLite 连接、建表迁移、提醒认领
│   ├── models.py            # Pydantic 请求/响应模型与校验
│   ├── reminder.py          # 提醒线程、飞书签名、重试与熔断
│   ├── webhook_security.py  # Webhook URL 白名单与 SSRF 防护
│   ├── timezone.py          # Asia/Shanghai 时间工具
│   └── data/                # 运行时 SQLite 目录
├── static/
│   ├── index.html           # 任务管理页
│   ├── tasks.html           # 时间线页
│   ├── app.js               # 任务管理页逻辑
│   ├── tasks.js             # 时间线页逻辑
│   ├── api_client.js        # CSRF / Token 统一请求封装
│   ├── mast.js              # 页头日期
│   └── styles.css           # 全站样式
├── tests/                   # API、鉴权、数据库、提醒、Webhook 安全测试
├── Dockerfile
├── docker-compose.yml
├── .env.example
├── requirements.txt
├── requirements-dev.txt
└── pyproject.toml           # ruff 规则集
```

</details>

### 常见问题

**在 `.env` 里改了 `TODO_WEBHOOK_RETRY_*`，Docker 里没生效？**

`docker-compose.yml` 已透传 `.env.example` 里的运行期变量；如果你新增了自定义变量，仍需补进 `environment` 后执行 `docker compose up -d`。直接跑 Python 时应用也不会读取 `.env`，需要用 `export` 或 `set -a; . ./.env; set +a`。

**飞书返回 200，但群里没有消息？**

HTTP 200 只代表请求到达，程序还会检查响应体的业务码。查看服务端日志中的 `business failure` 或 `Failed to send`；常见原因是机器人被移出群、Webhook 被重置、开启签名校验但未配置 `TODO_FEISHU_WEBHOOK_SECRET`，或本机时钟偏移过大。

**页面提示需要访问令牌 / 接口返回 401、403？**

部署设置了 `TODO_API_TOKEN`。在弹窗中粘贴令牌即可，令牌只对当前标签页有效；换标签页需重新粘贴。403 也可能是跨站 `Origin` 或 CSRF cookie 缺失，先正常加载一次页面再重试。

**停机一晚后为什么没有补发全部提醒？**

开始/截止提醒超过 `TODO_STALE_REMINDER_WINDOW_SECONDS`（默认 1 小时）会被直接标记为已处理，避免一次推送大量过期消息；每日提醒也不会超过任务截止时间。需要更长补发窗口可调大该变量，但要自行承担集中推送的后果。

**修改了端口或想局域网访问？**

本地运行时改 `--port`；Docker 改 `docker-compose.yml` 的端口映射。改成非回环监听前必须设置 `TODO_API_TOKEN`，并建议放在带 TLS 与访问控制的反向代理之后，否则等同于公开设置页里的 Webhook。

### 贡献与许可

- 提交前运行与 CI 相同的命令：`python -m pytest -q`、`ruff check .`、`ruff format --check .`（依赖见 `requirements-dev.txt`）。
- 新增依赖必须在 `requirements.txt` 中锁定精确版本；`fastapi`、`starlette`、`pydantic` 需成对升级。
- 修改环境变量时同步更新本 README 的配置表与 `.env.example`；接口行为变化同步 `CHANGELOG.md`。
- 安全问题不要开公开 Issue，请走 `SECURITY.md` 的私下渠道。参与讨论即视为同意 `CODE_OF_CONDUCT.md`。
- 项目使用 [MIT License](LICENSE)，Copyright (c) 2026 Qianxia666。

<a id="english"></a>

## English

### Overview

A self-hosted reminder service for individuals and small teams. You write tasks in a small web UI; a background thread scans SQLite every 30 seconds and pushes due reminders as plain text through a Feishu (Lark) custom-bot webhook. There are no user accounts and no server to provision: tasks and settings live in one SQLite file, and the server listens on `127.0.0.1:8000` by default.

### Features

- **Three reminder types** — at task start, N minutes before the deadline (`1`–`10080`, default `30`), and once per day at a fixed time (default `09:00`) while the task is active.
- **Polling with claim-based de-duplication** — the worker runs every 30 seconds and atomically claims a reminder slot in `reminder_claims` keyed by `(task_id, type, key)`, with a UUID owner token and a 90-second default TTL.
- **Bounded retries and a circuit breaker** — failed deliveries back off exponentially (`5s → 10s → 20s …`, capped at 60 seconds, at most 5 attempts, 60-second total sleep budget), further clamped by the claim TTL. After 3 consecutive exhausted deliveries, pushes are muted for 900 seconds and downgraded to local logs.
- **Feishu request signing** — with `TODO_FEISHU_WEBHOOK_SECRET` set, every push carries a `timestamp` and an HMAC-SHA256 `sign` generated at send time, never at scheduling time.
- **Webhook egress allow-list** — HTTPS only by default, hosts limited to `open.feishu.cn` / `open.larksuite.com`, and those hosts must use the `/open-apis/bot/v2/hook/` path. Private, loopback, link-local and reserved IP literals are rejected, URLs with embedded credentials or fragments are refused, redirects are disabled, and response bodies are capped at 64 KiB.
- **Two auth modes** — with `TODO_API_TOKEN` empty, the API relies on same-origin double-submit CSRF (`todo_csrf` cookie plus `X-CSRF-Token`); with a token set, every `/api/*` request needs `Authorization: Bearer` or `X-API-Token`, compared via `hmac.compare_digest`.
- **One time zone** — storage, scheduling, comparisons and display all use `Asia/Shanghai`. Naive input is interpreted as Beijing time, all-day tasks are normalized to `00:00` / `23:59`, and the host time zone is irrelevant.
- **Build-free frontend** — plain HTML, CSS and ES modules under `static/`, no bundler. `/` is the task workspace and `/tasks` is a timeline sorted by start time.
- **Docker and automatic migrations** — a `python:3.11-slim` image running as uid 10001, with the data volume mounted at `/app/app/data`; SQLite applies column and index migrations at boot (`SCHEMA_VERSION = 3`) without dropping data.

### How it works

```mermaid
flowchart LR
    A["Create / update a task<br/>POST or PUT /api/tasks"] --> B["SQLite: tasks"]
    B --> C["Worker tick every 30s<br/>expire_stale_notifications()"]
    C --> D["list_tasks_for_reminders()"]
    D --> E{"Due and not sent?"}
    E -->|"no"| C
    E -->|"yes"| F["claim_notification_with_token()<br/>row in reminder_claims, TTL 90s"]
    F --> G["Build text message<br/>optional HMAC-SHA256 signature"]
    G --> H["POST to allow-listed webhook<br/>no redirects, 64 KiB cap"]
    H --> I{"HTTP below 400<br/>and business code 0?"}
    I -->|"yes"| J["complete_notification()<br/>set notified flag"]
    I -->|"no"| K{"Retry budget left?"}
    K -->|"yes"| H
    K -->|"no"| L["release_notification_claim()<br/>mute after failure threshold"]
    J --> C
    L --> C
```

Each tick retires stale reminders before selecting candidates:

| Type | Trigger | Frequency |
| --- | --- | --- |
| Start | `start_all_day = 0`, `now >= start_at`, and `start_notified = 0` | once per task |
| Deadline | `end_at` exists, `now >= end_at - lead minutes`, and `end_notified = 0` | once per task |
| Daily | `daily_reminder` enabled, past `start_at`, not past `end_at`, daily time reached, and `last_daily_notified` is not today | once per day |

Implementation notes:

- Start and deadline reminders older than `TODO_STALE_REMINDER_WINDOW_SECONDS` (default one hour) are marked handled instead of delivered, so a restart does not flush a backlog. They also set `start_skipped` / `end_skipped`, so the task list shows "expired, not sent" rather than "sent". Daily reminders are already bounded by the task deadline. All-day tasks never send a start reminder.
- Changing the start or deadline resets only the affected flags (including the skip marker) and clears matching claims; only toggling the daily switch resets `last_daily_notified` — a reschedule does not, because the daily claim key embeds the schedule snapshot and the old key stops matching.
- A failed delivery releases its claim for the next tick. If the process dies after Feishu accepted a message but before the flag is written, that reminder can be sent once more — the semantics are at-least-once.

### Quick start

#### Docker (recommended)

```bash
git clone https://github.com/Qianxia666/todo-reminder.git
cd todo-reminder
cp .env.example .env          # optional: set TODO_API_TOKEN and friends
docker compose up -d --build
```

Open <http://127.0.0.1:8000>. Data lives in the `todo_data` volume and survives `docker compose down`.

#### Local

Python 3.11 or 3.12 is required:

```bash
python3.11 -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

#### First-run configuration

1. Add a custom bot to your Feishu group and copy its `https://open.feishu.cn/open-apis/bot/v2/hook/...` URL.
2. In the "提醒设置" panel, paste the webhook, set the lead time and daily time, save, then use the test button.
3. Before exposing the service beyond loopback, generate a token and restart with it:

   ```bash
   python -c "import secrets; print(secrets.token_urlsafe(32))"
   ```

   ```bash
   export TODO_API_TOKEN="<generated token>"   # PowerShell: $env:TODO_API_TOKEN = "..."
   ```

### Configuration

The application does not read `.env` itself (there is no `python-dotenv`). `docker compose` performs `${VAR}` substitution from the adjacent `.env` file and injects only the variables listed in `environment`. Invalid numeric values (non-numeric, `NaN`, below the minimum) fall back to the default.

| Variable | Default | Description |
| --- | --- | --- |
| `TODO_API_TOKEN` | empty | Empty = local mode with same-origin CSRF; set = token mode, every `/api/*` call needs Bearer or `X-API-Token`. |
| `TODO_ALLOWED_ORIGINS` | empty | Extra origins accepted when a reverse proxy rewrites `Host`; comma-separated, `https://todo.example.com` or a bare host; empty means only `Host` and loopback origins. Configure this behind a reverse proxy — `X-Forwarded-Host` is never trusted. |
| `TODO_FEISHU_WEBHOOK_SECRET` | empty | Signing secret for the Feishu bot; when set, pushes include `timestamp` and `sign`. Environment only, never stored. |
| `TODO_ALLOWED_WEBHOOK_HOSTS` | empty | Extra allowed webhook hosts, comma-separated; `*.example.com` wildcards work. |
| `TODO_ALLOW_PRIVATE_WEBHOOK_HOSTS` | off | Set to `1`/`true`/`yes`/`on` to allow private, loopback or reserved IP literals. |
| `TODO_ALLOW_INSECURE_WEBHOOK_HTTP` | off | Same values; permits `http://` webhooks on trusted networks only. |
| `TODO_DB_PATH` | `app/data/reminder.db` | SQLite file path; relative paths resolve against the project root. |
| `TODO_SQLITE_TIMEOUT_SECONDS` | `30` | SQLite connect timeout in seconds, minimum `0.1`. |
| `TODO_SQLITE_BUSY_TIMEOUT_MS` | `30000` | SQLite `busy_timeout` in milliseconds, minimum `0`. |
| `TZ` | `Asia/Shanghai` | Local time zone for the container/process; reminders always use Beijing time. |
| `TODO_WEBHOOK_TIMEOUT_SECONDS` | `5` | Per-request webhook timeout in seconds, minimum `0.1`. |
| `TODO_NOTIFICATION_CLAIM_TTL_SECONDS` | `90` | Claim TTL in seconds; never shorter than `ceil(webhook timeout) + 5`. |
| `TODO_STALE_REMINDER_WINDOW_SECONDS` | `3600` | Start/deadline reminders older than this are not delivered (seconds, minimum `1`). |
| `TODO_WEBHOOK_RETRY_BASE_SECONDS` | `5` | Backoff base in seconds; `0` retries immediately. |
| `TODO_WEBHOOK_RETRY_FACTOR` | `2` | Backoff multiplier, minimum `1` (fixed delay when `1`). |
| `TODO_WEBHOOK_RETRY_MAX_DELAY_SECONDS` | `60` | Upper bound for a single wait, minimum `0`. |
| `TODO_WEBHOOK_RETRY_MAX_ATTEMPTS` | `5` | Attempts per delivery including the first, minimum `1`. |
| `TODO_WEBHOOK_RETRY_BUDGET_SECONDS` | `60` | Total sleep budget per delivery; retries stop when exceeded. |
| `TODO_WEBHOOK_FAILURE_THRESHOLD` | `3` | Consecutive exhausted deliveries that trip the breaker, minimum `1`. |
| `TODO_WEBHOOK_QUIET_WINDOW_SECONDS` | `900` | Breaker quiet window in seconds; `0` disables muting. |

`docker-compose.yml` forwards the runtime variables listed in `.env.example` (auth, origin allowlist, webhook hosts/switches, retry and storage timeouts); `TODO_DB_PATH` is overridden by the `todo_data` volume and is not forwarded. Add any custom variable to `environment` yourself:

```yaml
environment:
  - TZ=Asia/Shanghai
  - TODO_API_TOKEN=${TODO_API_TOKEN:-}
  - TODO_WEBHOOK_TIMEOUT_SECONDS=10
  - TODO_WEBHOOK_RETRY_MAX_ATTEMPTS=3
```

### Usage

**Task workspace (`/`)** — create, edit and delete tasks. The start time is required, the deadline optional, and each can be a specific time or an all-day value. The daily toggle controls recurring pushes. The overview row shows total, pending start, pending deadline and webhook state.

**Timeline (`/tasks`)** — tasks ordered by start time, with a dot for the start and a dash for the deadline, plus a manual refresh button.

**Webhook masking** — `GET /api/settings` returns a masked URL such as `https://open.feishu.cn/.../****abcd` plus a `webhook_configured` flag; the plaintext never leaves the server. Leaving the input empty keeps the stored URL, and echoing the mask back makes the server resolve the real value rather than overwrite it. To actually remove the URL, send `clear_webhook: true` with an empty `webhook_url` (the "clear webhook" checkbox in the settings panel); sending an empty `webhook_url` without `clear_webhook` while a URL is stored returns `400` pointing at that flag, and sending both returns `400` as well.

**Token mode** — on a 401/403 the page shows a token prompt. The token is kept in `sessionStorage` only: it disappears when the tab closes and is never written to cookies or `localStorage`. Rotating the token means changing `TODO_API_TOKEN` and restarting.

**Time zone and precision** — everything is interpreted and displayed in `Asia/Shanghai`. A naive `2026-12-14T09:00` means 09:00 Beijing time; all-day starts normalize to `00:00` and all-day deadlines to `23:59`. Comparisons are minute-based, so a tick at `17:00:30` still handles the 17:00 reminder.

**Rescheduling and catch-up** — editing only the title leaves reminder state untouched; changing a start or deadline resets just that reminder. The daily marker is not cleared by rescheduling (its claim key carries the schedule snapshot, so an old snapshot simply stops matching); only toggling the daily switch resets it, which keeps a rescheduled task from pushing twice on the same day. Start/deadline reminders missed while the service was down are still delivered within the one-hour window; anything older is skipped.

### API

Pages and static assets are anonymous; every `/api/*` route goes through the auth middleware, whose mode depends on `TODO_API_TOKEN`.

| Method | Path | Auth | Description |
| --- | --- | --- | --- |
| `GET` | `/` | none | Task workspace page; also sets the `todo_csrf` cookie |
| `GET` | `/tasks` | none | Timeline page |
| `GET` | `/api/tasks` | token / CSRF | All tasks ordered by start, deadline, then id |
| `POST` | `/api/tasks` | token / CSRF | Create a task; returns `201` with the task |
| `PUT` | `/api/tasks/{id}` | token / CSRF | Partial update, omitted fields unchanged; `404` if missing |
| `DELETE` | `/api/tasks/{id}` | token / CSRF | Delete a task; returns `204` |
| `GET` | `/api/settings` | token / CSRF | Read settings; webhook is masked |
| `POST` | `/api/settings` | token / CSRF | Save webhook, lead minutes and daily time; all three required |
| `POST` | `/api/settings/test` | token / CSRF | Send a test message: `400` for config / Feishu business errors, `504` on timeout, `502` when the connection or upstream fails |
| `GET` | `/static/*` | none | Static assets, served with `Cache-Control: no-store` |

Request fields are defined in `app/models.py`: tasks take `title` (1–200 chars), `description` (max 2000), `start_at`, `start_all_day`, `end_at`, `end_all_day` and `daily_reminder`; settings take `webhook_url`, `deadline_notice_minutes` (`1`–`10080`) and `daily_reminder_time` (`HH:MM`).

Interactive API docs are intentionally disabled: `docs_url`, `redoc_url` and `openapi_url` are `None`, so `/docs`, `/redoc` and `/openapi.json` return 404. Export the schema locally when you need it:

```bash
python -c "import json; from app.main import app; print(json.dumps(app.openapi(), ensure_ascii=False, indent=2))" > openapi.local.json
```

### Security

- **Webhook SSRF controls** — HTTPS only unless explicitly relaxed; the host must be `open.feishu.cn`, `open.larksuite.com` or listed in `TODO_ALLOWED_WEBHOOK_HOSTS`; official hosts must use the `/open-apis/bot/v2/hook/` prefix; embedded credentials and fragments are rejected; IP literals outside public routed space (loopback, private, link-local, cloud metadata) are refused unless `TODO_ALLOW_PRIVATE_WEBHOOK_HOSTS` is set.
- **Egress behaviour** — redirects are disabled, responses are read up to 64 KiB, and transport errors are logged server-side while callers receive a fixed message, so proxy or DNS topology never leaks through the API.
- **Success criteria** — besides an HTTP status below 400, the response must be a JSON object with `code` (or `StatusCode`) equal to `0`. An HTTP 200 with a business error is never marked as sent.
- **Credential comparison** — the API token and CSRF nonce are compared with `hmac.compare_digest`; a missing credential yields 401 (with `WWW-Authenticate: Bearer` in token mode), a mismatch 403.
- **Limits of local mode** — the CSRF double submit only proves the caller can read a first-party cookie; it does not identify a user. Any client that can reach the port can fetch the cookie and then read or write tasks and settings. Set `TODO_API_TOKEN` when you need real access control.
- **Cross-site rejection** — when `Origin` is present its hostname must match `Host`, be `127.0.0.1` / `localhost` / `::1`, or be listed in `TODO_ALLOWED_ORIGINS`; `Origin: null` is always rejected. Configure `TODO_ALLOWED_ORIGINS` when a reverse proxy rewrites `Host` — `X-Forwarded-Host` is caller-supplied and never trusted.
- **Response headers** — every response carries `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `Cache-Control: no-store` and a CSP without `unsafe-inline`, `unsafe-eval` or third-party origins.
- **Sensitive data** — settings responses contain only the masked webhook, `TODO_FEISHU_WEBHOOK_SECRET` is never stored or returned, and logs never print a full webhook URL.
- **What is absent** — no multi-user model, no roles, no session login and no built-in rate limiting; the webhook is stored in plaintext in SQLite; the retry breaker lives in process memory, so multiple workers count independently. Put rate limiting and multi-tenancy in a reverse proxy if you need them.

### Project layout

<details>
<summary>Expand the tree</summary>

```text
todo-reminder/
├── app/
│   ├── main.py              # FastAPI app, routes, security headers, CSP
│   ├── api_auth.py          # Token mode / same-origin CSRF middleware
│   ├── database.py          # SQLite access, migrations, reminder claims
│   ├── models.py            # Pydantic models and validation
│   ├── reminder.py          # Worker thread, signing, retries, breaker
│   ├── webhook_security.py  # Webhook allow-list and SSRF guard
│   ├── timezone.py          # Asia/Shanghai helpers
│   └── data/                # Runtime SQLite directory
├── static/
│   ├── index.html           # Task workspace
│   ├── tasks.html           # Timeline
│   ├── app.js               # Workspace logic
│   ├── tasks.js             # Timeline logic
│   ├── api_client.js        # Shared CSRF / token fetch wrapper
│   ├── mast.js              # Header date
│   └── styles.css           # Site styles
├── tests/                   # API, auth, database, reminder, webhook tests
├── Dockerfile
├── docker-compose.yml
├── .env.example
├── requirements.txt
├── requirements-dev.txt
└── pyproject.toml           # ruff rule set
```

</details>

### FAQ

**I changed `TODO_WEBHOOK_RETRY_*` in `.env` but Docker ignores it.**

`docker-compose.yml` forwards the runtime variables from `.env.example`; any custom variable you add still has to be listed in `environment` before `docker compose up -d`. A plain Python run does not read `.env` either — export the variables or use `set -a; . ./.env; set +a`.

**Feishu returns 200 but no message arrives.**

HTTP 200 only means the request was accepted. The service also checks the business code; look for `business failure` or `Failed to send` in the logs. Typical causes: the bot was removed from the group, the webhook was reset, signing is enabled on the bot but `TODO_FEISHU_WEBHOOK_SECRET` is unset, or the local clock is significantly off.

**The page asks for an access token, or the API returns 401/403.**

The deployment sets `TODO_API_TOKEN`. Paste the token into the prompt; it is scoped to the current tab, so a new tab needs it again. A 403 can also come from a cross-site `Origin` or a missing CSRF cookie, so load the page normally first.

**Why weren't all reminders delivered after a night of downtime?**

Start and deadline reminders older than `TODO_STALE_REMINDER_WINDOW_SECONDS` (one hour by default) are marked handled to avoid a burst of stale messages, and daily reminders never outlive the deadline. Raise the window if you need a longer catch-up period, accepting the larger burst.

**How do I change the port or expose it on the LAN?**

Change `--port` for local runs, or the port mapping in `docker-compose.yml` for Docker. Before listening on a non-loopback address, set `TODO_API_TOKEN` and preferably put the service behind a TLS-terminating reverse proxy with access control; otherwise the webhook stored in settings is effectively public.

### Contributing and license

- Run the same checks as CI before opening a PR: `python -m pytest -q`, `ruff check .`, `ruff format --check .` (install `requirements-dev.txt` first).
- Pin new dependencies in `requirements.txt`; `fastapi`, `starlette` and `pydantic` must be upgraded together.
- Update the configuration table and `.env.example` when adding variables, and `CHANGELOG.md` for behaviour changes.
- Report security issues privately as described in `SECURITY.md`, not in a public issue. Participation is covered by `CODE_OF_CONDUCT.md`.
- Released under the [MIT License](LICENSE), Copyright (c) 2026 Qianxia666.
