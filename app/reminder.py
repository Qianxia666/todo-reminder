from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import math
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from datetime import time as dtime
from http.client import HTTPException as HTTPProtocolException
from threading import Event, Lock, Thread
from typing import Any, Literal
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import database
from .models import MAX_DEADLINE_NOTICE_MINUTES
from .timezone import BEIJING_TZ, ensure_beijing, now_in_beijing
from .webhook_security import normalize_webhook_url

logger = logging.getLogger(__name__)


def _env_float(name: str, default: float, *, minimum: float) -> float:
    raw = os.getenv(name)
    try:
        value = float(raw) if raw is not None else default
    except (TypeError, ValueError):
        value = default
    if not math.isfinite(value) or value < minimum:
        return default
    return value


def _env_int(name: str, default: int, *, minimum: int) -> int:
    raw = os.getenv(name)
    try:
        value = int(raw) if raw is not None else default
    except (TypeError, ValueError):
        value = default
    return value if value >= minimum else default


WEBHOOK_TIMEOUT_SECONDS = _env_float("TODO_WEBHOOK_TIMEOUT_SECONDS", 5.0, minimum=0.1)
MIN_CLAIM_TTL_SECONDS = math.ceil(WEBHOOK_TIMEOUT_SECONDS) + 5
DEFAULT_CLAIM_TTL_SECONDS = max(
    _env_int("TODO_NOTIFICATION_CLAIM_TTL_SECONDS", 90, minimum=1),
    MIN_CLAIM_TTL_SECONDS,
)

# Webhook retry / breaker defaults. Deliberately conservative: one delivery gets
# at most 5 attempts, waiting 5s → 10s → 20s → 40s between them (capped at 60s),
# and the total sleep budget stays inside the notification claim so a retry can
# never outlive the claim and let another cycle double-push the same reminder.
WEBHOOK_RETRY_BASE_SECONDS = _env_float("TODO_WEBHOOK_RETRY_BASE_SECONDS", 5.0, minimum=0.0)
WEBHOOK_RETRY_FACTOR = _env_float("TODO_WEBHOOK_RETRY_FACTOR", 2.0, minimum=1.0)
WEBHOOK_RETRY_MAX_DELAY_SECONDS = _env_float(
    "TODO_WEBHOOK_RETRY_MAX_DELAY_SECONDS", 60.0, minimum=0.0
)
WEBHOOK_RETRY_MAX_ATTEMPTS = _env_int("TODO_WEBHOOK_RETRY_MAX_ATTEMPTS", 5, minimum=1)
WEBHOOK_RETRY_BUDGET_SECONDS = _env_float("TODO_WEBHOOK_RETRY_BUDGET_SECONDS", 60.0, minimum=0.0)
WEBHOOK_FAILURE_THRESHOLD = _env_int("TODO_WEBHOOK_FAILURE_THRESHOLD", 3, minimum=1)
WEBHOOK_QUIET_WINDOW_SECONDS = _env_float("TODO_WEBHOOK_QUIET_WINDOW_SECONDS", 900.0, minimum=0.0)

# 错过时间窗太久的提醒不再补推：进程停机 / 任务早已过期时，晚发进来的推送
# 对用户没有价值，只会造成一次「轰炸」。默认 1 小时，可用环境变量覆盖。
DEFAULT_STALE_REMINDER_WINDOW_SECONDS = _env_int(
    "TODO_STALE_REMINDER_WINDOW_SECONDS", 3600, minimum=1
)


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


_WEBHOOK_OPENER = build_opener(_NoRedirectHandler())
MAX_WEBHOOK_RESPONSE_BYTES = 64 * 1024
WEBHOOK_RESPONSE_CHUNK_BYTES = 8 * 1024
# 失败 detail 会经 /api/settings/test 回到调用方。传输层异常的 str(exc) 里常含
# 代理地址、DNS 服务器、errno 等内部拓扑，故对外只回固定文案，真实异常只写
# 服务端日志。
WEBHOOK_UNREACHABLE_MESSAGE = "无法连接 Webhook，请检查网络或 Webhook 地址后重试"

# 失败归类，供 HTTP 层选择状态码：config / business -> 400，timeout -> 504，
# transport / upstream -> 502。
WebhookFailure = Literal["config", "timeout", "transport", "upstream", "business"]


