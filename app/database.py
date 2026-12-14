from __future__ import annotations

import math
import os
import sqlite3
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from .timezone import ensure_beijing, now_in_beijing

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"


def _resolve_db_path() -> Path:
    configured_path = os.getenv("TODO_DB_PATH", "").strip()
    if not configured_path:
        return DATA_DIR / "reminder.db"
    db_path = Path(configured_path).expanduser()
    if not db_path.is_absolute():
        db_path = BASE_DIR.parent / db_path
    return db_path


DB_PATH = _resolve_db_path()
DB_PATH.parent.mkdir(parents=True, exist_ok=True)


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


SQLITE_TIMEOUT_SECONDS = _env_float("TODO_SQLITE_TIMEOUT_SECONDS", 30.0, minimum=0.1)
SQLITE_BUSY_TIMEOUT_MS = _env_int("TODO_SQLITE_BUSY_TIMEOUT_MS", 30000, minimum=0)
NotificationType = Literal["start", "end", "daily"]
SCHEMA_VERSION = 3

TaskMutation = Callable[[Mapping[str, Any]], tuple[dict[str, Any], Sequence[NotificationType]]]

_TASK_UPDATE_COLUMNS = frozenset(
    {
        "title",
        "description",
        "start_at",
        "start_all_day",
        "end_at",
        "end_all_day",
        "start_notified",
        "end_notified",
        "start_skipped",
        "end_skipped",
        "daily_reminder",
        "last_daily_notified",
    }
)

# 「提醒已过期，标记为已处理」所涉及的列：
# (已处理状态列, 跳过标记列, 判定未改期的日程列, 是否跳过全天任务)。
# 只覆盖受日程约束的 start / end；daily 的发送本来就以任务截止时间为上界，
# 不存在任意晚发的窗口，因此这里刻意没有 daily 条目。
#
# skip 标记把「真的推送过」和「过期未推送」区分开：两者都要求不再发送，
# 但列表必须如实显示，不能让用户以为提醒已经送达。
#
# start 跳过全天任务：全天开始被归一为当天 00:00，1 小时 stale 窗口在清晨就会
# 把它判成"过期"，从而在用户根本没收到提醒的情况下写上 start_notified=1。
# 全天任务本来就不发开始提醒（app/reminder.py::_handle_start），这里也不标记，
# 让任务列表如实显示"未发送"。
_STALE_FLAG_COLUMNS: dict[str, tuple[str, str, str, bool]] = {
    "start": ("start_notified", "start_skipped", "start_at", True),
    "end": ("end_notified", "end_skipped", "end_at", False),
}


