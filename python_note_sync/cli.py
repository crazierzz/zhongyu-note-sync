from __future__ import annotations

import argparse
import getpass
import json
import logging
import sys
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from . import secrets
from . import stop_switch

from .ai_provider import (
    AIProviderRegistry,
    DEFAULT_AI_CONFIG,
    DEFAULT_CONTEXT_WINDOW_TOKENS,
    DEFAULT_MAX_OUTPUT_TOKENS,
    DEFAULT_REASONING_EFFORT,
    REASONING_EFFORTS,
)
from .client import CloudNotesClient, CloudNotesError
from .db_tools import (
    StateDatabaseError,
    describe_database,
    format_database,
    format_sql_result,
    local_iso,
    run_sql,
)
from .runner import (
    build_resource_report,
    format_resource_report,
    mark_pages_seen,
    run_sync,
)
from .state import SyncState
from .task_config import (
    DEFAULT_SETTLE_SECONDS,
    DEFAULT_TASK_CONFIG,
    TaskConfig,
    clear_task,
    load_task,
    save_task,
    with_run_overrides,
)
from .token_store import SERVICE_NAME, TokenStore

DEFAULT_STATE = Path.home() / ".zhongyu-note-sync" / "state.sqlite3"
_UNFINISHED = ("pending_ai", "pending_upload")


class _DefaultValueFormatter(argparse.HelpFormatter):
    """在 -h 输出里补上参数的默认值；开关型、必填与空默认值不显示。"""

    @staticmethod
    def _suffix(action: argparse.Action) -> str:
        if action.required or "%(default)" in (action.help or ""):
            return ""
        default = action.default
        if default is None or default is False or default is argparse.SUPPRESS:
            return ""
        if isinstance(default, (str, list, tuple, dict, set)) and not default:
            return ""
        return f"（默认 {default}）"

    def _get_help_string(self, action: argparse.Action) -> str:
        help_text = (action.help or "").strip()
        suffix = self._suffix(action)
        if not suffix:
            return action.help or ""
        return f"{help_text}{suffix}" if help_text else suffix

    def _format_action(self, action: argparse.Action) -> str:
        return super()._format_action(action)


class _Parser(argparse.ArgumentParser):
    """让主命令与所有子命令的帮助统一使用带默认值的格式。"""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("formatter_class", _DefaultValueFormatter)
        super().__init__(*args, **kwargs)


def _credential_key(school: str, username: str) -> str:
    return f"{school.strip()}|{username.strip()}"


def _trace_printer() -> Callable[[str], None]:
    def emit(message: str) -> None:
        # 走 stderr，保证 --json 输出仍是合法 JSON。
        print(f"[trace] {message}", file=sys.stderr, flush=True)

    return emit


def _local_iso(value: str) -> str:
    """Render a stored UTC timestamp in the current local time zone."""
    return local_iso(value)


def _status_report(path: Path, account: str | None, note_id: str | None) -> dict:
    state = SyncState(path, read_only=True)
    try:
        notes = state.inspect_notes()
    finally:
        state.close()
    if account:
        needle = account.lower()
        notes = [note for note in notes if needle in note["accountKey"].lower()]
    if note_id:
        needle = note_id.lower()
        notes = [note for note in notes if needle in note["sourceFileId"].lower()]
    for note in notes:
        note["createdAt"] = _local_iso(note["createdAt"])
        for page in note["pages"]:
            page["createdAt"] = _local_iso(page["createdAt"])
            page["updatedAt"] = _local_iso(page["updatedAt"])
    pages = [page for note in notes for page in note["pages"]]
    return {
        "stateFile": str(path),
        "stateFileExists": path.exists(),
        "timeZone": str(datetime.now().astimezone().tzinfo),
        "noteCount": len(notes),
        "pageCount": len(pages),
        "unfinishedCount": sum(
            1 for page in pages if page["status"] in _UNFINISHED
        ),
        "notes": notes,
    }


def _short_time(value: str) -> str:
    return value[:19].replace("T", " ")


