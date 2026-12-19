"""默认运行任务配置（systemd 定时器里无参数 `zy-note-sync run` 读的就是它）。

bootstrap 只管环境和定时；"跑什么"（账号、源/目标目录、正则、每轮页数）存在这里，
由 `zy-note-sync task set` 写入，`zy-note-sync run` 不带任务参数时读取。

字段：
    school / username  官方账号（与 setup 保存的凭据键一致）
    source / target    源目录 / 目标目录（完整路径，如 c/i、c/o）
    pattern            匹配源笔记名的正则（默认 ".*"）
    max_pages          每轮最多新处理多少页（0 = 不限）
    settle_seconds     源笔记最近修改后等待多少秒才处理（0 = 关闭；默认 120）
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from .client import CloudNotesError

DEFAULT_TASK_CONFIG = Path.home() / ".zhongyu-note-sync" / "task.json"
DEFAULT_SETTLE_SECONDS = 120
_FORMAT = "zhongyu-task"
_VERSION = 1


@dataclass(frozen=True)
class TaskConfig:
    school: str
    username: str
    source: str
    target: str
    pattern: str = ".*"
    max_pages: int = 10
    settle_seconds: int = DEFAULT_SETTLE_SECONDS

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def config_path(path: Path | None = None) -> Path:
    return Path(path).expanduser() if path else DEFAULT_TASK_CONFIG


def validate_task(data: dict[str, object]) -> TaskConfig:
    """把 JSON 字典校验成 TaskConfig；缺字段/非法值给出可读错误。"""
    values: dict[str, object] = {}
    for name in ("school", "username", "source", "target"):
        value = str(data.get(name) or "").strip()
        if not value:
            raise CloudNotesError(f"任务配置缺少 {name}（用 zy-note-sync task set 重新设置）")
        values[name] = value

    pattern = str(data.get("pattern") or ".*").strip() or ".*"
    try:
        re.compile(pattern)
    except re.error as exc:
        raise CloudNotesError(f"任务配置的 pattern 不是合法正则：{exc}") from exc

    raw_pages = data.get("max_pages", 10)
    try:
        max_pages = int(raw_pages)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise CloudNotesError("任务配置的 max_pages 必须是整数") from exc
    if max_pages < 0:
        raise CloudNotesError("任务配置的 max_pages 不能为负数（0 表示不限）")

    raw_settle = data.get("settle_seconds", DEFAULT_SETTLE_SECONDS)
    try:
        settle_seconds = int(raw_settle)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise CloudNotesError("任务配置的 settle_seconds 必须是整数") from exc
    if settle_seconds < 0:
        raise CloudNotesError("任务配置的 settle_seconds 不能为负数（0 表示关闭）")

    return TaskConfig(
        school=str(values["school"]),
        username=str(values["username"]),
        source=str(values["source"]),
        target=str(values["target"]),
        pattern=pattern,
        max_pages=max_pages,
        settle_seconds=settle_seconds,
    )


def save_task(config: TaskConfig, path: Path | None = None) -> Path:
    """原子写入任务配置（权限 600；不含密码，但含账号与目录结构）。"""
    destination = config_path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    payload = {"format": _FORMAT, "version": _VERSION, **config.to_dict()}
    temporary: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=destination.parent, prefix=".task-", delete=False
        ) as handle:
            temporary = handle.name
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, destination)
        temporary = None
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)
    return destination


def load_task(path: Path | None = None) -> TaskConfig:
    source = config_path(path)
    if not source.is_file():
        raise CloudNotesError(
            f"尚未配置任务：找不到 {source}\n"
            "  先执行：zy-note-sync task set --school <学校> --username <账号> "
            "--source <源目录> --target <目标目录> --pattern \".*\""
        )
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CloudNotesError(f"任务配置无法读取：{source}（{exc}）") from exc
    if not isinstance(data, dict):
        raise CloudNotesError(f"任务配置格式不对：{source}（应为 JSON 对象）")
    return validate_task(data)


def clear_task(path: Path | None = None) -> bool:
    source = config_path(path)
    try:
        source.unlink()
        return True
    except FileNotFoundError:
        return False


def with_max_pages(config: TaskConfig, max_pages: int | None) -> TaskConfig:
    return config if max_pages is None else replace(config, max_pages=max_pages)


def with_run_overrides(
    config: TaskConfig,
    *,
    max_pages: int | None = None,
    settle_seconds: int | None = None,
) -> TaskConfig:
    changes: dict[str, int] = {}
    if max_pages is not None:
        changes["max_pages"] = max_pages
    if settle_seconds is not None:
        changes["settle_seconds"] = settle_seconds
    return replace(config, **changes) if changes else config