def _connect() -> sqlite3.Connection:
    """Create a SQLite connection configured for mixed API/thread usage."""
    conn = sqlite3.connect(DB_PATH, timeout=SQLITE_TIMEOUT_SECONDS)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def init_db() -> None:
    """Create or migrate the SQLite schema without losing existing data."""
    with closing(_connect()) as conn:
        current_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if current_version > SCHEMA_VERSION:
            raise RuntimeError(
                f"Database schema version {current_version} is newer than this application supports ({SCHEMA_VERSION})"
            )

        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                description TEXT,
                start_at TEXT NOT NULL,
                start_all_day INTEGER NOT NULL DEFAULT 0,
                end_at TEXT,
                end_all_day INTEGER NOT NULL DEFAULT 0,
                start_notified INTEGER NOT NULL DEFAULT 0,
                end_notified INTEGER NOT NULL DEFAULT 0,
                start_skipped INTEGER NOT NULL DEFAULT 0,
                end_skipped INTEGER NOT NULL DEFAULT 0,
                daily_reminder INTEGER NOT NULL DEFAULT 0,
                last_daily_notified TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                webhook_url TEXT DEFAULT '',
                deadline_notice_minutes INTEGER NOT NULL DEFAULT 30,
                daily_reminder_time TEXT NOT NULL DEFAULT '09:00'
            );

            CREATE TABLE IF NOT EXISTS reminder_claims (
                task_id INTEGER NOT NULL,
                notification_type TEXT NOT NULL,
                notification_key TEXT NOT NULL,
                claim_token TEXT NOT NULL DEFAULT '',
                claimed_at TEXT NOT NULL,
                claimed_until TEXT NOT NULL,
                PRIMARY KEY (task_id, notification_type, notification_key)
            );
            """
        )

        # Compatibility columns must be added before indexes or statements that
        # reference them. Older databases otherwise fail during application boot.
        _ensure_column(conn, "tasks", "daily_reminder", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "tasks", "last_daily_notified", "TEXT")
        _ensure_column(conn, "tasks", "start_skipped", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "tasks", "end_skipped", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "settings", "daily_reminder_time", "TEXT NOT NULL DEFAULT '09:00'")
        _ensure_column(conn, "reminder_claims", "claim_token", "TEXT NOT NULL DEFAULT ''")

        _normalize_legacy_timestamp_offsets(conn)

        conn.executescript(
            """
            CREATE INDEX IF NOT EXISTS idx_tasks_start_at ON tasks(start_at);
            CREATE INDEX IF NOT EXISTS idx_tasks_end_at ON tasks(end_at);
            CREATE INDEX IF NOT EXISTS idx_tasks_daily_reminder ON tasks(daily_reminder, end_at);
            CREATE INDEX IF NOT EXISTS idx_reminder_claims_expiry ON reminder_claims(claimed_until);
            """
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO settings (
                id, webhook_url, deadline_notice_minutes, daily_reminder_time
            ) VALUES (1, '', 30, '09:00')
            """
        )
        conn.execute(
            "UPDATE settings SET daily_reminder_time = COALESCE(NULLIF(daily_reminder_time, ''), '09:00') WHERE id = 1"
        )
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.commit()


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in columns:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def _normalize_legacy_timestamp_offsets(conn: sqlite3.Connection) -> None:
    """把历史遗留的无时区时间戳补成 ``+08:00``。

    早期版本按字面量写入 ``2026-12-14T09:00``。SQLite 的 ``julianday()`` 把
    这种字符串当成 UTC，而 :func:`ensure_beijing` 把 naive 值当北京时间，
    两者差 8 小时：stale 窗口会整体偏移，重启后旧提醒仍会被补推。
    这里一次性迁移，让 SQL 比较与 Python 侧语义一致。
    """
    for column in ("start_at", "end_at"):
        # 列名来自上面的字面量元组，值不含外部输入，不构成注入面。
        conn.execute(
            f"""
            UPDATE tasks
            SET {column} = {column} || '+08:00'
            WHERE {column} IS NOT NULL
              AND length({column}) > 10
              AND substr({column}, 11) NOT LIKE '%+%'
              AND substr({column}, 11) NOT LIKE '%-%'
              AND substr({column}, 11) NOT LIKE '%Z%'
              AND substr({column}, 11) NOT LIKE '%z%'
            """  # noqa: S608
        )


