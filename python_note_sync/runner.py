from __future__ import annotations

import logging
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable
from urllib.parse import unquote, urlsplit

from . import page_builder
from .page_geometry import read_page_size
from . import transport
from .transport import HelperClientAdapter, generate_custom_file_id, get_user_id
from .ai_provider import (
    AIProviderRegistry,
    build_messages,
    request_completion,
)
from .client import CloudNotesClient, CloudNotesError
from .clock import service_now
from .freshness import is_still_settling, latest_note_activity
from .models import Note, NoteResource
from .note_text import (
    PageTextExtraction,
    extract_page_text_with_diagnostics,
    referenced_text_files,
)
from .page_commands import parse_page_commands
from .typst_render import Layout, render_reply_pages
from .state import SyncState
from .stop_switch import StopRequested
from .task_config import DEFAULT_SETTLE_SECONDS

log = logging.getLogger("python_note_sync")
_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}

TraceFn = Callable[[str], None]


def _tracer(trace: TraceFn | None) -> TraceFn:
    return trace if trace is not None else (lambda _message: None)


@dataclass(frozen=True)
class ManifestPage:
    page_index: int
    resources: tuple[NoteResource, ...]


def _resource_name(resource: NoteResource) -> str:
    candidates = _resource_name_candidates(resource)
    if not candidates:
        raise CloudNotesError("资源清单中的资源路径无效")
    return candidates[0]


def _resource_name_candidates(resource: NoteResource) -> tuple[str, ...]:
    raw_names = [
        resource.raw.get("id"),
        resource.raw.get("fileName"),
        resource.raw.get("filePath"),
        resource.raw.get("resourceName"),
        resource.raw.get("path"),
    ]
    url_path = unquote(urlsplit(resource.url).path)
    if url_path:
        raw_names.append(url_path)

    candidates: list[str] = []
    for raw_name in raw_names:
        value = str(raw_name or "").replace("\\", "/").strip("/")
        if not value:
            continue
        if "://" in value:
            value = unquote(urlsplit(value).path).strip("/")
        normalized = PurePosixPath(value)
        if normalized.is_absolute() or any(
            part in {"", ".", ".."} for part in normalized.parts
        ):
            continue
        candidate = normalized.as_posix()
        if candidate not in candidates:
            candidates.append(candidate)
    return tuple(candidates)


def _manifest_pages(resources: list[NoteResource]) -> list[ManifestPage]:
    grouped: dict[int, list[NoteResource]] = {}
    for resource in resources:
        grouped.setdefault(resource.page_index, []).append(resource)
    return [
        ManifestPage(page_index=index, resources=tuple(grouped[index]))
        for index in sorted(grouped)
    ]


def _find_resource(name: str, resources: tuple[NoteResource, ...]) -> NoteResource | None:
    normalized = str(PurePosixPath(name.replace("\\", "/"))).lstrip("/")
    exact = [
        resource
        for resource in resources
        if normalized in _resource_name_candidates(resource)
    ]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        raise CloudNotesError(f"笔记文本资源引用不唯一: {name}")
    base = PurePosixPath(normalized).name
    matching = [
        resource
        for resource in resources
        if any(
            PurePosixPath(candidate).name == base
            for candidate in _resource_name_candidates(resource)
        )
    ]
    if len(matching) == 1:
        return matching[0]
    if len(matching) > 1:
        raise CloudNotesError(f"笔记文本资源文件名冲突: {name}")
    return None


def _snapshot_resource(page: ManifestPage) -> NoteResource:
    candidates = [
        resource
        for resource in page.resources
        if resource.resource_type == 1
        and any(
            PurePosixPath(candidate).name.lower() == "snapshot.bin"
            for candidate in _resource_name_candidates(resource)
        )
    ]
    if len(candidates) != 1:
        raise CloudNotesError(
            f"页面 {page.page_index + 1} 必须且只能有一个 snapshot.bin"
        )
    return candidates[0]


def _extract_page_text(
    client: CloudNotesClient, page: ManifestPage
) -> tuple[NoteResource, tuple[str, ...], PageTextExtraction, int]:
    snapshot_resource = _snapshot_resource(page)
    snapshot = client.download_resource(snapshot_resource)
    references = referenced_text_files(snapshot)
    text_resources: dict[str, bytes] = {}
    unavailable_references: list[str] = []
    for reference in references:
        resource = _find_resource(reference, page.resources)
        if resource is None:
            continue
        if not resource.url:
            unavailable_references.append(reference)
            continue
        if resource.resource_type != 1:
            raise CloudNotesError(f"文本引用的资源类型无效: {reference}")
        text_resources[reference] = client.download_resource(resource)
    result = extract_page_text_with_diagnostics(
        snapshot, text_resources, tuple(unavailable_references)
    )
    return snapshot_resource, references, result, 1 + len(text_resources)


