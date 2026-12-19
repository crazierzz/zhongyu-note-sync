"""分区预处理的结构化回归：中文粗体、LaTeX 方言归一化、公式编号右对齐。"""

from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path

from python_note_sync import typst_render as tr

LAYOUT = tr.Layout(
    page=(1668, 873), margin_left=36, margin_top=32, margin_bottom=32, font_size=30
)


def bold_pairs_valid(markdown: str) -> list[str]:
    """按 CommonMark flanking 规则检查一行内所有 **…** 是否合法闭合。"""
    bad: list[str] = []
    in_fence = False
    for line in markdown.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        for match in re.finditer(r"\*\*(.+?)\*\*", line):
            inner = match.group(1)
            before = line[match.start() - 1] if match.start() > 0 else ""
            after = line[match.end()] if match.end() < len(line) else ""
            left_ok = bool(inner) and not inner[0].isspace() and (
                not tr._is_punctuation(inner[0])  # noqa: SLF001
                or before == ""
                or before.isspace()
                or tr._is_punctuation(before)  # noqa: SLF001
            )
            right_ok = bool(inner) and not inner[-1].isspace() and (
                not tr._is_punctuation(inner[-1])  # noqa: SLF001
                or after == ""
                or after.isspace()
                or tr._is_punctuation(after)  # noqa: SLF001
            )
            if not (left_ok and right_ok):
                bad.append(line.strip()[:80])
    return bad


class CjkBoldTests(unittest.TestCase):
    def test_colon_moved_outside(self) -> None:
        self.assertEqual(
            tr.prepare_markdown("**结论：**正文", ""), "**结论**：正文"
        )

    def test_quotes_moved_outside(self) -> None:
        converted = tr.prepare_markdown("**“几何不变性”**和**“化简”**思想", "")
        self.assertEqual(bold_pairs_valid(converted), [])
        self.assertNotIn("”**", converted)
        self.assertIn("**化简**", converted)

    def test_parenthesis_moved_outside(self) -> None:
        converted = tr.prepare_markdown("**交换图（Commutative Diagram）**画", "")
        self.assertEqual(bold_pairs_valid(converted), [])
        self.assertIn("**交换图（Commutative Diagram**）画", converted)

    def test_leading_punctuation_after_cjk(self) -> None:
        converted = tr.prepare_markdown("看**（1）**说明", "")
        self.assertEqual(converted, "看（**1**）说明")

    def test_already_valid_left_alone(self) -> None:
        for text in ("查看**变量**。", "**粗体**和", "**bold** text"):
            self.assertEqual(tr.prepare_markdown(text, ""), text)

    def test_math_at_edge_gets_thin_space(self) -> None:
        converted = tr.prepare_markdown(r"**\(x^2\)**和", "")
        self.assertEqual(converted, "**$x^2$**\u2009和")
        self.assertEqual(bold_pairs_valid(converted), [])

    def test_code_block_bold_untouched(self) -> None:
        source = "```python\nx = 1  # **not bold** $a$\n```"
        self.assertEqual(tr.prepare_markdown(source, ""), source)


class MathNormalizationTests(unittest.TestCase):
    def test_linebreak_spacing_dropped(self) -> None:
        converted = tr.prepare_markdown(r"\[ y=mx+n,\\[2mm] x^2=4 \]", "")
        self.assertEqual(converted, r"$$y=mx+n,\\ x^2=4$$")

    def test_tag_kept_for_display_removed_for_inline(self) -> None:
        self.assertEqual(tr.prepare_markdown(r"\[ a=b \tag{1} \]", ""), r"$$a=b \tag{1}$$")
        self.assertEqual(tr.prepare_markdown(r"\( a=b \tag{1} \)", ""), "$a=b$")

    def test_only_first_tag_kept(self) -> None:
        converted = tr.prepare_markdown(r"\[ a=b \tag{1} \tag{2} \]", "")
        self.assertEqual(converted.count(r"\tag{"), 1)

    def test_tag_content_with_math_delimiters_becomes_text(self) -> None:
        # 线上 test1-第2页：\tag{\(\ast\)} 曾原样显示成 (\(\ast\))
        self.assertEqual(
            tr.prepare_markdown(r"\[ \sum_i z(R_i) C_i = 0 \tag{\(\ast\)} \]", ""),
            r"$$\sum_i z(R_i) C_i = 0 \tag{∗}$$",
        )
        self.assertEqual(tr.prepare_markdown(r"\[ a=b \tag{$\ast$} \]", ""), r"$$a=b \tag{∗}$$")
        self.assertEqual(tr.prepare_markdown(r"\[ a=b \tag{\ast} \]", ""), r"$$a=b \tag{∗}$$")
        self.assertEqual(tr.prepare_markdown(r"\[ a=b \tag{\text{★}} \]", ""), r"$$a=b \tag{★}$$")
        self.assertEqual(tr.prepare_markdown(r"\[ a=b \tag{2a} \]", ""), r"$$a=b \tag{2a}$$")

    def test_label_and_notag_removed(self) -> None:
        self.assertEqual(
            tr.prepare_markdown(r"\[ a=b \label{eq:1} \notag \]", ""), "$$a=b$$"
        )

    def test_frac_aliases(self) -> None:
        self.assertEqual(
            tr.prepare_markdown(r"\( \dfrac12 + \tfrac{a}{b} \)", ""),
            r"$\frac12 + \frac{a}{b}$",
        )

    def test_multiline_math_collapsed(self) -> None:
        converted = tr.prepare_markdown("\\[\na=b\n=\nc\n\\]", "")
        self.assertEqual(converted, "$$a=b = c$$")

    def test_currency_not_treated_as_math(self) -> None:
        self.assertEqual(tr.prepare_markdown("价格 $5 到 $10 之间", ""), "价格 $5 到 $10 之间")

    def test_tokenizer_isolates_regions(self) -> None:
        kinds = [kind for kind, _ in tr._tokenize("正文 `code` $a$ \\[b\\]\n```\nblock\n```\n")]  # noqa: SLF001
        self.assertEqual(kinds, ["text", "code", "text", "math_inline", "text", "math_block", "text", "code"])


class TaggedRenderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name)

    def test_tagged_equation_renders(self) -> None:
        text = "前文。\n\n\\[\nr\\alpha^2+(s-p)\\alpha-q=0. \\tag{1}\n\\]\n"
        pages = tr.render_reply_pages(text, "", self.out, LAYOUT, stem="p")
        self.assertEqual(len(pages), 1)
        self.assertEqual(pages[0].name, "p1.png")

    def test_cjk_bold_renders_clean(self) -> None:
        text = "**结论：**正文，**“几何不变性”**和**“化简”**思想。"
        pages = tr.render_reply_pages(text, "", self.out, LAYOUT, stem="p")
        self.assertGreaterEqual(len(pages), 1)

    def test_template_has_right_aligned_numbering(self) -> None:
        source = tr._template_source(LAYOUT)  # noqa: SLF001
        self.assertIn("render-math", source)
        self.assertIn("align(right", source)
        self.assertIn("columns: (1fr, auto, 1fr)", source)


if __name__ == "__main__":
    unittest.main()
