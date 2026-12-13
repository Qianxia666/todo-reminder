# 参与贡献

感谢你愿意改进「飞书任务提醒」。本项目是一个单机 / 内网自托管工具，改动尽量小而可验证：
**先让测试通过，再让行为更好**。

## 行为准则

- 讨论聚焦代码与行为，不针对个人。
- 提交安全问题时不要开公开 Issue，请走 [SECURITY.md](SECURITY.md) 的私下渠道。
- 本项目采用 MIT 许可证。你提交的代码默认以 MIT 许可证授权（inbound = outbound）。

## 环境准备

需要 **Python 3.11 或 3.12**。`Dockerfile` 基于 `python:3.11-slim`。CI 由
`.github/workflows/ci.yml` 提供，push 到 `main` 和所有 PR 都会触发三个 job：

| job | 实际命令 | 说明 |
| --- | --- | --- |
| `lint` | `ruff check .`、`ruff format --check .` | Python 3.11，含 `S` 族 bandit 规则 |
| `test` | `python -m pytest -q` | Python 3.11 |
| `audit` | `pip-audit -r requirements.txt` | `pip-audit==2.10.1`，扫描钉版依赖 |

workflow 的 `uses:` 全部锁 40 位 commit SHA，权限仅 `contents: read`。
CI 是最后一道门禁，本地仍建议先跑一遍同样的命令。

```bash
cd todo-reminder
python3.11 -m venv .venv
.venv/bin/python -m pip install -U pip
.venv/bin/python -m pip install -r requirements.txt -r requirements-dev.txt
```

Windows PowerShell 对应：

```powershell
py -3.11 -m venv .venv
.venv\Scripts\python.exe -m pip install -U pip
.venv\Scripts\python.exe -m pip install -r requirements.txt -r requirements-dev.txt
```

说明：`requirements-dev.txt` 已经包含测试与 lint 工具——`httpx==0.27.2`（测试用）
和 `ruff==0.17.7`（钉版，与 `pyproject.toml` 的 `[tool.ruff]` 规则集保持同步）。
装依赖时一次装齐即可，不需要再单独 `pip install ruff`：

```bash
.venv/bin/python -m pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/ruff --version   # 应输出 ruff 0.17.7
```

## 本地启动

```bash
.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

打开 `http://127.0.0.1:8000/`（任务管理）、`http://127.0.0.1:8000/tasks`（时间线）。

> **接口文档不对外暴露**：`app/main.py:136-138` 把 `docs_url`、`redoc_url`、`openapi_url`
> 全部设为 `None`，因此 `/docs`、`/redoc`、`/openapi.json` 均返回 404。`/docs` 与 `/redoc`
> 依赖 CDN 与内联脚本，和全站严格 CSP 冲突；`/openapi.json` 匿名可读等于把全部路由与
> 请求模型交出去。
>
> 查接口请读 `app/models.py` 的类型标注与 `tests/test_api.py` 的用例。需要机器可读契约时，
> 在本地 Python 会话中导出，不经 HTTP 暴露：
>
> ```bash
> .venv/bin/python -c "import json; from app.main import app; print(json.dumps(app.openapi(), ensure_ascii=False, indent=2))" > openapi.local.json
> ```
>
> 如确需恢复任一页面，必须同时提交 path 级 CSP 例外（或明确的访问控制方案）并更新
> `tests/test_api.py` 中锁死这三个路由的用例。

调试时建议把数据库指向临时文件，避免污染 `app/data/reminder.db`：

```bash
TODO_DB_PATH=/tmp/todo-dev.db .venv/bin/python -m uvicorn app.main:app --reload --port 8000
```

## 测试与检查

以下命令均在**项目根目录**执行，已在本仓库实测通过。

```bash
# 全量单元测试（本次实测 90 passed；用例数随迭代变化，请以实际输出为准）
.venv/bin/python -m unittest discover -s tests -t . -v

# 语法编译检查
.venv/bin/python -m compileall -q app tests

# 代码风格检查（ruff 已随 requirements-dev.txt 安装）
.venv/bin/ruff check .
```