def _name_matcher(pattern: str) -> re.Pattern[str]:
    try:
        return re.compile(pattern or "", re.IGNORECASE)
    except re.error as exc:
        raise CloudNotesError(f"笔记名称正则表达式无效：{exc}") from exc


def _matched_notes(
    client: CloudNotesClient, source_id: str, pattern: str
) -> list[Note]:
    matcher = _name_matcher(pattern)
    return [
        note
        for note in client.list_children(source_id)
        if note.type in (1, 12) and matcher.search(note.file_name)
    ]


def _oss_location(url: str) -> tuple[str, str]:
    """Return ``(bucket host, object key)``; both empty when there is no URL."""
    if not url:
        return "", ""
    parts = urlsplit(url)
    return (parts.hostname or "").lower(), unquote(parts.path).lstrip("/")


def _resource_entry(resource: NoteResource) -> dict:
    bucket, key = _oss_location(resource.url)
    candidates = _resource_name_candidates(resource)
    name = PurePosixPath(key).name if key else ""
    if not name and candidates:
        name = PurePosixPath(candidates[0]).name
    return {
        "pageIndex": resource.page_index,
        "resourceType": resource.resource_type,
        "name": name,
        "id": str(resource.raw.get("id") or ""),
        "bucket": bucket,
        "objectKey": key,
        "url": resource.url,
    }


def build_resource_report(
    client: CloudNotesClient,
    source_path: str | None = None,
    pattern: str = "",
    *,
    note_id: str | None = None,
    trace: TraceFn | None = None,
) -> dict:
    """List every resource of the matched notes with its OSS object key.

    Read-only: it resolves the folder and reads resource manifests, never
    downloads resource bodies and never writes to CloudNotes.
    """
    emit = _tracer(trace)
    matcher = _name_matcher(pattern)
    source: dict | None = None
    if source_path:
        source = client.resolve_folder_details(source_path)
        candidates = client.list_children(source["id"])
        emit(
            f"目录已解析：{source['path']}（{source['id']}），"
            f"直接子项 {len(candidates)} 条"
        )
    else:
        candidates = [
            note
            for note in client.get_all_notes()
            if not note.raw.get("isRecycleBin")
        ]
        emit(f"未指定 --source：读取全部笔记 {len(candidates)} 条")
    matched = [
        note
        for note in candidates
        if note.type in (1, 12) and matcher.search(note.file_name)
    ]
    if note_id:
        needle = note_id.strip().lower()
        matched = [note for note in matched if needle in note.file_id.lower()]
    emit(f"匹配笔记 {len(matched)} 条，开始读取资源清单")

    notes: list[dict] = []
    total = 0
    for note in matched:
        resources = client.get_resources(note.file_id)
        _bucket, prefix = _oss_location(str(note.raw.get("fileUrl") or ""))
        pages = [
            {
                "pageIndex": page.page_index,
                "resourceCount": len(page.resources),
                "resources": [
                    _resource_entry(resource) for resource in page.resources
                ],
            }
            for page in _manifest_pages(resources)
        ]
        total += len(resources)
        notes.append(
            {
                "fileId": note.file_id,
                "fileName": note.file_name,
                "type": note.type,
                "updateTime": note.update_time,
                "ossPrefix": prefix,
                "pageCount": len(pages),
                "resourceCount": len(resources),
                "pages": pages,
            }
        )
        emit(
            f"笔记 {note.file_id}「{note.file_name}」：{len(pages)} 页 / "
            f"{len(resources)} 条资源"
        )
    emit(f"读取完成：{len(notes)} 篇笔记，{total} 条资源")
    return {
        "mode": "resources-read-only",
        "cloudWrites": 0,
        "resourceBodiesDownloaded": 0,
        "sourceFolder": source,
        "pattern": pattern or "",
        "noteId": note_id or "",
        "candidateNoteCount": len(candidates),
        "noteCount": len(notes),
        "resourceCount": total,
        "notes": notes,
    }


