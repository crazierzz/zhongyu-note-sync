"""page_geometry 单元测试：protobuf 读写与几何模型。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from python_note_sync import page_geometry as geo

TEMPLATES = Path(__file__).resolve().parents[1] / "python_note_sync" / "templates"


def load(rel: str) -> bytes:
    return (TEMPLATES / rel.replace("/", "\\")).read_bytes()


class VarintTests(unittest.TestCase):
    def test_roundtrip_varint(self) -> None:
        for value in (0, 1, 127, 128, 300, 2**20, -1, -12345):
            encoded = geo._write_varint(value)          # noqa: SLF001
            decoded, offset = geo._read_varint(encoded, 0)  # noqa: SLF001
            self.assertEqual(offset, len(encoded))
            if value >= 0:
                self.assertEqual(decoded, value)

    def test_parse_serialize_roundtrip(self) -> None:
        tree = [
            [1, geo._INT_WIRE, 42],                     # noqa: SLF001
            [2, geo._BYTES_WIRE, b"abc"],               # noqa: SLF001
            [3, geo._FIXED32_WIRE, b"\x00\x00\x80\x3f"],  # noqa: SLF001
        ]
        self.assertEqual(geo.parse(geo.serialize(tree)), tree)

    def test_truncated_payload_is_rejected(self) -> None:
        with self.assertRaises(geo.PageGeometryError):
            geo.parse(b"\x0a\x10abc")


class HeaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.header = load(geo.PAGE_HEADER)

    def test_read_page_size(self) -> None:
        self.assertEqual(geo.read_page_size(self.header), (2200, 1309))

    def test_paper_defaults_are_opaque(self) -> None:
        paper = geo.read_header_paper(self.header)
        self.assertEqual(paper["backgroundColor"], paper["lastBackgroundColor"])
        self.assertEqual(paper["lineColor"], paper["lastLineColor"])

    def test_patch_paper_sets_both_sides_and_alpha(self) -> None:
        patched = geo.patch_header_paper(
            self.header, background_argb=0xFFFFFFFF, line_color_argb=0
        )
        paper = geo.read_header_paper(patched)
        self.assertEqual(paper["backgroundColor"], 0xFFFFFFFF)
        self.assertEqual(paper["lastBackgroundColor"], 0xFFFFFFFF)
        self.assertEqual(paper["lineColor"], 0)
        self.assertEqual(paper["lastLineColor"], 0)
        # 其它字段（画布尺寸、网格间距）不受影响
        self.assertEqual(geo.read_page_size(patched), (2200, 1309))
        self.assertEqual(paper["lineSpace"], 64.0)

    def test_patch_paper_is_idempotent(self) -> None:
        once = geo.patch_header_paper(self.header, background_argb=0xFFFFFFFF, line_color_argb=0)
        twice = geo.patch_header_paper(once, background_argb=0xFFFFFFFF, line_color_argb=0)
        self.assertEqual(once, twice)


class ImageBoxTests(unittest.TestCase):
    def setUp(self) -> None:
        self.snapshot = load(geo.PAGE_SNAPSHOT)

    def test_template_uses_translation_for_position(self) -> None:
        box = geo.read_image_box(self.snapshot)
        self.assertAlmostEqual(box.width, 1675.0)
        self.assertAlmostEqual(box.height, 1047.0)
        self.assertAlmostEqual(box.translate_x, 262.23992919921875, places=3)
        self.assertAlmostEqual(box.translate_y, 130.89996337890625, places=3)

    def test_patch_writes_size_only_rect_and_translation(self) -> None:
        patched = geo.patch_image_box(
            self.snapshot, width=2000.0, height=1047.0,
            translate_x=100.0, translate_y=131.0,
        )
        box = geo.read_image_box(patched)
        self.assertEqual(box.rect, (0.0, 0.0, 2000.0, 1047.0))
        self.assertEqual(
            box.effective_rect, (100.0, 131.0, 2100.0, 1178.0)
        )

    def test_patched_matrix_is_uniform_and_keeps_per_sp_2(self) -> None:
        patched = geo.patch_image_box(
            self.snapshot, width=2000.0, height=1047.0,
            translate_x=100.0, translate_y=131.0,
        )
        node = geo._image_node(geo.parse(patched))     # noqa: SLF001
        matrix = dict(
            (field, geo._float(value))                  # noqa: SLF001
            for field, wire, value in geo.parse(
                geo._find(node, 4, geo._BYTES_WIRE)[2]  # noqa: SLF001
            )
            if wire == geo._FIXED32_WIRE                 # noqa: SLF001
        )
        self.assertAlmostEqual(matrix[2], matrix[6])
        self.assertEqual(matrix[10], 1.0)
        self.assertEqual(matrix[3], 0.0)
        self.assertEqual(matrix[5], 0.0)

    def test_patch_is_idempotent(self) -> None:
        once = geo.patch_image_box(
            self.snapshot, width=2000.0, height=1047.0,
            translate_x=100.0, translate_y=131.0,
        )
        twice = geo.patch_image_box(
            once, width=2000.0, height=1047.0,
            translate_x=100.0, translate_y=131.0,
        )
        self.assertEqual(once, twice)

    def test_other_nodes_are_preserved(self) -> None:
        before = geo.parse(self.snapshot)
        patched = geo.patch_image_box(
            self.snapshot, width=2000.0, height=1047.0,
            translate_x=100.0, translate_y=131.0,
        )
        after = geo.parse(patched)
        # 顶层字段数量不变（cameraMatrix + graphSnapshot）
        self.assertEqual([node[0] for node in before], [node[0] for node in after])

    def test_rejects_non_positive_size(self) -> None:
        with self.assertRaises(geo.PageGeometryError):
            geo.patch_image_box(self.snapshot, width=0.0, height=1047.0,
                                translate_x=0.0, translate_y=0.0)


class ImageSizeTests(unittest.TestCase):
    def test_reads_png_jpeg_webp(self) -> None:
        from PIL import Image

        with tempfile.TemporaryDirectory() as temporary:
            for fmt, suffix in (("PNG", "png"), ("JPEG", "jpg"), ("WEBP", "webp")):
                path = Path(temporary) / f"probe.{suffix}"
                Image.new("RGB", (123, 45), "white").save(path, format=fmt)
                self.assertEqual(geo.image_size(path.read_bytes()), (123, 45))

    def test_rejects_garbage(self) -> None:
        with self.assertRaises(geo.PageGeometryError):
            geo.image_size(b"not an image at all")


class ContainSizeTests(unittest.TestCase):
    def test_preserves_aspect_within_box(self) -> None:
        width, height = geo.contain_size(2000, 1000, 400, 500)
        self.assertAlmostEqual(width / height, 400 / 500)
        self.assertLessEqual(width, 2000)
        self.assertLessEqual(height, 1000)

    def test_rejects_zero(self) -> None:
        with self.assertRaises(geo.PageGeometryError):
            geo.contain_size(0, 100, 10, 10)


if __name__ == "__main__":
    unittest.main()
