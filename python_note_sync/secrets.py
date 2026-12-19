"""跨平台凭据存储。

Windows 用系统凭据管理器（`keyring` 的 WinVault 后端）；Linux 服务器上通常没有 D-Bus，
`keyring` 会退化成 fail 后端 —— 之前只能让用户装 `keyrings.alt` 并设环境变量。
这里统一收口，三种后端：

| 后端 | 适用 | 存储位置 |
|---|---|---|
| `keyring` | Windows（默认）、装了 SecretService 的桌面 Linux | 系统凭据库 |
| `file` | 无 D-Bus 的服务器；**auto 时的自动回退** | `~/.zhongyu-note-sync/secrets.json`（POSIX 上 0600） |
| `env` | 完全不想落盘（systemd `Environment=` / 容器 Secret） | 进程环境变量 |

选择顺序：`ZY_NOTE_SYNC_SECRET_BACKEND`（`keyring` / `file` / `env`）→ 否则 auto：
问一次 keyring 能不能用，不能用就退回 `file`。

`env` 后端是**只读**的，变量名约定：

* 云笔记账号密码：`ZY_NOTE_SYNC_PASSWORD`
* AI provider API key：`ZY_NOTE_SYNC_AI_KEY_<PROVIDER_ID 大写>`（非字母数字转 `_`）
* Token 缓存：不落盘（每次运行用密码登录一次）
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path

# 注意：不要在这里 import client —— client → token_store → secrets 会成环。
# 需要 CloudNotesError 时在函数里延迟导入。


def _error(message: str) -> Exception:
    from .client import CloudNotesError

    return CloudNotesError(message)

#: 与 keyring 的 service 名保持一致
ACCOUNT_SERVICE = "zhongyu-note-sync"
AI_SERVICE = "zhongyu-note-sync-ai"

SECRETS_FILE = Path.home() / ".zhongyu-note-sync" / "secrets.json"
_BACKEND_ENV = "ZY_NOTE_SYNC_SECRET_BACKEND"
_FILE_ENV = "ZY_NOTE_SYNC_SECRETS_FILE"

_resolved: str | None = None


def secrets_path() -> Path:
    override = os.environ.get(_FILE_ENV)
    return Path(override).expanduser() if override else SECRETS_FILE


def reset_cache() -> None:
    """清掉后端探测结果（测试或运行中切换后端时用）。"""
    global _resolved
    _resolved = None


def backend() -> str:
    """当前生效的后端名：keyring / file / env。"""
    global _resolved
    if _resolved is not None:
        return _resolved
    requested = (os.environ.get(_BACKEND_ENV) or "").strip().lower()
    if requested in ("keyring", "file", "env"):
        _resolved = requested
        return _resolved
    if requested:
        raise _error(
            f"{_BACKEND_ENV} 只能是 keyring / file / env，收到：{requested}"
        )
    _resolved = "keyring" if _keyring_usable() else "file"
    return _resolved


def _keyring_usable() -> bool:
    try:
        import keyring
        from keyring.backends import fail

        backend_object = keyring.get_keyring()
        if isinstance(backend_object, fail.Keyring):
            return False
        # 真正读一次：无 D-Bus 时 SecretService 会在调用时报错
        keyring.get_password(ACCOUNT_SERVICE, "__probe__")
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- 对外 API


def get(service: str, key: str) -> str | None:
    mode = backend()
    if mode == "env":
        return _env_get(service, key)
    if mode == "file":
        return _file_read().get(service, {}).get(key)
    try:
        import keyring

        return keyring.get_password(service, key)
    except Exception:
        # 运行期 keyring 突然不可用（比如凭据库被锁）：退回文件，不让任务整体失败
        return _file_read().get(service, {}).get(key)


def set(service: str, key: str, value: str) -> None:  # noqa: A001 - 与 get 对称
    mode = backend()
    if mode == "env":
        raise _error(
            "当前使用环境变量后端（只读）；请改用 setup 时的 file/keyring 后端，"
            "或更新环境变量本身"
        )
    if mode == "file":
        payload = _file_read()
        payload.setdefault(service, {})[key] = value
        _file_write(payload)
        return
    import keyring

    keyring.set_password(service, key, value)


def delete(service: str, key: str) -> None:
    mode = backend()
    if mode == "env":
        return                      # 环境变量由外部管理，静默忽略
    if mode == "file":
        payload = _file_read()
        if key in payload.get(service, {}):
            del payload[service][key]
            if not payload[service]:
                del payload[service]
            _file_write(payload)
        return
    try:
        import keyring

        if keyring.get_password(service, key) is not None:
            keyring.delete_password(service, key)
    except Exception:
        pass


def describe() -> str:
    """给 setup / ai-provider 的输出用的一句话说明。"""
    mode = backend()
    if mode == "env":
        return "环境变量后端（只读）"
    if mode == "file":
        return f"本地文件 {secrets_path()}（请确保权限 600）"
    return "系统凭据管理器"


# ---------------------------------------------------------------- 文件后端


def _file_read() -> dict[str, dict[str, str]]:
    path = secrets_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise _error(f"无法读取凭据文件：{path}") from exc
    if not isinstance(data, dict):
        raise _error(f"凭据文件格式无效：{path}")
    return {
        str(service): {str(k): str(v) for k, v in values.items()}
        for service, values in data.items()
        if isinstance(values, dict)
    }


def _file_write(payload: dict[str, dict[str, str]]) -> None:
    path = secrets_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", prefix=".secrets-", dir=path.parent,
            delete=False,
        ) as output:
            temporary = Path(output.name)
            json.dump(payload, output, ensure_ascii=False, indent=2)
            output.flush()
            os.fsync(output.fileno())
        try:
            os.chmod(temporary, 0o600)          # POSIX 生效；Windows 上只是去只读位
        except OSError:
            pass
        temporary.replace(path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


# ---------------------------------------------------------------- 环境变量后端


def _env_name(service: str, key: str) -> str | None:
    if service == ACCOUNT_SERVICE:
        if key.endswith("|access") or key.endswith("|refresh") or key.endswith("|metadata"):
            return None                          # Token 缓存不落环境变量
        return "ZY_NOTE_SYNC_PASSWORD"
    if service == AI_SERVICE:
        provider = re.sub(r"[^A-Za-z0-9]", "_", key).upper()
        return f"ZY_NOTE_SYNC_AI_KEY_{provider}"
    return None


def _env_get(service: str, key: str) -> str | None:
    name = _env_name(service, key)
    if name is None:
        return None
    value = os.environ.get(name)
    return value or None