def format_resource_report(report: dict) -> str:
    source = report["sourceFolder"]
    pattern = report["pattern"]
    condition = f"名称正则 {pattern}" if pattern else "名称正则未指定（匹配全部）"
    if report["noteId"]:
        condition += f"；fileId 包含 {report['noteId']}"
    lines = [
        (
            f"目录：{source['path']}（{source['id']}）"
            if source
            else "目录：未指定（扫描全部笔记）"
        ),
        (
            f"筛选：{condition}；候选笔记 {report['candidateNoteCount']} 条，"
            f"匹配 {report['noteCount']} 条，资源 {report['resourceCount']} 条"
        ),
    ]
    if not report["notes"]:
        lines.append("")
        lines.append("没有匹配的笔记。")
        return "\n".join(lines)
    for note in report["notes"]:
        lines.append("")
        lines.append(
            f"笔记 {note['fileId']}「{note['fileName']}」 type={note['type']} "
            f"{note['pageCount']} 页 / {note['resourceCount']} 条资源"
        )
        if note["ossPrefix"]:
            lines.append(f"  OSS 前缀：{note['ossPrefix']}")
        if not note["pages"]:
            lines.append("  （没有资源）")
        for page in note["pages"]:
            lines.append(
                f"  第{page['pageIndex'] + 1}页（pageIndex={page['pageIndex']}）"
                f"{page['resourceCount']} 条"
            )
            for number, resource in enumerate(page["resources"], start=1):
                head = (
                    f"    {number:>2}. type={resource['resourceType']} "
                    f"{resource['name'] or '(未命名)'}"
                )
                if resource["objectKey"]:
                    lines.append(
                        f"{head}  {resource['bucket']}/{resource['objectKey']}"
                    )
                else:
                    lines.append(f"{head}  （清单无 ossImageUrl，没有 OSS key）")
    return "\n".join(lines)


def _error_text(exc: Exception) -> str:
    return str(exc) if isinstance(exc, CloudNotesError) else type(exc).__name__


def _safe_note_name(source_name: str, page_index: int, suffix: str = "") -> str:
    """回复笔记名：``{源笔记名}{-源id前6位}-第N页``（后缀只在源笔记重名时给）。"""
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", Path(source_name).stem).strip(" .")
    stem = (stem or "笔记")[: 48 - len(suffix)]
    return f"{stem}{suffix}-第{page_index + 1}页"


def duplicate_source_names(notes: list[Note]) -> set[str]:
    """匹配到的源笔记里，重名的那些名字（只在重名时消歧，不打扰其它）。"""
    counts: dict[str, int] = {}
    for note in notes:
        counts[note.file_name] = counts.get(note.file_name, 0) + 1
    return {name for name, count in counts.items() if count > 1}


def name_suffix_for(note: Note, duplicates: set[str]) -> str:
    return f"-{note.file_id[:6]}" if note.file_name in duplicates else ""


_LEGACY_NAME_PREFIX = "AI回复-"


_REPLY_PAGE_SUFFIX = re.compile(r"-第\d+页$")


def _reply_title(note_name: str) -> str:
    """渲染用的页首标题：去掉回复笔记名里的 `-第N页` 后缀。"""
    stripped = _REPLY_PAGE_SUFFIX.sub("", note_name).strip()
    return stripped or note_name


def _note_name_base(stored_name: str) -> str:
    """回复笔记的名字（一条笔记含多页，不再带 -part 后缀）。"""
    base = str(stored_name).strip()
    if base.startswith(_LEGACY_NAME_PREFIX):
        base = base[len(_LEGACY_NAME_PREFIX):].strip()
    return base or "笔记"


def reply_layout(canvas: tuple[int, int]) -> Layout:
    """一条回复页的版式：页面像素 = 显示尺寸，固定字号 30（F2/F3 定稿）。"""
    return Layout(
        page=page_builder.body_pixel_size(canvas),
        margin_left=36,
        margin_top=32,
        margin_bottom=32,
        font_size=30,
    )


#: 页面没有任何文字时使用的默认提示词（视觉模型自动接管）
DEFAULT_IMAGE_PROMPT = "请分析这一页的内容并回答。"


def decide_page_input(
    page_text: str,
    commands,
) -> tuple[bool, str, str]:
    """决定这一轮"发不发图 + 用什么提示词"。

    * **有文字** → 默认纯文本；只有显式 `!image` 才附整页缩略图（避免无谓计费）。
    * **无文字** → 自动附整页缩略图，并用默认提示词。

    所有模型都按支持图片输入处理（不再区分文/图模型），因此这里没有能力分支。

    返回 ``(send_image, prompt, reason)``，``reason`` 用于 trace 与排障。
    """
    text = page_text.strip()
    explicit = bool(getattr(commands, "include_image", False))
    prompt = getattr(commands, "prompt", "").strip()

    if explicit:
        return True, prompt or DEFAULT_IMAGE_PROMPT, "explicit"
    if text:
        if not prompt:
            raise CloudNotesError("页面没有可发送的提示词文字")
        return False, prompt, "text"
    return True, prompt or DEFAULT_IMAGE_PROMPT, "auto_no_text"


