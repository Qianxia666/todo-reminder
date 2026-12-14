# 更新日志

本文件格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [未发布]

### 修复

- 设置页无法清除 Webhook：`POST /api/settings` 新增 `clear_webhook`，掩码只在等于库内地址的精确掩码时表示「保持原值」（`app/main.py`）。
- 反向代理改写 `Host` 导致 `/api/*` 全部 403：新增 `TODO_ALLOWED_ORIGINS`，反代部署时配置对外域名（`app/api_auth.py`）。
- `TODO_TRUST_PROXY` 无条件采信 `X-Forwarded-Host`，可伪造同源 Origin 绕过校验：删除该信任路径（`app/api_auth.py`）。
- 本地模式 CSRF：删除从未参与校验的进程级 nonce 字段，`todo_csrf` 只对 HTML 页面下发，不再发给 404/静态资源（`app/api_auth.py`）。
- 旧库中的掩码（`http://` 或无 path 地址）回传即 422 导致整页设置无法保存：`SettingsUpdate.webhook_url` 不再在 pydantic 阶段校验，改为端点解析掩码/清除语义后再校验（`app/models.py`、`app/main.py`）。
- `clear_webhook=true` 与非空 `webhook_url` 同时提交会静默清空、空 `webhook_url` 会静默清库：两者均改为 `400` 并提示使用 `clear_webhook`（`app/main.py`）。
- 全天任务的开始提醒被 1 小时 stale 窗口吞掉却标记为已发送：全天任务不再发送开始提醒，`start_notified` 保持 `0`（`app/reminder.py`、`app/database.py`）。
- `/api/settings/test` 把上游故障统一报成 400：传输超时改为 `504`、连接/上游失败改为 `502`，`detail` 不再包含远端原文（`app/main.py`、`app/reminder.py`）。
- 改期会重置每日提醒状态导致当天重复推送：只有「每日提醒」开关翻转才重置（`app/main.py`）。
- 每日提醒时间 `9:00` 被 422 拒绝：归一化为 `09:00`，非法值返回中文错误（`app/models.py`）。
- Webhook 掩码把 query 计入 token 末 4 位：改为按 URL path 取末段（`app/main.py`）。
- 截止提醒可能早于任务开始时间：提醒点改为 `max(start_at, end_at - lead)`（`app/reminder.py`）。
- 时间线页失败时吞掉后端 `detail`：复用与主页面一致的错误解析（`static/tasks.js`）。
- 上游错误响应体读取失败（截断/连接中断）时 `IncompleteRead` 穿透成 500：错误体读取纳入协议异常兜底（`app/reminder.py`）。
- 被 stale 窗口退休的提醒在列表里显示成「已推送」：新增 `start_skipped` / `end_skipped`，显示「已过期未发送」（`app/database.py`、`app/models.py`、`static/app.js`、`static/tasks.js`，`SCHEMA_VERSION = 3`）。
- 本地模式下 CSRF cookie 丢失时错误提示「需要访问令牌」且无法自愈：按 401 响应体区分 `missing csrf token`，提示刷新页面（`static/api_client.js`）。
- 库里带非 `+08:00` 偏移的日程被 stale 窗口误判过期：时间比较改用 `julianday()`（`app/database.py`）。

## [1.0.0] - 2026-12-11

首个公开发布版本。此前的内部迭代（OpenAPI `version` 标记为 `0.4.0`）已合并进本版本，
不单列历史条目。

### 新增

- 任务管理：新建、编辑、删除任务，`PUT /api/tasks/{id}` 支持部分字段更新
  （`app/main.py:313-319`）。
- 时间模式：开始时间与可选截止时间均支持「具体时间」与「全天」；全天任务自动归一到
  北京时间 `00:00` / `23:59` 边界（`app/timezone.py`、`app/main.py:170-176`）。
- 统一时区：后端存储、提醒计算与前端展示一律使用 `Asia/Shanghai`，与宿主机时区无关
  （`app/timezone.py`）。
- 三类提醒：开始提醒、截止前 N 分钟提醒（默认 30 分钟，范围 1–10080）、每日固定时间提醒
  （默认 `09:00`）。后台 worker 默认每 30 秒轮询一次（`app/reminder.py`）。