def _row_to_task(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "title": row["title"],
        "description": row["description"],
        "start_at": row["start_at"],
        "start_all_day": bool(row["start_all_day"]),
        "end_at": row["end_at"],
        "end_all_day": bool(row["end_all_day"]),
        "start_notified": bool(row["start_notified"]),
        "end_notified": bool(row["end_notified"]),
        "start_skipped": bool(row["start_skipped"]),
        "end_skipped": bool(row["end_skipped"]),
        "daily_reminder": bool(row["daily_reminder"]),
        "last_daily_notified": row["last_daily_notified"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _fetch_task(conn: sqlite3.Connection, task_id: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return _row_to_task(row) if row else None


def list_tasks() -> list[dict[str, Any]]:
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT * FROM tasks ORDER BY start_at, COALESCE(end_at, start_at), id"
        ).fetchall()
    return [_row_to_task(row) for row in rows]


def list_tasks_for_reminders() -> list[dict[str, Any]]:
    """Return only tasks that may still produce reminders."""
    # Task inputs are minute-precision. Keep a task eligible through the whole
    # configured end minute so a polling worker cannot miss a 17:00 reminder
    # merely because it wakes at 17:00:15.
    now_minute_iso = now_in_beijing().replace(second=0, microsecond=0).isoformat()
    with closing(_connect()) as conn:
        rows = conn.execute(
            """
            SELECT *
            FROM tasks
            WHERE (start_notified = 0 AND start_all_day = 0)
               OR (end_notified = 0 AND end_at IS NOT NULL)
               OR (daily_reminder = 1 AND (end_at IS NULL OR julianday(end_at) >= julianday(?)))
            ORDER BY start_at, COALESCE(end_at, start_at), id
            """,
            (now_minute_iso,),
        ).fetchall()
    return [_row_to_task(row) for row in rows]


def expire_stale_notifications(window_seconds: int, *, now: datetime | None = None) -> int:
    """Retire reminders that fell further behind than ``window_seconds``.

    A worker that was down (or a task created long ago) must not dump every
    missed reminder on the user once it wakes up: for ``start`` / ``end`` the
    schedule moment is a hard bound, so anything already older than
    ``now - window_seconds`` is flagged as handled instead of pushed.

    ``daily`` intentionally has no entry in ``_STALE_FLAG_COLUMNS``: its send
    is already bounded by the task deadline, so there is no late-delivery
    window to close. ``start`` additionally skips all-day tasks, whose
    normalized 00:00 start would otherwise be retired (and flagged as sent)
    before the worker ever gets a chance to look at them.

    Returns the number of notification flags newly set to "handled".
    """
    window_seconds = max(1, int(window_seconds))
    reference = ensure_beijing(now) if now is not None else now_in_beijing()
    cutoff_iso = (reference - timedelta(seconds=window_seconds)).isoformat()
    reference_iso = reference.isoformat()
    retired = 0
    with closing(_connect()) as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
            for (
                notified_column,
                skipped_column,
                schedule_column,
                skip_all_day,
            ) in _STALE_FLAG_COLUMNS.values():
                # 列名与固定条件都来自上方 _STALE_FLAG_COLUMNS 常量白名单，值走 ?
                # 绑定，因此这条 f-string 不含任何外部文本，不构成注入面。
                all_day_filter = " AND start_all_day = 0" if skip_all_day else ""
                cursor = conn.execute(
                    f"""
                    UPDATE tasks
                    SET {notified_column} = 1, {skipped_column} = 1, updated_at = ?
                    WHERE {notified_column} = 0
                      AND {schedule_column} IS NOT NULL
                      AND julianday({schedule_column}) < julianday(?)
                      {all_day_filter}
                    """,  # noqa: S608
                    (reference_iso, cutoff_iso),
                )
                retired += cursor.rowcount
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return retired


def get_task(task_id: int) -> dict[str, Any] | None:
    with closing(_connect()) as conn:
        return _fetch_task(conn, task_id)


def create_task(data: dict[str, Any]) -> dict[str, Any]:
    unknown_columns = set(data) - _TASK_UPDATE_COLUMNS
    if unknown_columns:
        raise ValueError(f"Unsupported task fields: {', '.join(sorted(unknown_columns))}")

    now_iso = now_in_beijing().isoformat()
    payload = {
        **data,
        "start_notified": 0,
        "end_notified": 0,
        "start_skipped": 0,
        "end_skipped": 0,
        "daily_reminder": int(bool(data.get("daily_reminder", 0))),
        "last_daily_notified": None,
        "created_at": now_iso,
        "updated_at": now_iso,
    }
    columns = ", ".join(payload.keys())
    placeholders = ", ".join(["?"] * len(payload))
    values = list(payload.values())
    # 列名只可能来自 _TASK_UPDATE_COLUMNS 白名单（见上方 unknown_columns 校验）
    # 与本函数的字面量字段；SQLite 不允许把列名做成绑定参数，值则一律走 ?
    # 占位符。所以这条 f-string 里不含任何外部文本，不构成注入面。
    insert_sql = f"INSERT INTO tasks ({columns}) VALUES ({placeholders})"  # noqa: S608
    with closing(_connect()) as conn:
        cursor = conn.execute(insert_sql, values)
        task_id = cursor.lastrowid
        conn.commit()
        created = _fetch_task(conn, task_id)
    if created is None:
        raise RuntimeError(f"Failed to load created task {task_id}")
    return created


def mutate_task(task_id: int, mutation: TaskMutation) -> dict[str, Any] | None:
    """Read, derive and write a task under one SQLite write transaction.

    This is used by partial API updates so concurrent requests cannot merge
    against a stale snapshot and silently overwrite one another's changes.
    """
    with closing(_connect()) as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = _fetch_task(conn, task_id)
            if existing is None:
                conn.commit()
                return None

            data, clear_claim_types = mutation(existing)
            unknown_columns = set(data) - _TASK_UPDATE_COLUMNS
            if unknown_columns:
                raise ValueError(f"Unsupported task fields: {', '.join(sorted(unknown_columns))}")

            payload = data.copy()
            payload["updated_at"] = now_in_beijing().isoformat()
            # assignments 的键已被上面的 unknown_columns 校验限制在
            # _TASK_UPDATE_COLUMNS 白名单内，值走 ? 绑定，无外部文本插值。
            assignments = ", ".join(f"{key} = ?" for key in payload)
            values = [*payload.values(), task_id]
            update_sql = f"UPDATE tasks SET {assignments} WHERE id = ?"  # noqa: S608
            conn.execute(update_sql, values)
            _clear_notification_claims(conn, task_id, clear_claim_types)
            updated = _fetch_task(conn, task_id)
            conn.commit()
            return updated
        except Exception:
            conn.rollback()
            raise


def update_task(
    task_id: int,
    data: dict[str, Any],
    *,
    clear_claim_types: Sequence[NotificationType] = (),
) -> dict[str, Any] | None:
    unknown_columns = set(data) - _TASK_UPDATE_COLUMNS
    if unknown_columns:
        raise ValueError(f"Unsupported task fields: {', '.join(sorted(unknown_columns))}")

    payload = data.copy()
    payload["updated_at"] = now_in_beijing().isoformat()
    # 同上：键已通过 unknown_columns 校验限制在白名单内，值走 ? 绑定。
    assignments = ", ".join(f"{key} = ?" for key in payload)
    values = [*payload.values(), task_id]
    update_sql = f"UPDATE tasks SET {assignments} WHERE id = ?"  # noqa: S608
    with closing(_connect()) as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = _fetch_task(conn, task_id)
            if not existing:
                conn.commit()
                return None
            conn.execute(update_sql, values)
            _clear_notification_claims(conn, task_id, clear_claim_types)
            updated = _fetch_task(conn, task_id)
            conn.commit()
            return updated
        except Exception:
            conn.rollback()
            raise


def delete_task(task_id: int) -> bool:
    with closing(_connect()) as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM reminder_claims WHERE task_id = ?", (task_id,))
            cursor = conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
            conn.commit()
            return cursor.rowcount == 1
        except Exception:
            conn.rollback()
            raise


def _clear_notification_claims(
    conn: sqlite3.Connection,
    task_id: int,
    notification_types: Sequence[NotificationType],
) -> None:
    if not notification_types:
        return
    # 这里刻意不用 `IN (...)` 拼占位符：notification_types 是固定三值
    # （start/end/daily）的 Literal，逐条参数化 DELETE 让 SQL 成为纯字面量，
    # 既无拼接、也不需要 noqa 掩盖（最多 3 条语句，开销可忽略）。
    conn.executemany(
        "DELETE FROM reminder_claims WHERE task_id = ? AND notification_type = ?",
        [(task_id, notification_type) for notification_type in notification_types],
    )


def clear_notification_claims(task_id: int, notification_types: Sequence[NotificationType]) -> None:
    if not notification_types:
        return
    with closing(_connect()) as conn:
        _clear_notification_claims(conn, task_id, notification_types)
        conn.commit()


def daily_notification_key(task: dict[str, Any], daily_date: str) -> str:
    """Build a daily claim key tied to the schedule snapshot being processed."""
    return "|".join(
        (
            "v2",
            daily_date,
            str(task.get("start_at") or ""),
            "1" if task.get("start_all_day") else "0",
            str(task.get("end_at") or ""),
            "1" if task.get("end_all_day") else "0",
        )
    )


def _daily_notification_is_pending(row: sqlite3.Row, notification_key: str) -> bool:
    daily_date = notification_key
    if notification_key.startswith("v2|"):
        parts = notification_key.split("|", 5)
        if len(parts) != 6:
            return False
        _, daily_date, start_at, start_all_day, end_at, end_all_day = parts
        if (
            # 与 start/end 的 claim 一致按分钟精度比较：历史秒级行被 API
            # 归一化后，原始字符串比较会让进行中的 daily claim 被判失效。
            _schedule_point(row["start_at"]) != _schedule_point(start_at)
            or bool(row["start_all_day"]) != (start_all_day == "1")
            or _schedule_point(row["end_at"]) != _schedule_point(end_at)
            or bool(row["end_all_day"]) != (end_all_day == "1")
        ):
            return False
    return bool(row["daily_reminder"]) and row["last_daily_notified"] != daily_date


def _schedule_point(value: Any) -> str | None:
    """Return the minute-precision canonical form of a schedule timestamp.

    Legacy rows can carry seconds, and the API rewrites them to minute
    precision with an explicit +08:00 offset on the next edit. An in-flight
    reminder claim still carries the raw string read before that edit, so
    comparing raw strings would make a valid claim look stale and the same
    reminder would be sent twice after an unrelated change.
    """
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return ensure_beijing(parsed).replace(second=0, microsecond=0).isoformat()


def _notification_is_pending(
    conn: sqlite3.Connection,
    task_id: int,
    notification_type: NotificationType,
    notification_key: str,
) -> bool:
    row = conn.execute(
        """
        SELECT start_at, end_at, start_notified, end_notified,
               start_all_day, end_all_day, daily_reminder, last_daily_notified
        FROM tasks
        WHERE id = ?
        """,
        (task_id,),
    ).fetchone()
    if row is None:
        return False
    if notification_type == "start":
        return not row["start_notified"] and _schedule_point(row["start_at"]) == _schedule_point(
            notification_key
        )
    if notification_type == "end":
        return (
            not row["end_notified"]
            and row["end_at"] is not None
            and _schedule_point(row["end_at"]) == _schedule_point(notification_key)
        )
    if notification_type == "daily":
        return _daily_notification_is_pending(row, notification_key)
    raise ValueError(f"Unsupported notification type: {notification_type}")


def claim_notification_with_token(
    task_id: int,
    notification_type: NotificationType,
    notification_key: str,
    ttl_seconds: int,
) -> str | None:
    """Atomically claim a current reminder slot and return its owner token."""
    ttl_seconds = max(1, int(ttl_seconds))
    now = now_in_beijing()
    claim_until = now + timedelta(seconds=ttl_seconds)
    claim_token = uuid.uuid4().hex
    with closing(_connect()) as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM reminder_claims WHERE claimed_until <= ?", (now.isoformat(),))
            if not _notification_is_pending(conn, task_id, notification_type, notification_key):
                conn.commit()
                return None
            cursor = conn.execute(
                """
                INSERT INTO reminder_claims (
                    task_id,
                    notification_type,
                    notification_key,
                    claim_token,
                    claimed_at,
                    claimed_until
                )
                SELECT ?, ?, ?, ?, ?, ?
                WHERE NOT EXISTS (
                    SELECT 1
                    FROM reminder_claims
                    WHERE task_id = ?
                      AND notification_type = ?
                      AND notification_key = ?
                      AND claimed_until > ?
                )
                """,
                (
                    task_id,
                    notification_type,
                    notification_key,
                    claim_token,
                    now.isoformat(),
                    claim_until.isoformat(),
                    task_id,
                    notification_type,
                    notification_key,
                    now.isoformat(),
                ),
            )
            conn.commit()
            return claim_token if cursor.rowcount == 1 else None
        except Exception:
            conn.rollback()
            raise


def claim_notification(
    task_id: int, notification_type: NotificationType, notification_key: str, ttl_seconds: int
) -> bool:
    """Backward-compatible boolean wrapper around tokenized reminder claims."""
    return (
        claim_notification_with_token(task_id, notification_type, notification_key, ttl_seconds)
        is not None
    )


def release_notification_claim(
    task_id: int,
    notification_type: NotificationType,
    notification_key: str,
    claim_token: str | None = None,
) -> None:
    with closing(_connect()) as conn:
        if claim_token:
            conn.execute(
                """
                DELETE FROM reminder_claims
                WHERE task_id = ? AND notification_type = ?
                  AND notification_key = ? AND claim_token = ?
                """,
                (task_id, notification_type, notification_key, claim_token),
            )
        else:
            conn.execute(
                "DELETE FROM reminder_claims WHERE task_id = ? AND notification_type = ? AND notification_key = ?",
                (task_id, notification_type, notification_key),
            )
        conn.commit()


def complete_notification(
    task_id: int,
    notification_type: NotificationType,
    notification_key: str,
    *,
    daily_date: str | None = None,
    claim_token: str | None = None,
) -> bool:
    """Persist a successful send and clear its temporary claim atomically."""
    now_iso = now_in_beijing().isoformat()
    with closing(_connect()) as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
            claim_query = (
                "SELECT 1 FROM reminder_claims "
                "WHERE task_id = ? AND notification_type = ? AND notification_key = ?"
            )
            claim_params: tuple[Any, ...] = (task_id, notification_type, notification_key)
            if claim_token:
                claim_query += " AND claim_token = ?"
                claim_params += (claim_token,)
            if conn.execute(claim_query, claim_params).fetchone() is None:
                conn.commit()
                return False

            completed = False
            if notification_type in {"start", "end"}:
                column = "start_at" if notification_type == "start" else "end_at"
                # BEGIN IMMEDIATE 已持有写锁：先读后判与随后的 UPDATE 不会被
                # 并发编辑插入，分钟精度比较不会放过真正的改期。
                current = conn.execute(
                    f"SELECT {column} AS value FROM tasks WHERE id = ?",  # noqa: S608
                    (task_id,),
                ).fetchone()
                schedule_matches = current is not None and _schedule_point(
                    current["value"]
                ) == _schedule_point(notification_key)
                if notification_type == "start":
                    completed = (
                        schedule_matches
                        and conn.execute(
                            "UPDATE tasks SET start_notified = 1, updated_at = ? "
                            "WHERE id = ? AND start_notified = 0",
                            (now_iso, task_id),
                        ).rowcount
                        == 1
                    )
                else:
                    completed = (
                        schedule_matches
                        and conn.execute(
                            "UPDATE tasks SET end_notified = 1, updated_at = ? "
                            "WHERE id = ? AND end_notified = 0",
                            (now_iso, task_id),
                        ).rowcount
                        == 1
                    )
            elif notification_type == "daily":
                if daily_date is None:
                    raise ValueError("daily_date is required for daily notification completion")
                completed = (
                    conn.execute(
                        "UPDATE tasks SET last_daily_notified = ?, updated_at = ? "
                        "WHERE id = ? AND daily_reminder = 1 "
                        "AND (last_daily_notified IS NULL OR last_daily_notified != ?)",
                        (daily_date, now_iso, task_id, daily_date),
                    ).rowcount
                    == 1
                )
            else:
                raise ValueError(f"Unsupported notification type: {notification_type}")

            if claim_token:
                conn.execute(
                    "DELETE FROM reminder_claims WHERE task_id = ? AND notification_type = ? "
                    "AND notification_key = ? AND claim_token = ?",
                    (task_id, notification_type, notification_key, claim_token),
                )
            else:
                conn.execute(
                    "DELETE FROM reminder_claims WHERE task_id = ? AND notification_type = ? AND notification_key = ?",
                    (task_id, notification_type, notification_key),
                )
            conn.commit()
            return completed
        except Exception:
            conn.rollback()
            raise


def get_settings() -> dict[str, Any]:
    with closing(_connect()) as conn:
        row = conn.execute("SELECT * FROM settings WHERE id = 1").fetchone()
        if not row:
            conn.execute(
                """
                INSERT OR IGNORE INTO settings (
                    id, webhook_url, deadline_notice_minutes, daily_reminder_time
                ) VALUES (1, '', 30, '09:00')
                """
            )
            conn.commit()
            row = conn.execute("SELECT * FROM settings WHERE id = 1").fetchone()
    if row is None:
        raise RuntimeError("settings row missing after recovery")
    return {
        "webhook_url": row["webhook_url"] or "",
        "deadline_notice_minutes": row["deadline_notice_minutes"],
        "daily_reminder_time": row["daily_reminder_time"] or "09:00",
    }


def update_settings(
    webhook_url: str, deadline_notice_minutes: int, daily_reminder_time: str
) -> dict[str, Any]:
    with closing(_connect()) as conn:
        conn.execute(
            """
            INSERT INTO settings (id, webhook_url, deadline_notice_minutes, daily_reminder_time)
            VALUES (1, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                webhook_url = excluded.webhook_url,
                deadline_notice_minutes = excluded.deadline_notice_minutes,
                daily_reminder_time = excluded.daily_reminder_time
            """,
            (webhook_url, deadline_notice_minutes, daily_reminder_time),
        )
        conn.commit()
    return get_settings()