def _upload_bundle(
    client: CloudNotesClient,
    state: SyncState,
    turn: dict,
    pages: list,
    *,
    note_name: str,
    target_id: str,
    file_id: str,
    emit: Callable[[str], None],
) -> str:
    """上传一页笔记的所有对象；撞到主键冲突就换新 id 重试一次。

    ``Notes/AddOrUpdate`` 是插入语义，主键是 ``租户-用户-fileId``。
    回收站里的笔记仍然占着主键，而 ``Notes/GetAll`` 有时看不到它
    （或者刚好被并发/手动操作抢了），于是兜底：换一个 fileId 再投一次。
    对象 key 由 fileId 派生，重试会落到新的一批 key 上，旧对象留在 OSS 无害。
    """
    adapter = HelperClientAdapter(client)
    user_id = get_user_id(adapter)
    page_number = int(turn["page_index"]) + 1

    def upload(target_id_file: str):
        return page_builder.upload_pages(
            adapter,
            user_id=user_id,
            file_id=target_id_file,
            pages=pages,
            note_name=note_name,
            parent_id=target_id,
            progress=lambda message: emit(f"第{page_number}页 {message}"),
        )

    try:
        upload(file_id)
        return file_id
    except transport.ZhongYuError as exc:
        if "Duplicate entry" not in str(exc):
            raise
        # 极少数情况（同一个新 id 撞上了已存在的行）：再换一个重投一次
        replacement = generate_custom_file_id("h")
        emit(
            f"第{page_number}页 笔记主键被占用（{file_id[:6]}…），"
            f"换新 id 重投：{replacement[:6]}…"
        )
        state.replace_output_file_id(
            str(turn["account_key"]),
            str(turn["source_file_id"]),
            int(turn["page_index"]),
            replacement,
        )
        upload(replacement)
        return replacement


def _deliver_turn(
    client: CloudNotesClient,
    state: SyncState,
    target_id: str,
    turn: dict,
    trace: TraceFn | None = None,
    *,
    rebuild: bool = False,
) -> None:
    """把一个轮次的回复渲染成 N 页，并作为**一条**笔记上传（多页 = 多 versionId）。"""
    emit = _tracer(trace)
    page_number = int(turn["page_index"]) + 1
    note_name = _note_name_base(str(turn["output_name"]))
    file_id = str(turn["output_file_id"])

    # Notes/AddOrUpdate 是插入语义（主键 = 租户-用户-fileId），同一 fileId 第二次
    # 提交必撞 9999；回收站里的笔记也占着主键。所以"续做"一律换新 id 重建，
    # 不去猜云端那条是 live 还是 recycled。
    if rebuild:
        rebuilt = generate_custom_file_id("h")
        state.replace_output_file_id(
            str(turn["account_key"]),
            str(turn["source_file_id"]),
            int(turn["page_index"]),
            rebuilt,
        )
        emit(f"第{page_number}页 重建输出笔记：{file_id[:6]}… → {rebuilt[:6]}…")
        file_id = rebuilt
    canvas = read_page_size(page_builder.load_base_templates()[page_builder.TEMPLATE_HEADER])
    layout = reply_layout(canvas)

    with tempfile.TemporaryDirectory(prefix="zy-ai-reply-") as temporary:
        rendered = render_reply_pages(
            str(turn["reply_text"]), _reply_title(note_name), Path(temporary), layout,
            trace=emit,
        )
        emit(
            f"第{page_number}页 渲染完成：{len(rendered)} 页 "
            f"{layout.page[0]}×{layout.page[1]}（{note_name}）"
        )
        pages = [page_builder.build_page(path.read_bytes(), canvas=canvas) for path in rendered]
        file_id = _upload_bundle(
            client,
            state,
            turn,
            pages,
            note_name=note_name,
            target_id=target_id,
            file_id=file_id,
            emit=emit,
        )
        emit(f"第{page_number}页 已上传：{len(pages)} 页 → fileId={file_id}")

    state.mark_turn_complete(
        str(turn["account_key"]),
        str(turn["source_file_id"]),
        int(turn["page_index"]),
    )
    emit(f"第{page_number}页 状态 pending_upload → complete")


