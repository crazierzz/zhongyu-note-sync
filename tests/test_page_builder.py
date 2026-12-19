"""page_builder 单元测试：7 对象、摘要链、几何约束、缩略图取景、资源条目。"""

from __future__ import annotations

import hashlib
import unittest
from io import BytesIO

import numpy as np
from PIL import Image, ImageDraw

from python_note_sync import page_builder as pb
from python_note_sync import page_geometry as geo

CANVAS_FILE = pb.TEMPLATE_DIR / pb.TEMPLATE_HEADER


def canvas() -> tuple[int, int]:
    return geo.read_page_size(CANVAS_FILE.read_bytes())


def make_body(size: tuple[int, int] | None = None, *, colour=(255, 255, 255)) -> bytes:
    """造一张"正文图"：白底 + 1px 外框，便于在缩略图里定位。"""
    size = size or pb.body_pixel_size(canvas())
    image = Image.new("RGB", size, colour)
    draw = ImageDraw.Draw(image)
    draw.rectangle([0, 0, size[0] - 1, size[1] - 1], outline=(0, 0, 0), width=3)
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


class GeometryTests(unittest.TestCase):
    def test_body_pixel_size_matches_display(self) -> None:
        self.assertEqual(pb.body_pixel_size(canvas()), (1668, 873))

    def test_thumbnail_geometry(self) -> None:
        zoom, offset_x, offset_y, box_w, box_h = pb.thumbnail_geometry(canvas())
        self.assertAlmostEqual(zoom, 1092 / 1309)
        # 画布水平居中，垂直贴顶
        self.assertAlmostEqual(offset_x, (1920 - 2200 * zoom) / 2, places=6)
        self.assertAlmostEqual(offset_y, 0.0, places=6)
        self.assertAlmostEqual(box_w, (pb.IMAGE_RECT[2]) * zoom, places=6)


class BuildPageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.body = make_body()
        self.page = pb.build_page(self.body)

    def test_exactly_seven_objects(self) -> None:
        self.assertEqual(len(self.page.files), 6, "6 个模板对象")
        self.assertTrue(self.page.body, "第 7 个是正文图本体")

    def test_object_names(self) -> None:
        names = sorted(rel.split("/")[-1] for rel in self.page.files)
        self.assertEqual(
            names,
            ["a2b4fb47-3623-45be-9fe9-57fc62e66651_file.bin", "header.bin",
             "page_router.bin", "router.bin", "screenshot.png", "snapshot.bin"],
        )

    def test_no_history_records(self) -> None:
        for rel in self.page.files:
            self.assertNotIn("command.bin", rel)
            self.assertNotIn("matrix.bin", rel)
        router = geo.parse(self.page.files[pb.TEMPLATE_ROUTER])
        self.assertEqual([node[0] for node in router], [5], "router 只留 file 条目")

    def test_paper_is_white_without_grid(self) -> None:
        paper = geo.read_header_paper(self.page.files[pb.TEMPLATE_HEADER])
        self.assertEqual(paper["backgroundColor"], 0xFFFFFFFF)
        self.assertEqual(paper["lastBackgroundColor"], 0xFFFFFFFF)
        self.assertEqual(paper["lineColor"], 0)
        self.assertEqual(paper["lastLineColor"], 0)

    def test_image_box_uses_size_and_translation(self) -> None:
        box = geo.read_image_box(self.page.files[pb.TEMPLATE_SNAPSHOT])
        self.assertEqual(box.rect, (0.0, 0.0, 2000.0, 1047.0))
        self.assertEqual(box.effective_rect, (100.0, 131.0, 2100.0, 1178.0))

    def test_image_box_fits_canvas(self) -> None:
        width, height = canvas()
        _, _, right, bottom = geo.read_image_box(
            self.page.files[pb.TEMPLATE_SNAPSHOT]
        ).effective_rect
        self.assertLessEqual(right + 100, width, "右侧至少留 100px 边距")
        self.assertLessEqual(bottom + 131, height)

    def test_file_record_carries_name_size_and_digest(self) -> None:
        record = self.page.files[pb.TEMPLATE_FILE]
        info = self._file_info(record)
        self.assertEqual(info["name"], self.page.body_name)
        self.assertEqual((info["width"], info["height"]), (1668, 873))
        self.assertEqual(info["validate"], hashlib.sha256(self.body).hexdigest())

    def test_router_digest_matches_file_record(self) -> None:
        router = geo.parse(self.page.files[pb.TEMPLATE_ROUTER])
        entry = geo.parse(router[0][2])
        digest = next(node[2].decode() for node in entry if node[0] == 2)
        self.assertEqual(
            digest, hashlib.sha256(self.page.files[pb.TEMPLATE_FILE]).hexdigest()
        )

    def test_body_name_matches_snapshot_filepath(self) -> None:
        self.assertEqual(
            self.page.body_name,
            pb.snapshot_image_filename(self.page.files[pb.TEMPLATE_SNAPSHOT]),
        )

    def test_thumbnail_is_viewport_sized(self) -> None:
        self.assertEqual(geo.image_size(self.page.files[pb.SCREENSHOT]), pb.VIEWPORT)

    def test_thumbnail_places_body_at_expected_offset(self) -> None:
        shot = Image.open(BytesIO(self.page.files[pb.SCREENSHOT])).convert("RGB")
        array = np.asarray(shot).astype(int).mean(axis=2)
        rows, cols = np.where(array < 120)      # 正文图的黑色外框
        zoom = pb.zoom_for(canvas())
        _, offset_x, offset_y, _, _ = pb.thumbnail_geometry(canvas())
        expected_x = offset_x + pb.IMAGE_TRANSLATION[0] * zoom
        expected_y = offset_y + pb.IMAGE_TRANSLATION[1] * zoom
        self.assertLessEqual(abs(cols.min() - expected_x), 3)
        self.assertLessEqual(abs(rows.min() - expected_y), 3)

    def test_wrong_body_size_is_rejected(self) -> None:
        with self.assertRaises(pb.PageBuildError):
            pb.build_page(make_body((800, 418)))

    def test_wrong_aspect_is_rejected(self) -> None:
        with self.assertRaises(pb.PageBuildError):
            pb.build_page(make_body((1668, 800)))

    @staticmethod
    def _file_info(record: bytes) -> dict:
        source = geo.parse(record)
        info: dict = {}
        for node in geo.parse(source[0][2]):
            if node[0] == 1:
                info["name"] = node[2].decode()
            elif node[0] == 2:
                info["width"] = int(node[2])
            elif node[0] == 3:
                info["height"] = int(node[2])
            elif node[0] == 4:
                info["validate"] = node[2].decode()
        return info


