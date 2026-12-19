"""公式换行 bug：多行 $$ 里出现"只有一行 ="会被 Markdown 当成标题下划线。"""

from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path

from python_note_sync import typst_render as tr

LAYOUT = tr.Layout(
    page=(1668, 873), margin_left=36, margin_top=32, margin_bottom=32, font_size=30
)

#: 线上真实回复样本：整篇只有这一条公式
REAL_REPLY = (
    "\\[\n"
    "\\left(\\frac{N_1}{V}\\right)^{\\Delta n}\n"
    "=\n"
    "\\left(\\frac{N_2}{V}\\right)^{\\Delta n}\n"
    "\\]"
)


class PrepareMarkdownTests(unittest.TestCase):
    def test_display_math_has_no_inner_newline(self) -> None:
        markdown = tr.prepare_markdown(REAL_REPLY, "")
        blocks = re.findall(r"\$\$(.*?)\$\$", markdown, re.S)
        self.assertEqual(len(blocks), 1, markdown)
        self.assertNotIn("\n", blocks[0])
        self.assertIn("\\frac{N_1}{V}", blocks[0])

    def test_lonely_equals_line_is_gone(self) -> None:
        markdown = tr.prepare_markdown(REAL_REPLY, "")
        for line in markdown.splitlines():
            self.assertNotEqual(line.strip(), "=", "仍然存在单独一行的 =（会被当成 setext 标题）")

    def test_multiline_display_math_in_body(self) -> None:
        source = "说明：\n\n$$\na=b\n=\nc\n$$\n\n结束\n"
        markdown = tr.prepare_markdown(source, "")
        blocks = re.findall(r"\$\$(.*?)\$\$", markdown, re.S)
        self.assertEqual(len(blocks), 1, markdown)
        self.assertEqual(blocks[0].split(), ["a=b", "=", "c"])

    def test_inline_math_newline_collapsed(self) -> None:
        markdown = tr.prepare_markdown("值 $a\n=b$ 结束", "")
        self.assertIn("$a =b$", markdown)

    def test_code_fences_untouched(self) -> None:
        source = "正文\n\n```python\nx = 1\n\n$notmath$\n```\n\n公式 $a\n=b$ 结束\n"
        markdown = tr.prepare_markdown(source, "")
        self.assertIn("```python\nx = 1\n\n$notmath$\n```", markdown)


class RenderRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name)

    def test_real_reply_renders_one_page(self) -> None:
        pages = tr.render_reply_pages(REAL_REPLY, "", self.out, LAYOUT, stem="p")
        self.assertEqual(len(pages), 1)
        self.assertEqual(pages[0].name, "p1.png")

    def test_similar_named_file_is_not_treated_as_page(self) -> None:
        (self.out / "p-image.png").write_bytes(b"not a page")
        pages = tr.render_reply_pages("正文\n", "", self.out, LAYOUT, stem="p")
        self.assertEqual([page.name for page in pages], ["p1.png"])

    def test_multi_page_order_is_numeric(self) -> None:
        body = "\n\n".join(f"## 第{i}节\n\n正文。" for i in range(1, 40))
        pages = tr.render_reply_pages(body, "", self.out, LAYOUT, stem="p")
        self.assertGreater(len(pages), 2)
        numbers = [int(re.search(r"p(\d+)\.png$", page.name).group(1)) for page in pages]
        self.assertEqual(numbers, sorted(numbers))


if __name__ == "__main__":
    unittest.main()