def truncated_reply_error(completion, model, *, reply_chars: int):
    """回复被截断时返回要在轮次里抛出的错误；未截断返回 None。

    `finish_reason=length` 表示达到 max_tokens 或上下文上限 —— 半截回复不能当成品
    上传，否则笔记里会出现半截分析（实测：思考吃完输出额度，正文只剩几百字）。
    """
    if completion.finish_reason != "length":
        return None
    if model.max_output_tokens is not None:
        hint = f"把该假名的 max_output_tokens 调大（当前 {model.max_output_tokens}）"
    else:
        hint = (
            "降低思考强度（reasoning_effort），或给该假名显式设一个 max_output_tokens"
        )
    return CloudNotesError(
        f"回复被截断（finish_reason=length）：正文 {reply_chars} 字符、"
        f"推理 {len(completion.reasoning)} 字符。建议{hint}"
    )


def _complete_turn(
    client: CloudNotesClient,
    state: SyncState,
    registry: AIProviderRegistry,
    target_id: str,
    turn: dict,
    trace: TraceFn | None = None,
    *,
    rebuild: bool = False,
) -> None:
    emit = _tracer(trace)
    page_number = int(turn["page_index"]) + 1
    if turn["status"] == "pending_ai":
        provider, model = registry.spec(str(turn["model_ref"]))
        history = state.conversation_history(
            str(turn["account_key"]),
            str(turn["source_file_id"]),
            str(turn["created_at"]),
        )
        messages = build_messages(
            registry.system_prompt,
            history,
            str(turn["prompt_text"]),
            Path(str(turn["image_path"])) if turn["image_path"] else None,
            model,
        )
        emit(
            f"第{page_number}页 状态 pending_ai：模型={turn['model_ref']} "
            f"历史轮次={len(history)} 消息数={len(messages)} 含图={bool(turn['image_path'])}"
        )
        completion = request_completion(provider, model, messages)
        reply = completion.text
        emit(
            f"第{page_number}页 AI 返回 {len(reply)} 字符"
            + (f"，推理片段 {len(completion.reasoning)} 字符（不渲染）"
               if completion.reasoning else "")
            + f"，finish_reason={completion.finish_reason or '（未提供）'}"
            + f"，假名={turn['model_ref']} 思考强度={model.reasoning_effort}"
        )
        truncated = truncated_reply_error(
            completion, model, reply_chars=len(reply)
        )
        if truncated is not None:
            raise truncated
        state.store_reply(
            str(turn["account_key"]),
            str(turn["source_file_id"]),
            int(turn["page_index"]),
            reply,
        )
        emit(f"第{page_number}页 状态 pending_ai → pending_upload")
        turn = state.get_turn(
            str(turn["account_key"]),
            str(turn["source_file_id"]),
            int(turn["page_index"]),
        )
        if not turn or turn["status"] != "pending_upload":
            raise CloudNotesError("AI 回复已返回，但无法持久化待上传结果")
    if turn["status"] == "pending_upload":
        _deliver_turn(client, state, target_id, turn, trace, rebuild=rebuild)


