from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from datetime import time as dtime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import database
from .api_auth import ApiAuthMiddleware
from .models import (
    MAX_DEADLINE_NOTICE_MINUTES,
    Settings,
    SettingsUpdate,
    Task,
    TaskCreate,
    TaskUpdate,
    WebhookTestRequest,
    _validate_hhmm,
)
from .reminder import ReminderService
from .timezone import BEIJING_TZ, ensure_beijing
from .webhook_security import normalize_webhook_url

logging.basicConfig(level=logging.INFO)

BASE_DIR = Path(__file__).resolve().parent
FRONTEND_DIR = BASE_DIR.parent / "static"


# One site-wide policy, no per-path exceptions. It is this strict because the
# shipped frontend genuinely has no inline <script>/<style>, no inline event
# handlers, no `eval`/`new Function`, no dynamic `.style.` writes and no
# third-party assets — verified by tests/test_api.py::test_html_pages_send_strict_csp
# and ::test_static_js_avoids_csp_hostile_patterns rather than assumed here.
# `frame-ancestors 'none'` mirrors the `x-frame-options: DENY` header below so the
# two mechanisms cannot drift apart.
CONTENT_SECURITY_POLICY = "; ".join(
    (
        "default-src 'self'",
        "script-src 'self'",
        "style-src 'self'",
        "img-src 'self' data:",
        "font-src 'self'",
        "connect-src 'self'",
        "object-src 'none'",
        "frame-ancestors 'none'",
        "base-uri 'none'",
        "form-action 'self'",
    )
)


