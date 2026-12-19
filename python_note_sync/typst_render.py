"""把 AI 回复（Markdown）渲染成页面图：Typst 管线。

整条流程由外部成熟组件接管，我们只负责"喂料 + 定尺寸"：

```
Markdown ──cmarker──▶ Typst ──typst(PyPI)──▶ PNG（每页一张，精确像素）
                        ├─ mitex：LaTeX 公式（\\(...\\) / \\[...\\]）
                        └─ merman：```mermaid 流程图（Rust/WASM，无浏览器）
```

为什么换掉自研渲染器：表格要真表格（列宽/对齐/跨页表头）、流程图、公式兼容性，
这些交给 Typst 比手写更靠谱，而且分页、孤行、两端对齐都由它负责。

关于"尺寸不能虚"（历史教训）：`Layout.page` 是**像素**尺寸，编译时 `ppi=72`
使 1pt == 1px，因此 Typst 输出的 PNG 与页面显示尺寸**逐像素相等**，不存在二次缩放。
"""

from __future__ import annotations

import re
import tempfile
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .client import CloudNotesError

#: 随包分发的 Typst 包（cmarker / mitex / merman），保证离线可用
PACKAGE_DIR = Path(__file__).resolve().parent / "typst_packages"
FONT_DIR = Path(__file__).resolve().parent / "fonts"
#: 正文/公式字体（思源宋体，随包分发）
FONT_FAMILY = "Source Han Serif CN"
#: 代码字体：ASCII 等宽且中文正好 2 个字符宽，代码里的中文因此能对齐（随包分发，OFL）
CODE_FONT_FAMILY = "Noto Sans Mono CJK SC"
INK = "#262a30"

_CMARKER = "@preview/cmarker:0.1.10"
_MITEX = "@preview/mitex:0.2.7"
_MERMAN = "@preview/merman:0.7.0"


@dataclass(frozen=True)
class Layout:
    """一页版式（页面像素尺寸 = 该页在官方 App 里的显示尺寸）。"""

    page: tuple[int, int]
    margin_left: int
    margin_top: int
    margin_bottom: int
    font_size: int
    line_height_ratio: float = 1.6


# ---------------------------------------------------------------- 分区预处理
#
# 一条回复里混着三种语法：Markdown（**粗体**／表格／代码块）、LaTeX（数学）、mhchem。
# 旧实现用几条全局正则一起改，互相误伤：中文标点贴着 `**` 的定界符问题管不到，
# `\\[2mm]` 与 `\[…\]` 又会抢同一个 `\[`。
#
# 现在先**分段**（代码围栏／行内代码／块级数学／行内数学／正文），每段只跑自己那套
# 归一化，再拼回去——正则不可能跨区，问题也就没有藏身处。

_CE = re.compile(r"\\ce\s*\{([^{}]*)\}", re.S)
#: mhchem 箭头 → mitex 数学箭头；`->[X]` 这类带标签的写法先单独处理
_ARROWS = {
    "<=>": r"\rightleftharpoons",
    "<->": r"\leftrightarrow",
    "->": r"\rightarrow",
    "<-": r"\leftarrow",
    "=>": r"\Longrightarrow",
}
_ARROW_LABELLED = (
    (re.compile(r"<=>\s*\[([^\]]*)\]"),
     lambda match: r"\xrightleftharpoons{" + match.group(1) + "}"),
    (re.compile(r"->\s*\[([^\]]*)\]"),
     lambda match: r"\xrightarrow{" + match.group(1) + "}"),
    (re.compile(r"<-\s*\[([^\]]*)\]"),
     lambda match: r"\xleftarrow{" + match.group(1) + "}"),
)