单独跑某个测试文件 / 用例：

```bash
.venv/bin/python -m unittest tests.test_reminder -v
.venv/bin/python -m unittest tests.test_api.TaskApiTests.test_crud_and_partial_update -v
```

前端没有构建步骤，`static/` 下就是原生 HTML / CSS / JavaScript。修改后可用：

```bash
node --check static/app.js
node --check static/tasks.js
```

## 改动约定

### 时间与提醒

- 所有时间统一用 `app/timezone.py` 的北京时间工具处理，**不要**直接使用裸 `datetime.now()`。
- 时间精度是分钟。新增比较逻辑时，先按分钟归一化再比较，否则会重演「旧库秒级时间
  导致提醒状态被误重置」的问题。
- 修改开始 / 截止时间只应重置**受影响**的提醒状态（`start_notified`、`end_notified`、
  `last_daily_notified`），不要整行重置。
- 提醒发送必须经过 claim（认领）+ owner token + TTL，不要绕过 `app/database.py` 直接写状态。

### 数据库

- 变更表结构时：**先** `ALTER TABLE` 补列，**再**建依赖该列的索引，并同步更新
  `SCHEMA_VERSION`。
- 必须补一个「旧库升级」测试（参考 `tests/test_database.py` 里的迁移用例）。
- 不要降低 `SCHEMA_VERSION`，也不要让程序接受比自己新的库版本。

### Webhook / 网络

- 任何外发请求都必须先过 `app/webhook_security.py` 的 `normalize_webhook_url()`。
- 不要开启自动重定向；响应必须限长读取。
- 判断发送成功要看飞书业务状态码（`code == 0` / `StatusCode == 0`），不能只看 HTTP 200。
- 日志里不要输出完整 Webhook URL（其中含 token）。

### 依赖

- 新增依赖必须写进 `requirements.txt` 并锁定精确版本（`==`），同时说明理由。
- `fastapi`、`starlette`、`pydantic` 必须成对升级，否则会破坏内部导入。
- 升级依赖后请贴出 `pip-audit -r requirements.txt` 的结果。

## 提交与 PR

1. Fork → 从 `main` 拉分支：`git checkout -b fix/settings-422`。
2. 一次提交只做一件事；提交信息用祈使句简述行为变化，例如：
   - `fix: 缺省 webhook_url 时返回 422 而不是清空配置`
   - `feat: 支持飞书签名校验`
   - `docs: 补充 TODO_ALLOW_PRIVATE_WEBHOOK_HOSTS 说明`
3. 提交前自检：
   - [ ] 新增 / 修改的行为有对应测试
   - [ ] `unittest discover` 全绿
   - [ ] `compileall` 无输出
   - [ ] `ruff check .` 无告警
   - [ ] 涉及接口变化时同步更新 `README.md` 与 `CHANGELOG.md`
4. 提交前请按 `.github/PULL_REQUEST_TEMPLATE.md` 填写；Bug 报告与功能建议请用
   `.github/ISSUE_TEMPLATE/` 表单（`bug_report.yml` / `feature_request.yml`），不要发空 Issue。
5. PR 描述里写清：**问题现象 → 原因 → 改法 → 验证命令与输出**。
   涉及安全问题的修复请先走私下渠道，不要在公开 PR 里贴可复现攻击细节。

## 文档

- `README.md` 面向「没部署过网页项目」的读者，命令要能直接复制执行。
- `CHANGELOG.md` 按 Keep a Changelog：`新增 / 变更 / 修复 / 安全 / 已知限制`，
  版本号遵循 SemVer。
- 修改环境变量时，请同时更新 `README.md` 的「配置说明」表。

## 许可

本项目使用 [MIT 许可证](LICENSE)。Copyright (c) 2026 Qianxia666。
