"""云笔记页面几何：只做"读尺寸 / 写图片盒 / 改纸张"三件事。

设计依据（全部来自对官方客户端的实测）：

* `outRect` **必须是尺寸盒**（left/top = 0），位置只能写在 `matrix.transX/transY`。
  F4 判别：把 left/top 直接写进 outRect、矩阵平移清零，会被官方 App 重算，
  表现为"页面偏移 + 左上被裁 + 右下留白"。
* `matrix` 必须等比（scaleX == scaleY），且 perSp2 = 1，否则仿射退化。
* 纸张/网格来自 `Header` 的 f10/f11（底色）与 f13/f14（网格），
  `lineColor = 0` 表示不画网格；底色必须带 alpha（0 会变全透明）。
* 卡片尺寸与图片像素的关系：正文图像素 = outRect 尺寸 × zoom（zoom = 视口高/画布高），
  这样 App 才会 1:1 贴图、只经历一次抗锯齿（F2 实测）。

本模块只做 protobuf 层的读写，不关心业务。
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

PAGE_HEADER = "a888b5fb-e65d-4611-a3af-1f80a0fb6ced/header.bin"
PAGE_SNAPSHOT = "a888b5fb-e65d-4611-a3af-1f80a0fb6ced/snapshot.bin"

_INT_WIRE = 0
_FIXED64_WIRE = 1
_BYTES_WIRE = 2
_FIXED32_WIRE = 5

# GraphSnapshot.graphEnum
GRAPH_IMAGE = 2

_W = _FIXED32_WIRE


class PageGeometryError(RuntimeError):
    pass


Node = list  # [field_number, wire_type, value]
FieldTree = list  # list[Node]


# --------------------------------------------------------------- protobuf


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
    raise PageGeometryError("protobuf varint 无效")


def _write_varint(value: int) -> bytes:
    if value < 0:
        value += 1 << 64
    out = bytearray()
    while value > 0x7F:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def parse(data: bytes) -> FieldTree:
    tree: FieldTree = []
    offset = 0
    while offset < len(data):
        key, offset = _read_varint(data, offset)
        field, wire = key >> 3, key & 7
        if field == 0:
            raise PageGeometryError("protobuf 字段编号无效")
        if wire == _INT_WIRE:
            value, offset = _read_varint(data, offset)
        elif wire == _FIXED64_WIRE:
            if offset + 8 > len(data):
                raise PageGeometryError("protobuf fixed64 被截断")
            value = data[offset : offset + 8]
            offset += 8
        elif wire == _FIXED32_WIRE:
            if offset + 4 > len(data):
                raise PageGeometryError("protobuf fixed32 被截断")
            value = data[offset : offset + 4]
            offset += 4
        elif wire == _BYTES_WIRE:
            length, offset = _read_varint(data, offset)
            if offset + length > len(data):
                raise PageGeometryError("protobuf 长度字段被截断")
            value = data[offset : offset + length]
            offset += length
        else:
            raise PageGeometryError(f"不支持的 protobuf wire type: {wire}")
        tree.append([field, wire, value])
    return tree


def serialize(tree: FieldTree) -> bytes:
    out = bytearray()
    for field, wire, value in tree:
        out += _write_varint((field << 3) | wire)
        if wire == _INT_WIRE:
            out += _write_varint(int(value))
        elif wire == _BYTES_WIRE:
            out += _write_varint(len(value))
            out += value
        else:
            out += value
    return bytes(out)


def _float(value: bytes) -> float:
    return struct.unpack("<f", value)[0]


def _pack(value: float) -> bytes:
    return struct.pack("<f", float(value))


def _find(tree: FieldTree, field: int, wire: int) -> Node | None:
    for node in tree:
        if node[0] == field and node[1] == wire:
            return node
    return None


def _signed32(value: int) -> int:
    value &= 0xFFFFFFFF
    return value - 0x100000000 if value >= 0x80000000 else value


# --------------------------------------------------------------- 读


def read_page_size(header: bytes) -> tuple[int, int]:
    """Header{2: width, 3: height}"""
    tree = parse(header)
    width = _find(tree, 2, _INT_WIRE)
    height = _find(tree, 3, _INT_WIRE)
    if width is None or height is None:
        raise PageGeometryError("header.bin 缺少页面宽高")
    return int(width[2]), int(height[2])


def read_header_paper(header: bytes) -> dict:
    """纸张设置：底色（f10/f11）与网格（f13/f14）。"""
    out = {
        "backgroundColor": None,
        "lastBackgroundColor": None,
        "lineColor": None,
        "lastLineColor": None,
        "lineSpace": None,
        "lineWidth": None,
    }
    for field, wire, value in parse(header):
        if wire == _INT_WIRE and field == 10:
            out["backgroundColor"] = value & 0xFFFFFFFF
        elif wire == _INT_WIRE and field == 11:
            out["lastBackgroundColor"] = value & 0xFFFFFFFF
        elif wire == _BYTES_WIRE and field in (13, 14):
            for f, w, v in parse(value):
                if f == 1 and w == _INT_WIRE:
                    key = "lineColor" if field == 13 else "lastLineColor"
                    out[key] = v & 0xFFFFFFFF
                elif f == 2 and w == _FIXED32_WIRE:
                    out["lineSpace"] = _float(v)
                elif f == 4 and w == _FIXED32_WIRE:
                    out["lineWidth"] = _float(v)
    return out


@dataclass(frozen=True)
class ImageBox:
    """一页的图片节点几何：尺寸盒 + 平移。"""

    width: float
    height: float
    translate_x: float
    translate_y: float

    @property
    def rect(self) -> tuple[float, float, float, float]:
        return (0.0, 0.0, self.width, self.height)

    @property
    def effective_rect(self) -> tuple[float, float, float, float]:
        return (
            self.translate_x,
            self.translate_y,
            self.translate_x + self.width,
            self.translate_y + self.height,
        )


def _image_node(tree: FieldTree) -> FieldTree:
    graph = _find(tree, 2, _BYTES_WIRE)
    if graph is None:
        raise PageGeometryError("snapshot.bin 缺少 graphSnapshot")
    for node in parse(graph[2]):
        if node[0] != 5 or node[1] != _BYTES_WIRE:
            continue
        child = parse(node[2])
        kind = _find(child, 2, _INT_WIRE)
        if kind is not None and int(kind[2]) == GRAPH_IMAGE:
            return child
    raise PageGeometryError("snapshot.bin 缺少页面图片节点")


def read_image_box(snapshot: bytes) -> ImageBox:
    node = _image_node(parse(snapshot))
    rect = _find(node, 3, _BYTES_WIRE)
    matrix = _find(node, 4, _BYTES_WIRE)
    if rect is None or matrix is None:
        raise PageGeometryError("图片节点缺少 outRect / matrix")
    rect_values = {
        item[0]: _float(item[2]) for item in parse(rect[2]) if item[1] == _FIXED32_WIRE
    }
    matrix_values = {
        item[0]: _float(item[2]) for item in parse(matrix[2]) if item[1] == _FIXED32_WIRE
    }
    scale_x = matrix_values.get(2, 0.0)
    scale_y = matrix_values.get(6, 0.0)
    left = rect_values.get(1, 0.0)
    top = rect_values.get(2, 0.0)
    return ImageBox(
        width=rect_values.get(3, 0.0) - left,
        height=rect_values.get(4, 0.0) - top,
        translate_x=matrix_values.get(4, 0.0) + left * scale_x,
        translate_y=matrix_values.get(7, 0.0) + top * scale_y,
    )


def image_size(data: bytes) -> tuple[int, int]:
    """Read PNG / JPEG / WEBP dimensions without third-party libraries."""
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        return struct.unpack(">II", data[16:24])
    if data[:2] == b"\xff\xd8":
        offset = 2
        while offset + 9 < len(data):
            if data[offset] != 0xFF:
                offset += 1
                continue
            marker = data[offset + 1]
            if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                offset += 2
                continue
            length = struct.unpack(">H", data[offset + 2 : offset + 4])[0]
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                height, width = struct.unpack(">HH", data[offset + 5 : offset + 9])
                return width, height
            offset += 2 + length
        raise PageGeometryError("JPEG 缺少 SOF 段")
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        chunk = data[12:16]
        if chunk == b"VP8X":
            return 1 + int.from_bytes(data[24:27], "little"), 1 + int.from_bytes(
                data[27:30], "little"
            )
        if chunk == b"VP8 ":
            width = int.from_bytes(data[26:28], "little") & 0x3FFF
            height = int.from_bytes(data[28:30], "little") & 0x3FFF
            return width, height
        if chunk == b"VP8L":
            bits = int.from_bytes(data[21:25], "little")
            return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
        raise PageGeometryError(f"不支持的 WEBP 分块：{chunk!r}")
    raise PageGeometryError("无法识别的页面图片格式")


def contain_size(
    box_width: float, box_height: float, content_width: int, content_height: int
) -> tuple[float, float]:
    """内容按比例放进盒子的尺寸（不拉伸）。"""
    if min(box_width, box_height, content_width, content_height) <= 0:
        raise PageGeometryError("页面或图片尺寸必须为正数")
    scale = min(box_width / content_width, box_height / content_height)
    return content_width * scale, content_height * scale


# --------------------------------------------------------------- 写


def _write_rect(values: tuple[float, float, float, float]) -> bytes:
    """按 left/top/right/bottom 生成 RectF（四个字段总是写全）。"""
    tree: FieldTree = []
    for index, field in enumerate((1, 2, 3, 4), start=0):
        tree.append([field, _W, _pack(values[index])])
    return serialize(tree)


def _write_matrix(scale: float, translate_x: float, translate_y: float) -> bytes:
    """等比矩阵：scaleX=scaleY=scale，perSp2=1（缺了 perSp2 会退化）。"""
    tree: FieldTree = [
        [2, _W, _pack(scale)],
        [3, _W, _pack(0.0)],
        [4, _W, _pack(translate_x)],
        [5, _W, _pack(0.0)],
        [6, _W, _pack(scale)],
        [7, _W, _pack(translate_y)],
        [10, _W, _pack(1.0)],
    ]
    return serialize(tree)


def patch_image_box(
    snapshot: bytes,
    *,
    width: float,
    height: float,
    translate_x: float,
    translate_y: float,
) -> bytes:
    """把图片节点改成"尺寸盒 + 矩阵平移"的写法（唯一被官方 App 接受的表示）。"""
    if min(width, height) <= 0:
        raise PageGeometryError("图片盒尺寸必须为正数")
    tree = parse(snapshot)

    def walk(nodes: FieldTree) -> bool:
        changed = False
        for node in nodes:
            if node[1] != _BYTES_WIRE:
                continue
            try:
                child = parse(node[2])
            except PageGeometryError:
                continue
            nested = walk(child)
            kind = _find(child, 2, _INT_WIRE)
            own = False
            if kind is not None and int(kind[2]) == GRAPH_IMAGE:
                rect = _find(child, 3, _BYTES_WIRE)
                matrix = _find(child, 4, _BYTES_WIRE)
                if rect is None or matrix is None:
                    raise PageGeometryError("图片节点缺少 outRect / matrix")
                rect[2] = _write_rect((0.0, 0.0, float(width), float(height)))
                matrix[2] = _write_matrix(1.0, float(translate_x), float(translate_y))
                own = True
            if nested or own:
                node[2] = serialize(child)
                changed = True
        return changed

    if not walk(tree):
        raise PageGeometryError("snapshot.bin 中没有可改写的图片节点")
    return serialize(tree)


def patch_header_paper(
    header: bytes, *, background_argb: int, line_color_argb: int
) -> bytes:
    """改纸张底色与网格颜色（`lineColor=0` 表示不画网格）。

    底色必须带 alpha：`Color(0)` 在客户端是**全透明**，会露出底层。
    f10/f11 与 f13/f14 必须成对设置，否则"无限纸张"与画布会出现色差矩形。
    """
    tree = parse(header)
    background = _signed32(background_argb)
    line_color = _signed32(line_color_argb)
    seen: set[int] = set()
    for node in tree:
        if node[1] == _INT_WIRE and node[0] in (10, 11):
            node[2] = background
            seen.add(node[0])
        elif node[1] == _BYTES_WIRE and node[0] in (13, 14):
            config = parse(node[2])
            for item in config:
                if item[1] == _INT_WIRE and item[0] == 1:
                    item[2] = line_color
                    seen.add(node[0])
            node[2] = serialize(config)
    missing = {10, 11, 13, 14} - seen
    if missing:
        raise PageGeometryError(f"header.bin 缺少纸张字段：{sorted(missing)}")
    return serialize(tree)