def _ce_to_math(body: str) -> str:
    r"""把 mhchem 的 `\ce{...}` 内容改写成 mitex 能吃的数学式。

    只做常见化学式的字形化：元素符号保持正体、紧跟字母/右括号的数字变下标、
    `^3+` / `^-` 变上标电荷，`->` / `<=>` 等箭头保留为数学箭头。
    `\command` 序列原样透传（避免把 `\rightleftharpoons` 拆成字母）。
    """
    text = body.strip()
    # 带标签的箭头（mhchem：->[FeCl3]）先翻译，否则会被当成方括号
    for pattern, build in _ARROW_LABELLED:
        text = pattern.sub(build, text)
    for source, target in _ARROWS.items():
        text = text.replace(source, target)
    # 行尾的 ^ 表示气体（mhchem 语义）
    text = re.sub(r"\s*\^\s*$", lambda _match: r"\uparrow", text)

    def _sub(digits: str) -> str:
        return "_{" + digits + "}"

    out: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\":
            command = re.match(r"\\[a-zA-Z]+", text[index:])
            if command:
                out.append(command.group(0))
                index += len(command.group(0))
                continue
            out.append(char)
            index += 1
            continue
        if char.isalpha():
            # 连续的拉丁字母视作一组元素符号（Fe / SCN / FeCl 都保持正体）
            end = index + 1
            while end < len(text) and text[end].isascii() and text[end].isalpha():
                end += 1
            out.append(r"\mathrm{" + text[index:end] + "}")
            index = end
            digits = re.match(r"\d+", text[index:])
            if digits:
                out.append(_sub(digits.group(0)))
                index += len(digits.group(0))
            continue
        if char == ")" and out:
            out.append(")")
            index += 1
            digits = re.match(r"\d+", text[index:])
            if digits:
                out.append(_sub(digits.group(0)))
                index += len(digits.group(0))
            continue
        if char == "^":
            charge = re.match(r"\^\{?([0-9]*[+-])", text[index:])
            if charge:
                out.append("^{" + charge.group(1) + "}")
                index += len(charge.group(0))
                continue
        if char == "_":
            sub = re.match(r"_\{?([0-9]+)", text[index:])
            if sub:
                out.append(_sub(sub.group(1)))
                index += len(sub.group(0))
                continue
        out.append(char)
        index += 1
    return "".join(out)


# ---------- 3.1 数学区归一化 ----------

#: LaTeX 的行距可选参数 `\\[2mm]`：mitex 不认识，会把 `[2mm]` 当正文排出来
_LINEBREAK_SPACING = re.compile(
    r"\\\\\s*\[\s*[0-9.]+\s*(?:pt|px|em|ex|mm|cm|in|bp|pc|mu)\s*\]"
)
_LABEL = re.compile(r"\\label\s*\{[^{}]*\}")
_NOTAG = re.compile(r"\\(?:notag|nonumber)\b")
_TAG = re.compile(r"\\tag\*?\s*\{((?:[^{}]|\{[^{}]*\})*)\}")
_FRAC_ALIAS = re.compile(r"\\(?:dfrac|tfrac)(?![A-Za-z])")


def _normalize_tag(raw: str) -> str:
    r"""把 `\tag{...}` 的内容变成可读纯文本。

    模型常写 `\tag{\(\ast\)}` / `\tag{$\ast$}` / `\tag{\ast}` 这类带数学
    定界符或 LaTeX 命令的编号；模板把 tag 当普通文本排在右边，所以这里先剥掉
    定界符、把常见命令换成字符（`\ast` → `∗`），避免页面上出现 `(\(\ast\))`。
    """
    text = raw.strip()
    for wrap in (("\\(", "\\)"), ("$", "$"), ("\\[", "\\]")):
        left, right = wrap
        if text.startswith(left) and text.endswith(right) and len(text) > len(left) + len(right) - 1:
            text = text[len(left): len(text) - len(right)].strip()
    if "\\" in text:
        text = math_to_plain_text(text)
    return text.strip()