- 提醒去重与重试：SQLite claim 机制保证「同一提醒同一时刻只有一个 worker 发送」；
  发送失败释放 claim，下一个轮询周期自动重试（`app/database.py` claim 相关函数）。
- 飞书自定义机器人签名：配置 `TODO_FEISHU_WEBHOOK_SECRET` 后，每条推送自动附带
  `timestamp` + `sign`，签名时间戳在发送时生成（`app/reminder.py:99-109`）。
- 设置页与连通性测试：`GET/POST /api/settings`、`POST /api/settings/test`
  （`app/main.py:366-385`）。
- 双页面：任务管理工作台 `/`、时间线总览 `/tasks`（`app/main.py:262-271`）。
- SQLite 自动建表与增量迁移，当前 `SCHEMA_VERSION = 2`；旧库缺列时先补列再建索引
  （`app/database.py`）。
- Docker 部署：`Dockerfile` + `docker-compose.yml`，数据卷 `todo_data`，端口默认只映射
  `127.0.0.1:8000`（`docker-compose.yml:12-13`）。

### 安全

- Webhook 默认只接受 HTTPS；默认仅放行 `open.feishu.cn`、`open.larksuite.com`，
  官方域名还要求路径以 `/open-apis/bot/v2/hook/` 开头（`app/webhook_security.py:86-98`）。
- SSRF 防护：即使运维通过 `TODO_ALLOWED_WEBHOOK_HOSTS` 扩展白名单，IP 字面量形式的
  回环 / 内网 / 链路本地 / 云元数据地址仍会被拒绝，除非显式设置
  `TODO_ALLOW_PRIVATE_WEBHOOK_HOSTS=1`（`app/webhook_security.py:27-39,86-90`）。
- Webhook 客户端禁止自动重定向，避免允许域名 302 到其他目标（`app/reminder.py:56-64`）。
- Webhook 响应体上限 64 KiB，HTTP 错误响应同样限长读取（`app/reminder.py:66,144-152`）。
- 业务状态码校验：只有响应体 `code == 0` 或 `StatusCode == 0` 才记为发送成功，
  HTTP 200 + 非 JSON / 缺业务状态码一律视为失败，避免提醒被永久标记已发送
  （`app/reminder.py:170-193`）。
- `/api/` 响应统一 `Cache-Control: no-store`；全站附加
  `X-Content-Type-Options: nosniff`、`X-Frame-Options: DENY`、`Referrer-Policy: no-referrer`
  与 `Content-Security-Policy`（`app/main.py` 的 `CONTENT_SECURITY_POLICY` +
  安全头中间件）。CSP 为全站单一策略、无 per-path 例外：
  `default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:;
  font-src 'self'; connect-src 'self'; object-src 'none'; frame-ancestors 'none';
  base-uri 'none'; form-action 'self'`，不含 `'unsafe-inline'` / `'unsafe-eval'` / 任何
  第三方源。`frame-ancestors 'none'` 与 `X-Frame-Options: DENY` 同口径，
  由 `tests/test_api.py` 锁死。
- 依赖升级：`fastapi 0.166.0` + `starlette 1.10.0` + `pydantic 2.14.4` 成对升级，
  修复 21 项已披露漏洞（详见 `findings/P2_security.md`）。
- 镜像构建上下文加固：`.dockerignore` 的 SQLite 规则由 `app/data/*.sqlite` +
  `app/data/*.sqlite3` 两条合并为一条 `app/data/*.sqlite*`（`.dockerignore:12`），
  同时覆盖主库与其 `-wal` / `-shm` / `-journal` 侧文件——侧文件与主库同页存着
  同样的业务数据，旧写法只锚定主库名，会让这些侧文件跟着
  `Dockerfile:19 COPY app ./app` 进镜像。口径与 `.gitignore:13-17` 的运行时
  数据段对齐，且不误伤占位文件 `app/data/.gitkeep`
  （由 `tests/test_build_context_round2.py` 锁死）。

### 修复

- 并发局部更新丢写：任务读取、patch 合并、时间标准化、提醒状态重置、旧 claim 清理改为
  同一个 `BEGIN IMMEDIATE` 事务内完成（`app/database.py` 的 `mutate_task`）。