def _format_status(report: dict) -> str:
    lines = [
        f"状态库：{report['stateFile']}"
        f"（{'存在' if report['stateFileExists'] else '不存在，视为尚无状态'}）",
        f"源笔记 {report['noteCount']} 条，页面 {report['pageCount']} 条，"
        f"未完成 {report['unfinishedCount']} 条，时间为 {report['timeZone']}",
    ]
    if not report["notes"]:
        lines.append("")
        lines.append("没有匹配的已登记源笔记；下一次 run 会处理所有匹配页面。")
        return "\n".join(lines)
    for note in report["notes"]:
        counts = "、".join(
            f"{status}={count}" for status, count in sorted(note["counts"].items())
        )
        lines.append("")
        lines.append(
            f"账号 {note['accountKey']} → 源笔记 {note['sourceFileId']} "
            f"→ 目标 {note['targetFolderId']}"
            f"（建立于 {_short_time(note['createdAt'])}）"
        )
        lines.append(f"  页面状态：{counts or '（无页面）'}")
        for page in note["pages"]:
            details = []
            if page["modelRef"]:
                details.append(f"模型={page['modelRef']}")
            if page["hasImage"]:
                details.append("含图")
            if page["outputName"]:
                details.append(f"输出={page['outputName']}")
            if page["outputFileId"]:
                details.append(f"id={page['outputFileId']}")
            if page["error"]:
                details.append(f"错误={page['error']}")
            details.append(f"更新于 {_short_time(page['updatedAt'])}")
            lines.append(
                f"  第{page['pageIndex'] + 1}页  {page['status']:<14} "
                + "  ".join(details)
            )
    return "\n".join(lines)


def _add_task_subcommand(subparsers) -> None:
    task = subparsers.add_parser(
        "task", help="配置默认运行任务（定时触发的 `run` 不带参数时读取它）"
    )
    task_sub = task.add_subparsers(
        dest="task_command", required=True, parser_class=_Parser
    )

    task_set = task_sub.add_parser("set", help="写入任务配置（账号、源/目标目录、正则、每轮页数、静默期）")
    task_set.add_argument("--school", required=True, help="学校代码")
    task_set.add_argument("--username", required=True, help="官方账号")
    task_set.add_argument("--source", required=True, help="源目录完整路径，例如 c/i")
    task_set.add_argument("--target", required=True, help="回复笔记的目标目录，例如 c/o")
    task_set.add_argument("--pattern", default=".*", help="用于匹配源笔记名的 Python 正则表达式")
    task_set.add_argument(
        "--max-pages", type=int, default=10, metavar="N",
        help="本轮最多新处理多少页（0 表示不限）",
    )
    task_set.add_argument(
        "--settle-seconds", type=int, default=DEFAULT_SETTLE_SECONDS, metavar="秒",
        help="源笔记最近修改后等待多少秒才处理（0 表示关闭）",
    )
    task_set.add_argument(
        "--config", type=Path, default=DEFAULT_TASK_CONFIG, help="任务配置文件"
    )

    task_show = task_sub.add_parser("show", help="查看当前任务配置")
    task_show.add_argument(
        "--config", type=Path, default=DEFAULT_TASK_CONFIG, help="任务配置文件"
    )
    task_show.add_argument("--json", action="store_true", help="输出 JSON")

    task_clear = task_sub.add_parser("clear", help="删除任务配置")
    task_clear.add_argument(
        "--config", type=Path, default=DEFAULT_TASK_CONFIG, help="任务配置文件"
    )


def _run_task_command(args: argparse.Namespace) -> None:
    if args.task_command == "set":
        config = TaskConfig(
            school=args.school.strip(),
            username=args.username.strip(),
            source=args.source.strip(),
            target=args.target.strip(),
            pattern=args.pattern.strip() or ".*",
            max_pages=args.max_pages,
            settle_seconds=args.settle_seconds,
        )
        if config.max_pages < 0:
            raise SystemExit("[出错] --max-pages 不能为负数；0 表示不限")
        if config.settle_seconds < 0:
            raise SystemExit("[出错] --settle-seconds 不能为负数；0 表示关闭")
        path = save_task(config, args.config)
        print(f"任务配置已保存：{path}")
        print(f"  账号：{config.school} / {config.username}")
        print(f"  源目录：{config.source}")
        print(f"  目标目录：{config.target}")
        print(f"  匹配正则：{config.pattern}")
        print(f"  每轮页数：{config.max_pages if config.max_pages else '不限'}")
        print(
            "  静默期："
            + (f"{config.settle_seconds} 秒" if config.settle_seconds else "关闭")
        )
        return
    if args.task_command == "show":
        try:
            config = load_task(args.config)
        except CloudNotesError as exc:
            print(f"[出错] {exc}", file=sys.stderr)
            raise SystemExit(1)
        payload = {
            "configFile": str(args.config),
            **config.to_dict(),
        }
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"任务配置：{args.config}")
            print(f"  账号：{config.school} / {config.username}")
            print(f"  源目录：{config.source}")
            print(f"  目标目录：{config.target}")
            print(f"  匹配正则：{config.pattern}")
            print(f"  每轮页数：{config.max_pages if config.max_pages else '不限'}")
            print(
                "  静默期："
                + (f"{config.settle_seconds} 秒" if config.settle_seconds else "关闭")
            )
        return
    removed = clear_task(args.config)
    print(f"已删除任务配置：{args.config}" if removed else f"任务配置不存在：{args.config}")


