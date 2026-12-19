"""急停开关：云笔记里存在 `c/stop` 这条笔记时，切到「停止挡位」。

为什么放在云端而不是本地：定时任务无人值守，出问题时最方便的操作是在手机上
把那条例行/写歪的源笔记旁边新建一条名为 `stop` 的笔记 —— 不需要登录服务器。

行为约定：

* **触发**：每次运行开始时（以及每条源笔记之前）检查 `stop_path` 目录下有没有
  名为 `stop_name` 的笔记。找到就写一个本地标记文件，本轮立刻结束，不调模型、
  不上传、不改状态库。
* **保持**：标记存在期间，**一个网络请求都不发**——`run` 在登录之前看到标记就直接
  退出（`preflight`）。定时器照常唤醒，但只读本地文件。
* **解除**：必须手动，两种方式：
  - `zy-note-sync run ... --resume`（清标记，本次继续跑，并重新检查云端是否还停着）
  - `deploy/bootstrap.sh configure --schedule 10m`（切挡位时会清标记）
  删掉云端那条 `stop` 笔记**不会**自动解除——因为急停期不发请求，程序看不到云端变化。
* 想彻底不再唤醒（连检查都不做），用 `deploy/bootstrap.sh configure --schedule stop`
  停掉 timer。

标记文件与状态库放在一起（默认 `~/.zhongyu-note-sync/stop`），内容是 JSON，
记录触发时间与命中的笔记 id，便于事后追溯。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from .clock import service_now
from .models import Note

DEFAULT_STOP_PATH = "c"
DEFAULT_STOP_NAME = "stop"
FLAG_NAME = "stop"


class StopCheckError(RuntimeError):
    """急停检查本身失败（例如配置的目录不存在）。"""


class StopRequested(RuntimeError):
    """跑批途中发现急停开关被打开：立刻收尾，不再处理后续笔记。"""


def flag_path(state_path: Path) -> Path:
    """标记文件：与状态库同目录下的 `stop`。"""
    return Path(state_path).expanduser().parent / FLAG_NAME


def read_flag(state_path: Path) -> dict | None:
    path = flag_path(state_path)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"triggeredAt": "", "noteId": "", "noteName": DEFAULT_STOP_NAME}
    return payload if isinstance(payload, dict) else None


def write_flag(state_path: Path, *, note: Note | None = None, where: str = "") -> Path:
    path = flag_path(state_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "triggeredAt": service_now().strftime("%Y-%m-%d %H:%M:%S"),
        "noteId": note.file_id if note else "",
        "noteName": note.file_name if note else DEFAULT_STOP_NAME,
        "where": where,
        "reason": "云端存在 stop 笔记",
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:  # 仅本机可读
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def clear_flag(state_path: Path) -> bool:
    path = flag_path(state_path)
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False


def find_stop_note(notes: list[Note], stop_name: str = DEFAULT_STOP_NAME) -> Note | None:
    """文件名等于 stop_name（忽略大小写与首尾空白）的笔记。"""
    wanted = stop_name.strip().casefold()
    for note in notes:
        if note.file_name.strip().casefold() == wanted:
            return note
    return None


def preflight(
    state_path: Path, *, resume: bool = False, ignore: bool = False
) -> tuple[str, str]:
    """进程启动时**不联网**的前置判断。

    返回 `(action, message)`：

    * ``"run"``    —— 本地没有锁，可以继续（随后才登录联网）；
    * ``"locked"`` —— 处于急停：调用方必须立刻退出，**不得发送任何请求**。
    """
    if ignore:
        return "run", ""

    flag = read_flag(state_path)
    if flag is None:
        return "run", ""

    if resume:
        clear_flag(state_path)
        return (
            "run",
            f"已手动解除本地急停标记（--resume；触发于 {flag.get('triggeredAt', '未知时间')}）",
        )

    when = flag.get("triggeredAt", "未知时间")
    return (
        "locked",
        f"本地急停锁定中（自 {when}），本轮不发送任何请求。\n"
        f"        解除：zy-note-sync run ... --resume，或 ./deploy/bootstrap.sh configure --schedule 10m",
    )


def detect(client, stop_path: str = DEFAULT_STOP_PATH, stop_name: str = DEFAULT_STOP_NAME) -> Note | None:
    """在云端 stop_path 目录下找 stop 笔记；目录不存在时抛 StopCheckError。"""
    try:
        folder_id = client.resolve_folder(stop_path)
    except Exception as exc:  # noqa: BLE001 - 上层统一转成可读错误
        raise StopCheckError(f"急停目录 {stop_path} 无法定位：{exc}") from exc
    return find_stop_note(client.list_children(folder_id), stop_name)


def decide(
    client,
    state_path: Path,
    *,
    stop_path: str = DEFAULT_STOP_PATH,
    stop_name: str = DEFAULT_STOP_NAME,
    resume: bool = False,
) -> tuple[str, str]:
    """决定本轮该干什么。

    返回 `(action, message)`：

    * ``"run"``   —— 正常干活；
    * ``"resumed"``—— 刚解除急停（标记已清），本轮继续跑；
    * ``"paused"`` —— 仍处于急停，直接结束本轮（不调模型）；
    * ``"stopped"``—— 刚被急停（已写标记），本轮结束。
    """
    flagged = read_flag(state_path) is not None

    try:
        note = detect(client, stop_path, stop_name)
    except StopCheckError as exc:
        if flagged:
            return "paused", f"急停标记仍在（检查失败：{exc}）；先手动解除：run --resume"
        return "run", f"跳过急停检查：{exc}"

    if note is not None:
        if flagged:
            previous = read_flag(state_path) or {}
            return (
                "paused",
                f"急停中：{stop_path}/{stop_name} 仍然存在"
                f"（自 {previous.get('triggeredAt', '未知时间')} 起）；"
                "删掉该笔记后下次运行自动恢复",
            )
        write_flag(state_path, note=note, where=f"{stop_path}/{stop_name}")
        return (
            "stopped",
            f"检测到 {stop_path}/{stop_name}「{note.file_name}」，已切到停止挡位；"
            f"删掉这条笔记后下次运行自动恢复",
        )

    return "run", ""
