# 安全策略

## 支持范围

| 版本 | 安全更新 |
| --- | --- |
| `1.x`（最新发布） | 接受报告并修复 |
| 更早的内部构建 | 不单独维护，请先升级到最新版 |

本项目是**单机 / 内网自托管工具**，不是多租户服务。下面的说明描述当前代码的真实行为，
**本仓库没有经过第三方安全审计**，本文档也不构成任何合规或 SLA 承诺。

## 如何报告漏洞

请**不要**在公开 Issue 里贴可复现的攻击细节、Webhook 地址或数据库文件。

优先渠道：GitHub 私有漏洞报告
<https://github.com/Qianxia666/todo-reminder/security/advisories/new>

若无法使用该渠道，可以开一个不含细节的 Issue，只说明「需要私下沟通安全问题」，
维护者会回复后续联系方式。

报告里请尽量包含：

- 受影响版本 / commit，部署方式（本机 uvicorn 还是 Docker）；
- 复现步骤与最小输入（Webhook URL 请打码，不要贴真实 token）；
- 影响判断：能读取什么、能写什么、是否需要前置条件（例如已开启局域网访问）；
- 你期望的正确行为。

## 威胁面（按代码现状）

### 1. 接口鉴权：默认本地可信，公开部署必须设令牌

页面（`GET /`、`GET /tasks`）保持匿名可读，只为一件事：把「输入访问令牌」的界面送到浏览器。
**全部 7 条 `/api/*` 路由**都经过 `ApiAuthMiddleware`（`app/api_auth.py:164`，
在 `app/main.py:152` 注册），并按环境变量 `TODO_API_TOKEN` 在两种模式间切换
（`app/api_auth.py:50`、`app/api_auth.py:72`）：

- **令牌模式**（`TODO_API_TOKEN` 非空）：请求必须带 `Authorization: Bearer <token>`
  或 `X-API-Token: <token>`。缺失返回 `401` 并附 `WWW-Authenticate: Bearer`，
  不匹配返回 `403`；比较走 `hmac.compare_digest`（`app/api_auth.py:207`）。
  浏览器端令牌只存 `sessionStorage`，关闭标签页即消失，不写 Cookie、不写
  `localStorage`（`static/api_client.js`）。
- **本地模式**（未设置该变量）：只要求同源 CSRF 双提交。页面响应下发
  `todo_csrf` cookie（`SameSite=Strict`，https 下加 `Secure`，`app/api_auth.py`），
  值为首次访问 HTML 页面时随机生成的 nonce，同一浏览器会话内复用，清除
  `todo_csrf` cookie 后重新生成；前端把它的值回填到 `X-CSRF-Token` 头
  （`static/api_client.js`），服务端只比较 cookie 与请求头是否一致，不一致返回 `403`。
  这条 cookie **故意不加 `HttpOnly`**：双提交校验本身就要让 JS 读到它；
  它只用于请求校验、不携带任何身份信息，服务端也不保存任何进程级秘密。
- **两种情况都拦跨站请求**：`Origin` 存在且 hostname 与 `Host` 不符、也不在回环地址或
  `TODO_ALLOWED_ORIGINS` 白名单内时返回 `403`，`Origin: null` 也拒绝。
  反向代理改写了 `Host` 时，请显式配置 `TODO_ALLOWED_ORIGINS`；服务端**不采信
  `X-Forwarded-Host`**，因为该头由客户端提供，采信它等于让请求自证同源、绕过本层校验
  （`app/api_auth.py`）。
- 未授权的 `/api/*` 响应同样带 CSP、`cache-control: no-store`、
  `x-content-type-options: nosniff`：鉴权层在安全头**内层**（`app/main.py:146-153` 有注释说明顺序）。

**部署方责任**：默认只监听回环地址（`docker-compose.yml` 的端口映射为 `127.0.0.1:8000:8000`，
本机运行文档统一使用 `--host 127.0.0.1`）。一旦改成 `0.0.0.0` 或放到公网，
**必须**设置 `TODO_API_TOKEN` 为高强度随机值（`python -c "import secrets;print(secrets.token_urlsafe(32))"`），
并在前置代理上补 TLS 与访问控制。未设令牌却监听非回环地址，等于把设置页里的
飞书 Webhook URL（含机器人 token）暴露给所有能连上端口的人。

### 2. 飞书 Webhook：签名与重放窗口

- 签名算法：`HMAC-SHA256(key = "<timestamp>\n<secret>", msg = 空)`，结果 base64，
  与飞书自定义机器人文档一致（`app/reminder.py:83-96`，测试
  `tests/test_reminder.py::FeishuSignatureTests`）。
- 时间戳在**发送时**用 `int(time.time())` 生成，不复用任务计划时间（`app/reminder.py:99-109`）。
- 密钥来自环境变量 `TODO_FEISHU_WEBHOOK_SECRET`，不写入数据库、不出现在 API 响应里
  （`app/settings` 只存 Webhook URL）。