def _add_provider_subcommand(subparsers) -> None:
    providers = subparsers.add_parser("ai-provider", help="管理 AI provider 与模型假名")
    actions = providers.add_subparsers(dest="provider_action", required=True)

    add = actions.add_parser("add-provider", help="添加 provider（地址与 API key）")
    add.add_argument("--id", required=True, help="provider ID，例如 deepseek")
    add.add_argument("--base-url", required=True, help="HTTPS OpenAI 兼容 API base URL")
    add.add_argument(
        "--config", type=Path, default=DEFAULT_AI_CONFIG, help="provider 配置文件"
    )

    set_alias = actions.add_parser(
        "set-alias", help="新增或修改假名（假名 = provider + 模型 + 思考强度）"
    )
    set_alias.add_argument("alias", help="假名，例如 快 / 深")
    set_alias.add_argument("--provider", required=True, help="已存在的 provider ID")
    set_alias.add_argument("--model", required=True, help="该 provider 的模型 ID")
    set_alias.add_argument(
        "--effort", default=DEFAULT_REASONING_EFFORT, choices=list(REASONING_EFFORTS),
        help="该假名的思考强度",
    )
    set_alias.add_argument(
        "--context-window-tokens", type=int, default=DEFAULT_CONTEXT_WINDOW_TOKENS,
        help="上下文窗口 token 数（须与模型真实窗口一致）",
    )
    set_alias.add_argument(
        "--max-output-tokens", type=int, default=DEFAULT_MAX_OUTPUT_TOKENS,
        help="单次回复的 max_tokens；默认不发送（用 provider 默认，DeepSeek 思考模式 64K）",
    )
    set_alias.add_argument("--default", action="store_true", help="同时设为默认假名")
    set_alias.add_argument(
        "--config", type=Path, default=DEFAULT_AI_CONFIG, help="provider 配置文件"
    )

    list_alias = actions.add_parser("list-alias", help="列出全部假名")
    list_alias.add_argument("--json", action="store_true", help="输出 JSON")
    list_alias.add_argument(
        "--config", type=Path, default=DEFAULT_AI_CONFIG, help="provider 配置文件"
    )

    remove_alias = actions.add_parser("remove-alias", help="删除假名")
    remove_alias.add_argument("alias", help="要删除的假名")
    remove_alias.add_argument(
        "--config", type=Path, default=DEFAULT_AI_CONFIG, help="provider 配置文件"
    )

    set_default = actions.add_parser("set-default", help="设置默认假名")
    set_default.add_argument("--alias", required=True, help="已存在的假名")
    set_default.add_argument(
        "--config", type=Path, default=DEFAULT_AI_CONFIG, help="provider 配置文件"
    )

    list_command = actions.add_parser("list", help="列出 provider 与假名（不显示密钥）")
    list_command.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    list_command.add_argument(
        "--config", type=Path, default=DEFAULT_AI_CONFIG, help="provider 配置文件"
    )

    remove = actions.add_parser("remove-provider", help="删除 provider 及其假名与密钥")
    remove.add_argument("--id", required=True, help="provider ID")
    remove.add_argument(
        "--config", type=Path, default=DEFAULT_AI_CONFIG, help="provider 配置文件"
    )

    set_key = actions.add_parser("set-key", help="更新某个 provider 的 API key")
    set_key.add_argument("--id", required=True, help="provider ID")
    set_key.add_argument(
        "--config", type=Path, default=DEFAULT_AI_CONFIG, help="provider 配置文件"
    )


def _display_width(text: str) -> int:
    """终端显示宽度：中日韩全角字符按 2 列算。"""
    width = 0
    for char in text:
        width += 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
    return width


def _pad(text: str, width: int) -> str:
    return text + " " * max(0, width - _display_width(text))


