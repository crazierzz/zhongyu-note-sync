"""页面输入决策：有文字/无文字、!image、视觉模型边界的组合。"""

from __future__ import annotations

import unittest

from python_note_sync import page_commands
from python_note_sync.runner import DEFAULT_IMAGE_PROMPT, decide_page_input


def decide(text: str):
    commands = page_commands.parse_page_commands(text)
    return decide_page_input(text, commands)


class PageInputTests(unittest.TestCase):
    def test_text_only_page_does_not_attach_image(self) -> None:
        send, prompt, reason = decide("请解释这一页")
        self.assertFalse(send)
        self.assertEqual(prompt, "请解释这一页")
        self.assertEqual(reason, "text")

    def test_text_page_with_explicit_image(self) -> None:
        send, prompt, reason = decide("!image\n看图")
        self.assertTrue(send)
        self.assertEqual(reason, "explicit")
        self.assertEqual(prompt, "看图")

    def test_no_text_auto_attaches_image(self) -> None:
        send, prompt, reason = decide("")
        self.assertTrue(send)
        self.assertEqual(prompt, DEFAULT_IMAGE_PROMPT)
        self.assertEqual(reason, "auto_no_text")

    def test_no_text_with_vision_model_and_empty_prompt(self) -> None:
        # 只有 !image 没有文字：显式优先，提示词补默认
        send, prompt, reason = decide("!image")
        self.assertTrue(send)
        self.assertEqual(reason, "explicit")
        self.assertEqual(prompt, DEFAULT_IMAGE_PROMPT)

    def test_whitespace_only_counts_as_no_text(self) -> None:
        send, prompt, _reason = decide("   \n\t ")
        self.assertTrue(send)
        self.assertEqual(prompt, DEFAULT_IMAGE_PROMPT)


class PageCommandTests(unittest.TestCase):
    def test_empty_prompt_is_allowed(self) -> None:
        # 空提示词不再抛错（由 runner 补默认），便于"纯图片页"自动处理
        commands = page_commands.parse_page_commands("!image\n")
        self.assertEqual(commands.prompt, "")
        self.assertTrue(commands.include_image)


if __name__ == "__main__":
    unittest.main()
