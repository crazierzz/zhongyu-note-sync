from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from . import secrets

SERVICE_NAME = secrets.ACCOUNT_SERVICE


class TokenCacheError(RuntimeError):
    pass


@dataclass(frozen=True)
class TokenRecord:
    api_base: str
    access_token: str
    refresh_token: str
    access_expires_at: float | None
    refresh_expires_at: float | None


class TokenStore:
    """Keep OAuth tokens in the OS credential store, never in the SQLite state DB."""

    def __init__(self, credential_key: str):
        self.key = f"tokens|{credential_key}"

    def load(self) -> TokenRecord | None:
        access_token = secrets.get(SERVICE_NAME, f"{self.key}|access")
        refresh_token = secrets.get(SERVICE_NAME, f"{self.key}|refresh")
        metadata = secrets.get(SERVICE_NAME, f"{self.key}|metadata")
        if not access_token and not refresh_token and not metadata:
            return None
        if not access_token or not metadata:
            raise TokenCacheError("凭据库中的 Token 缓存不完整。请重新运行 setup 后再试。")
        try:
            value: Any = json.loads(metadata)
            return TokenRecord(
                api_base=str(value["api_base"]),
                access_token=access_token,
                refresh_token=refresh_token or "",
                access_expires_at=_optional_float(value.get("access_expires_at")),
                refresh_expires_at=_optional_float(value.get("refresh_expires_at")),
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise TokenCacheError(
                "凭据库中的 Token 缓存格式无效。请重新运行 setup 后再试。"
            ) from exc

    def save(self, record: TokenRecord) -> None:
        secrets.set(SERVICE_NAME, f"{self.key}|access", record.access_token)
        if record.refresh_token:
            secrets.set(SERVICE_NAME, f"{self.key}|refresh", record.refresh_token)
        else:
            self._delete_if_present(f"{self.key}|refresh")
        metadata = {
            "api_base": record.api_base,
            "access_expires_at": record.access_expires_at,
            "refresh_expires_at": record.refresh_expires_at,
        }
        secrets.set(
            SERVICE_NAME,
            f"{self.key}|metadata",
            json.dumps(metadata, separators=(",", ":")),
        )

    def clear(self) -> None:
        for suffix in ("access", "refresh", "metadata"):
            self._delete_if_present(f"{self.key}|{suffix}")

    @staticmethod
    def _delete_if_present(key: str) -> None:
        secrets.delete(SERVICE_NAME, key)


def _optional_float(value: object) -> float | None:
    if value is None:
        return None
    return float(value)