def _format_provider_table(registry: AIProviderRegistry) -> str:
    public = registry.list_public()
    lines = [f"默认假名      {public['defaultAlias'] or '（未设置）'}", ""]
    if not public["providers"]:
        lines.append("还没有 provider：zy-note-sync ai-provider add-provider --id ... --base-url ...")
        return "\n".join(lines)

    keys = {p["id"]: p["apiKeyConfigured"] for p in public["providers"]}
    rows = [
        (item["alias"], f"{item['provider']}/{item['model']}",
         item["reasoningEffort"], item["isDefault"], item["provider"])
        for item in public["aliases"]
    ]
    if not rows:
        lines.append("  （还没有假名：ai-provider set-alias 快 --provider <id> --model <模型ID>）")
    else:
        headers = ("假名", "provider/模型", "思考强度")
        widths = [
            max([_display_width(headers[0])] + [_display_width(r[0]) for r in rows]),
            max([_display_width(headers[1])] + [_display_width(r[1]) for r in rows]),
            max([_display_width(headers[2])] + [_display_width(r[2]) for r in rows]),
        ]
        lines.append(
            "  " + "  ".join(_pad(h, w) for h, w in zip(headers, widths)) + "  默认"
        )
        for alias, target, effort, is_default, provider_id in rows:
            line = "  " + "  ".join(
                _pad(value, width)
                for value, width in zip((alias, target, effort), widths)
            )
            line += "← 当前" if is_default else ""
            if not keys.get(provider_id, False):
                line += "  ⚠ 缺少密钥"
            lines.append(line.rstrip())

    lines.append("")
    for provider in public["providers"]:
        state = "密钥已配置" if provider["apiKeyConfigured"] else "⚠ 缺少密钥"
        lines.append(f"[{provider['id']}] {provider['baseUrl']} · {state}")
    return "\n".join(lines).rstrip()


def _configure_ai_provider(args: argparse.Namespace) -> None:
    registry = AIProviderRegistry(args.config)
    if registry.needs_save:
        print(
            "提示：检测到旧版本配置，已按 v2 读取；下次修改"
            "（add-provider/set-alias/set-default/remove-provider 等）时自动写回新格式。",
            file=sys.stderr,
        )

    if args.provider_action == "list":
        print(
            json.dumps(registry.list_public(), ensure_ascii=False, indent=2)
            if getattr(args, "json", False)
            else _format_provider_table(registry)
        )
        return

    if args.provider_action == "set-default":
        print(f"默认假名已设为 {registry.set_default(args.alias)}")
        return

    if args.provider_action == "remove-provider":
        registry.remove_provider(args.id)
        print(f"已删除 provider {args.id}（含其假名与凭据库中的密钥）")
        return

    if args.provider_action == "set-key":
        api_key = getpass.getpass(f"{args.id} API key（不会回显）: ")
        registry.set_api_key(args.id, api_key)
        print(f"{args.id} 的 API key 已更新")
        return

    if args.provider_action == "list-alias":
        items = registry.list_public()["aliases"]
        if args.json:
            print(json.dumps(
                {item["alias"]: {
                    "provider": item["provider"],
                    "model": item["model"],
                    "reasoning_effort": item["reasoningEffort"],
                    "is_default": item["isDefault"],
                } for item in items},
                ensure_ascii=False, indent=2,
            ))
        else:
            print("\n".join(
                f"{item['alias']:<10} {item['provider']}/{item['model']}  "
                f"思考={item['reasoningEffort']}"
                + ("  ← 默认" if item["isDefault"] else "")
                for item in items
            ) or "（还没有假名）")
        return

    if args.provider_action == "remove-alias":
        registry.remove_alias(args.alias)
        print(f"已删除假名 {args.alias}")
        return

    if args.provider_action == "set-alias":
        entry = registry.add_alias(
            args.alias,
            provider_id=args.provider,
            model_id=args.model,
            reasoning_effort=args.effort,
            context_window_tokens=args.context_window_tokens,
            max_output_tokens=args.max_output_tokens,
            make_default=args.default,
        )
        print(f"假名 {entry.alias} → {entry.describe()}")
        return

    api_key = getpass.getpass(f"{args.id} API key（不会回显）: ")
    if not api_key:
        raise SystemExit("API key 不能为空")
    created = registry.add_provider(args.id, args.base_url, api_key)
    print(
        f"Provider {args.id} "
        + ("已添加" if created else "已更新（地址与密钥）")
        + "，密钥存入 Windows Credential Manager。"
    )
    if not registry.aliases:
        print(
            "下一步：用 set-alias 配置模型，例如\n"
            f"  zy-note-sync ai-provider set-alias 快 --provider {args.id} "
            "--model <模型ID> --default"
        )