def _normalize_math_body(body: str, *, display: bool) -> str:
    r"""数学区归一化：把模型常用的 LaTeX 方言拉回 mitex 能正确渲染的子集。

    * `\ce{...}` → mitex 数学式
    * `\\[2mm]` → `\\`（丢弃行距参数）
    * `\label{...}` / `\notag` / `\nonumber` → 删除
    * `\dfrac` / `\tfrac` → `\frac`
    * `\tag{x}`：块级数学里保留（模板负责右对齐渲染），行内数学里删除；
      多个 `\tag` 只保留第一个
    * 公式内换行压成空格（否则 Markdown 会把单独一行的 `=` 当成标题下划线）
    """
    text = _CE.sub(lambda match: _ce_to_math(match.group(1)), body)
    text = _LINEBREAK_SPACING.sub(r"\\\\", text)
    text = _LABEL.sub("", text)
    text = _NOTAG.sub("", text)
    text = _FRAC_ALIAS.sub(r"\\frac", text)
    text = _TAG.sub(lambda match: r"\tag{" + _normalize_tag(match.group(1)) + "}", text)
    if display:
        seen = False

        def keep_first(match: re.Match[str]) -> str:
            nonlocal seen
            if seen:
                return ""
            seen = True
            return match.group(0)

        text = _TAG.sub(keep_first, text)
    else:
        text = _TAG.sub("", text)
    return re.sub(r"\s+", " ", text).strip()


# ---------- 3.2 正文区归一化：中文粗体的定界符贴合 ----------

_ASCII_PUNCTUATION = set("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")
_BOLD = re.compile(r"\*\*((?:(?!\n[ \t]*\n).)+?)\*\*", re.S)
#: 数学/代码占位符的边界字符：在 flanking 规则里等价于 `$` / 反引号（标点）
_TOKEN_EDGE = "\x00"
_THIN_SPACE = "\u2009"


def _is_punctuation(char: str) -> bool:
    if not char:
        return False
    if char == _TOKEN_EDGE:
        return True
    if char in _ASCII_PUNCTUATION:
        return True
    return unicodedata.category(char).startswith("P")


def _fix_cjk_emphasis(text: str) -> str:
    r"""按 markdown-cjk-friendly 规则修 `**粗体**` 的定界符贴合问题。

    CommonMark 要求闭合 `**` 前不能是"标点紧跟正文"；中文没有空格，
    所以 `**结论：**正文`、`**“几何不变性”**和` 都会退化成原样文本。
    处理办法：
      * 把紧贴定界符的标点挪到 `**` 外面（`**结论**：正文`）；
      * 公式/代码占位符挪不动，就在定界符外侧补一个细空格（视觉无感，规则合法）。
    """
    pieces: list[str] = []
    cursor = 0
    for match in _BOLD.finditer(text):
        start, end = match.span()
        pieces.append(text[cursor:start])
        built = "".join(pieces)
        before = built[-1] if built else ""
        inner = match.group(1)
        after = text[end] if end < len(text) else ""
        prefix = ""
        suffix = ""

        def left_ok(candidate: str) -> bool:
            if not candidate or candidate[0].isspace():
                return False
            if not _is_punctuation(candidate[0]):
                return True
            return before == "" or before.isspace() or _is_punctuation(before)

        def right_ok(candidate: str) -> bool:
            if not candidate or candidate[-1].isspace():
                return False
            if not _is_punctuation(candidate[-1]):
                return True
            return after == "" or after.isspace() or _is_punctuation(after)

        while inner and not inner.startswith(_TOKEN_EDGE) and not left_ok(inner):
            prefix += inner[0]
            inner = inner[1:]
        while inner and not inner.endswith(_TOKEN_EDGE) and not right_ok(inner):
            suffix = inner[-1] + suffix
            inner = inner[:-1]

        if not inner:
            pieces.append(match.group(0))
            cursor = end
            continue

        if inner.startswith(_TOKEN_EDGE) and not left_ok(inner):
            prefix += _THIN_SPACE
        if inner.endswith(_TOKEN_EDGE) and not right_ok(inner):
            suffix = _THIN_SPACE + suffix

        pieces.append(prefix + "**" + inner + "**" + suffix)
        cursor = end
    pieces.append(text[cursor:])
    return "".join(pieces)


