"""源笔记“刚修改过”判定（静默期）。

云笔记的页面结构（snapshot/文本/图片资源）可能先落盘，lastModified/updateTime
稍后才更新；在结构尚未写完整时拉取，会把半成品当成本轮输入，甚至生成空白页或
不完整的 AI 回复。这里用笔记及其资源的最新服务端时间戳做“静默期”判断：最近
``settle_seconds`` 秒内仍有改动的笔记本轮先不处理，等下一次运行再读。
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Sequence

from .clock import SERVICE_TZ
from .models import Note, NoteResource

_NUMERIC_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")
# 服务端资源时间戳字段；注意不要读 note 的 expirationTimeStamp。
_RESOURCE_TIME_FIELDS = ("updateTimeStamp", "createTimeStamp")


def parse_server_time(value: object) -> datetime | None:
    """解析服务端时间，统一返回北京时间；无法解析返回 None。

    支持 ``YYYY-MM-DD HH:MM:SS``、ISO 8601（含 T/Z/时区）、秒或毫秒 Unix 时间戳
    （数字或数字字符串）。无时区的时间按北京时间解释。
    """
    if value is None or isinstance(value, bool):
        return None

    if isinstance(value, (int, float)):
        if value == 0:
            return None
        seconds = float(value)
        if abs(seconds) >= 1e12:  # 毫秒时间戳
            seconds /= 1000.0
        try:
            return datetime.fromtimestamp(seconds, SERVICE_TZ)
        except (OverflowError, OSError, ValueError):
            return None

    text = str(value).strip()
    if not text or text == "0":
        return None

    if _NUMERIC_RE.fullmatch(text):
        try:
            seconds = float(text)
        except ValueError:
            return None
        if abs(seconds) >= 1e12:
            seconds /= 1000.0
        try:
            return datetime.fromtimestamp(seconds, SERVICE_TZ)
        except (OverflowError, OSError, ValueError):
            return None

    normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=SERVICE_TZ)
    return parsed.astimezone(SERVICE_TZ)


def latest_note_activity(
    note: Note, resources: Sequence[NoteResource]
) -> tuple[datetime | None, str]:
    """返回笔记及所有资源里最新的服务端时间戳与来源说明。"""
    candidates: list[tuple[datetime, str]] = []
    note_time = parse_server_time(note.update_time)
    if note_time is not None:
        candidates.append((note_time, "笔记 updateTime"))
    for resource in resources:
        for field in _RESOURCE_TIME_FIELDS:
            raw_time = parse_server_time(resource.raw.get(field))
            if raw_time is not None:
                candidates.append(
                    (raw_time, f"第{resource.page_index + 1}页资源 {field}")
                )
    if not candidates:
        return None, ""
    return max(candidates, key=lambda item: item[0])


def is_still_settling(
    latest: datetime | None, now: datetime, settle_seconds: int
) -> bool:
    """最近一次源改动距今不足 ``settle_seconds`` 秒时为 True。"""
    if latest is None or settle_seconds <= 0:
        return False
    if now.tzinfo is None:
        now = now.replace(tzinfo=SERVICE_TZ)
    return (now - latest).total_seconds() < settle_seconds