def _prepare_new_turn(
    client: CloudNotesClient,
    state: SyncState,
    registry: AIProviderRegistry,
    note: Note,
    target_id: str,
    page: ManifestPage,
    trace: TraceFn | None = None,
    *,
    name_suffix: str = "",
) -> dict:
    emit = _tracer(trace)
    account = client.account_key
    page_number = page.page_index + 1
    session = state.get_session(account, note.file_id)
    if not session or str(session["target_folder_id"]) != target_id:
        raise CloudNotesError("源笔记 AI 会话状态不存在")
    last_alias = state.last_model_ref(account, note.file_id)
    emit(
        f"第{page_number}页 会话已确认：目标目录={target_id} "
        f"上次假名={last_alias or '（无）'}"
    )

    _, _, extraction, _ = _extract_page_text(client, page)
    # 诊断信息只在 --trace / 出错时体现：无文字页（reason=no_text）是正常情况，
    # 外部引用缺失也已在下面按 EzyBoard 规则静默回退，不再刷 WARNING。
    if extraction.error:
        raise CloudNotesError(extraction.error)
    page_text = extraction.text
    emit(
        f"第{page_number}页 文本已抽取：{len(page_text)} 字符 "
        f"诊断={len(extraction.diagnostics)} 项"
    )
    commands = parse_page_commands(page_text)
    emit(
        f"第{page_number}页 页面指令：含图={commands.include_image} "
        f"指定模型={commands.model_ref or '（无）'} 提示词={len(commands.prompt)} 字符"
    )

    # 每页都可以重新指定；没指定就沿用该笔记上次用过的假名；再没有就用默认假名
    requested = commands.model_ref or last_alias or registry.default_alias
    if not requested:
        raise CloudNotesError(
            "尚未配置默认假名；请用 ai-provider set-alias 创建假名，"
            "并在笔记里写 !model <假名>"
        )
    entry = registry.entry(requested)
    chosen_model = entry.alias
    provider, model = registry.spec(chosen_model)
    send_image, prompt_text, reason = decide_page_input(page_text, commands)
    emit(
        f"第{page_number}页 选定假名：{entry.alias} → {entry.describe()}"
        f" 附图={send_image}（{reason}）"
    )

    image_path: Path | None = None
    if send_image:
        image_resources = [
            resource for resource in page.resources if resource.resource_type == 2
        ]
        if len(image_resources) != 1:
            raise CloudNotesError(
                f"页面 {page.page_index + 1} 的整页缩略图缺失或不唯一"
            )
        image = client.download_resource(image_resources[0])
        suffix = PurePosixPath(_resource_name(image_resources[0])).suffix.lower()
        if suffix not in _IMAGE_SUFFIXES:
            raise CloudNotesError("页面缩略图格式不支持")
        if suffix == ".jpg":
            suffix = ".jpeg"
        from io import BytesIO
        from PIL import Image

        try:
            with Image.open(BytesIO(image)) as decoded:
                decoded.verify()
        except (OSError, ValueError) as exc:
            raise CloudNotesError("官方页面缩略图不是有效图片") from exc
        image_path = state.save_image(
            account, note.file_id, page.page_index, image, suffix
        )
        emit(f"第{page_number}页 缩略图已缓存：{image_path}（{len(image)} 字节）")

    output_id = generate_custom_file_id("h")
    output_name = _safe_note_name(note.file_name, page.page_index, name_suffix)
    turn = state.create_turn(
        account,
        note.file_id,
        page.page_index,
        chosen_model,
        prompt_text,
        image_path,
        output_id,
        output_name,
    )
    emit(
        f"第{page_number}页 已登记轮次：状态={turn['status']} "
        f"输出 id={output_id} 名称={output_name}"
    )
    return turn


def _pending_pages(
    client: CloudNotesClient,
    state: SyncState,
    note: Note,
    target_id: str,
    resources: list[NoteResource],
    trace: TraceFn | None = None,
) -> list[ManifestPage]:
    """Return pages that have never been processed, in page order."""
    emit = _tracer(trace)
    account = client.account_key
    pages = _manifest_pages(resources)
    session = state.get_session(account, note.file_id)
    if session is None:
        emit(
            f"首次见到该源笔记：建立会话（现有 {len(pages)} 页全部待处理）"
        )
        state.create_session(account, note.file_id, target_id)
        bound_target = target_id
        known: set[int] = set()
    else:
        bound_target = str(session["target_folder_id"])
        known = state.known_page_indices(account, note.file_id)
    pending = [page for page in pages if page.page_index not in known]
    emit(
        f"已处理页码 {sorted(known)}；当前页码 {[page.page_index for page in pages]}；"
        f"待处理页码 {[page.page_index for page in pending]}"
    )
    return pending, bound_target


def target_change_action(*, bound_target: str, requested_target: str, has_work: bool) -> str:
    """目标目录与已绑定目录不一致时该怎么办。

    * ``"ok"``：一致，正常处理；
    * ``"skip"``：不一致但这一轮没有任何待处理内容（新页/未完成轮次），直接跳过；
    * ``"conflict"``：不一致且确实有活要干 → 报错，让用户显式处理
      （用 status --remove-source 或另建目标），不静默重建会话。
    """
    if bound_target == requested_target:
        return "ok"
    return "conflict" if has_work else "skip"


