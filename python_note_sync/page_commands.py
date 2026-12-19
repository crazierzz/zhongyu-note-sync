from __future__ import annotations

from dataclasses import dataclass

from .client import CloudNotesError


@dataclass(frozen=True)
class PageCommands:
    prompt: str
    include_image: bool
    model_ref: str | None


def parse_page_commands(text: str) -> PageCommands:
    prompt_lines: list[str] = []
    include_image = False
    model_ref: str | None = None

    for line in text.splitlines():
        command = line.strip()
        if command == "!image":
            include_image = True
            continue
        if command == "!model" or command.startswith("!model "):
            if model_ref is not None:
                raise CloudNotesError("同一页面只能指定一次 !model")
            parts = command.split(maxsplit=1)
            if len(parts) != 2 or not parts[1].strip():
                raise CloudNotesError("模型命令格式应为：!model 假名")
            model_ref = parts[1].strip()
            continue
        prompt_lines.append(line)

    # 允许空提示词：整页只有 `!image`（或页面本身没文字）时由调用方补默认提示词。
    prompt = "\n".join(prompt_lines).strip()
    return PageCommands(prompt, include_image, model_ref)