def _build_parser() -> _Parser:
    parser = _Parser(prog="zy-note-sync")
    subparsers = parser.add_subparsers(
        dest="command", required=True, parser_class=_Parser
    )
    setup = subparsers.add_parser("setup", help="安全保存云笔记账号凭据")
    setup.add_argument("--school", required=True, help="学校代码")
    setup.add_argument("--username", required=True, help="官方账号")
    _add_task_subcommand(subparsers)
    _add_provider_subcommand(subparsers)

    run = subparsers.add_parser(
        "run",
        help="扫描新页面并逐页进行 AI 对话（不给任务参数时读取 task set 保存的配置）",
    )
    run.add_argument("--school", help="学校代码（省略则用 task set 保存的配置）")
    run.add_argument("--username", help="官方账号（省略则用 task set 保存的配置）")
    run.add_argument("--source", help="源目录完整路径，例如 学科/数学")
    run.add_argument("--target", help="回复笔记的目标目录")
    run.add_argument("--pattern", help="用于匹配源笔记名的 Python 正则表达式")
    run.add_argument(
        "--task-config",
        type=Path,
        default=DEFAULT_TASK_CONFIG,
        help="任务配置文件（默认 ~/.zhongyu-note-sync/task.json）",
    )
    run.add_argument("--state", type=Path, default=DEFAULT_STATE, help="本地状态库路径")
    run.add_argument(
        "--ai-config", type=Path, default=DEFAULT_AI_CONFIG, help="provider 配置文件"
    )
    run.add_argument("--login-check", action="store_true", help="仅验证官方登录")
    run.add_argument(
        "--stop-path",
        default=stop_switch.DEFAULT_STOP_PATH,
        metavar="目录",
        help="急停开关所在目录（默认 c；该目录下出现名为 stop 的笔记即停止）",
    )
    run.add_argument(
        "--stop-name",
        default=stop_switch.DEFAULT_STOP_NAME,
        metavar="名字",
        help="急停笔记名（默认 stop，忽略大小写）",
    )
    run.add_argument(
        "--no-stop-check",
        action="store_true",
        help="跳过急停检查（仅用于调试；定时任务不要关）",
    )
    run.add_argument(
        "--resume",
        action="store_true",
        help="强制解除本地急停标记，本轮照常运行",
    )
    run.add_argument(
        "--max-pages",
        type=int,
        default=None,
        metavar="N",
        help="本轮最多新处理多少页（跨所有匹配笔记共享；0 表示不限；默认取任务配置里的值）",
    )
    run.add_argument(
        "--settle-seconds",
        type=int,
        default=None,
        metavar="秒",
        help="源笔记最近修改后等待多少秒才处理（0 表示关闭；默认取任务配置里的值）",
    )
    run.add_argument(
        "--request-delay",
        type=float,
        default=0.0,
        metavar="秒",
        help="每个 API 请求前随机等待 0.5~N 秒（默认 0：不延迟）",
    )
    run.add_argument(
        "--trace",
        action="store_true",
        help="逐步输出每个步骤的状态（会话、新页码、模型、AI 调用、渲染、上传）",
    )

    status = subparsers.add_parser("status", help="离线查看本地任务状态（只读，不联网）")
    status.add_argument("--state", type=Path, default=DEFAULT_STATE, help="本地状态库路径")
    status.add_argument("--account", help="仅显示 account_key 包含该子串的账号")
    status.add_argument("--note-id", help="仅显示源笔记 id 包含该子串的笔记")
    status.add_argument("--json", action="store_true", help="输出 JSON")
    status.add_argument(
        "--sql",
        metavar="SQL",
        help="手动执行 SQL（默认只读，多条用分号分隔）；与 --tables 可叠加使用",
    )
    status.add_argument(
        "--allow-write",
        action="store_true",
        help="仅与 --sql 联用：允许 SQL 真正修改状态库",
    )
    status.add_argument(
        "--tables",
        action="store_true",
        help="打印每张表的结构、行数与前 20 行",
    )
    status.add_argument(
        "--rows",
        type=int,
        default=20,
        metavar="N",
        help="--tables 每张表显示的行数（0 表示只看结构）",
    )

    maintenance = status.add_mutually_exclusive_group()
    maintenance.add_argument(
        "--clear", action="store_true",
        help="清空全部状态（两表一起删；需 --yes，或先 --dry-run）",
    )
    maintenance.add_argument(
        "--remove-source", metavar="ID",
        help="删除某个源笔记（id 子串）的全部状态",
    )
    maintenance.add_argument(
        "--remove-target", metavar="ID",
        help="删除绑定到某个目标目录（id 子串）的所有源笔记状态",
    )
    status.add_argument(
        "--purge-media", action="store_true",
        help="与维护动作联用：一并删除 conversation-media 里缓存的页面图",
    )
    status.add_argument(
        "--yes", action="store_true", help="与 --clear 联用：确认执行"
    )
    status.add_argument(
        "--dry-run", action="store_true",
        help="与维护动作联用：只统计，不修改",
    )

    mark_seen = subparsers.add_parser(
        "mark-seen",
        help="把匹配笔记现有页面标记为已处理（不调用 AI），用于升级后跳过历史页",
    )
    mark_seen.add_argument("--school", required=True)
    mark_seen.add_argument("--username", required=True)
    mark_seen.add_argument("--source", required=True, help="源目录完整路径")
    mark_seen.add_argument(
        "--target",
        help="目标目录；省略时沿用该源笔记已绑定的目标目录",
    )
    mark_seen.add_argument("--pattern", required=True, help="匹配源笔记名的正则")
    mark_seen.add_argument(
        "--state", type=Path, default=DEFAULT_STATE, help="本地状态库路径"
    )
    mark_seen.add_argument("--dry-run", action="store_true", help="只预览，不写状态库")
    mark_seen.add_argument("--trace", action="store_true", help="逐步输出标记过程")

    resources = subparsers.add_parser(
        "resources",
        help="只读列出匹配笔记的全部资源及其 OSS object key",
    )
    resources.add_argument("--school", required=True)
    resources.add_argument("--username", required=True)
    resources.add_argument(
        "--source",
        help="源目录完整路径，例如 学科/数学；省略时在全部笔记中查找",
    )
    resources.add_argument(
        "--pattern",
        default="",
        help="用于匹配源笔记名的 Python 正则表达式；省略时匹配全部笔记",
    )
    resources.add_argument(
        "--note-id",
        help="仅保留 fileId 包含该子串的笔记",
    )
    resources.add_argument("--json", action="store_true", help="输出 JSON")
    resources.add_argument(
        "--trace",
        action="store_true",
        help="逐步输出目录解析与资源读取进度（写入标准错误）",
    )

    return parser