def run_sync(
    client: CloudNotesClient,
    source_path: str,
    target_path: str,
    pattern: str,
    registry: AIProviderRegistry,
    state: SyncState,
    *,
    max_pages: int = 10,
    settle_seconds: int = DEFAULT_SETTLE_SECONDS,
    trace: TraceFn | None = None,
    stop_check: Callable[[], tuple[str, str]] | None = None,
) -> tuple[int, int]:
    emit = _tracer(trace)
    unlimited = max_pages <= 0
    budget = 0 if unlimited else max_pages
    source_id = client.resolve_folder(source_path)
    target_id = client.resolve_folder(target_path)
    if source_id == target_id:
        raise CloudNotesError("源目录与目标目录必须不同")
    matched = _matched_notes(client, source_id, pattern)
    duplicates = duplicate_source_names(matched)
    for note in matched:
        emit(
            f"匹配到笔记 {note.file_id[:6]}「{note.file_name}」"
            + ("（重名，回复名将带 id 后缀）" if note.file_name in duplicates else "")
        )
    emit(
        f"目录已解析：源={source_path}（{source_id}） 目标={target_path}（{target_id}）；"
        f"匹配笔记 {len(matched)} 条；本轮新页配额="
        f"{'不限' if unlimited else max_pages}"
    )
    succeeded = failed = 0
    quota_exhausted = False

    for note in matched:
        # 每条笔记开工前问一次急停开关：长跑时不必等下一轮定时才停
        if stop_check is not None:
            action, message = stop_check()
            if action in {"paused", "stopped"}:
                raise StopRequested(message)
        if not unlimited and budget <= 0:
            quota_exhausted = True
            break
        try:
            note_failed = False
            resources = client.get_resources(note.file_id)
            emit(
                f"笔记 {note.file_id}「{note.file_name}」：资源 {len(resources)} 条"
            )
            now = service_now()
            latest, latest_source = latest_note_activity(note, resources)
            fresh = is_still_settling(latest, now, settle_seconds)
            if settle_seconds > 0 and latest is None:
                emit("源笔记没有可用时间戳，跳过静默期检查")
            session = state.get_session(client.account_key, note.file_id)
            if session is None and fresh:
                assert latest is not None
                age = max(0, int((now - latest).total_seconds()))
                emit(
                    f"源笔记最近修改于 {latest.strftime('%Y-%m-%d %H:%M:%S')}"
                    f"（{latest_source}，{age} 秒前），静默期 {settle_seconds} 秒未到："
                    "本轮不处理，等待下次运行"
                )
                continue
            pending_pages, bound_target = _pending_pages(
                client, state, note, target_id, resources, trace
            )
            deferred_count = 0
            if fresh:
                assert latest is not None
                deferred_count = len(pending_pages)
                if deferred_count:
                    age = max(0, int((now - latest).total_seconds()))
                    emit(
                        f"源笔记最近修改于 {latest.strftime('%Y-%m-%d %H:%M:%S')}"
                        f"（{latest_source}，{age} 秒前），静默期 {settle_seconds} 秒未到："
                        f"延后 {deferred_count} 个待处理新页（不登记、不调用 AI）"
                    )
                pending_pages = []
            # Resume persisted work before making any later turn, so retries do not
            # call the model again or reorder this note's conversation.
            unfinished = state.unfinished_turns(
                client.account_key, note.file_id
            )
            action = target_change_action(
                bound_target=bound_target,
                requested_target=target_id,
                has_work=bool(pending_pages or unfinished),
            )
            if action == "skip":
                emit(
                    f"目标目录已从 {bound_target} 改为 {target_id}，"
                    "但本轮没有待处理内容：跳过（历史与绑定保持不变）"
                )
                continue
            if action == "conflict":
                raise CloudNotesError(
                    f"该源笔记已绑定目标目录 {bound_target}，与本次的 {target_id} 不同，"
                    "而这一轮还有 "
                    f"{len(pending_pages)} 个新页 / {len(unfinished)} 个未完成轮次要处理。"
                    "为保持同一 AI 会话历史不静默重建：请改用原目标目录，"
                    "或用 status --remove-source <id> 清掉该笔记状态后重来。"
                )
            if unfinished:
                emit(
                    "未完成轮次："
                    + "、".join(
                        f"第{int(turn['page_index']) + 1}页={turn['status']}"
                        for turn in unfinished
                    )
                )
            for turn in unfinished:
                try:
                    emit(f"续做第{int(turn['page_index']) + 1}页（{turn['status']}）")
                    _complete_turn(
                        client,
                        state,
                        registry,
                        target_id,
                        turn,
                        trace,
                        rebuild=True,
                    )
                    succeeded += 1
                except Exception as exc:
                    state.set_turn_error(
                        client.account_key,
                        note.file_id,
                        int(turn["page_index"]),
                        _error_text(exc),
                    )
                    failed += 1
                    note_failed = True
                    emit(
                        f"续做第{int(turn['page_index']) + 1}页失败，状态保留 "
                        f"{turn['status']}：{_error_text(exc)}"
                    )
                    log.error(
                        "待处理对话轮次失败；源笔记 id=%s，页序=%d，错误=%s",
                        note.file_id,
                        int(turn["page_index"]) + 1,
                        _error_text(exc),
                    )
                    break
            if note_failed:
                continue

            for position, page in enumerate(pending_pages):
                if not unlimited and budget <= 0:
                    quota_exhausted = True
                    emit(
                        f"本轮配额已用完：本笔记还剩 {len(pending_pages) - position} 页未处理，"
                        f"后续笔记留到下次运行"
                    )
                    break
                turn: dict | None = None
                try:
                    emit(
                        f"新建第{page.page_index + 1}页轮次"
                        f"（剩余配额={'不限' if unlimited else budget}）"
                    )
                    turn = _prepare_new_turn(
                        client, state, registry, note, target_id, page, trace,
                        name_suffix=name_suffix_for(note, duplicates),
                    )
                    if not unlimited:
                        budget -= 1
                    # 新页第一次投递：用 create_turn 时分配的 id，不重建
                    _complete_turn(
                        client,
                        state,
                        registry,
                        target_id,
                        turn,
                        trace,
                    )
                    succeeded += 1
                except Exception as exc:
                    if turn is not None:
                        state.set_turn_error(
                            client.account_key,
                            note.file_id,
                            page.page_index,
                            _error_text(exc),
                        )
                    failed += 1
                    emit(
                        f"第{page.page_index + 1}页失败"
                        f"（状态={turn['status'] if turn else '未登记'}）：{_error_text(exc)}"
                    )
                    log.error(
                        "新增页面对话失败；源笔记 id=%s，页序=%d，错误=%s",
                        note.file_id,
                        page.page_index + 1,
                        _error_text(exc),
                    )
                    break
        except Exception as exc:
            failed += 1
            emit(f"扫描笔记 {note.file_id} 失败：{_error_text(exc)}")
            log.error(
                "扫描源笔记失败；源笔记 id=%s，错误=%s",
                note.file_id,
                _error_text(exc),
            )
    emit(f"本轮结束：成功 {succeeded} 轮，失败 {failed} 轮")
    if quota_exhausted:
        emit(
            f"--max-pages={max_pages} 配额已用完，剩余页面会在下一次 run 处理"
        )
        log.info(
            "--max-pages=%s 配额已用完，剩余页面将在下一次运行处理", max_pages
        )
    return succeeded, failed