# ---------- 3.3 分段扫描 ----------

def _backslashes_before(text: str, index: int) -> int:
    count = 0
    position = index - 1
    while position >= 0 and text[position] == "\\":
        count += 1
        position -= 1
    return count


def _fence_end(text: str, start: int) -> int:
    """从围栏首行起点找到闭合围栏之后的位置（未闭合就到文末）。"""
    length = len(text)
    line_end = text.find("\n", start)
    if line_end == -1:
        return length
    cursor = line_end + 1
    while cursor < length:
        next_end = text.find("\n", cursor)
        if next_end == -1:
            next_end = length
        if text[cursor:next_end].lstrip().startswith("```"):
            return next_end + 1 if next_end < length else length
        cursor = next_end + 1
    return length


def _find_backtick_run(text: str, start: int, count: int) -> int:
    needle = "`" * count
    position = start
    while True:
        found = text.find(needle, position)
        if found == -1:
            return -1
        before_ok = found == 0 or text[found - 1] != "`"
        after_ok = found + count >= len(text) or text[found + count] != "`"
        if before_ok and after_ok:
            return found
        position = found + 1


def _find_dollar(text: str, start: int, *, double: bool) -> int:
    needle = "$$" if double else "$"
    position = start
    while True:
        found = text.find(needle, position)
        if found == -1:
            return -1
        if _backslashes_before(text, found) % 2 == 1:
            position = found + 1
            continue
        if double:
            return found
        if found == start or text[found - 1].isspace():
            position = found + 1
            continue
        after = text[found + 1] if found + 1 < len(text) else ""
        if after == "$":
            position = found + 2
            continue
        if after.isdigit():
            position = found + 1
            continue
        return found


def _tokenize(text: str) -> list[tuple[str, str]]:
    """把 Markdown 切成段：text / code / math_block / math_inline。"""
    segments: list[tuple[str, str]] = []
    buffer: list[str] = []

    def flush() -> None:
        if buffer:
            segments.append(("text", "".join(buffer)))
            buffer.clear()

    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        at_line_start = index == 0 or text[index - 1] == "\n"

        if at_line_start:
            line_end = text.find("\n", index)
            if line_end == -1:
                line_end = length
            if text[index:line_end].lstrip().startswith("```"):
                end = _fence_end(text, index)
                flush()
                segments.append(("code", text[index:end]))
                index = end
                continue

        if char == "`":
            run = 1
            while index + run < length and text[index + run] == "`":
                run += 1
            closing = _find_backtick_run(text, index + run, run)
            if closing != -1:
                flush()
                segment_end = closing + run
                segments.append(("code", text[index:segment_end]))
                index = segment_end
                continue
            buffer.append(text[index:index + run])
            index += run
            continue

        if char == "\\" and _backslashes_before(text, index) % 2 == 0:
            nxt = text[index + 1] if index + 1 < length else ""
            if nxt == "[":
                close = text.find("\\]", index + 2)
                if close != -1:
                    flush()
                    segments.append(("math_block", text[index + 2:close]))
                    index = close + 2
                    continue
            if nxt == "(":
                close = text.find("\\)", index + 2)
                if close != -1:
                    flush()
                    segments.append(("math_inline", text[index + 2:close]))
                    index = close + 2
                    continue
            buffer.append(char)
            index += 1
            continue

        if char == "$":
            if index + 1 < length and text[index + 1] == "$":
                close = _find_dollar(text, index + 2, double=True)
                if close != -1:
                    flush()
                    segments.append(("math_block", text[index + 2:close]))
                    index = close + 2
                    continue
            else:
                nxt = text[index + 1] if index + 1 < length else ""
                if nxt and not nxt.isspace() and nxt != "$":
                    close = _find_dollar(text, index + 1, double=False)
                    if close != -1:
                        flush()
                        segments.append(("math_inline", text[index + 1:close]))
                        index = close + 1
                        continue
            buffer.append(char)
            index += 1
            continue

        buffer.append(char)
        index += 1

    flush()
    return segments


