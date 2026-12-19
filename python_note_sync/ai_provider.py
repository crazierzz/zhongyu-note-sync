"""AI provider 配置与调用。

**核心模型：假名 →（provider, 模型, 思考强度）**，一个假名就是一套完整的选择：

```json
{
  "format": "zhongyu-ai-providers",
  "version": 2,
  "default_alias": "快",
  "aliases": {
    "快": {"provider": "ds", "model": "deepseek-flash", "reasoning_effort": "none"},
    "深": {"provider": "ds", "model": "deepseek-reasoner", "reasoning_effort": "high"}
  },
  "providers": {"ds": {"base_url": "https://api.deepseek.com"}},
  "system_prompt": "..."
}
```

笔记里只写 `!model 深`；没写就沿用该笔记上一页用过的假名，再没有就用 `default_alias`。
思考强度跟着假名走，因此不再有"给模型单独设强度"或"锁定模型"的概念。
"""

from __future__ import annotations

import base64
import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from . import secrets
from .client import CloudNotesError

AI_CREDENTIAL_SERVICE = secrets.AI_SERVICE
DEFAULT_AI_CONFIG = Path.home() / ".zhongyu-note-sync" / "ai.json"
#: 输出上限默认**不发送**：交给 provider 自己的默认值。
#: 原因：max_tokens 是"推理 + 正文"的总和，写死任何数字都可能被推理吃掉
#: （线上实测：推理 14K 字符把 8K 额度耗尽，正文只剩 272 字符）。
#: DeepSeek 官方：非思考模式默认 8K、思考模式默认 64K（reasoning_effort=max 时 128K），
#: 上限 384K；不填即用这些默认。
DEFAULT_MAX_OUTPUT_TOKENS: int | None = None
#: 不发送 max_tokens 时，估算上下文预算用的输出预留
ASSUMED_OUTPUT_TOKENS = 32768
#: 上下文窗口默认值：按 256K 估。**必须与模型真实窗口一致**，否则历史预算会算错。
DEFAULT_CONTEXT_WINDOW_TOKENS = 262144
_MAX_IMAGE_BYTES = 8 * 1024 * 1024
_ALIAS = re.compile(r"^[A-Za-z0-9_\-\u4e00-\u9fff]{1,32}$")
_PROVIDER_ID = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
_REPLY_FORMAT_INSTRUCTIONS = (
    "回复将以 Markdown 排版成图片。数学公式必须使用固定分隔符："
    r"行内公式写作 \(...\)，独立公式写作 \[...\]。"
    "不要使用 $...$ 或 $$...$$ 作为公式分隔符；代码中的公式示例保持为代码。"
)

REASONING_EFFORTS = ("none", "low", "medium", "high", "max")
DEFAULT_REASONING_EFFORT = "none"


def normalize_effort(value: object, *, allow_none: bool = True) -> str:
    text = str(value or "").strip().lower()
    if allow_none and not text:
        return DEFAULT_REASONING_EFFORT
    if text not in REASONING_EFFORTS:
        raise CloudNotesError(
            f"思考强度只能是 {'/'.join(REASONING_EFFORTS)} 之一，收到：{value!r}"
        )
    return text


@dataclass(frozen=True)
class ModelConfig:
    """解析假名之后拿到的调用参数。"""

    model_id: str
    context_window_tokens: int = DEFAULT_CONTEXT_WINDOW_TOKENS
    #: None = 不发送 max_tokens，使用 provider 默认
    max_output_tokens: int | None = DEFAULT_MAX_OUTPUT_TOKENS
    reasoning_effort: str = DEFAULT_REASONING_EFFORT


@dataclass(frozen=True)
class ProviderConfig:
    provider_id: str
    base_url: str


@dataclass(frozen=True)
class AliasEntry:
    """假名绑定：一套完整的模型选择。"""

    alias: str
    provider_id: str
    model_id: str
    reasoning_effort: str = DEFAULT_REASONING_EFFORT
    context_window_tokens: int = DEFAULT_CONTEXT_WINDOW_TOKENS
    max_output_tokens: int | None = DEFAULT_MAX_OUTPUT_TOKENS

    def describe(self) -> str:
        return f"{self.provider_id}/{self.model_id}（思考强度 {self.reasoning_effort}）"