def mark_pages_seen(
    client: CloudNotesClient,
    source_path: str,
    target_path: str | None,
    pattern: str,
    state: SyncState,
    *,
    dry_run: bool = False,
    trace: TraceFn | None = None,
) -> dict:
    """Register existing pages as handled without prompts, replies or AI calls."""
    emit = _tracer(trace)
    source_id = client.resolve_folder(source_path)
    target_id = client.resolve_folder(target_path) if target_path else None
    matched = _matched_notes(client, source_id, pattern)
    emit(
        f"目录已解析：源={source_path}（{source_id}）；匹配笔记 {len(matched)} 条；"
        f"模式={'只读预览' if dry_run else '写入'}"
    )
    notes: list[dict] = []
    marked_total = 0
    for note in matched:
        session = state.get_session(client.account_key, note.file_id)
        bound_target = str(session["target_folder_id"]) if session else None
        note_target = bound_target or target_id
        pages = _manifest_pages(client.get_resources(note.file_id))
        indexes = [page.page_index for page in pages]
        if session is None:
            if note_target is None:
                raise CloudNotesError(
                    f"源笔记 {note.file_id} 尚未绑定目标目录；请先用 run 处理过一次，"
                    "或提供 --target"
                )
            if not dry_run:
                state.create_session(client.account_key, note.file_id, note_target)
            emit(f"笔记 {note.file_id}：新建会话 → 目标 {note_target}")
        elif target_id is not None and bound_target != target_id:
            raise CloudNotesError(
                f"源笔记 {note.file_id} 已绑定目标目录 {bound_target}，与 --target 不一致"
            )
        known = state.known_page_indices(client.account_key, note.file_id)
        to_mark = [index for index in indexes if index not in known]
        if not dry_run:
            marked_total += state.mark_pages_seen(
                client.account_key, note.file_id, to_mark
            )
        else:
            marked_total += len(to_mark)
        emit(
            f"笔记 {note.file_id}「{note.file_name}」：当前 {len(indexes)} 页 "
            f"（{indexes}），已处理 {sorted(known)}，本次标记 {to_mark}"
        )
        notes.append(
            {
                "fileId": note.file_id,
                "fileName": note.file_name,
                "pageIndexes": indexes,
                "alreadySeen": sorted(known),
                "markedPageIndexes": to_mark,
            }
        )
    emit(f"标记完成：{len(notes)} 篇笔记，共 {marked_total} 页")
    return {
        "mode": "mark-seen-dry-run" if dry_run else "mark-seen",
        "stateFile": str(state.path),
        "noteCount": len(notes),
        "markedPageCount": marked_total,
        "notes": notes,
    }