def _handle_status(args: argparse.Namespace, parser: _Parser) -> None:
    maintenance = args.clear or args.remove_source or args.remove_target
    if maintenance and (args.sql or args.tables):
        parser.error("--clear/--remove-source/--remove-target 不能与 --sql/--tables 混用")
    if maintenance and (args.account or args.note_id):
        parser.error("维护动作不接受 --account/--note-id")
    if (args.purge_media or args.dry_run or args.yes) and not maintenance:
        parser.error("--purge-media/--dry-run/--yes 只能与维护动作一起使用")
    if args.yes and not args.clear:
        parser.error("--yes 只能与 --clear 一起使用")
    if args.allow_write and not args.sql:
        parser.error("--allow-write 只能与 --sql 一起使用")
    if args.rows < 0:
        parser.error("--rows 不能为负数；0 表示只显示结构")
    if (args.account or args.note_id) and (args.sql or args.tables):
        parser.error("--account/--note-id 只能用于默认的任务状态视图")
    if args.clear or args.remove_source or args.remove_target:
        _run_status_maintenance(args)
        return
    sql_failed = False
    try:
        if args.sql:
            result = run_sql(
                args.state, args.sql, allow_write=args.allow_write
            )
            print(
                json.dumps(result, ensure_ascii=False, indent=2)
                if args.json
                else format_sql_result(result)
            )
            sql_failed = not result["ok"]
        if args.tables:
            description = describe_database(args.state, row_limit=args.rows)
            print(
                json.dumps(description, ensure_ascii=False, indent=2)
                if args.json
                else format_database(description)
            )
        if not args.sql and not args.tables:
            report = _status_report(args.state, args.account, args.note_id)
            print(
                json.dumps(report, ensure_ascii=False, indent=2)
                if args.json
                else _format_status(report)
            )
    except StateDatabaseError as exc:
        print(f"[出错] {exc}", file=sys.stderr)
        raise SystemExit(1)
    if sql_failed:
        raise SystemExit(1)
    return


