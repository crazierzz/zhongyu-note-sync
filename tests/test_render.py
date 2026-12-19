"""Typst 渲染管线：尺寸、分页、表格、Mermaid、公式与降级。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from PIL import Image

from python_note_sync import typst_render as tr

LAYOUT = tr.Layout(
    page=(1668, 873), margin_left=36, margin_top=32, margin_bottom=32, font_size=30
)


def render(text: str, title: str = "测试标题") -> list[Path]:
    directory = tempfile.TemporaryDirectory()
    _KEEP.append(directory)          # 让 PNG 活到断言结束
    return tr.render_reply_pages(text, title, Path(directory.name), LAYOUT, stem="p")


_KEEP: list[tempfile.TemporaryDirectory] = []


def page_size(path: Path) -> tuple[int, int]:
    with Image.open(path) as image:
        return image.size


class SizeTests(unittest.TestCase):
    def test_page_is_exactly_layout_pixels(self) -> None:
        pages = render("只有一段正文。")
        self.assertGreaterEqual(len(pages), 1)
        for path in pages:
            self.assertEqual(page_size(path), LAYOUT.page)

    def test_ppi_semantics_is_one_pt_per_pixel(self) -> None:
        # ppi=72 是"1pt == 1px"的关键；改掉它页面尺寸就不再等于 Layout.page
        source = tr._template_source(LAYOUT)          # noqa: SLF001
        self.assertIn(f"width: {LAYOUT.page[0]}pt", source)
        self.assertIn(f"height: {LAYOUT.page[1]}pt", source)
        self.assertIn(f'size: {LAYOUT.font_size}pt', source)


class PaginationTests(unittest.TestCase):
    def test_long_content_spans_multiple_pages(self) -> None:
        body = "\n\n".join(f"第{i}段：这是一段用来把内容推到多页的中文正文。" * 3
                           for i in range(1, 14))
        pages = render(body)
        self.assertGreater(len(pages), 1)
        for path in pages:
            self.assertEqual(page_size(path), LAYOUT.page)

    def test_title_is_injected_once(self) -> None:
        source = tr.prepare_markdown("正文内容。", "唯一标题")
        self.assertTrue(source.startswith("# 唯一标题"))
        self.assertEqual(source.count("唯一标题"), 1)

    def test_no_title_means_no_heading(self) -> None:
        self.assertEqual(tr.prepare_markdown("正文。", ""), "正文。")


class MarkdownConversionTests(unittest.TestCase):
    def test_inline_and_display_delimiters(self) -> None:
        converted = tr.prepare_markdown(r"前 \(x^2\) 后" "\n\n" r"\[ a = b \]", "")
        self.assertIn("$x^2$", converted)
        self.assertIn("$$a = b$$", converted)

    def test_ce_becomes_mathrm_math(self) -> None:
        converted = tr.prepare_markdown(r"\( \ce{H2O} \)", "")
        self.assertIn(r"$\mathrm{H}_{2}\mathrm{O}$", converted)

    def test_ce_charges_and_equilibrium(self) -> None:
        converted = tr.prepare_markdown(r"\( \ce{Fe^3+ + 3SCN^- <=> Fe(SCN)3} \)", "")
        self.assertIn(r"\mathrm{Fe}^{3+}", converted)
        self.assertIn(r"\mathrm{SCN}^{-}", converted)
        self.assertIn(r"\rightleftharpoons", converted)
        self.assertIn(r"_{3}", converted)

    def test_ce_arrow_label_and_gas_marker(self) -> None:
        converted = tr.prepare_markdown(r"\( \ce{2H2O2 ->[FeCl3] 2H2O + O2^} \)", "")
        self.assertIn(r"\xrightarrow{\mathrm{FeCl}_{3}}", converted)
        self.assertIn(r"\uparrow", converted)

    def test_bare_ce_outside_math(self) -> None:
        converted = tr.prepare_markdown("水是 \\ce{H2O} 吧", "")
        self.assertIn("$", converted)
        self.assertIn(r"\mathrm{H}_{2}\mathrm{O}", converted)

    def test_plain_text_fallback(self) -> None:
        text = tr.math_to_plain_text(r"\mathrm{Fe}^{3+} \xrightarrow{cat} \mathrm{H}_2")
        self.assertIn("Fe", text)
        self.assertIn("→", text)
        self.assertNotIn("\\", text)


class FeatureTests(unittest.TestCase):
    def test_table_renders_true_table(self) -> None:
        table = ("| 物质 | 颜色 | 现象 |\n|:---|:---:|---:|\n"
                 "| FeSO4 | 浅绿 | 溶于水 |\n| KSCN | 无色 | 变血红 |\n")
        pages = render(table)
        self.assertEqual(len(pages), 1)

    def test_mermaid_flowchart_renders(self) -> None:
        diagram = ("```mermaid\nflowchart TD\n"
                   "  A[样品] --> B{加 KSCN?}\n"
                   "  B -->|是| C[变血红]\n  B -->|否| D[无现象]\n```\n")
        pages = render(diagram)
        self.assertGreaterEqual(len(pages), 1)
        self.assertEqual(page_size(pages[0]), LAYOUT.page)

    def test_display_math_renders(self) -> None:
        pages = render(r"\[ 2H_2O_2 \xrightarrow{\text{FeCl}_3} 2H_2O + O_2\uparrow \]")
        self.assertEqual(page_size(pages[0]), LAYOUT.page)

    def test_cjk_inside_math_renders(self) -> None:
        pages = render(r"现象：\( \text{血红色} \)")
        self.assertEqual(page_size(pages[0]), LAYOUT.page)

    def test_broken_formula_falls_back_to_text(self) -> None:
        messages: list[str] = []
        directory = tempfile.TemporaryDirectory()
        _KEEP.append(directory)
        pages = tr.render_reply_pages(
            r"公式：\( \foobar{undefined} + 1 \)",
            "坏公式", Path(directory.name), LAYOUT, stem="p", trace=messages.append,
        )
        self.assertGreaterEqual(len(pages), 1)
        self.assertTrue(any("纯文本公式" in message for message in messages))

    def test_empty_reply_rejected(self) -> None:
        from python_note_sync.client import CloudNotesError

        with self.assertRaises(CloudNotesError):
            tr.render_reply_pages("   ", "", Path(tempfile.mkdtemp()), LAYOUT)


class PackageDataTests(unittest.TestCase):
    def test_vendored_typst_packages_present(self) -> None:
        for name in ("cmarker", "mitex", "merman"):
            self.assertTrue(
                (tr.PACKAGE_DIR / "preview" / name).is_dir(),
                f"缺少随包分发的 Typst 包：{name}",
            )

    def test_bundled_fonts_present(self) -> None:
        self.assertTrue((tr.FONT_DIR / "SourceHanSerifCN-Regular.otf").is_file())
        # 代码字体：ASCII 等宽 + 中文正好 2 字符宽，代码里的中文才能对齐
        self.assertTrue((tr.FONT_DIR / "NotoSansMonoCJKsc-Regular.otf").is_file())


class CodeFontTests(unittest.TestCase):
    def test_code_block_uses_cjk_mono_font(self) -> None:
        source = tr._template_source(LAYOUT)          # noqa: SLF001
        self.assertIn('"Noto Sans Mono CJK SC"', source)
        self.assertNotIn("SimSun", source)

    def test_cjk_mono_font_is_two_ascii_wide(self) -> None:
        """代码里中文字符宽度必须是 ASCII 的 2 倍，否则等宽网格会错位。"""
        from fontTools.ttLib import TTFont

        font = TTFont(str(tr.FONT_DIR / "NotoSansMonoCJKsc-Regular.otf"), lazy=True)
        try:
            cmap = font.getBestCmap()
            metrics = font["hmtx"].metrics
            ascii_width = metrics[cmap[ord("A")]][0]
            cjk_width = metrics[cmap[ord("血")]][0]
            self.assertEqual(cjk_width, ascii_width * 2)
            self.assertEqual(metrics[cmap[ord("i")]][0], ascii_width, "ASCII 应等宽")
        finally:
            font.close()

    def test_code_block_with_cjk_renders(self) -> None:
        pages = render("```python\n# 中文注释\nprint('血红色')\n```\n")
        self.assertGreaterEqual(len(pages), 1)
        self.assertEqual(page_size(pages[0]), LAYOUT.page)


if __name__ == "__main__":
    unittest.main()