def _expand_ce(segments: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """正文里裸写的 `\\ce{...}`（模型忘了包数学分隔符）转成行内数学段。"""
    expanded: list[tuple[str, str]] = []
    for kind, text in segments:
        if kind != "text":
            expanded.append((kind, text))
            continue
        cursor = 0
        for match in _CE.finditer(text):
            if match.start() > cursor:
                expanded.append(("text", text[cursor:match.start()]))
            expanded.append(("math_inline", _ce_to_math(match.group(1))))
            cursor = match.end()
        if cursor < len(text):
            expanded.append(("text", text[cursor:]))
    return expanded


def _assemble(segments: list[tuple[str, str]]) -> str:
    """归一化各段并拼回 Markdown；数学/代码先用占位符隔开再修中文粗体。"""
    finals: list[str] = []
    pieces: list[str] = []
    for kind, text in segments:
        if kind == "text":
            pieces.append(text)
            continue
        if kind == "code":
            final = text
        elif kind == "math_block":
            body = _normalize_math_body(text, display=True)
            final = f"$${body}$$" if body else ""
        else:
            body = _normalize_math_body(text, display=False)
            final = f"${body}$" if body else ""
        token = f"{_TOKEN_EDGE}{len(finals)}{_TOKEN_EDGE}"
        finals.append(final)
        pieces.append(token)
    document = _fix_cjk_emphasis("".join(pieces))
    for index, final in enumerate(finals):
        document = document.replace(f"{_TOKEN_EDGE}{index}{_TOKEN_EDGE}", final)
    return document


def prepare_markdown(text: str, title: str) -> str:
    """把 AI 回复预处理成 cmarker 能吃的 Markdown。

    流程：分段（代码 / 数学 / 正文）→ 各段归一化 → 拼回 → 修中文粗体贴合。
    """
    segments = _expand_ce(_tokenize(text))
    body = _assemble(segments)
    heading = f"# {title.strip()}\n\n" if title.strip() else ""
    return heading + body


def math_to_plain_text(expression: str) -> str:
    """兜底：把数学式降级成可读文本（Typst 编译失败时用）。"""
    text = re.sub(r"\\(?:text|mathrm|mathbf|mathit|operatorname|ce)\s*\{([^{}]*)\}", r"\1", expression)
    for command, symbol in (
        (r"\xrightarrow", "→"), (r"\rightarrow", "→"), (r"\longrightarrow", "→"),
        (r"\leftarrow", "←"), (r"\uparrow", "↑"), (r"\downarrow", "↓"),
        (r"\rightleftharpoons", "⇌"), (r"\leftrightarrow", "↔"),
        (r"\times", "×"), (r"\cdot", "·"), (r"\pm", "±"), (r"\approx", "≈"),
        (r"\le", "≤"), (r"\ge", "≥"), (r"\ne", "≠"), (r"\infty", "∞"),
        (r"\ast", "∗"), (r"\star", "⋆"), (r"\dagger", "†"), (r"\ddagger", "‡"),
        (r"\prime", "′"), (r"\cdots", "⋯"), (r"\ldots", "…"), (r"\dots", "…"),
        (r"\Rightarrow", "⇒"), (r"\to", "→"), (r"\mapsto", "↦"),
    ):
        text = text.replace(command, symbol)
    text = re.sub(r"\\[a-zA-Z]+", "", text)
    text = text.replace("{", "").replace("}", "").replace("$", "").replace("\\", " ")
    return re.sub(r"\s+", " ", text).strip()


def strip_math(markdown: str) -> str:
    """把 Markdown 里的数学式全部替换成纯文本（编译失败时的降级重试）。"""
    body = re.sub(
        r"\$\$(.+?)\$\$",
        lambda match: math_to_plain_text(match.group(1)),
        markdown,
        flags=re.S,
    )
    return re.sub(
        r"\$(.+?)\$",
        lambda match: math_to_plain_text(match.group(1)),
        body,
        flags=re.S,
    )


# ---------------------------------------------------------------- Typst 模板

# 用 @@NAME@@ 占位而不是 str.format：Typst 代码里到处都是 `{ }`，
# 走 format 就得逐个转义，极易出错。
_TEMPLATE = """#set page(
  width: @@WIDTH@@pt, height: @@HEIGHT@@pt,
  margin: (left: @@ML@@pt, right: @@ML@@pt, top: @@MT@@pt, bottom: @@MB@@pt),
  fill: white,
)
#set text(font: "@@FONT@@", size: @@SIZE@@pt, lang: "zh", fill: rgb("@@INK@@"))
#set par(leading: @@LEADING@@em, justify: true)
#set heading(numbering: none)
#show heading.where(level: 1): it => block(above: 0.6em, below: 0.4em)[
  #text(size: @@SIZE@@pt * 1.45, weight: "bold")[#it.body]
]
#show heading.where(level: 2): it => block(above: 0.5em, below: 0.3em)[
  #text(size: @@SIZE@@pt * 1.22, weight: "bold")[#it.body]
]
#show heading.where(level: 3): it => block(above: 0.4em, below: 0.2em)[
  #text(size: @@SIZE@@pt * 1.08, weight: "bold")[#it.body]
]
#show strong: set text(weight: "bold")
#show link: set text(fill: rgb("#2563a0"))

// 代码：随包的 CJK 等宽字体（ASCII 等宽、中文正好 2 个字符宽）。
// 用 DejaVu Sans Mono 之类纯拉丁等宽字体时，中文只能回退到宋体——既不对齐、字号也显大。
#show raw: set text(font: ("@@CODEFONT@@", "DejaVu Sans Mono"))
#show raw.where(block: true): it => block(
  above: 0.6em, below: 0.6em, width: 100%,
  inset: 10pt, radius: 4pt, fill: rgb("#f4f6f8"), stroke: 0.4pt + rgb("#dbe3ea"),
)[#set text(size: @@SIZE@@pt * 0.86)
  #it]

// 表格：描边 + 表头底色 + 居中（cmarker 的 scope 覆盖会破坏 table 模块，
// 因此用全局 set；宽度按内容自适应）
#set table(
  stroke: 0.4pt + rgb("#c9d2dc"),
  inset: (x: 0.4em, y: 0.3em),
)
#show table: set align(center)

// 引用：左侧竖线
#show quote.where(block: true): it => block(
  above: 0.6em, below: 0.6em, inset: (left: 12pt), width: 100%,
  stroke: (left: 2.5pt + rgb("#1a94a0")),
)[#text(fill: rgb("#4b5563"))[#it.body]]

#import "@@CMARKER@@": render
#import "@@MITEX@@": mi, mitex
#import "@@MERMAN@@": mermaid

// ```mermaid 代码块 → merman 渲染（无浏览器）
#show raw.where(lang: "mermaid"): it => block(
  above: 0.8em, below: 0.8em, width: 100%,
  align(center, mermaid(it.text, width: 92%)),
)

// 公式：块级走 mitex；若带 \tag{...} 就把编号右对齐到页面右边缘
// （参数名必须叫 block 才对得上 cmarker 的调用约定，所以先把内置 block 存个别名）
#let _block = block
#let render-math(expression, block: false) = {
  if not block {
    return mi(expression)
  }
  let body = expression
  let tag = none
  let marker = "\\\\tag{"
  let at = body.position(marker)
  if at != none {
    let rest = body.slice(at + 5, body.len())
    let close = rest.position("}")
    if close != none {
      tag = rest.slice(0, close)
      body = body.slice(0, at) + body.slice(at + 5 + close + 1, body.len())
    }
  }
  if tag == none {
    return mitex("$" + body + "$")
  }
  _block(width: 100%, above: 0.8em, below: 0.8em)[
    #grid(
      columns: (1fr, auto, 1fr),
      [],
      align(center, mitex("$" + body + "$")),
      align(right, [(#tag)]),
    )
  ]
}

#render(
  read("body.md"),
  math: (expression, block: false) => render-math(expression, block: block),
)
"""


def _template_source(layout: Layout) -> str:
    substitutions = {
        "@@WIDTH@@": str(layout.page[0]),
        "@@HEIGHT@@": str(layout.page[1]),
        "@@ML@@": str(layout.margin_left),
        "@@MT@@": str(layout.margin_top),
        "@@MB@@": str(layout.margin_bottom),
        "@@SIZE@@": str(layout.font_size),
        "@@LEADING@@": f"{layout.line_height_ratio - 1.0:.2f}",
        "@@FONT@@": FONT_FAMILY,
        "@@CODEFONT@@": CODE_FONT_FAMILY,
        "@@INK@@": INK,
        "@@CMARKER@@": _CMARKER,
        "@@MITEX@@": _MITEX,
        "@@MERMAN@@": _MERMAN,
    }
    source = _TEMPLATE
    for token, value in substitutions.items():
        source = source.replace(token, value)
    if "@@" in source:
        raise CloudNotesError("Typst 模板仍有未替换的占位符")
    return source


# ---------------------------------------------------------------- 编译


def render_reply_pages(
    text: str,
    title: str,
    output_directory: Path,
    layout: Layout,
    *,
    stem: str = "reply",
    trace: Callable[[str], None] | None = None,
) -> list[Path]:
    """把一条回复渲染成 N 张页面图，返回按页序排好的路径。"""
    import typst

    if not text.strip() and not title.strip():
        raise CloudNotesError("AI 回复为空，无法排版")

    markdown = prepare_markdown(text, title)
    output_directory.mkdir(parents=True, exist_ok=True)
    emit = trace or (lambda _message: None)

    with tempfile.TemporaryDirectory(prefix="zy-typst-") as temporary:
        work = Path(temporary)
        (work / "body.md").write_text(markdown, encoding="utf-8")
        source = work / "page.typ"
        source.write_text(_template_source(layout), encoding="utf-8")
        pattern = str(output_directory / f"{stem}{{n}}.png")
        kwargs = {
            "output": pattern,
            "format": "png",
            "ppi": 72.0,                       # 1pt == 1px → 输出像素精确
            "font_paths": [str(FONT_DIR)],
            "package_path": str(PACKAGE_DIR),
            "root": str(work),
        }

        def compile_once() -> None:
            typst.compile(str(source), **kwargs)

        try:
            compile_once()
        except Exception as exc:                 # TypstError / 插件错误
            emit(f"Typst 首次编译失败（{type(exc).__name__}），改用纯文本公式重试")
            (work / "body.md").write_text(strip_math(markdown), encoding="utf-8")
            try:
                compile_once()
            except Exception as second:
                raise CloudNotesError(
                    f"页面排版失败：{type(second).__name__}: {str(second).strip()[:300]}"
                ) from second

    page_pattern = re.compile(rf"^{re.escape(stem)}(\d+)\.png$")
    rendered = sorted(
        (path for path in output_directory.glob(f"{stem}*.png") if page_pattern.match(path.name)),
        key=lambda path: int(page_pattern.match(path.name).group(1)),  # type: ignore[union-attr]
    )
    if not rendered:
        raise CloudNotesError("页面排版没有产出任何图片")
    return rendered