class AIProviderRegistry:
    def __init__(self, path: Path = DEFAULT_AI_CONFIG):
        self.path = path
        self.providers: dict[str, ProviderConfig] = {}
        self.aliases: dict[str, AliasEntry] = {}
        self.default_alias = ""
        self.system_prompt = "你是一个认真、清晰、尊重用户上下文的助手。"
        #: 读到旧版本配置时置 True，下一次保存会写成 v2
        self.needs_save = False
        if path.exists():
            self._load()

    # ------------------------------------------------------------ 读取

    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise CloudNotesError(f"无法读取 AI provider 配置：{self.path}") from exc
        if not isinstance(data, dict) or data.get("format") != "zhongyu-ai-providers":
            raise CloudNotesError("AI provider 配置格式无法识别，拒绝覆盖")

        version = data.get("version")
        if version == 1:
            self._load_v1(data)
            return
        if version != 2:
            raise CloudNotesError(f"AI provider 配置版本不支持：{version}")
        self._load_v2(data)

    def _load_v1(self, data: dict) -> None:
        """v1（provider.models + supports_images）→ v2（假名绑定）。

        · 每个模型变成一个同名假名，思考强度取模型上记录值或全局默认；
        · v1 的 aliases（alias → provider/model）合并进来；
        · 旧字段 supports_images 忽略（现在一律按支持图片处理）。
        """
        legacy_default_effort = (
            normalize_effort(data.get("default_reasoning_effort", ""), allow_none=False)
            if data.get("default_reasoning_effort") else DEFAULT_REASONING_EFFORT
        )
        providers: dict[str, ProviderConfig] = {}
        aliases: dict[str, AliasEntry] = {}
        default_ref = str(data.get("default_model") or "")
        default_alias = ""

        for provider_id, raw in (data.get("providers") or {}).items():
            _validate_provider_id(provider_id)
            base_url = _validate_base_url(str(raw.get("base_url") or ""))
            providers[provider_id] = ProviderConfig(provider_id, base_url)
            for model_id, model_data in (raw.get("models") or {}).items():
                effort = (
                    normalize_effort(model_data.get("reasoning_effort", ""), allow_none=False)
                    if model_data.get("reasoning_effort") else legacy_default_effort
                )
                alias = model_id if model_id not in aliases else f"{provider_id}-{model_id}"
                _validate_alias(alias)
                aliases[alias] = AliasEntry(
                    alias=alias,
                    provider_id=provider_id,
                    model_id=str(model_id),
                    reasoning_effort=effort,
                    context_window_tokens=int(
                        model_data.get("context_window_tokens", DEFAULT_CONTEXT_WINDOW_TOKENS)
                    ),
                    max_output_tokens=_optional_output_tokens(
                        model_data.get("max_output_tokens"),
                        context=int(model_data.get(
                            "context_window_tokens", DEFAULT_CONTEXT_WINDOW_TOKENS)),
                    ),
                )
                if f"{provider_id}/{model_id}" == default_ref:
                    default_alias = alias

        for alias, target in (data.get("aliases") or {}).items():
            _validate_alias(alias)
            provider_id, _, model_id = str(target).partition("/")
            if provider_id not in providers:
                continue
            aliases[alias] = AliasEntry(
                alias=alias,
                provider_id=provider_id,
                model_id=model_id,
                reasoning_effort=legacy_default_effort,
            )

        self.providers = providers
        self.aliases = aliases
        self.default_alias = default_alias or next(iter(aliases), "")
        self.system_prompt = _load_prompt(data, self.system_prompt)
        self.needs_save = True

    def _load_v2(self, data: dict) -> None:
        providers: dict[str, ProviderConfig] = {}
        for provider_id, raw in (data.get("providers") or {}).items():
            _validate_provider_id(provider_id)
            if not isinstance(raw, dict):
                raise CloudNotesError(f"AI provider 配置无效：{provider_id}")
            providers[provider_id] = ProviderConfig(
                provider_id, _validate_base_url(str(raw.get("base_url") or ""))
            )

        aliases: dict[str, AliasEntry] = {}
        for alias, raw in (data.get("aliases") or {}).items():
            _validate_alias(alias)
            if not isinstance(raw, dict):
                raise CloudNotesError(f"假名配置无效：{alias}")
            provider_id = str(raw.get("provider") or "")
            model_id = str(raw.get("model") or "").strip()
            if provider_id not in providers:
                raise CloudNotesError(f"假名 {alias} 指向不存在的 provider：{provider_id}")
            if not model_id:
                raise CloudNotesError(f"假名 {alias} 缺少模型 ID")
            aliases[alias] = AliasEntry(
                alias=alias,
                provider_id=provider_id,
                model_id=model_id,
                reasoning_effort=normalize_effort(
                    raw.get("reasoning_effort", ""), allow_none=False
                ) if raw.get("reasoning_effort") else DEFAULT_REASONING_EFFORT,
                context_window_tokens=int(
                    raw.get("context_window_tokens", DEFAULT_CONTEXT_WINDOW_TOKENS)
                ),
                max_output_tokens=_optional_output_tokens(
                    raw.get("max_output_tokens"),
                    context=int(raw.get(
                        "context_window_tokens", DEFAULT_CONTEXT_WINDOW_TOKENS)),
                ),
            )

        self.providers = providers
        self.aliases = aliases
        default_alias = str(data.get("default_alias") or "")
        if default_alias and default_alias not in aliases:
            raise CloudNotesError(f"default_alias 指向不存在的假名：{default_alias}")
        self.default_alias = default_alias or next(iter(aliases), "")
        self.system_prompt = _load_prompt(data, self.system_prompt)

    # ------------------------------------------------------------ 保存

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "format": "zhongyu-ai-providers",
            "version": 2,
            "default_alias": self.default_alias,
            "system_prompt": self.system_prompt,
            "providers": {
                pid: {"base_url": provider.base_url}
                for pid, provider in self.providers.items()
            },
            "aliases": {
                alias: {
                    "provider": entry.provider_id,
                    "model": entry.model_id,
                    "reasoning_effort": entry.reasoning_effort,
                    "context_window_tokens": entry.context_window_tokens,
                    **({"max_output_tokens": entry.max_output_tokens}
                       if entry.max_output_tokens is not None else {}),
                }
                for alias, entry in self.aliases.items()
            },
        }
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", prefix=".ai-config-",
                dir=self.path.parent, delete=False,
            ) as output:
                temporary = Path(output.name)
                json.dump(payload, output, ensure_ascii=False, indent=2)
                output.flush()
                os.fsync(output.fileno())
            temporary.replace(self.path)
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()
        self.needs_save = False

    # ------------------------------------------------------------ 解析

    def entry(self, alias: str) -> AliasEntry:
        text = (alias or "").strip()
        if not text:
            raise CloudNotesError(
                "没有指定假名；请先用 ai-provider add-provider 加 provider，"
                "或在笔记里写 !model <假名>"
            )
        entry = self.aliases.get(text)
        if entry is None:
            raise CloudNotesError(f"未知的模型假名：{text}；可用：{self.alias_hint()}")
        return entry

    def spec(self, alias: str) -> tuple[ProviderConfig, ModelConfig]:
        """假名 → (provider, 调用参数)。"""
        entry = self.entry(alias)
        provider = self.providers.get(entry.provider_id)
        if provider is None:
            raise CloudNotesError(f"假名 {entry.alias} 指向的 provider 不存在：{entry.provider_id}")
        return provider, ModelConfig(
            model_id=entry.model_id,
            context_window_tokens=entry.context_window_tokens,
            max_output_tokens=entry.max_output_tokens,
            reasoning_effort=entry.reasoning_effort,
        )

    def alias_hint(self) -> str:
        if not self.aliases:
            return "（尚未配置假名，用 ai-provider set-alias 添加）"
        return "、".join(self.aliases)

    # ------------------------------------------------------------ 修改

    def add_provider(self, provider_id: str, base_url: str, api_key: str) -> bool:
        """新增或更新一个 provider（只管地址与密钥；模型通过 set-alias 配置）。

        返回 True 表示新建，False 表示更新已有 provider。
        """
        _validate_provider_id(provider_id)
        if not api_key.strip():
            raise CloudNotesError("API key 不能为空")
        normalized = _validate_base_url(base_url)
        created = provider_id not in self.providers
        self.providers[provider_id] = ProviderConfig(provider_id, normalized)
        # 先写密钥再写配置：配置写成功就一定能用；反之最多留一个无主密钥（无害）
        secrets.set(AI_CREDENTIAL_SERVICE, provider_id, api_key.strip())
        self._save()
        return created

    def add_alias(
        self,
        alias: str,
        *,
        provider_id: str,
        model_id: str,
        reasoning_effort: str = DEFAULT_REASONING_EFFORT,
        context_window_tokens: int = DEFAULT_CONTEXT_WINDOW_TOKENS,
        max_output_tokens: int | None = DEFAULT_MAX_OUTPUT_TOKENS,
        make_default: bool = False,
    ) -> AliasEntry:
        _validate_alias(alias)
        if provider_id not in self.providers:
            raise CloudNotesError(f"没有这个 provider：{provider_id}")
        if not model_id.strip():
            raise CloudNotesError("模型 ID 不能为空")
        _validate_limits(context_window_tokens, max_output_tokens)
        entry = AliasEntry(
            alias=alias,
            provider_id=provider_id,
            model_id=model_id.strip(),
            reasoning_effort=normalize_effort(reasoning_effort),
            context_window_tokens=context_window_tokens,
            max_output_tokens=max_output_tokens,
        )
        self.aliases[alias] = entry
        if make_default or not self.default_alias:
            self.default_alias = alias
        self._save()
        return entry

    def set_default(self, alias: str) -> str:
        entry = self.entry(alias)
        self.default_alias = entry.alias
        self._save()
        return entry.alias

    def remove_alias(self, alias: str) -> None:
        if alias not in self.aliases:
            raise CloudNotesError(f"没有这个假名：{alias}")
        del self.aliases[alias]
        if self.default_alias == alias:
            self.default_alias = next(iter(self.aliases), "")
        self._save()

    def remove_provider(self, provider_id: str) -> None:
        if provider_id not in self.providers:
            raise CloudNotesError(f"没有这个 provider：{provider_id}")
        del self.providers[provider_id]
        for alias in [a for a, e in self.aliases.items() if e.provider_id == provider_id]:
            del self.aliases[alias]
        if self.default_alias not in self.aliases:
            self.default_alias = next(iter(self.aliases), "")
        secrets.delete(AI_CREDENTIAL_SERVICE, provider_id)
        self._save()

    def set_api_key(self, provider_id: str, api_key: str) -> None:
        if provider_id not in self.providers:
            raise CloudNotesError(f"没有这个 provider：{provider_id}")
        if not api_key.strip():
            raise CloudNotesError("API key 不能为空")
        secrets.set(AI_CREDENTIAL_SERVICE, provider_id, api_key.strip())

    # ------------------------------------------------------------ 展示

    def list_public(self) -> dict:
        return {
            "defaultAlias": self.default_alias,
            "aliases": [
                {
                    "alias": alias,
                    "provider": entry.provider_id,
                    "model": entry.model_id,
                    "reasoningEffort": entry.reasoning_effort,
                    "contextWindowTokens": entry.context_window_tokens,
                    "maxOutputTokens": entry.max_output_tokens,
                    "isDefault": alias == self.default_alias,
                }
                for alias, entry in sorted(self.aliases.items())
            ],
            "providers": [
                {
                    "id": provider.provider_id,
                    "baseUrl": provider.base_url,
                    "apiKeyConfigured": bool(
                        secrets.get(AI_CREDENTIAL_SERVICE, provider.provider_id)
                    ),
                }
                for provider in self.providers.values()
            ],
        }