def _resolve_run_args(args: argparse.Namespace, parser: _Parser) -> None:
    if args.max_pages is not None and args.max_pages < 0:
        parser.error("--max-pages 不能为负数；0 表示不限")
    if args.settle_seconds is not None and args.settle_seconds < 0:
        parser.error("--settle-seconds 不能为负数；0 表示关闭")
    if args.request_delay < 0:
        parser.error("--request-delay 不能为负数")
    if args.login_check:
        # 只验证登录：只需要账号（显式给出就用，否则读任务配置）
        if not (args.school and args.username):
            try:
                task = load_task(args.task_config)
            except CloudNotesError as exc:
                print(f"[出错] {exc}", file=sys.stderr)
                raise SystemExit(2)
            args.school = args.school or task.school
            args.username = args.username or task.username
    else:
        explicit = [args.school, args.username, args.source, args.target, args.pattern]
        if any(value is not None for value in explicit):
            if not all(value is not None and str(value).strip() for value in explicit):
                parser.error(
                    "run 要么全部给出 --school/--username/--source/--target/--pattern，"
                    "要么全部省略（使用 task set 保存的任务配置）"
                )
            resolved = TaskConfig(
                school=str(args.school),
                username=str(args.username),
                source=str(args.source),
                target=str(args.target),
                pattern=str(args.pattern),
                max_pages=args.max_pages if args.max_pages is not None else 10,
                settle_seconds=(
                    args.settle_seconds
                    if args.settle_seconds is not None
                    else DEFAULT_SETTLE_SECONDS
                ),
            )
        else:
            try:
                resolved = with_run_overrides(
                    load_task(args.task_config),
                    max_pages=args.max_pages,
                    settle_seconds=args.settle_seconds,
                )
            except CloudNotesError as exc:
                print(f"[出错] {exc}", file=sys.stderr)
                raise SystemExit(2)
        args.school = resolved.school
        args.username = resolved.username
        args.source = resolved.source
        args.target = resolved.target
        args.pattern = resolved.pattern
        args.max_pages = resolved.max_pages
        args.settle_seconds = resolved.settle_seconds


