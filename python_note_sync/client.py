from __future__ import annotations

import base64
import json
import random
import time
from urllib.parse import quote, urlsplit, urlunsplit

import httpx

from .crypto import decrypt_text, encrypt_text
from .models import Note, NoteResource
from .token_store import TokenRecord, TokenStore

_sleep = time.sleep

DISCOVERY_URL = "https://hagateway.zykj.org/api/discovery/"
MAX_RESOURCE_BYTES = 64 * 1024 * 1024


class CloudNotesError(RuntimeError):
    pass


class AuthenticationError(CloudNotesError):
    pass


def _require_https(url: str) -> str:
    parts = urlsplit(url)
    if (
        parts.scheme.lower() != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        raise CloudNotesError("为保护账号凭据，仅允许 HTTPS 官方 API 地址；发现服务返回了非 HTTPS 地址。")
    return url.rstrip("/")


def _normalize_oss_resource_url(url: str) -> tuple[str, bool]:
    parts = urlsplit(url)
    if parts.scheme.lower() == "https" and parts.hostname:
        return url, False
    hostname = (parts.hostname or "").lower()
    if (
        parts.scheme.lower() == "http"
        and hostname.endswith(".aliyuncs.com")
        and parts.username is None
        and parts.password is None
        and parts.port is None
    ):
        return urlunsplit(("https", parts.netloc, parts.path, parts.query, parts.fragment)), True
    return url, False


def _json_result(response: httpx.Response) -> dict:
    response.raise_for_status()
    try:
        value = response.json()
    except ValueError as exc:
        raise CloudNotesError("官方服务返回的不是有效 JSON") from exc
    if not isinstance(value, dict):
        raise CloudNotesError("官方服务返回结构无效")
    return value


def _jwt_claims(token: str) -> dict:
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
        if not isinstance(claims, dict):
            raise ValueError("JWT payload is not an object")
        return claims
    except (IndexError, ValueError, json.JSONDecodeError) as exc:
        raise CloudNotesError("登录 Token 格式无效") from exc


def _expires_at(token: str, seconds: object) -> float | None:
    try:
        claim = _jwt_claims(token).get("exp")
    except CloudNotesError:
        claim = None
    if claim is not None:
        try:
            return float(claim)
        except (TypeError, ValueError):
            pass
    try:
        return time.time() + float(seconds) if seconds is not None else None
    except (TypeError, ValueError):
        return None


class CloudNotesClient:
    def __init__(
        self,
        school_code: str,
        username: str,
        password: str,
        token_store: TokenStore | None = None,
        timeout: float = 45,
        request_delay: tuple[float, float] | None = None,
    ):
        self.school_code = school_code.strip()
        self.username = username
        self._password = password
        self.token_store = token_store
        self.http = httpx.Client(timeout=timeout, follow_redirects=False, trust_env=False)
        self.api_base = ""
        self.access_token = ""
        self.refresh_token = ""
        self.access_expires_at: float | None = None
        self.refresh_expires_at: float | None = None
        self.user_id = ""
        # 每个请求前随机等待 [min, max] 秒：把"同一秒连发一串请求"的特征摊开
        self.request_delay = request_delay
        # 目录列举缓存：parent_id → 子项列表。一次 run 内目录结构不变，
        # 而 resolve_folder 会从根目录逐级重走，急停检查又会再列一次同一个目录，
        # 缓存后空跑从 7 次目录请求降到 3 次。写入类操作会清空它。
        self._children: dict[str, list[Note]] = {}

    def close(self) -> None:
        self.http.close()

    def __enter__(self) -> CloudNotesClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def login(self) -> None:
        if not self.school_code:
            raise CloudNotesError("学校代码不能为空")
        response = self.http.get(DISCOVERY_URL + quote(self.school_code, safe=""))
        discovery = _json_result(response)
        server = discovery.get("server")
        if not isinstance(server, str):
            raise CloudNotesError("学校发现结果缺少 server 地址")
        self.api_base = _require_https(server)

        cached = self.token_store.load() if self.token_store else None
        if cached and self._same_origin(cached.api_base, self.api_base):
            self._use_tokens(cached)
            now = time.time()
            if (
                self.access_expires_at is not None
                and self.access_expires_at <= now + 300
                and (self.refresh_expires_at is None or self.refresh_expires_at > now)
                and self._refresh()
            ):
                self._load_user()
                return
            if self.access_expires_at is None or self.access_expires_at > now:
                try:
                    self._load_user()
                    return
                except AuthenticationError:
                    pass

        self._password_login()
        self._load_user()

    @staticmethod
    def _same_origin(first: str, second: str) -> bool:
        left, right = urlsplit(first), urlsplit(second)
        return (
            left.scheme.lower(),
            (left.hostname or "").lower(),
            left.port,
        ) == (
            right.scheme.lower(),
            (right.hostname or "").lower(),
            right.port,
        )

    def _use_tokens(self, record: TokenRecord) -> None:
        self.access_token = record.access_token
        self.refresh_token = record.refresh_token
        self.access_expires_at = record.access_expires_at
        self.refresh_expires_at = record.refresh_expires_at

    def _password_login(self) -> None:
        response = self.http.post(
            f"{self.api_base}/api/TokenAuth/Login",
            json={"userName": self.username, "password": self._password, "clientType": 1},
            headers={"Accept": "application/json"},
        )
        result = _json_result(response).get("result") or {}
        access = str(result.get("accessToken") or "")
        if not access:
            raise CloudNotesError("官方登录未返回 accessToken")
        self.access_token = access
        self.refresh_token = str(result.get("refreshToken") or "")
        self.access_expires_at = _expires_at(access, result.get("expireInSeconds"))
        self.refresh_expires_at = _expires_at(
            self.refresh_token, result.get("refreshExpireInSeconds")
        ) if self.refresh_token else None
        self._save_tokens()

    def _save_tokens(self) -> None:
        if self.token_store and self.access_token:
            self.token_store.save(TokenRecord(
                api_base=self.api_base,
                access_token=self.access_token,
                refresh_token=self.refresh_token,
                access_expires_at=self.access_expires_at,
                refresh_expires_at=self.refresh_expires_at,
            ))

    def _auth_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.access_token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def _refresh(self) -> bool:
        if not self.refresh_token or not self.access_token:
            return False
        response = self.http.post(
            f"{self.api_base}/api/TokenAuth/RefreshToken",
            headers={
                "Authorization": f"Bearer {self.access_token}",
                "refreshtoken": self.refresh_token,
                "Content-Type": "application/json",
            },
        )
        if response.status_code != 200:
            return False
        result = _json_result(response).get("result") or {}
        access = result.get("accessToken")
        if not access:
            return False
        self.access_token = str(access)
        self.refresh_token = str(result.get("refreshToken") or self.refresh_token)
        self.access_expires_at = _expires_at(
            self.access_token, result.get("expireInSeconds")
        )
        self.refresh_expires_at = _expires_at(
            self.refresh_token, result.get("refreshExpireInSeconds")
        ) or self.refresh_expires_at
        self._save_tokens()
        return True

    def _throttled_request(self, method: str, path: str, **kwargs: object) -> httpx.Response:
        """带"人类间隔"和退避重试的单次请求。

        · ``request_delay`` 让相邻请求之间随机停顿，避免毫秒级连发；
        · 429/502/503/504 视为服务端限流或抖动，按 Retry-After / 指数退避重试两次。
        """
        last: httpx.Response | None = None
        for attempt in range(3):
            if self.request_delay:
                low, _high = self.request_delay
                high = _high
                if high > low:
                    _sleep(random.uniform(low, high))
                elif low > 0:
                    _sleep(low)
            response = self.http.request(
                method, f"{self.api_base}{path}", headers=self._auth_headers(), **kwargs
            )
            last = response
            if response.status_code not in (429, 502, 503, 504) or attempt == 2:
                return response
            try:
                wait = float(response.headers.get("Retry-After") or 0)
            except (TypeError, ValueError):
                wait = 0.0
            _sleep(wait if wait > 0 else 5.0 * (2**attempt))
        return last if last is not None else self.http.request(method, path, **kwargs)

    def _request(self, method: str, path: str, **kwargs: object) -> httpx.Response:
        response = self._throttled_request(method, path, **kwargs)
        if response.status_code == 401 and self._refresh():
            response = self._throttled_request(method, path, **kwargs)
        if response.status_code == 401:
            self._password_login()
            response = self._throttled_request(method, path, **kwargs)
        if response.status_code == 401:
            raise AuthenticationError("登录已失效，请重新验证保存在系统凭据库中的账号")
        return response

    def _load_user(self) -> None:
        response = self._request("GET", "/api/services/app/User/GetInfoAsync")
        payload = _json_result(response).get("result") or {}
        user_id = payload.get("userId") or payload.get("id")
        if user_id is None:
            claims = _jwt_claims(self.access_token)
            user_id = claims.get("sub") or claims.get("nameid")
        if user_id is None:
            raise CloudNotesError("无法从官方用户信息中确定 userId")
        self.user_id = str(user_id)

    def _cloud_data(self, method: str, endpoint: str, *, query: str | None = None, body: object = None) -> dict:
        path = endpoint
        if query is not None:
            # CloudNotes treats the entire query string as the ciphertext; it is not
            # a conventional key=value parameter. Match the frontend's raw `?{base64}`.
            path += "?" + encrypt_text(query)
        content = encrypt_text(json.dumps(body, ensure_ascii=False, separators=(",", ":"))) if body is not None else None
        try:
            response = self._request(method, path, content=content)
            data = _json_result(response)
        except httpx.HTTPStatusError as exc:
            raise CloudNotesError(
                f"CloudNotes 接口返回 HTTP {exc.response.status_code}: {endpoint}"
            ) from exc
        if data.get("code") != 0:
            raise CloudNotesError(str(data.get("msg") or f"CloudNotes 接口失败: {endpoint}"))
        encrypted = data.get("data")
        if not encrypted:
            return {}
        try:
            decoded = json.loads(decrypt_text(str(encrypted)))
        except (ValueError, TypeError) as exc:
            raise CloudNotesError(f"CloudNotes 响应无法解密: {endpoint}") from exc
        return decoded if isinstance(decoded, dict) else {"value": decoded}

    def list_children(self, parent_id: str = "0") -> list[Note]:
        """列出一个目录下的子项；同一 parent_id 在一次 run 内只请求一次。"""
        cached = self._children.get(str(parent_id))
        if cached is not None:
            return cached
        result = self._cloud_data(
            "GET",
            "/CloudNotes/api/Notes/GetByParentId",
            query=f"parentid={parent_id}&isNoteNode=true",
        )
        values = result.get("noteList") or []
        notes = [
            Note.from_api(value)
            for value in values
            if isinstance(value, dict) and not value.get("isRecycleBin")
        ]
        self._children[str(parent_id)] = notes
        return notes

    def invalidate_children(self) -> None:
        """清空目录缓存：写入（新建/改名/上传）之后调用。"""
        self._children.clear()

    def get_all_notes(self) -> list[Note]:
        result = self._cloud_data("GET", "/CloudNotes/api/Notes/GetAll")
        values = result.get("noteList") or []
        return [Note.from_api(value) for value in values if isinstance(value, dict)]

    def resolve_folder(self, path: str) -> str:
        return self.resolve_folder_details(path)["id"]

    def resolve_folder_details(self, path: str) -> dict:
        parts = [part.strip() for part in path.replace("\\", "/").split("/") if part.strip()]
        parent_id = "0"
        resolved = []
        for part in parts:
            matches = [note for note in self.list_children(parent_id) if note.type == 0 and note.file_name == part]
            if len(matches) != 1:
                raise CloudNotesError(f"目录路径不唯一或不存在：{part}（父目录 ID {parent_id}）")
            parent_id = matches[0].file_id
            resolved.append({"name": part, "fileId": parent_id})
        return {"path": "/".join(parts), "id": parent_id, "components": resolved}

    def get_resources(self, file_id: str) -> list[NoteResource]:
        result = self._cloud_data(
            "GET",
            "/CloudNotes/api/Resources/GetByFileId",
            query=f"fileId={file_id}",
        )
        values = result.get("resourceList") or []
        resources: list[NoteResource] = []
        for value in values:
            if not isinstance(value, dict):
                continue
            url = str(value.get("ossImageUrl") or "")
            if not url:
                if not any(
                    value.get(key)
                    for key in ("id", "fileName", "filePath", "resourceName", "path")
                ):
                    continue
            else:
                url, _ = _normalize_oss_resource_url(url)
            resources.append(NoteResource(
                page_index=int(value.get("pageIndex") or 0),
                resource_type=int(value.get("resourceType") or 0),
                url=url,
                raw=value,
            ))
        return resources

    def download_resource(self, resource: NoteResource) -> bytes:
        if not resource.url:
            raise CloudNotesError(
                f"官方资源清单包含资源但没有 ossImageUrl: "
                f"{resource.raw.get('id') or resource.raw.get('fileName') or 'unknown'}"
            )
        if urlsplit(resource.url).scheme.lower() != "https":
            raise CloudNotesError("资源地址不是 HTTPS；为避免明文传输，已拒绝下载")
        with self.http.stream("GET", resource.url) as response:
            if response.is_redirect:
                raise CloudNotesError("资源服务器要求重定向；客户端不会跟随重定向")
            response.raise_for_status()
            length = response.headers.get("Content-Length")
            if length and int(length) > MAX_RESOURCE_BYTES:
                raise CloudNotesError("单个笔记资源超过 64 MiB 安全上限")
            chunks: list[bytes] = []
            size = 0
            for chunk in response.iter_bytes():
                size += len(chunk)
                if size > MAX_RESOURCE_BYTES:
                    raise CloudNotesError("单个笔记资源超过 64 MiB 安全上限")
                chunks.append(chunk)
            return b"".join(chunks)

    @property
    def account_key(self) -> str:
        return f"{urlsplit(self.api_base).netloc.lower()}|{self.user_id}"
