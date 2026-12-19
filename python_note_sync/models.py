from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Note:
    file_id: str
    file_name: str
    type: int
    parent_id: str
    update_time: str
    raw: dict[str, Any]

    @classmethod
    def from_api(cls, value: dict[str, Any]) -> Note:
        raw_type = value.get("type")
        return cls(
            file_id=str(value.get("fileId", "")),
            file_name=str(value.get("fileName", "")),
            type=int(raw_type) if raw_type is not None else -1,
            parent_id=str(value.get("parentId") or "0"),
            update_time=str(value.get("updateTime") or value.get("updateTimeStamp") or ""),
            raw=value,
        )


@dataclass(frozen=True)
class NoteResource:
    page_index: int
    resource_type: int
    url: str
    raw: dict[str, Any]
