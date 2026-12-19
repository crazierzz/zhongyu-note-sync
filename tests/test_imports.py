"""静态护栏：用了 stdlib 模块却没 import（NameError 只在运行到那行才炸）。

历史 bug：run 里加了 `time.sleep(pause)` 的节律代码，但没写 `import time`，
单测没走到那条分支，装到服务器上跑定时才炸出 NameError。
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent.parent / "python_note_sync"

#: 常见 stdlib / 三方模块；只检查"以 X. 形式出现"的调用
MODULES = (
    "argparse", "base64", "collections", "csv", "dataclasses", "datetime",
    "decimal", "hashlib", "hmac", "httpx", "io", "itertools", "json", "logging",
    "math", "os", "pathlib", "platform", "random", "re", "shutil", "socket",
    "sqlite3", "string", "struct", "subprocess", "sys", "tempfile", "textwrap",
    "threading", "time", "typing", "unicodedata", "urllib", "uuid", "warnings",
    "zipfile", "zlib",
)

_TRIPLE = re.compile(r'"""(?:.|\n)*?"""|\'\'\'(?:.|\n)*?\'\'\'')


def strip_strings(source: str) -> str:
    """去掉三引号字符串（docstring / 模板）与注释，避免误判。"""
    text = _TRIPLE.sub("", source)
    return "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )


def find_missing_imports(source: str, filename: str = "<src>") -> list[str]:
    code = strip_strings(source)
    problems: list[str] = []
    for module in MODULES:
        used = re.search(rf"(?<![\w.]){re.escape(module)}\.\w", code)
        if not used:
            continue
        imported = re.search(
            rf"^\s*(?:import\s+{re.escape(module)}\b"
            rf"|from\s+{re.escape(module)}\b)",
            code,
            re.MULTILINE,
        )
        if not imported:
            line = code[: used.start()].count("\n") + 1
            problems.append(f"{filename} 用了 {module}. 却没有 import（第 {line} 行附近）")
    return problems


class ModuleImportTests(unittest.TestCase):
    def test_every_used_module_is_imported(self) -> None:
        problems: list[str] = []
        for path in sorted(PACKAGE.glob("*.py")):
            problems.extend(
                find_missing_imports(path.read_text(encoding="utf-8"), path.name)
            )
        self.assertEqual(problems, [], "\n".join(problems))

    def test_checker_catches_the_historical_bug(self) -> None:
        """曾经的真实代码：time.sleep 没有 import time。"""
        broken = (
            'import random\n'
            'def f(pause):\n'
            '    time.sleep(pause)\n'
        )
        self.assertEqual(len(find_missing_imports(broken, "cli.py")), 1)
        fixed = "import random\nimport time\n" + broken.split("\n", 1)[1]
        self.assertEqual(find_missing_imports(fixed, "cli.py"), [])

    def test_checker_ignores_docstrings_and_comments(self) -> None:
        sample = '"""例子：time.sleep(1)"""\n# random.uniform(0, 1)\nx = 1\n'
        self.assertEqual(find_missing_imports(sample, "doc.py"), [])

    def test_all_modules_compile(self) -> None:
        import py_compile
        import tempfile

        with tempfile.TemporaryDirectory() as temporary:
            for path in sorted(PACKAGE.glob("*.py")):
                py_compile.compile(
                    str(path), cfile=str(Path(temporary) / f"{path.stem}.pyc"), doraise=True
                )


if __name__ == "__main__":
    unittest.main()
