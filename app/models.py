from __future__ import annotations

import re
from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .timezone import ensure_beijing
from .webhook_security import normalize_webhook_url

_HHMM_PATTERN = re.compile(r"^(\d{1,2}):(\d{2})$")

# 提前提醒量：接口校验、设置页回显与调度侧必须共用同一口径，否则库里的脏值
# （如 10**18）会让调度层的 timedelta 溢出，任务截止提醒永久失败。非法值与越界
# 值统一回落到默认 30 分钟，设置页显示的也就是调度实际采用的值。
DEFAULT_DEADLINE_NOTICE_MINUTES = 30
MAX_DEADLINE_NOTICE_MINUTES = 10080


def coerce_deadline_notice_minutes(value: object) -> int:
    """Normalize a stored lead time to the range accepted by the API."""
    try:
        minutes = int(value)
    except (TypeError, ValueError):
        return DEFAULT_DEADLINE_NOTICE_MINUTES
    if not 1 <= minutes <= MAX_DEADLINE_NOTICE_MINUTES:
        return DEFAULT_DEADLINE_NOTICE_MINUTES
    return minutes


def _validate_hhmm(value: str) -> str:
    """Normalize ``H:MM`` / ``HH:MM`` to ``HH:MM`` and reject impossible times.

    Frontends and `datetime-local` style inputs happily produce ``9:00``, so a
    strict two-digit check would turn a valid 24h time into a 422. Only values
    that cannot be a time of day are rejected.
    """
    match = _HHMM_PATTERN.fullmatch(value.strip())
    if match is None:
        raise ValueError("每日提醒时间格式不正确，请使用 HH:MM（24 小时制）")
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 23 or minute > 59:
        raise ValueError("每日提醒时间不合法：小时需在 0-23、分钟需在 0-59 之间")
    return f"{hour:02d}:{minute:02d}"


def _normalize_optional_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _normalize_boundary(value: datetime, all_day: bool, *, is_end: bool) -> datetime:
    normalized = ensure_beijing(value)
    if not all_day:
        # 入库时会截断到分钟（main._normalize_datetime），校验阶段必须先对齐，
        # 否则 10:00:45 / 10:00:30 这种「入库后相等」的输入会被误判为倒序。
        return normalized.replace(second=0, microsecond=0)
    return normalized.replace(
        hour=23 if is_end else 0,
        minute=59 if is_end else 0,
        second=0,
        microsecond=0,
    )


def _end_must_not_be_before_start(
    start_at: datetime,
    end_at: datetime | None,
    *,
    start_all_day: bool = False,
    end_all_day: bool = False,
) -> None:
    if end_at is None:
        return
    normalized_start = _normalize_boundary(start_at, start_all_day, is_end=False)
    normalized_end = _normalize_boundary(end_at, end_all_day, is_end=True)
    if normalized_end < normalized_start:
        raise ValueError("End time must be after start time")


class TaskBase(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    title: str = Field(..., min_length=1, max_length=200)
    description: str | None = Field(None, max_length=2000)
    start_at: datetime
    start_all_day: bool = False
    end_at: datetime | None = None
    end_all_day: bool = False
    daily_reminder: bool = False

    @field_validator("title")
    @classmethod
    def _validate_title(cls, value: str) -> str:
        title = value.strip()
        if not title:
            raise ValueError("Title cannot be blank")
        return title

    @field_validator("description", mode="before")
    @classmethod
    def _normalize_description(cls, value: object) -> str | None:
        return _normalize_optional_text(value)

    @model_validator(mode="after")
    def _ensure_end_after_start(self) -> TaskBase:
        _end_must_not_be_before_start(
            self.start_at,
            self.end_at,
            start_all_day=self.start_all_day,
            end_all_day=self.end_all_day,
        )
        return self


class TaskCreate(TaskBase):
    pass


class TaskUpdate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    title: str | None = Field(None, min_length=1, max_length=200)
    description: str | None = Field(None, max_length=2000)
    start_at: datetime | None = None
    start_all_day: bool | None = None
    end_at: datetime | None = None
    end_all_day: bool | None = None
    daily_reminder: bool | None = None

    @field_validator("title")
    @classmethod
    def _validate_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        title = value.strip()
        if not title:
            raise ValueError("Title cannot be blank")
        return title

    @field_validator("description", mode="before")
    @classmethod
    def _normalize_description(cls, value: object) -> str | None:
        return _normalize_optional_text(value)

    @model_validator(mode="after")
    def _ensure_end_after_start(self) -> TaskUpdate:
        if (
            self.start_at is not None
            and self.end_at is not None
            and self.start_all_day is not None
            and self.end_all_day is not None
        ):
            _end_must_not_be_before_start(
                self.start_at,
                self.end_at,
                start_all_day=self.start_all_day,
                end_all_day=self.end_all_day,
            )
        return self


class Task(TaskBase):
    id: int
    start_notified: bool
    end_notified: bool
    start_skipped: bool = False
    end_skipped: bool = False
    last_daily_notified: date | None = None
    created_at: datetime
    updated_at: datetime


class Settings(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    # webhook_url 是飞书机器人的访问凭据（hook token 等同密码），HTTP 响应里
    # 一律是掩码；webhook_configured 才是给前端判断"是否已配置"的权威信号。
    webhook_url: str = Field("", max_length=500)
    deadline_notice_minutes: int = Field(30, ge=1, le=MAX_DEADLINE_NOTICE_MINUTES)
    daily_reminder_time: str = Field("09:00")
    webhook_configured: bool = Field(False)

    @field_validator("daily_reminder_time")
    @classmethod
    def _validate_time(cls, value: str) -> str:
        return _validate_hhmm(value)


class SettingsUpdate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    # 这里刻意不做 URL 校验：GET /api/settings 回给前端的是掩码，旧库里可能存着
    # http:// 地址或缺少 path 的地址，它们的掩码（如 http://host/****、****）
    # 在 pydantic 阶段会被判非法，导致整页设置因一个回传字段而 422。
    # 掩码 / 清除语义由 app/main.py 端点解析完毕后，再校验真正要写库的值。
    webhook_url: str = Field(..., max_length=500)
    deadline_notice_minutes: int = Field(..., ge=1, le=MAX_DEADLINE_NOTICE_MINUTES)
    daily_reminder_time: str = Field(...)
    # 显式清除 Webhook：前端留空表示「保持原值」，所以停用推送必须另有开关，
    # 不能靠空字符串表达（否则擦掉地址和保持不变会共用同一个请求体）。
    clear_webhook: bool = Field(False)

    @field_validator("daily_reminder_time")
    @classmethod
    def _validate_time(cls, value: str) -> str:
        return _validate_hhmm(value)


class WebhookTestRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    webhook_url: str = Field(..., min_length=1, max_length=500)

    @field_validator("webhook_url")
    @classmethod
    def _validate_webhook_url(cls, value: str) -> str:
        # 前端可能把 GET 下发的掩码原样回传（“测试已保存的地址”）。掩码不是
        # 真实 URL，必须留给端点先解析出库内地址再校验，否则旧库里的 http
        # 地址会在 pydantic 阶段被拒成 422，端点里的掩码分支永远走不到。
        if "****" in value:
            return value
        return normalize_webhook_url(value, allow_blank=False)