- 重放窗口：飞书服务端只接受时间戳在自身时间窗内的请求（官方文档为 1 小时量级）。
  在有效窗口内，被抓包的请求体可以被重放并产生**重复消息**。本项目**没有**实现本地
  nonce / 去重缓存，防护依赖 HTTPS 传输保密 + 飞书侧时间窗。这是已知限制。
- 本机时钟偏移过大会直接导致签名校验失败（`19021`）。

### 3. SSRF 与出网边界

`POST /api/settings` 与 `POST /api/settings/test` 都会让服务端向外发请求，因此
`app/webhook_security.py` 做了以下收口：

| 规则 | 实现位置 |
| --- | --- |
| 默认只允许 `https` | `app/webhook_security.py:73-76` |
| 默认只允许 `open.feishu.cn`、`open.larksuite.com` | `app/webhook_security.py:8,29-40` |
| 官方域名必须匹配 `/open-apis/bot/v2/hook/…` 路径 | `app/webhook_security.py:95-98` |
| 拒绝 URL 内嵌用户名 / 密码 / fragment | `app/webhook_security.py:77-83` |
| 拒绝回环、内网、链路本地（含云元数据 `169.254.169.254`）、保留地址的 IP 字面量 | `app/webhook_security.py:27-39,86-90` |
| 禁止自动 HTTP 重定向 | `app/reminder.py:56-64` |
| 响应体上限 64 KiB | `app/reminder.py:66,144-152` |

逃生开关（默认关闭，属于「显式降级」）：

- `TODO_ALLOWED_WEBHOOK_HOSTS`：追加允许的域名，逗号分隔；
- `TODO_ALLOW_INSECURE_WEBHOOK_HTTP=1`：允许明文 HTTP；
- `TODO_ALLOW_PRIVATE_WEBHOOK_HOSTS=1`：允许 IP 字面量指向内网 / 回环。

三个开关同时打开会实质性地把服务变成内网 POST 代理，务必只在隔离环境使用。

### 4. 限流

**本项目没有内置限流**（无 IP 维度、无接口维度）。端口可达时，任何人都可以高频调用接口，
包括触发外发 Webhook。需要限流请在反向代理层（nginx `limit_req`、Caddy、云 WAF）实现。

### 5. 数据与会话

- Webhook URL（含机器人 token）以**明文**存于 SQLite 的 `settings` 表。请保护数据库文件
  与宿主机权限，不要把 `app/data/` 提交到仓库或放进公开备份。
- 日志不会输出完整 Webhook URL，只记录错误类型与截断后的响应体
  （`app/reminder.py:147-172`）。
- 没有账号体系，也就没有会话 Cookie 或登录态；本地模式下只有一个不携带身份的
  CSRF 双提交 nonce（见「威胁面 1」）。
- `/api/settings/test` 的失败响应只给状态码或飞书错误码，不包含远端响应原文；
  传输层异常细节只写服务端日志。
- SQLite 开启 WAL（`app/database.py`），运行时会在数据目录生成 `-wal` / `-shm` 文件，
  备份时请一并处理。

### 6. 前端

- 页面为同源静态文件，无内联脚本注入点；`static/app.js`、`static/tasks.js` 对任务文本走
  文本节点 / 属性赋值。
- 已核实 4 处 `innerHTML` 使用点不含用户可控 HTML（详见 `findings/P2_security.md` 第三节）。
- 全站响应附带 `X-Content-Type-Options: nosniff`、`X-Frame-Options: DENY`、
  `Referrer-Policy: no-referrer`；`/api/` 响应附带 `Cache-Control: no-store`。

### 7. 依赖

- `requirements.txt` 全部锁定精确版本；`fastapi` / `starlette` / `pydantic` 必须成对升级。
- 审计结论见 `findings/P2_security.md`：`pip-audit` 对 `requirements.txt` 与已安装环境
  两个通道均为 `No known vulnerabilities found`（2026-12-10 的快照，之后新披露的漏洞需重新扫描）。

## 明确不在范围内

- 未设置 `TODO_API_TOKEN` 就把服务暴露到公网所导致的未授权访问（见「威胁面 1」，属于部署责任）。
- 依赖上游自身的 0-day（请同时上报上游项目）。
- 宿主机、Docker 守护进程、反向代理、飞书服务端的问题。
- 需要物理接触 / 已 root 才能实施的攻击。
- 社会工程、钓鱼、DoS 压测（本项目无抗压设计，也未做压测）。

## 已知限制汇总

1. 只有单令牌 / 同源 CSRF 两种守门方式，没有多用户、没有角色、没有接口限流：令牌一旦泄漏，全量读写权限即刻到手，只能靠轮换 `TODO_API_TOKEN` 止损。
2. Webhook 明文存储。
3. 重放窗口内可能重复推送；外部 Webhook 无幂等键，进程崩溃可能导致一次重复消息。
4. 没有第三方审计，也没有渗透测试报告。

如果你在自己的部署里踩到上面某条的边界，欢迎按「如何报告漏洞」的渠道反馈，
但请先确认它不属于已知限制。