@dataclass(frozen=True)
class WebhookDelivery:
    """一次投递的结果，附带失败阶段以便上层映射 HTTP 状态码。"""

    success: bool
    detail: str
    failure: WebhookFailure | None = None

    def as_tuple(self) -> tuple[bool, str]:
        return self.success, self.detail


def _open_webhook_request(request: Request):
    return _WEBHOOK_OPENER.open(request, timeout=WEBHOOK_TIMEOUT_SECONDS)


def _read_webhook_body(stream: Any) -> bytes:
    """读取 Webhook 响应体，最多 ``MAX_WEBHOOK_RESPONSE_BYTES + 1`` 字节。

    ``urllib`` 的 ``timeout`` 只是单次 socket 操作超时：对端若每隔几秒才吐
    一个字节，``read()`` 能远超超时持续阻塞，把唯一的调度线程钉死。真实响应
    都带 ``read1``，这里按块读取并检查总截止时间，让一次投递有硬上界；
    只实现 ``read`` 的测试桩/自定义流保持原来的单次读取语义。
    """
    limit = MAX_WEBHOOK_RESPONSE_BYTES + 1
    read1 = getattr(stream, "read1", None)
    if read1 is None:
        return stream.read(limit)

    deadline = time.monotonic() + WEBHOOK_TIMEOUT_SECONDS
    chunks: list[bytes] = []
    total = 0
    while total < limit:
        if time.monotonic() > deadline:
            raise TimeoutError("Webhook response exceeded the read deadline")
        chunk = read1(min(WEBHOOK_RESPONSE_CHUNK_BYTES, limit - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)


def _validated_webhook_url(webhook: str) -> str | None:
    try:
        return normalize_webhook_url(webhook, allow_blank=False)
    except (TypeError, ValueError):
        return None


def _feishu_webhook_secret() -> str:
    """Return the optional Feishu custom-bot signing secret.

    Feishu rejects every push with code 19021 ("sign match fail") when the bot
    has 签名校验 enabled. The secret therefore has to travel through the
    environment, never through the settings table or the API responses.
    """
    return os.getenv("TODO_FEISHU_WEBHOOK_SECRET", "").strip()


def _feishu_signature(timestamp: int, secret: str) -> str:
    """Compute the Feishu custom-bot signature for ``timestamp``.

    Feishu's documented algorithm: HMAC-SHA256 with ``"<timestamp>\\n<secret>"``
    as the *key* and an empty message, base64 encoded. The receiver only
    accepts signatures whose timestamp is inside its one-hour tolerance
    window, so the timestamp must be created at send time — never cached at
    task scheduling time.
    """
    string_to_sign = f"{timestamp}\n{secret}"
    digest = hmac.new(string_to_sign.encode("utf-8"), b"", digestmod=hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


def _build_webhook_payload(message: str, *, timestamp: int | None = None) -> dict[str, Any]:
    """Build the outgoing text payload, signing it when a secret is configured."""
    payload: dict[str, Any] = {"msg_type": "text", "content": {"text": message}}
    secret = _feishu_webhook_secret()
    if not secret:
        return payload
    signed_at = int(time.time()) if timestamp is None else int(timestamp)
    payload["timestamp"] = str(signed_at)
    payload["sign"] = _feishu_signature(signed_at, secret)
    return payload


def _deliver_webhook_text(webhook: str, message: str) -> WebhookDelivery:
    validated_webhook = _validated_webhook_url(webhook)
    if not validated_webhook:
        return WebhookDelivery(False, "Webhook 地址不符合安全策略", "config")

    # S310 关注的 file:/自定义 scheme 面在这里被两道门挡住：
    #   1) normalize_webhook_url 只放行 https（显式开启 TODO_ALLOW_INSECURE_WEBHOOK_HTTP
    #      时才放行 http），并校验 host 白名单、拒绝内网/环回/保留 IP 字面量；
    #   2) 下面在调用点再断言一次 scheme ∈ {http, https}，使 Request() 的入参
    #      在本函数内即可自证，不必依赖跨模块推理。
    if urlparse(validated_webhook).scheme not in {"http", "https"}:
        logger.warning("Refusing webhook with non-http(s) scheme")
        return WebhookDelivery(False, "Webhook 地址必须是 http(s) 地址", "config")

    payload = _build_webhook_payload(message)
    request_body = json.dumps(payload).encode("utf-8")
    try:
        request = Request(  # noqa: S310 — scheme 已限定为 http(s)，见上方两道校验
            validated_webhook,
            data=request_body,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
    except ValueError:
        logger.warning("Invalid webhook URL configured")
        return WebhookDelivery(False, "Webhook 地址必须是有效的 http(s) 地址", "config")

    status_code = 0
    response_text = ""
    try:
        with _open_webhook_request(request) as response:
            status_code = getattr(response, "status", response.getcode())
            response_bytes = _read_webhook_body(response)
            if len(response_bytes) > MAX_WEBHOOK_RESPONSE_BYTES:
                logger.warning("Webhook response exceeded %s bytes", MAX_WEBHOOK_RESPONSE_BYTES)
                return WebhookDelivery(False, "Webhook 返回内容过大", "upstream")
            encoding = response.headers.get_content_charset("utf-8")
            try:
                response_text = response_bytes.decode(encoding, errors="replace")
            except LookupError:
                # 上游声明了不存在的 charset（如 charset=bogus）时 decode 抛
                # LookupError，它不在外层传输层异常的捕获范围内，会穿透成 500。
                logger.warning("Unknown webhook response charset %r, fallback to utf-8", encoding)
                response_text = response_bytes.decode("utf-8", errors="replace")
    except HTTPError as exc:
        status_code = exc.code
        try:
            response_bytes = _read_webhook_body(exc)
        except (HTTPProtocolException, OSError) as read_error:
            # 错误响应体被截断/连接中断时 read() 会抛 IncompleteRead 等
            # HTTPException，不在外层 except 的覆盖范围内；这里必须兜住，
            # 否则协议异常会穿透成 500。
            logger.warning("Failed to read webhook error body: %s", read_error)
            response_text = "<body unreadable>"
        else:
            if len(response_bytes) > MAX_WEBHOOK_RESPONSE_BYTES:
                response_text = "<response too large>"
            else:
                response_text = response_bytes.decode("utf-8", errors="replace")
        detail = f"Feishu webhook responded with {status_code}"
        logger.warning("%s: %s", detail, response_text[:200])
        return WebhookDelivery(False, detail, "upstream")
    except (URLError, OSError, HTTPProtocolException) as exc:
        # 传输层异常的文本常带代理地址、DNS 解析器、errno 等内部拓扑信息；
        # 它经 /api/settings/test 回给未授权方等于免费侦察。细节只进服务端日志，
        # 回给调用方的永远是固定文案。
        reason = getattr(exc, "reason", None)
        timed_out = isinstance(exc, TimeoutError) or isinstance(reason, TimeoutError)
        logger.warning("Failed to call Feishu webhook: %s", reason or exc)
        return WebhookDelivery(
            False, WEBHOOK_UNREACHABLE_MESSAGE, "timeout" if timed_out else "transport"
        )

    response_body: Any = None
    try:
        response_body = json.loads(response_text) if response_text else None
    except json.JSONDecodeError:
        response_body = None

    if status_code >= 400:
        detail = f"Feishu webhook responded with {status_code}"
        logger.warning("%s: %s", detail, response_text[:200])
        return WebhookDelivery(False, detail, "upstream")

    if not isinstance(response_body, dict):
        logger.warning("Webhook returned a non-JSON success response")
        return WebhookDelivery(False, "Webhook 返回格式不正确", "upstream")

    business_code = response_body.get("code", response_body.get("StatusCode"))
    if business_code not in (0, "0"):
        if business_code is None:
            logger.warning("Webhook response is missing a business status code")
            return WebhookDelivery(False, "Webhook 返回体缺少业务状态码", "upstream")
        # 远端 msg 属于第三方原文，不外泄：只回飞书错误码，细节留在服务端日志。
        detail = f"飞书返回错误码 {business_code}"
        logger.warning(
            "Feishu webhook business failure: %s (%s)",
            business_code,
            response_body.get("msg") or response_body.get("StatusMessage") or "",
        )
        return WebhookDelivery(False, detail, "business")

    return WebhookDelivery(True, "ok")


def _post_webhook_text(webhook: str, message: str) -> tuple[bool, str]:
    """Tuple view of :func:`_deliver_webhook_text` used by the retry dispatcher."""
    return _deliver_webhook_text(webhook, message).as_tuple()


def _dispatch_webhook_text(webhook: str, message: str) -> tuple[bool, str]:
    """Default transport used by :class:`WebhookDispatcher`.

    Kept as an indirection so tests can inject a fake transport into the
    dispatcher while production still resolves ``_post_webhook_text`` at call
    time (module-level patches keep working).
    """
    return _post_webhook_text(webhook, message)


@dataclass(frozen=True)
class WebhookRetryPolicy:
    """Bounded exponential backoff plus a circuit breaker for webhook pushes.

    ``max_attempts``/``budget_seconds`` bound a single delivery, while
    ``failure_threshold`` consecutive exhausted deliveries open a
    ``quiet_window_seconds`` breaker: pushes are downgraded to local logs
    instead of retrying against a dead Feishu endpoint every worker cycle.
    """

    base_delay: float = WEBHOOK_RETRY_BASE_SECONDS
    factor: float = WEBHOOK_RETRY_FACTOR
    max_attempts: int = WEBHOOK_RETRY_MAX_ATTEMPTS
    max_delay: float = WEBHOOK_RETRY_MAX_DELAY_SECONDS
    budget_seconds: float = WEBHOOK_RETRY_BUDGET_SECONDS
    failure_threshold: int = WEBHOOK_FAILURE_THRESHOLD
    quiet_window_seconds: float = WEBHOOK_QUIET_WINDOW_SECONDS

    def delay_after(self, attempt: int) -> float:
        """Seconds to wait before retrying after the 1-based ``attempt`` failed.

        ``base_delay * factor ** (attempt - 1)`` capped by ``max_delay``, so the
        sequence is monotonically non-decreasing and never unbounded.
        """
        if attempt < 1 or self.base_delay <= 0:
            return 0.0
        if self.factor <= 1:
            return min(self.base_delay, self.max_delay)
        try:
            delay = self.base_delay * (self.factor ** (attempt - 1))
        except OverflowError:  # absurd TODO_WEBHOOK_RETRY_MAX_ATTEMPTS from a typo'd env var
            delay = float("inf")
        return min(delay, self.max_delay)


def retry_policy_for_claim(
    claim_ttl_seconds: int, base: WebhookRetryPolicy | None = None
) -> WebhookRetryPolicy:
    """Clamp retries so one delivery always finishes inside its claim window.

    Every attempt can cost up to ``WEBHOOK_TIMEOUT_SECONDS`` and the sleeps in
    between cost their own time. If that total exceeds the claim TTL the next
    worker cycle may claim the very same reminder and push it twice, so both
    the attempt count and the sleep budget are derived from the claim window.
    """
    policy = base or WebhookRetryPolicy()
    per_attempt = max(1, math.ceil(WEBHOOK_TIMEOUT_SECONDS))
    attempts_that_fit = max(1, (claim_ttl_seconds - 1) // per_attempt)
    max_attempts = max(1, min(policy.max_attempts, attempts_that_fit))
    budget = max(
        0.0, min(policy.budget_seconds, claim_ttl_seconds - 1 - per_attempt * max_attempts)
    )
    return replace(policy, max_attempts=max_attempts, budget_seconds=budget)


class WebhookDispatcher:
    """Retry + breaker layer around the single-attempt webhook transport.

    ``_post_webhook_text`` stays single-attempt on purpose (a retry loop there
    would turn the 30s worker cycle into a request storm); retries live here,
    where the policy, the sleeper and the clock can all be injected.
    """

    def __init__(
        self,
        policy: WebhookRetryPolicy | None = None,
        *,
        sender: Callable[[str, str], tuple[bool, str]] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.policy = policy or WebhookRetryPolicy()
        self._sender = sender
        self._sleep = sleep
        self._clock = clock
        self._lock = Lock()
        self._consecutive_failures = 0
        self._silenced_until: float | None = None

    @property
    def silenced_until(self) -> float | None:
        return self._silenced_until

    def is_silenced(self) -> bool:
        with self._lock:
            return self._silenced_until is not None and self._clock() < self._silenced_until

    def deliver(self, webhook: str, message: str) -> tuple[bool, str]:
        """Push ``message`` with bounded retries; returns the last failure detail."""
        policy = self.policy
        if self._consume_silence():
            return False, "Webhook 投递处于静默窗口，本轮跳过"

        sender = self._sender or _dispatch_webhook_text
        spent = 0.0
        detail = "ok"
        for attempt in range(1, policy.max_attempts + 1):
            started_at = self._clock()
            success, detail = sender(webhook, message)
            # 预算必须计入 I/O 耗时：只统计 sleep 时，一次慢投递会让后续重试
            # 落在 claim 窗口之外，下一轮 worker 认领同一提醒后重复推送。
            spent += max(0.0, self._clock() - started_at)
            if success:
                self._record_success()
                return True, detail
            if attempt >= policy.max_attempts:
                break
            delay = policy.delay_after(attempt)
            if spent + delay > policy.budget_seconds:
                logger.warning(
                    "Webhook retry budget (%.1fs) exhausted after %s attempt(s)",
                    policy.budget_seconds,
                    attempt,
                )
                break
            if delay > 0:
                self._sleep(delay)
            spent += delay

        self._record_failure(detail)
        return False, detail

    def _consume_silence(self) -> bool:
        """True while muted; clears the breaker once the quiet window expired."""
        with self._lock:
            if self._silenced_until is None:
                return False
            if self._clock() < self._silenced_until:
                return True
            logger.info("Webhook quiet window elapsed; resuming delivery")
            self._silenced_until = None
            self._consecutive_failures = 0
            return False

    def _record_success(self) -> None:
        with self._lock:
            self._consecutive_failures = 0
            self._silenced_until = None

    def _record_failure(self, detail: str) -> None:
        with self._lock:
            self._consecutive_failures += 1
            if self._consecutive_failures < self.policy.failure_threshold:
                return
            self._consecutive_failures = 0
            self._silenced_until = self._clock() + self.policy.quiet_window_seconds
            logger.error(
                "Feishu webhook keeps failing (%s); muting pushes for %.0fs and downgrading to local logs",
                detail,
                self.policy.quiet_window_seconds,
            )


def _parse_datetime(value: str | None) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return ensure_beijing(datetime.fromisoformat(value))
    except ValueError:
        logger.warning("Invalid datetime stored in DB: %s", value)
        return None


def _format_human(dt: datetime) -> str:
    return ensure_beijing(dt).strftime("%Y-%m-%d %H:%M")


def _format_task_time(task: dict[str, Any], field_prefix: str) -> str:
    dt = _parse_datetime(task.get(f"{field_prefix}_at"))
    if not dt:
        return "未设置"
    if task.get(f"{field_prefix}_all_day"):
        return ensure_beijing(dt).strftime("%Y-%m-%d 全天")
    return _format_human(dt)


def _format_description(task: dict[str, Any]) -> str:
    description = task.get("description") or ""
    description_text = str(description).strip()
    return description_text or "无备注"


def _build_message(header: str, rows: list[tuple[str, str]], footer: str | None = None) -> str:
    lines = [header]
    lines.extend(f"{label}：{value}" for label, value in rows)
    if footer:
        lines.append(footer)
    return "\n".join(lines)


def _parse_hhmm(value: str | None) -> dtime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        hour, minute = map(int, value.split(":", 1))
        return dtime(hour=hour, minute=minute, tzinfo=BEIJING_TZ)
    except (AttributeError, TypeError, ValueError):
        logger.warning("Invalid daily reminder time configured: %s", value)
        return None


def _coerce_positive_int(value: object, *, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


class ReminderService:
    """Single-process reminder worker with DB-backed de-duplication."""

    def __init__(
        self,
        interval_seconds: int = 30,
        claim_ttl_seconds: int = DEFAULT_CLAIM_TTL_SECONDS,
        *,
        webhook_dispatcher: WebhookDispatcher | None = None,
    ) -> None:
        self.interval_seconds = max(1, int(interval_seconds))
        self.claim_ttl_seconds = max(MIN_CLAIM_TTL_SECONDS, int(claim_ttl_seconds))
        self.webhook_dispatcher = (
            webhook_dispatcher
            if webhook_dispatcher is not None
            else WebhookDispatcher(retry_policy_for_claim(self.claim_ttl_seconds))
        )
        self._thread: Thread | None = None
        self._stop_event = Event()
        self._lifecycle_lock = Lock()

    def start(self) -> None:
        with self._lifecycle_lock:
            thread = self._thread
            if thread is not None and thread.is_alive():
                if not self._stop_event.is_set():
                    return
                # A previous stop() timed out while this worker was finishing a
                # cycle. Give it a moment to exit, otherwise resume it instead
                # of leaving the service without an active worker.
                thread.join(timeout=max(1.0, WEBHOOK_TIMEOUT_SECONDS))
                if thread.is_alive():
                    self._stop_event.clear()
                    logger.info("Reminder worker resumed after an interrupted stop")
                    return
                self._thread = None
            self._stop_event.clear()
            self._thread = Thread(target=self._run, daemon=True, name="todo-reminder-worker")
            self._thread.start()
            logger.info("Reminder worker started")

    def stop(self) -> None:
        with self._lifecycle_lock:
            self._stop_event.set()
            thread = self._thread
        if thread:
            thread.join(timeout=max(5.0, WEBHOOK_TIMEOUT_SECONDS + 1.0))
            if thread.is_alive():
                logger.warning("Reminder worker did not stop before the shutdown timeout")
                return
            with self._lifecycle_lock:
                if self._thread is thread:
                    self._thread = None
            logger.info("Reminder worker stopped")

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.run_once()
            except Exception:  # pragma: no cover - defensive logging
                logger.exception("Reminder worker crashed")
            finally:
                self._stop_event.wait(self.interval_seconds)

    def run_once(self) -> None:
        settings = database.get_settings()
        webhook = settings.get("webhook_url", "").strip()
        # 调度侧与 /api/settings 共用同一上限：库里的历史脏值（如 10**18）
        # 若原样传给 timedelta 会抛 OverflowError，该任务的截止提醒将永久失败。
        deadline_notice_minutes = min(
            _coerce_positive_int(settings.get("deadline_notice_minutes"), default=30),
            MAX_DEADLINE_NOTICE_MINUTES,
        )
        reminder_time = _parse_hhmm(settings.get("daily_reminder_time")) or dtime(
            hour=9, tzinfo=BEIJING_TZ
        )

        # Breaker open: no HTTP at all this cycle. Reminders stay un-notified in
        # the DB, so they are delivered once the quiet window expires.
        if self.webhook_dispatcher.is_silenced():
            logger.warning("Feishu webhook is in its quiet window; skipping this reminder cycle")
            return

        now = now_in_beijing()
        # Retire everything that fell outside the late-delivery window *before*
        # reading the due list, so a restart (or a long-idle worker) never
        # flushes hours-old reminders to the user. 未配置 webhook 时同样要执行：
        # 否则默认部署下任务列表会永远停在「等待开始提醒」，与
        # *_skipped 的「已过期未发送」语义矛盾。
        retired = database.expire_stale_notifications(
            DEFAULT_STALE_REMINDER_WINDOW_SECONDS, now=now
        )
        if retired:
            logger.info(
                "Retired %s stale reminder(s) older than %ss",
                retired,
                DEFAULT_STALE_REMINDER_WINDOW_SECONDS,
            )

        if not webhook:
            return

        tasks = database.list_tasks_for_reminders()
        for task in tasks:
            try:
                self._handle_start(task, now, webhook)
                self._handle_deadline(task, now, webhook, deadline_notice_minutes)
                self._handle_daily(task, now, webhook, reminder_time)
            except Exception:
                logger.exception("Failed to process reminder task %s", task.get("id"))

    def _handle_start(self, task: dict[str, Any], now: datetime, webhook: str) -> None:
        if task.get("start_notified"):
            return
        # 全天任务的开始时刻被归一为当天 00:00，并不存在值得推送的"开始这一刻"。
        # 这里直接跳过发送，也不写 start_notified=1：任务列表应如实显示"未发送"，
        # 而不是被 stale 窗口伪造成"已发送"（见 database._STALE_FLAG_COLUMNS）。
        if task.get("start_all_day"):
            return
        start_at = _parse_datetime(task.get("start_at"))
        if not start_at or now < start_at:
            return
        message = _build_message(
            "【任务开始提醒】",
            [
                ("任务", task["title"]),
                ("开始时间", _format_task_time(task, "start")),
                ("备注", _format_description(task)),
            ],
            "请按计划推进任务。",
        )
        self._send_task_notification(task, "start", task.get("start_at") or "", webhook, message)

    def _handle_deadline(
        self, task: dict[str, Any], now: datetime, webhook: str, lead_minutes: int
    ) -> None:
        if task.get("end_notified"):
            return
        end_at = _parse_datetime(task.get("end_at"))
        if not end_at:
            return
        notice_point = end_at - timedelta(minutes=lead_minutes)
        # 提前提醒窗口不能越过任务开始时间：否则"提前 30 分钟"可能让 10:00 开始、
        # 10:20 截止的任务在 09:50 就收到截止提醒，早于任务本身。
        start_at = _parse_datetime(task.get("start_at"))
        if start_at is not None and start_at > notice_point:
            notice_point = start_at
        if now < notice_point:
            return
        # 实际剩余时间可能远小于配置的提前量（worker 停机后恢复、任务刚创建等），
        # 此时继续写「提前 N 分钟」与事实相反；按真实剩余时间改写文案。
        remaining_minutes = (end_at - now).total_seconds() / 60
        if remaining_minutes <= 0:
            lead_label = "已到期"
        elif remaining_minutes < lead_minutes:
            lead_label = f"剩余 {math.ceil(remaining_minutes)} 分钟"
        else:
            lead_label = f"提前 {lead_minutes} 分钟"
        message = _build_message(
            "【任务截止提醒】",
            [
                ("任务", task["title"]),
                ("截止时间", _format_task_time(task, "end")),
                ("提前提醒", lead_label),
                ("备注", _format_description(task)),
            ],
            "如已完成，请同步更新状态。",
        )
        self._send_task_notification(task, "end", task.get("end_at") or "", webhook, message)

    def _handle_daily(
        self, task: dict[str, Any], now: datetime, webhook: str, reminder_time: dtime
    ) -> None:
        if not task.get("daily_reminder"):
            return
        start_at = _parse_datetime(task.get("start_at"))
        if not start_at or now < start_at:
            return
        end_at = _parse_datetime(task.get("end_at"))
        if end_at and now.replace(second=0, microsecond=0) > end_at:
            return
        reminder_point = datetime.combine(now.date(), reminder_time)
        if now < reminder_point:
            return
        today_iso = now.date().isoformat()
        if task.get("last_daily_notified") == today_iso:
            return
        message = _build_message(
            "【今日进度提醒】",
            [
                ("任务", task["title"]),
                ("提醒时间", reminder_point.strftime("%H:%M")),
                ("开始时间", _format_task_time(task, "start")),
                ("截止时间", _format_task_time(task, "end") if end_at else "未设置"),
                ("备注", _format_description(task)),
            ],
            "请聚焦今日关键进展。",
        )
        notification_key = database.daily_notification_key(task, today_iso)
        self._send_task_notification(
            task, "daily", notification_key, webhook, message, daily_date=today_iso
        )

    def _send_task_notification(
        self,
        task: dict[str, Any],
        notification_type: database.NotificationType,
        notification_key: str,
        webhook: str,
        message: str,
        *,
        daily_date: str | None = None,
    ) -> bool:
        task_id = int(task["id"])
        claim_token = database.claim_notification_with_token(
            task_id, notification_type, notification_key, self.claim_ttl_seconds
        )
        if not claim_token:
            return False

        webhook_sent = False
        completed = False
        try:
            success, detail = self.webhook_dispatcher.deliver(webhook, message)
            if not success:
                logger.warning(
                    "Failed to send %s reminder for task %s: %s",
                    notification_type,
                    task_id,
                    detail,
                )
                return False
            webhook_sent = True

            completed = database.complete_notification(
                task_id,
                notification_type,
                notification_key,
                daily_date=daily_date,
                claim_token=claim_token,
            )
            if not completed:
                logger.info(
                    "Reminder %s for task %s was superseded before completion",
                    notification_type,
                    task_id,
                )
            return completed
        finally:
            if not webhook_sent:
                database.release_notification_claim(
                    task_id, notification_type, notification_key, claim_token
                )

    def send_test_message(self, webhook: str) -> WebhookDelivery:
        timestamp = now_in_beijing().strftime("%Y-%m-%d %H:%M:%S")
        message = f"飞书任务提醒连通性测试（{timestamp}）"
        return _deliver_webhook_text(webhook, message)