def main() -> None:
    parser = _build_parser()
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    if args.command == "task":
        _run_task_command(args)
        return
    if args.command == "ai-provider":
        _configure_ai_provider(args)
        return

    if args.command == "status":
        _handle_status(args, parser)
        return

    if args.command == "run":
        _resolve_run_args(args, parser)

    if args.command == "resources" and not (args.source or args.note_id):
        parser.error("resources 至少需要 --source 或 --note-id")

    # ---- 急停锁：必须在任何网络请求之前判断 ----
    if args.command == "run":
        action, message = stop_switch.preflight(
            args.state,
            resume=args.resume,
            ignore=args.no_stop_check,
        )
        if action == "locked":
            print(f"[急停] {message}")
            print("本轮完成：已上传 0 轮，失败 0（急停锁定，未发送任何请求）")
            return
        if message:
            print(f"[急停] {message}")

    key = _credential_key(args.school, args.username)
    token_store = TokenStore(key)
    if args.command == "setup":
        password = getpass.getpass("官方账号密码（不会回显）: ")
        if not password:
            parser.error("密码不能为空")
        secrets.set(SERVICE_NAME, key, password)
        token_store.clear()
        print(f"云笔记凭据已保存：{secrets.describe()}")
        return

    password = secrets.get(SERVICE_NAME, key)
    if not password:
        parser.error("凭据里没有此账号的密码；先运行 setup 命令（或检查 ZY_NOTE_SYNC_* 环境变量）。")
    # 请求间隔由显式参数控制：默认 0（不延迟）；给了 N 则每个 API 请求前随机等 0.5~N 秒。
    # bootstrap 配定时时会把选好的值写成 `--request-delay N`。
    request_delay = float(getattr(args, "request_delay", 0) or 0)

    with CloudNotesClient(
        args.school,
        args.username,
        password,
        token_store=token_store,
        request_delay=(0.5, request_delay) if request_delay > 0 else None,
    ) as client:
        client.login()
        trace = _trace_printer() if args.trace else None
        if args.command == "resources":
            try:
                report = build_resource_report(
                    client,
                    args.source,
                    args.pattern,
                    note_id=args.note_id,
                    trace=trace,
                )
            except CloudNotesError as exc:
                print(f"[出错] {exc}", file=sys.stderr)
                raise SystemExit(1)
            print(
                json.dumps(report, ensure_ascii=False, indent=2)
                if args.json
                else format_resource_report(report)
            )
            return
        if args.command == "mark-seen":
            state = (
                SyncState(args.state, read_only=True)
                if args.dry_run
                else SyncState(args.state)
            )
            try:
                report = mark_pages_seen(
                    client,
                    args.source,
                    args.target,
                    args.pattern,
                    state,
                    dry_run=args.dry_run,
                    trace=trace,
                )
            finally:
                state.close()
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return
        if args.login_check:
            print(
                json.dumps(
                    {
                        "mode": "login-check",
                        "authenticated": True,
                        "schoolCode": args.school,
                        "username": _mask_username(args.username),
                        "apiHost": urlsplit(client.api_base).hostname,
                        "userId": client.user_id,
                        "cloudDataWritten": False,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return

        # ---- 急停开关：c/stop 存在时切到停止挡位，本轮直接结束 ----
        if not args.no_stop_check:
            action, message = stop_switch.decide(
                client,
                args.state,
                stop_path=args.stop_path,
                stop_name=args.stop_name,
            )
            if message:
                print(f"[急停] {message}", file=sys.stderr if action == "paused" else None)
            if action in ("paused", "stopped"):
                print("本轮完成：已上传 0 轮，失败 0（急停挡位）")
                return

        def _stop_check() -> tuple[str, str]:
            return stop_switch.decide(
                client,
                args.state,
                stop_path=args.stop_path,
                stop_name=args.stop_name,
            )

        registry = AIProviderRegistry(args.ai_config)
        state = SyncState(args.state)
        try:
            succeeded, failed = run_sync(
                client=client,
                source_path=args.source,
                target_path=args.target,
                pattern=args.pattern,
                registry=registry,
                state=state,
                max_pages=args.max_pages,
                settle_seconds=args.settle_seconds,
                trace=trace,
                stop_check=None if args.no_stop_check else _stop_check,
            )
        except stop_switch.StopRequested as exc:
            print(f"[急停] {exc}")
            print("本轮被急停中断：已完成的部分已写入状态库，下一轮会继续")
            return
        finally:
            state.close()
    print(f"本轮完成：已上传 {succeeded} 轮，失败 {failed}")
    if failed:
        raise SystemExit(1)


def _run_status_maintenance(args: argparse.Namespace) -> None:
    """`status --clear / --remove-source / --remove-target`：清理状态库。

    与只读视图共享 `status` 命令，但完全离线、不创建状态库、不动云端。
    """
    path: Path = args.state
    if not path.exists():
        print(f"状态库不存在，无需处理：{path}")
        return

    if args.clear and not args.yes and not args.dry_run:
        print(
            "清空状态不可撤销：确认请加 --yes（或先用 --dry-run 看数量）",
            file=sys.stderr,
        )
        raise SystemExit(2)

    action = "clear" if args.clear else (
        "remove-source" if args.remove_source else "remove-target"
    )
    state = SyncState(path)
    try:
        if args.clear:
            result = state.clear_all(
                purge_media=args.purge_media, dry_run=args.dry_run
            )
        elif args.remove_source:
            result = state.remove_source(
                args.remove_source, purge_media=args.purge_media, dry_run=args.dry_run
            )
        else:
            result = state.remove_target(
                args.remove_target, purge_media=args.purge_media, dry_run=args.dry_run
            )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(2)
    finally:
        state.close()

    result["stateFile"] = str(path)
    result["action"] = action
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    verb = "将删除" if not result["applied"] else "已删除"
    print(
        f"{verb}：会话 {result['sessions']} 条、页面 {result['pages']} 条"
        + (f"、缓存图片 {result['media']} 张" if args.purge_media else "")
    )
    if result.get("sources"):
        print("涉及源笔记：" + "、".join(result["sources"]))
    if result.get("targets"):
        print("涉及目标目录：" + "、".join(result["targets"]))
    if not result["applied"]:
        print("（--dry-run，未修改任何数据）")


def _mask_username(username: str) -> str:
    if len(username) <= 2:
        return "*" * len(username)
    return username[0] + "*" * (len(username) - 2) + username[-1]


if __name__ == "__main__":
    main()