- 仅修改标题不再误重置提醒状态：旧库中的秒级 / naive 时间会先归一化再比较
  （`app/main.py` 的 `_normalize_stored_datetime`）。
- `POST /api/settings` 缺字段不再静默清空 Webhook：三个字段改为必填，缺省返回 422
  （`app/models.py` 的 `SettingsUpdate`）。
- 每日提醒跨日 / 改期重复推送：每日 claim key 绑定当前日程快照
  （`app/database.py` 的 `daily_notification_key`）。
- 截止分钟内的每日提醒漏发：提醒查询保留截止分钟的有效性。
- 数据库版本降级保护：`PRAGMA user_version` 高于程序支持版本时拒绝启动，不再覆盖版本号。
- 后台 worker 生命周期：上次 `stop()` 超时未退出的情况下，`start()` 能复用 / 重建线程，
  不会出现提醒彻底停摆。
- Webhook 协议层异常（`IncompleteRead`、`BadStatusLine` 等）按失败处理，不再穿透成 500。
- 内部变更入口拒绝空白标题，避免绕过 Pydantic 校验写入空标题。
- 旧版数据库缺列导致的启动失败：迁移顺序改为先补列、再建依赖索引。
- 设置单例记录被误删时自动恢复。

### 变更

- `TODO_NOTIFICATION_CLAIM_TTL_SECONDS` 存在下限：不小于 Webhook 超时 + 5 秒
  （默认 90 秒，`app/reminder.py:45-51`）。
- Docker Compose 默认端口从对外暴露改为 `127.0.0.1:8000:8000`，需要局域网访问时必须
  显式调整并自行承担认证 / TLS 责任。
- **行为变更**：关闭全部 HTTP 接口文档路由——`/docs`、`/redoc`、`/openapi.json`
  （`docs_url=None`、`redoc_url=None`、`openapi_url=None`，`app/main.py:136-138`）。
  `/docs` 与 `/redoc` 会从 `cdn.jsdelivr.net` 拉 css/js、从 `fastapi.tiangolo.com` 拉
  favicon，并注入内联初始化 `<script>`，保留它们就必须在 CSP 里加入 `'unsafe-inline'`
  与第三方源；`/openapi.json` 是纯 JSON（不涉及 CSP），但匿名可读会把完整路由图与
  请求/响应模型交给未授权方，等于免费侦察。三者一律不对外提供，并由
  `tests/test_api.py` 锁死。契约仍可在离屏（本地 Python 会话）用 `app.openapi()` 导出，
  发布期客户端生成不受影响。

### 已知限制

- 无内置用户登录与鉴权，任何能访问该端口的人都可以读写任务与提醒设置；默认仅监听
  本机回环地址。
- 无内置请求限流（rate limiting）。
- 飞书 Webhook 以明文存于 SQLite（`settings` 表），请保护数据库文件与宿主机权限。
- 外部 Webhook 没有幂等键：若飞书已收到消息、但进程在写回「已完成」前崩溃，
  claim 过期后仍可能重发一次。这是 at-least-once 语义的固有限制。
- 签名时间戳由本机时钟生成；本机时钟偏移过大会导致飞书侧签名校验失败。
- Webhook 熔断计数器（`_consecutive_failures`）与静默窗口在**进程内存**里
  （`app/reminder.py:277-368`）。多 worker 部署（如 `uvicorn --workers 4`）时每个进程各算
  各的，熔断阈值实际放大为 `N × TODO_WEBHOOK_FAILURE_THRESHOLD`，静默窗口也可能只有
  1/N 的进程在生效。当前部署模型是单 uvicorn 进程 + 单提醒线程（`Dockerfile`），因此不构成
  实际缺陷；这是**结构性限制**，不是可随手改的参数——把计数落到 SQLite 会引入每轮
  写竞争与跨进程事务，需要单独设计评审。

### 版本号说明

对外首个版本记为 `1.0.0`。`app/main.py:134` 中 FastAPI 的 `version="0.4.0"` 是历史内部编号，
只出现在本地 `app.openapi()` 的输出里（没有任何 HTTP 文档页面会展示它，`/docs` 已关闭）。
该不一致已记录，待下次改动代码时统一。

[1.0.0]: https://github.com/Qianxia666/todo-reminder/releases/tag/v1.0.0