class SecurityHeadersMiddleware:
    """Add conservative browser/cache headers without breaking the frontend."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                # Drop any cache-control emitted upstream, then set ours once, so
                # the final response never carries two conflicting directives.
                headers = [
                    (name, value)
                    for name, value in message.get("headers", [])
                    if name.lower() != b"cache-control"
                ]
                headers.extend(
                    [
                        (b"x-content-type-options", b"nosniff"),
                        (b"x-frame-options", b"DENY"),
                        (b"referrer-policy", b"no-referrer"),
                        (
                            b"content-security-policy",
                            CONTENT_SECURITY_POLICY.encode("ascii"),
                        ),
                        # Every response may carry task text / webhook state, so the
                        # whole app is uncacheable, not just /api/*.
                        (b"cache-control", b"no-store"),
                    ]
                )
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_headers)


class NoCacheStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope: Scope) -> Response:  # type: ignore[override]
        response = await super().get_response(path, scope)
        if response.status_code == 200:
            response.headers["Cache-Control"] = "no-store"
        return response


reminder_service = ReminderService()


@asynccontextmanager
async def lifespan(_: FastAPI):
    database.init_db()
    reminder_service.start()
    try:
        yield
    finally:
        reminder_service.stop()


# /docs, /redoc and /openapi.json are intentionally OFF (behaviour change vs.
# 0.4.0).
# Measured on FastAPI 0.166.0, the HTML doc pages load
#   CSS  https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui.css
#   JS   https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui-bundle.js
#   icon https://fastapi.tiangolo.com/img/favicon.png
# and inject an *inline* <script> bootstrap block. Keeping them would force
# 'unsafe-inline' plus three third-party origins into the CSP for the whole
# site, i.e. exactly the policy this project is trying to avoid.
# /openapi.json is a separate exposure: it is plain JSON (so CSP-irrelevant),
# but serving it anonymously hands the full route map and request/response
# models (/api/settings, /api/settings/test included) to unauthenticated
# callers, i.e. free reconnaissance. The contract is therefore not published
# over HTTP at all; it stays obtainable out-of-band for release-time client
# generation by calling `app.openapi()` in a local session. Re-enabling any of
# the three is a deliberate change that must ship a path-scoped CSP exception
# (HTML pages) or an explicit access-control story (schema), plus an update to
# this comment.
app = FastAPI(
    title="Feishu Task Reminder",
    version="0.4.0",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
# Registration order matters. Starlette inserts each new middleware at the head
# of the stack, so the *last* one added ends up outermost. ApiAuthMiddleware is
# added first and SecurityHeadersMiddleware second, which makes the security
# headers wrap the auth layer: a 401/403 body then leaves the process with the
# same CSP, `cache-control: no-store` and `x-content-type-options` as any other
# response, and nothing can short-circuit in front of the guard.
app.add_middleware(ApiAuthMiddleware)
app.add_middleware(SecurityHeadersMiddleware)
app.mount("/static", NoCacheStaticFiles(directory=FRONTEND_DIR), name="static")


def _file_response(filename: str) -> FileResponse:
    response = FileResponse(FRONTEND_DIR / filename)
    response.headers["Cache-Control"] = "no-store"
    return response


def _ensure_datetime(value: Any, field_name: str) -> datetime:
    if isinstance(value, datetime):
        return ensure_beijing(value)
    if isinstance(value, str) and value:
        try:
            return ensure_beijing(datetime.fromisoformat(value))
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail=f"字段 {field_name} 的时间格式不正确"
            ) from exc
    if value is None or value == "":
        raise HTTPException(status_code=400, detail=f"字段 {field_name} 不能为空")
    raise HTTPException(status_code=400, detail=f"字段 {field_name} 的时间格式不正确")


def _normalize_datetime(dt: datetime, all_day: bool, *, is_end: bool) -> datetime:
    normalized = ensure_beijing(dt)
    if all_day:
        target = dtime(hour=23 if is_end else 0, minute=59 if is_end else 0, tzinfo=BEIJING_TZ)
        return datetime.combine(normalized.date(), target)
    return normalized.replace(second=0, microsecond=0)


def _normalize_description(value: Any) -> str | None:
    if value is None:
        return None
    description = str(value).strip()
    return description or None


def _validate_time_window(start_at: datetime, end_at: datetime | None) -> None:
    if end_at is not None and end_at < start_at:
        raise HTTPException(status_code=400, detail="结束时间不能早于开始时间")


def _normalize_stored_datetime(value: Any, all_day: bool, *, is_end: bool) -> str | None:
    """Normalize a stored value so comparisons ignore legacy precision drift."""
    if not value:
        return None
    try:
        if isinstance(value, datetime):
            dt = ensure_beijing(value)
        elif isinstance(value, str):
            dt = ensure_beijing(datetime.fromisoformat(value))
        else:
            return None
    except ValueError:
        return None
    return _normalize_datetime(dt, all_day, is_end=is_end).isoformat()


def _prepare_task_payload(
    data: Mapping[str, Any], *, existing: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    merged = {**(existing or {}), **dict(data)}
    # 布尔开关不能用 bool(None) 兜底：显式 null 会被静默当成 false，全天任务
    # 降级成 00:00 定时任务、每日提醒被关掉，还会被判定为「改期」而清空已发送
    # 状态。null 在这里没有合法语义，直接拒绝比猜测意图安全。
    for flag in ("start_all_day", "end_all_day", "daily_reminder"):
        if flag in data and data[flag] is None:
            raise HTTPException(
                status_code=400,
                detail=f"字段 {flag} 不能为 null，请传 true 或 false",
            )
    required_fields = ["title", "start_at", "start_all_day"]
    for field in required_fields:
        if merged.get(field) in (None, ""):
            raise HTTPException(status_code=400, detail=f"字段 {field} 不能为空")

    title = str(merged["title"]).strip()
    if not title:
        raise HTTPException(status_code=400, detail="字段 title 不能为空")

    start_all_day = bool(merged.get("start_all_day"))
    start_dt = _normalize_datetime(
        _ensure_datetime(merged["start_at"], "start_at"), start_all_day, is_end=False
    )

    end_at_value = merged.get("end_at")
    end_all_day = bool(merged.get("end_all_day"))
    end_dt = None
    if end_at_value:
        end_dt = _normalize_datetime(
            _ensure_datetime(end_at_value, "end_at"), end_all_day, is_end=True
        )

    _validate_time_window(start_dt, end_dt)
    return {
        "title": title,
        "description": _normalize_description(merged.get("description")),
        "start_at": start_dt.isoformat(),
        "start_all_day": int(start_all_day),
        "end_at": end_dt.isoformat() if end_dt else None,
        "end_all_day": int(end_all_day if end_dt else False),
        "daily_reminder": int(bool(merged.get("daily_reminder"))),
    }


def _should_reset_start(existing: Mapping[str, Any], payload: Mapping[str, Any]) -> bool:
    existing_start = _normalize_stored_datetime(
        existing.get("start_at"), bool(existing.get("start_all_day")), is_end=False
    )
    return payload["start_at"] != existing_start or payload["start_all_day"] != int(
        bool(existing["start_all_day"])
    )


def _should_reset_end(existing: Mapping[str, Any], payload: Mapping[str, Any]) -> bool:
    existing_end = _normalize_stored_datetime(
        existing.get("end_at"), bool(existing.get("end_all_day")), is_end=True
    )
    return payload["end_at"] != existing_end or payload["end_all_day"] != int(
        bool(existing.get("end_all_day"))
    )


@app.get("/", response_class=FileResponse)
async def read_index() -> FileResponse:
    return _file_response("index.html")


@app.get("/tasks", response_class=FileResponse)
async def read_tasks_page() -> FileResponse:
    return _file_response("tasks.html")


@app.get("/api/tasks", response_model=list[Task])
def list_tasks() -> list[Task]:
    return database.list_tasks()


@app.post("/api/tasks", response_model=Task, status_code=201)
def create_task(task: TaskCreate) -> Task:
    payload = _prepare_task_payload(task.model_dump())
    return database.create_task(payload)


def _build_task_mutation(
    existing: Mapping[str, Any], patch: Mapping[str, Any]
) -> tuple[dict[str, Any], Sequence[database.NotificationType]]:
    payload = _prepare_task_payload(patch, existing=existing)
    reset_start = _should_reset_start(existing, payload)
    reset_end = _should_reset_end(existing, payload)
    # 只有「每日提醒」开关本身翻转时才清空 last_daily_notified。改期不重置：
    # 每日 claim key 携带日程快照（database.daily_notification_key），旧快照
    # 自然失效，而当天已推送过的事实必须保留，否则改期会让同一天再推一次。
    reset_daily = payload["daily_reminder"] != int(bool(existing.get("daily_reminder")))

    if reset_start:
        payload["start_notified"] = 0
        payload["start_skipped"] = 0
    if reset_end:
        payload["end_notified"] = 0
        payload["end_skipped"] = 0
    if reset_daily:
        payload["last_daily_notified"] = None

    claim_types: list[database.NotificationType] = []
    if reset_start:
        claim_types.append("start")
    if reset_end:
        claim_types.append("end")
    if reset_daily:
        claim_types.append("daily")
    return payload, claim_types


@app.put("/api/tasks/{task_id}", response_model=Task)
def update_task(task_id: int, task: TaskUpdate) -> Task:
    patch = task.model_dump(exclude_unset=True)
    updated = database.mutate_task(task_id, lambda existing: _build_task_mutation(existing, patch))
    if not updated:
        raise HTTPException(status_code=404, detail="Task not found")
    return updated  # type: ignore[return-value]


@app.delete("/api/tasks/{task_id}", status_code=204, response_class=Response)
def delete_task(task_id: int) -> Response:
    if not database.delete_task(task_id):
        raise HTTPException(status_code=404, detail="Task not found")
    return Response(status_code=204)


# 飞书 webhook 的最后一段 token 就是凭据：拿到它就能往该群发任意消息。
# 因此 /api/settings 的读写响应一律只回掩码（保留 scheme/host/路径前缀，仅替换
# token），前端用 webhook_configured 判断状态；前端回传掩码时服务端解引用库里
# 的真实地址，掩码永远不会被当真值写回数据库。
WEBHOOK_URL_MASK_MARKER = "****"


def mask_webhook_url(url: str) -> str:
    """Mask the hook token, keeping enough context to tell webhooks apart."""
    text = (url or "").strip()
    if not text:
        return ""
    try:
        parsed = urlsplit(text)
    except ValueError:
        # 库里的历史值可能来自写入校验上线之前（例如 "http://["），读路径
        # 不能因为一条脏数据就让 GET/POST /api/settings 全部 500。
        return WEBHOOK_URL_MASK_MARKER
    # 只看 path：query / fragment 属于地址参数，不能混进 token 的末 4 位。
    path = parsed.path.rstrip("/")
    head, sep, token = path.rpartition("/")
    if not sep or not token:
        return WEBHOOK_URL_MASK_MARKER
    suffix = token[-4:] if len(token) > 8 else ""
    masked_path = f"{head}/{WEBHOOK_URL_MASK_MARKER}{suffix}"
    if parsed.scheme and parsed.hostname:
        # 只按 scheme://host[:port] 重建：历史行可能带 userinfo（内嵌凭据的写入
        # 校验是后来才加的），原样回显 netloc 会把凭据重新发给浏览器。
        host = parsed.hostname
        if ":" in host:
            host = f"[{host}]"
        try:
            port = parsed.port
        except ValueError:
            port = None
        if port:
            host = f"{host}:{port}"
        return f"{parsed.scheme}://{host}{masked_path}"
    return masked_path


def _mask_matches_stored(value: str) -> bool:
    """True when ``value`` is exactly the mask of the stored webhook.

    Strict equality (instead of ``"****" in value``) is what makes "keep the
    existing hook" unambiguous: only the mask this server would have emitted for
    the currently stored URL counts, never any text that happens to contain the
    marker.
    """
    stored = _stored_webhook_url()
    return bool(stored) and value == mask_webhook_url(stored)


def _stored_webhook_url() -> str:
    return str(database.get_settings().get("webhook_url") or "")


def _settings_view(settings: Mapping[str, Any]) -> Settings:
    stored = str(settings.get("webhook_url") or "")
    # 库里可能有历史/手工写入的非法值：webhook_url 已在 mask 里兜底，这里把
    # 另外两个字段也归一化，避免一条脏数据让整个设置页 500 且无法自救。
    try:
        minutes = int(settings["deadline_notice_minutes"])
    except (KeyError, TypeError, ValueError):
        minutes = 30
    if not 1 <= minutes <= MAX_DEADLINE_NOTICE_MINUTES:
        minutes = 30

    time_text = str(settings["daily_reminder_time"] or "09:00")
    try:
        time_text = _validate_hhmm(time_text)
    except ValueError:
        time_text = "09:00"

    return Settings(
        webhook_url=mask_webhook_url(stored),
        deadline_notice_minutes=minutes,
        daily_reminder_time=time_text,
        webhook_configured=bool(stored),
    )


@app.get("/api/settings", response_model=Settings)
def read_settings() -> Settings:
    return _settings_view(database.get_settings())


def _resolve_webhook_url(raw: str, *, clear: bool) -> str:
    """Turn the submitted field into the value to store, then validate it.

    The response model only ever exposes a mask, so the value coming back is one
    of: a fresh URL, the exact mask of the stored URL ("keep it"), an empty
    string ("keep it", per the settings page), or empty + ``clear_webhook``
    ("delete it"). Masks are resolved *before* validation because a legacy
    ``http://`` or path-less stored URL produces a mask that would never pass
    :func:`normalize_webhook_url` on its own.
    """
    value = raw.strip()
    if clear:
        if value:
            raise HTTPException(
                status_code=400,
                detail="clear_webhook=true 时不能同时提交 webhook_url，请只保留其中一种语义",
            )
        return ""
    if _mask_matches_stored(value):
        # 前端原样回传掩码 = "保持现有 webhook 不变"。
        return _stored_webhook_url()
    if WEBHOOK_URL_MASK_MARKER in value:
        # 既不是库内地址的精确掩码、也不是普通地址：多半是过期或伪造的掩码，
        # 写进库只会得到一个永远发不出去的 Webhook。
        raise HTTPException(status_code=400, detail="Webhook 掩码已失效，请重新输入完整地址")
    if not value:
        if _stored_webhook_url():
            # 「留空 = 保持」不能被解释成「静默清空」：真要停用推送必须显式声明。
            raise HTTPException(
                status_code=400,
                detail="Webhook 地址留空表示保持原值；如需停用推送请勾选「清除 Webhook」（clear_webhook=true）",
            )
        return ""
    try:
        return normalize_webhook_url(value, allow_blank=False)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/api/settings", response_model=Settings)
def update_settings(payload: SettingsUpdate) -> Settings:
    webhook_url = _resolve_webhook_url(payload.webhook_url, clear=payload.clear_webhook)
    return _settings_view(
        database.update_settings(
            webhook_url,
            payload.deadline_notice_minutes,
            payload.daily_reminder_time,
        )
    )


@app.post("/api/settings/test")
async def test_settings_connectivity(payload: WebhookTestRequest) -> dict[str, str]:
    webhook = payload.webhook_url.strip()
    if _mask_matches_stored(webhook):
        # 允许"测试已保存的 webhook"：掩码 -> 库内真实地址，明文不出服务端。
        webhook = _stored_webhook_url()
    elif WEBHOOK_URL_MASK_MARKER in webhook:
        raise HTTPException(status_code=400, detail="Webhook 掩码已失效，请重新输入完整地址")
    if not webhook:
        raise HTTPException(status_code=400, detail="Webhook 地址不能为空")
    result = await run_in_threadpool(reminder_service.send_test_message, webhook)
    if not result.success:
        # 失败阶段决定状态码：配置错误 / 飞书业务码非 0 是调用方可修正的 400；
        # 传输超时是 504；连接失败与上游 4xx/5xx 是网关侧的 502。detail 只含
        # 状态码或飞书错误码，远端原文只进服务端日志。
        if result.failure == "timeout":
            status_code = 504
        elif result.failure in {"transport", "upstream"}:
            status_code = 502
        else:
            status_code = 400
        raise HTTPException(status_code=status_code, detail=result.detail or "Webhook 测试失败")
    return {"status": "ok", "message": "测试消息已成功发送到 Webhook"}
