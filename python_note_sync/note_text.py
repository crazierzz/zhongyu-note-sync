from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath

from .client import CloudNotesError

_MAX_PROTO_BYTES = 64 * 1024 * 1024
_MAX_GRAPH_DEPTH = 256

FieldValue = int | bytes
Fields = dict[int, list[tuple[int, FieldValue]]]


@dataclass(frozen=True)
class PageTextExtraction:
    text: str
    diagnostics: tuple[dict[str, str | int | bool], ...]
    error: str | None


def _read_varint(data: bytes, offset: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while offset < len(data) and shift < 70:
        byte = data[offset]
        offset += 1
        result |= (byte & 0x7F) << shift
        if byte < 0x80:
            return result, offset
        shift += 7
    raise CloudNotesError("笔记 protobuf 中的 varint 编码无效")


def _fields(data: bytes) -> Fields:
    if len(data) > _MAX_PROTO_BYTES:
        raise CloudNotesError("笔记 protobuf 超过 64 MiB 安全上限")
    values: Fields = {}
    offset = 0
    while offset < len(data):
        key, offset = _read_varint(data, offset)
        field_number, wire_type = key >> 3, key & 7
        if field_number == 0:
            raise CloudNotesError("笔记 protobuf 字段编号无效")
        if wire_type == 0:
            value, offset = _read_varint(data, offset)
        elif wire_type in (1, 5):
            length = 8 if wire_type == 1 else 4
            if offset + length > len(data):
                raise CloudNotesError("笔记 protobuf 固定长度字段被截断")
            value = data[offset : offset + length]
            offset += length
        elif wire_type == 2:
            length, offset = _read_varint(data, offset)
            if length > len(data) - offset:
                raise CloudNotesError("笔记 protobuf 长度字段被截断")
            value = data[offset : offset + length]
            offset += length
        else:
            raise CloudNotesError(f"不支持的笔记 protobuf wire type: {wire_type}")
        values.setdefault(field_number, []).append((wire_type, value))
    return values


def _int(fields: Fields, number: int, default: int = 0) -> int:
    for wire_type, value in fields.get(number, []):
        if wire_type == 0 and isinstance(value, int):
            value &= 0xFFFFFFFF
            return value - 0x100000000 if value >= 0x80000000 else value
    return default


def _string(fields: Fields, number: int) -> str:
    for wire_type, value in fields.get(number, []):
        if wire_type == 2 and isinstance(value, bytes):
            try:
                return value.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise CloudNotesError("笔记文本框不是有效 UTF-8") from exc
    return ""


def _nested(fields: Fields, number: int) -> list[Fields]:
    return [
        _fields(value)
        for wire_type, value in fields.get(number, [])
        if wire_type == 2 and isinstance(value, bytes)
    ]


def _normalized_name(name: str) -> str:
    return str(PurePosixPath(name.replace("\\", "/"))).lstrip("/")


def _graph(snapshot: bytes) -> Fields:
    fields = _fields(snapshot)
    graph = next(
        (
            value
            for wire_type, value in fields.get(2, [])
            if wire_type == 2 and isinstance(value, bytes)
        ),
        b"",
    )
    if not graph:
        raise CloudNotesError("snapshot.bin 缺少 GraphSnapshot 图元")
    return _fields(graph)


def _walk_graph(graph: Fields, depth: int = 0):
    if depth > _MAX_GRAPH_DEPTH:
        raise CloudNotesError("笔记图元层级超过安全上限")
    yield graph
    for child in _nested(graph, 5):
        yield from _walk_graph(child, depth + 1)


def referenced_text_files(snapshot: bytes) -> tuple[str, ...]:
    """Return external protobuf resources referenced by text graph nodes."""
    root = _graph(snapshot)
    names = {
        _normalized_name(_string(graph, 6))
        for graph in _walk_graph(root)
        if _int(graph, 2) == 5 and _string(graph, 6)
    }
    return tuple(sorted(names))


def extract_page_text_with_diagnostics(
    snapshot: bytes,
    text_resources: dict[str, bytes],
    unavailable_resources: tuple[str, ...] = (),
) -> PageTextExtraction:
    """Extract text like EzyBoard, falling back to inline text when a source is absent."""
    root = _graph(snapshot)
    normalized_resources = {
        _normalized_name(name): content for name, content in text_resources.items()
    }
    unavailable_names = {_normalized_name(name) for name in unavailable_resources}
    extracted: list[str] = []
    diagnostics: list[dict[str, str | int | bool]] = []
    parsed_sources: dict[str, list[Fields]] = {}

    def find_resource(name: str) -> tuple[str, list[Fields]] | None:
        wanted = _normalized_name(name)
        candidates = [
            (key, value)
            for key, value in normalized_resources.items()
            if key == wanted or PurePosixPath(key).name == PurePosixPath(wanted).name
        ]
        if len(candidates) != 1:
            if not candidates:
                return None
            raise CloudNotesError(f"笔记文本资源文件名冲突: {name}")
        key, content = candidates[0]
        if key not in parsed_sources:
            parsed_sources[key] = _nested(_fields(content), 1)
        return key, parsed_sources[key]

    for graph in _walk_graph(root):
        if _int(graph, 2) != 5:
            continue
        content = ""
        source_name = _string(graph, 6)
        item_index = _int(graph, 7)
        diagnostic: dict[str, str | int | bool] | None = None
        if source_name:
            source = find_resource(source_name)
            if source is None:
                diagnostic = {
                    "sourceName": source_name,
                    "sourceId": item_index,
                    "reason": (
                        "resource_not_downloadable"
                        if _normalized_name(source_name) in unavailable_names
                        else "resource_missing"
                    ),
                    "fallbackUsed": False,
                }
            else:
                _, records = source
                if item_index < 0 or item_index >= len(records):
                    diagnostic = {
                        "sourceName": source_name,
                        "sourceId": item_index,
                        "reason": "resource_index_out_of_range",
                        "fallbackUsed": False,
                    }
                else:
                    content = _string(records[item_index], 1)
                    if not content:
                        diagnostic = {
                            "sourceName": source_name,
                            "sourceId": item_index,
                            "reason": "external_text_empty",
                            "fallbackUsed": False,
                        }
        inline_content = _string(graph, 10)
        if not content:
            content = inline_content
            if diagnostic and inline_content:
                diagnostic["fallbackUsed"] = True
        if diagnostic:
            diagnostics.append(diagnostic)
        if content:
            extracted.append(content)
    text = "\n".join(extracted)
    error = None
    if not text:
        missing = next(
            (
                str(diagnostic["sourceName"])
                for diagnostic in diagnostics
                if diagnostic["reason"] == "resource_missing"
            ),
            None,
        )
        if missing:
            error = f"笔记文本框引用的资源未下载: {missing}"
        elif diagnostics:
            first = diagnostics[0]
            reason = (
                "官方资源没有可用下载地址"
                if first["reason"] == "resource_not_downloadable"
                else str(first["reason"])
            )
            error = f"笔记文本框外部内容不可用: {first['sourceName']} [{first['sourceId']}] ({reason})"
        elif not text.strip():
            # 页面没有文本框是**正常状态**（纯手写 / 纯图片页）：由 runner 决定
            # 是否自动附整页缩略图交给视觉模型，这里只标记诊断，不报错。
            diagnostics.append({
                "reason": "no_text",
                "fallbackUsed": False,
                "sourceName": "",
                "sourceId": 0,
            })
    return PageTextExtraction(text, tuple(diagnostics), error)