class ResourceEntryTests(unittest.TestCase):
    def setUp(self) -> None:
        body = make_body()
        self.page = pb.build_page(body)
        self.entries = pb.resource_entries(
            self.page,
            user_id="101",
            file_id="h" + "a" * 32,
            page_hash="0049259911313",
            page_index=2,
            base_oss="https://bucket.example/note_v2/res/101/20261212/x/0049259911313",
            stamp="2026-12-12 12:00:00",
        )

    def test_seven_entries_per_page(self) -> None:
        self.assertEqual(len(self.entries), 7)

    def test_page_index_and_page_name(self) -> None:
        for entry in self.entries:
            self.assertEqual(entry["pageIndex"], 2)
            self.assertTrue(entry["pageName"].endswith("/0049259911313"))

    def test_resource_types(self) -> None:
        types = {entry["id"].rsplit("/", 1)[-1]: entry["resourceType"]
                 for entry in self.entries}
        self.assertEqual(types["screenshot.png"], 2)
        self.assertEqual(types[self.page.body_name], 0)
        self.assertEqual(types["header.bin"], 1)

    def test_body_id_lands_under_res_image(self) -> None:
        body_entry = next(e for e in self.entries if e["resourceType"] == 0)
        self.assertIn("/res/image/", body_entry["id"])
        # OSS key 仍是扁平的（与上游一致）
        self.assertFalse(body_entry["ossImageUrl"].split("0049259911313/")[1].startswith("res/"))

    def test_md5_matches_bytes(self) -> None:
        for entry in self.entries:
            name = entry["id"].rsplit("/", 1)[-1]
            blob = self.page.files.get(
                next((rel for rel in self.page.files if rel.endswith(name)), ""), None
            )
            if blob is None:
                blob = self.page.body
            self.assertEqual(entry["md5"], hashlib.md5(blob).hexdigest().upper())


if __name__ == "__main__":
    unittest.main()