def _validate_alias(alias: str) -> None:
    if not isinstance(alias, str) or not _ALIAS.fullmatch(alias):
        raise CloudNotesError(
            "模型假名只能包含字母、数字、下划线、连字符或汉字（不超过 32 字符，不能含 /）"
        )


def _validate_provider_id(provider_id: str) -> None:
    if not _PROVIDER_ID.fullmatch(str(provider_id or "")):
        raise CloudNotesError("provider ID 仅允许字母、数字、下划线和连字符")


def _optional_output_tokens(value: object, *, context: int) -> int | None:
    """max_output_tokens：缺失或 0 → None（不发送，交给 provider）。"""
    if value in (None, "", 0):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise CloudNotesError(f"max_output_tokens 无效：{value!r}") from exc
    if number < 1 or number >= context:
        raise CloudNotesError("max_output_tokens 必须 ≥1 且小于 context_window_tokens")
    return number


def _validate_limits(context: int, output: int | None) -> None:
    if context < 256:
        raise CloudNotesError("context_window_tokens 至少 256")
    if output is not None and (output < 1 or output >= context):
        raise CloudNotesError("max_output_tokens 必须 ≥1 且小于 context_window_tokens")


def _load_prompt(data: dict, fallback: str) -> str:
    value = data.get("system_prompt", fallback)
    if not isinstance(value, str) or not value.strip():
        raise CloudNotesError("AI system prompt 必须为非空字符串")
    return value


