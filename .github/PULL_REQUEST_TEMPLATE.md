## 变更说明

<!-- 按 CONTRIBUTING.md「提交与 PR」的要求：问题现象 → 原因 → 改法。不要只写「优化了一下」。 -->

**问题现象**
<!-- 用户能看到什么？例如：配置页清空 webhook_url 后保存返回 500，设置被写成空串。 -->

**原因**
<!-- 定位到文件与函数。例如：app/main.py 的 settings 更新分支没有区分「字段缺省」与「显式置空」。 -->

**改法**
<!-- 改了什么、为什么这样改、有没有副作用。涉及数据迁移时说明 SCHEMA_VERSION 变化。 -->

## 关联 Issue

<!-- 没有对应 Issue 可写「无」，但请先说明问题来源。 -->

Closes #

## 测试情况

<!-- 贴真实命令与输出；只有「测试通过」四个字会被要求补充。 -->

```text
$ python -m pytest -q
（粘贴结果，例如：90 passed）
```

```text
$ python -m compileall -q app tests
（无输出即通过）
```

```text
$ ruff check .
（粘贴结果，CI 的 lint job 会跑同一条命令）
```

## 检查清单

- [ ] 已跑 `python -m pytest -q` 且全绿（或 `python -m unittest discover -s tests -t . -v`），结果已贴在「测试情况」
- [ ] 已跑 `python -m compileall -q app tests`，无输出
- [ ] 已跑 `ruff check .`，无告警
- [ ] 已更新 `CHANGELOG.md`（Keep a Changelog 分类：新增 / 变更 / 修复 / 安全 / 已知限制）
- [ ] 接口或环境变量有变化时，已同步 `README.md` 的「配置说明」与「API 速览」
- [ ] 表结构有变化时，已提升 `SCHEMA_VERSION`，并补一条「旧库升级」测试
- [ ] 涉及外发请求时仍经过 `app/webhook_security.py` 的 `normalize_webhook_url()`，日志不输出完整 Webhook URL
- [ ] 改过 `static/` 时已跑 `node --check static/app.js` 与 `node --check static/tasks.js`
- [ ] 没有提交 `app/data/`、`.env`、真实 Webhook URL 或 token
- [ ] 安全问题修复未在公开 PR 里贴可复现攻击细节（按 `SECURITY.md` 走私下渠道）

## 补充说明

<!-- 可选：截图、设计取舍、回滚方式、对现有部署的影响。 -->
