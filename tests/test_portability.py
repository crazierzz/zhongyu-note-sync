"""跨平台回归：路径拼接不能带 Windows 分隔符，模板必须能读到。"""

from __future__ import annotations

import unittest
from pathlib import Path

from python_note_sync import page_builder


class TemplatePathTests(unittest.TestCase):
    def test_templates_load(self) -> None:
        files = page_builder.load_base_templates()
        self.assertEqual(len(files), 5)
        self.assertTrue(all(isinstance(value, bytes) and value for value in files.values()))

    def test_no_windows_separator_conversion(self) -> None:
        """曾经写成 rel.replace("/", "\\\\")，Linux 上会拼出不存在的路径。"""
        source = Path(page_builder.__file__).read_text(encoding="utf-8")
        self.assertNotIn('replace("/", "\\\\")', source)
        self.assertNotIn("os.sep", source)

    def test_template_dir_uses_forward_slashes_in_constants(self) -> None:
        for rel in (
            page_builder.TEMPLATE_HEADER,
            page_builder.TEMPLATE_SNAPSHOT,
            page_builder.TEMPLATE_ROUTER,
            page_builder.TEMPLATE_FILE,
            page_builder.PAGE_ROUTER,
        ):
            self.assertNotIn("\\", rel, rel)
            self.assertTrue((page_builder.TEMPLATE_DIR / rel).is_file(), rel)


class NoPlatformSpecificImportTests(unittest.TestCase):
    def test_no_windows_only_modules(self) -> None:
        root = Path(__file__).resolve().parent.parent / "python_note_sync"
        banned = ("winreg", "msvcrt", "winsound", "win32api")
        for source_file in root.glob("*.py"):
            text = source_file.read_text(encoding="utf-8")
            for name in banned:
                self.assertNotIn(f"import {name}", text, f"{source_file.name} 引入了 {name}")


if __name__ == "__main__":
    unittest.main()