def _validate_base_url(value: str) -> str:
    parts = urlsplit(value.strip())
    if (
        parts.scheme.lower() != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        raise CloudNotesError("OpenAI-compatible base URL 必须是无凭据的 HTTPS URL")
    return value.strip().rstrip("/")


def api_key_for(provider: ProviderConfig) -> str:
    value = secrets.get(AI_CREDENTIAL_SERVICE, provider.provider_id)
    if not value:
        raise CloudNotesError(f"Windows Credential Manager 中未配置 provider API key：{provider.provider_id}")
    return value


def _image_content(path: Path) -> tuple[str, int]:
    try:
        content = path.read_bytes()
    except OSError as exc:
        raise CloudNotesError("无法读取对话图片") from exc
    if len(content) > _MAX_IMAGE_BYTES:
        raise CloudNotesError("对话图片超过 8 MiB 限制")
    # 官方按**内容**判断格式（不信任扩展名/MIME）；支持 JPEG/PNG/GIF/WebP
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif content.startswith(b"\xff\xd8"):
        mime = "image/jpeg"
    elif content.startswith((b"GIF87a", b"GIF89a")):
        mime = "image/gif"
    elif content.startswith(b"RIFF") and content[8:12] == b"WEBP":
        mime = "image/webp"
    else:
        raise CloudNotesError("对话图片格式仅支持 PNG、JPEG、GIF 或 WebP")
    encoded = base64.b64encode(content).decode("ascii")
    return f"data:{mime};base64,{encoded}", len(content)


def _tokens_approx(content: object) -> int:
    if isinstance(content, str):
        return max(1, (len(content) + 3) // 4)
    if isinstance(content, list):
        total = 0
        for item in content:
            if isinstance(item, dict):
                total += _tokens_approx(item.get("text", ""))
                if item.get("type") == "image_url":
                    total += 1024
        return total
    return 1


@dataclass(frozen=True)
class Completion:
    """一次模型调用的结果：正文 + （可选）推理过程 + 结束原因。"""

    text: str
    reasoning: str = ""
    finish_reason: str = ""


def build_messages(
    system_prompt: str,
    history: list[dict],
    user_text: str,
    image_path: Path | None,
    model: ModelConfig,
) -> list[dict]:
    effective_system_prompt = (
        f"{system_prompt.rstrip()}\n\n{_REPLY_FORMAT_INSTRUCTIONS}"
    )
    current_content: str | list[dict] = user_text
    if image_path is not None:
        data_url, _ = _image_content(image_path)
        current_content = [
            {"type": "text", "text": user_text},
            {"type": "image_url", "image_url": {"url": data_url}},
        ]
    base = [{"role": "system", "content": effective_system_prompt}]
    current = {"role": "user", "content": current_content}
    fixed_tokens = _tokens_approx(effective_system_prompt) + _tokens_approx(current_content)
    reserve = model.max_output_tokens or ASSUMED_OUTPUT_TOKENS
    budget = model.context_window_tokens - reserve - fixed_tokens
    if budget < 0:
        raise CloudNotesError("当前提示词超过所选模型配置的上下文限制")

    selected: list[dict] = []
    used = 0
    for turn in reversed(history):
        user_content: str | list[dict] = str(turn["prompt_text"])
        historical_image = turn.get("image_path")
        if historical_image:
            # 缓存图可能被清理/手工删除：历史轮次缺图就退化成纯文本，
            # 不能让整轮对话因为一张旧图失败（当前轮的图缺失仍然直接报错）。
            try:
                data_url, _ = _image_content(Path(historical_image))
            except CloudNotesError:
                data_url = ""
            if data_url:
                user_content = [
                    {"type": "text", "text": user_content},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ]
        user_message = {"role": "user", "content": user_content}
        assistant_message = {"role": "assistant", "content": str(turn["reply_text"])}
        turn_messages = [user_message, assistant_message]
        turn_tokens = sum(_tokens_approx(message["content"]) for message in turn_messages)
        if used + turn_tokens > budget:
            break
        selected[0:0] = turn_messages
        used += turn_tokens
    return base + selected + [current]


def request_completion(
    provider: ProviderConfig,
    model: ModelConfig,
    messages: list[dict],
    timeout: float = 120,
    *,
    reasoning_effort: str | None = None,
) -> Completion:
    """调用 OpenAI 兼容的 `/chat/completions`。

    `reasoning_effort`（none/low/medium/high）会作为 `reasoning_effort` 参数发出；
    值为 none 时不发该参数，交给 provider 的默认行为。
    返回正文，并把 provider 回传的推理内容（`reasoning_content` / `reasoning`）一并带回。
    """
    api_key = api_key_for(provider)
    url = provider.base_url + "/chat/completions"
    effort = normalize_effort(reasoning_effort or model.reasoning_effort)
    payload: dict = {"model": model.model_id, "messages": messages}
    if model.max_output_tokens is not None:
        # 不设就沿用 provider 默认（思考模式通常 64K）；写死小值会截断思考模型
        payload["max_tokens"] = model.max_output_tokens
    if effort != "none":
        payload["reasoning_effort"] = effort
    try:
        response = httpx.post(
            url,
            json=payload,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
        )
    except httpx.HTTPError as exc:
        raise CloudNotesError(
            f"AI provider 请求失败：{provider.provider_id}（{type(exc).__name__}）"
        ) from exc
    if response.status_code < 200 or response.status_code >= 300:
        raise CloudNotesError(
            f"AI provider 返回 HTTP {response.status_code}：{provider.provider_id}"
        )
    try:
        body = response.json()
        choice = body["choices"][0]
        message = choice["message"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise CloudNotesError(f"AI provider 响应结构无效：{provider.provider_id}") from exc

    reasoning = _reasoning_text(message)
    text = _message_text(message.get("content"))
    finish_reason = str(choice.get("finish_reason") or "")
    if not text:
        raise CloudNotesError(
            _empty_reply_reason(provider, choice, message, reasoning)
        )
    return Completion(text=text, reasoning=reasoning, finish_reason=finish_reason)


def _empty_reply_reason(
    provider: ProviderConfig, choice: dict, message: dict, reasoning: str
) -> str:
    """正文为空时给出可定位的信息，而不是一句"返回空回复"。"""
    finish = choice.get("finish_reason")
    fields = ",".join(sorted(str(key) for key in message)) or "（无）"
    content = message.get("content")
    shape = (
        f"list[{len(content)}]" if isinstance(content, list)
        else f"{type(content).__name__}({len(content) if isinstance(content, str) else '-'})"
    )
    detail = (
        f"AI provider 返回空回复：{provider.provider_id}"
        f"（finish_reason={finish}，消息字段={fields}，content={shape}，"
        f"推理长度={len(reasoning)}）"
    )
    if finish == "length" and reasoning:
        return detail + "。推理已用尽输出上限：降低思考强度，或调大假名的 max_output_tokens"
    if reasoning:
        return detail + "。只有推理内容、没有正文：确认该模型的回复字段是否为 content"
    if finish == "length":
        return detail + "。输出被截断且无正文：调大假名的 max_output_tokens"
    return detail + "。检查模型是否兼容 OpenAI /chat/completions 的 content 字段"


def _message_text(content: object) -> str:
    if isinstance(content, list):
        return "\n".join(
            item["text"]
            for item in content
            if isinstance(item, dict) and isinstance(item.get("text"), str)
        ).strip()
    if isinstance(content, str):
        return content.strip()
    return ""


def _reasoning_text(message: dict) -> str:
    """兼容不同 provider 的推理字段：DeepSeek `reasoning_content`、OpenRouter `reasoning`。"""
    for key in ("reasoning_content", "reasoning"):
        value = message.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, dict):
            for inner in ("content", "text", "summary"):
                candidate = value.get(inner)
                if isinstance(candidate, str) and candidate.strip():
                    return candidate.strip()
    return ""
