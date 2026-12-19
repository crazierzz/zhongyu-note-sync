"""云笔记低层传输：STS 临时凭证、OSS 直传、加密封包与资源/笔记写入。

本模块只负责"把字节可靠地送上去"，不关心页面内容格式（见 page_builder）。
签名与加密细节来自上游逆向实现，见 AI_HELPER_LICENSE；改动时务必保持：

* STS 的 `sign` 里 `fc` 是字符串 "note_v2"，而 body 里 `fc` 是数字 1（照抄官方）；
* OSS V1 签名不含 URL scheme，所以 http 的 `*.aliyuncs.com` 可以安全升级成 https；
* `Resources/AddOrUpdate` / `Notes/AddOrUpdate` 的 body 必须是密文。
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import json
import random
import sys
import time
import urllib.error
import urllib.request
import uuid
from urllib.parse import urlsplit, urlunsplit

from .client import CloudNotesError
from .clock import service_stamp


class ZhongYuError(CloudNotesError):
    """传输层错误（与 client 的 CloudNotesError 同源，便于上层统一捕获）。"""


def _forget_children(cli) -> None:
    """写操作之后让目录缓存失效（不是所有调用方都是完整 client，做能力判断）。"""
    forget = getattr(cli, "invalidate_children", None)
    if callable(forget):
        forget()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


#: 忽略系统代理、拒绝跟随重定向的直连 opener（OSS 直传与 API 写包都用它）
_DIRECT_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}), _NoRedirect()
)


# ---------------------------------------------------------------- 基础工具
def get_user_id(cli):
    """userId 取自 JWT 的 sub（与资源条目里的 userId 一致）。"""
    tok = cli.token or ""
    try:
        payload = tok.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        pl = json.loads(base64.urlsafe_b64decode(payload))
        return str(pl.get("sub") or "")
    except Exception:
        return ""


def generate_nonce():
    """复刻 generateNonce —— 就是标准 UUID v4。"""
    return str(uuid.uuid4())


def generate_custom_file_id(prefix="h", length=32):
    """
    复刻 generateCustomFileId：`h` + 32 位 **0-9a-z 三十六进制**随机串。

    ⚠️ 这里踩过坑：最初用 `uuid4().hex` 生成，那是**纯十六进制（0-9a-f）**，
    永远不含 g-z。而官方实现刻意重试到出现 g-z 为止，可见服务端/客户端
    对 ID 的字符集是有期待的（实测官方 fileId 形如
    `h08yneq62udrp6ikiopr1dfnlgsqg2h0u`，含 y/n/q/k/o/l/g）。
    """
    all_chars = "0123456789abcdefghijklmnopqrstuvwxyz"
    while True:
        body = "".join(random.choice(all_chars) for _ in range(length))
        if any("g" <= c <= "z" for c in body):
            return prefix + body


def md5_upper(data):
    """MD5 大写十六进制。接受 str（签名串）或 bytes（文件内容）。"""
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.md5(data).hexdigest().upper()


def page_hash_for(custom_file_id, page_index=0):
    """Return the deterministic 13-digit page folder id for one page of a note.

    官方客户端每次上传都用一个新的毫秒时间戳当页面目录名。同一页重传时
    （上传失败的续做、或改了渲染后重新投递），旧对象与旧资源条目会全部残留，
    页面上就出现第二张图盖住第一张。这里改成由稳定 fileId + 页码派生：
    重复上传落到**同一批 key**、资源 id 也不变，`Resources/AddOrUpdate`
    原地更新，不会多出图，也不会留孤儿对象。

    前两位是页码（00..99），因此**按目录名字典序排序 == 按页码排序**。
    这只是一条让目录列表看起来有序的便利，不是任何客户端的硬性要求：
    云笔记 App 与 Web 端（`src/views/note/NoteDetailView.vue`）都只认资源上的
    `pageIndex`；EzyBoardViewer 的 `createNoteVfs` 也按调用方给的 1-based
    `pageKey` 数字排序取页，都不读 pageName 的顺序。
    """
    digest = hashlib.sha256(
        ("page|%s|%d" % (custom_file_id, page_index)).encode("utf-8")
    ).digest()
    tail = int.from_bytes(digest[:8], "big") % (10 ** 11)
    return "%02d%011d" % (page_index % 100, tail)



def generate_sts_token(cli, user_id, fc="note_v2", fr="res", ft=2, fe="", fo="0",
                       nonce=None, ts=None):
    """
    换 STS 临时凭证。复刻 oss.ts 的 generateStsToken。

    注意 sign 与 body 的不一致（照抄官方，别"修"）：
      · sign 里的 fc 是**字符串** "note_v2"
      · body 里的 fc 是**数字** 1（V_MAP["note_v2"] = 1）
    """
    nonce = nonce or generate_nonce()
    ts = ts or int(time.time() * 1000)   # 绝对时间戳，与时区无关

    raw = "%s+%s+%s+%s+%s+%s+%s+%s" % (user_id, fc, fr, ft, fe, fo, nonce, ts)
    sign = md5_upper(raw)

    V_MAP = {"note_v2": 1}
    G_MAP = {"res": 1}
    body = {
        "fc": V_MAP.get(fc, 1),
        "fr": G_MAP.get(fr, 1),
        "ft": ft,
        "fe": fe,
        "fo": fo,
        "nonce": nonce,
        "ts": ts,
        "sign": sign,
    }
    status, text = cli._request(
        cli.api_base + "/api/services/app/ObjectStorage/GenerateTokenV2Async",
        method="POST", body=body,
        headers={"Accept": "application/json",
                 "Authorization": "Bearer " + (cli.token or ""),
                 "Content-Type": "application/json"},
        timeout=60)
    if status != 200:
        raise ZhongYuError("换 STS 失败 HTTP %s：%s" % (status, text[:300]))
    data = json.loads(text)
    if not data.get("result"):
        raise ZhongYuError("换 STS 失败：" + text[:300])
    return data["result"], nonce



def _secure_oss_base(endpoint, bucket):
    """Return the HTTPS base URL used for OSS requests.

    ⚠️ 官方 STS 实际返回的 endpoint 是 `http://…aliyuncs.com`（上游注释里也写了
    「官方笔记里存的是 http…别自作主张升级」）。但真正发 PUT 时用的是**临时
    STS 凭证**，走明文等于把 accessKeyId/securityToken 直接暴露在链路上，所以
    上传这一步必须走 HTTPS。Aliyun OSS 同一域名同时支持两种协议，签名串里也
    不含 scheme（见下面的 stringToSign），因此把 scheme 换成 https 不会改变
    签名结果 —— 只是让凭证不落在明文连接上。

    · 已是 https：原样返回
    · http + `*.aliyuncs.com` + 无端口/无凭据：升级为 https
    · 其它明文地址：拒绝（无法确认是官方 OSS 域名）
    """
    raw = str(endpoint or "").strip()
    if not raw:
        return "https://%s.oss-cn-hangzhou.aliyuncs.com" % bucket
    if "://" not in raw:
        raw = "https://" + raw
    parts = urlsplit(raw)
    hostname = (parts.hostname or "").lower()
    if (
        not hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        raise ZhongYuError("OSS endpoint 无效：%s" % raw)
    scheme = parts.scheme.lower()
    if scheme == "https":
        return urlunsplit(("https", parts.netloc, parts.path, "", ""))
    if (
        scheme == "http"
        and parts.port is None
        and (hostname == "aliyuncs.com" or hostname.endswith(".aliyuncs.com"))
    ):
        return urlunsplit(("https", parts.netloc, parts.path, "", ""))
    raise ZhongYuError(
        "OSS endpoint 必须是 HTTPS，或可安全升级为 HTTPS 的 *.aliyuncs.com：%s" % raw)


def oss_put(sts, remote_file, data, content_type="application/octet-stream",
            timeout=180, debug=False):
    """
    用 OSS V1 签名直传一个对象。

    stringToSign =
        VERB \\n Content-MD5 \\n Content-Type \\n Date \\n
        CanonicalizedOSSHeaders \\n CanonicalizedResource

    这里**刻意不发任何多余的 x-oss-* 头**（除了必须的 security-token），
    因为所有 x-oss-* 头都会被服务端算进签名 —— 多发一个就得同步签一个，
    少一事不如少一事。
    """
    ak = sts["accessKeyId"]
    sk = sts["accessKeySecret"]
    token = sts["securityToken"]
    bucket = sts["bucket"]
    endpoint = _secure_oss_base(sts.get("endpoint"), bucket).rstrip("/")

    url = endpoint + "/" + remote_file
    parsed_url = urlsplit(url)
    if parsed_url.scheme.lower() != "https" or not parsed_url.hostname:
        raise ZhongYuError("OSS 上传地址不是有效 HTTPS URL")
    date = datetime.datetime.now(datetime.timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")

    string_to_sign = "\n".join([
        "PUT",
        "",                      # Content-MD5 空
        content_type,
        date,
        "x-oss-security-token:" + token,
        "/%s/%s" % (bucket, remote_file),
    ])
    sig = base64.b64encode(
        hmac.new(sk.encode("utf-8"), string_to_sign.encode("utf-8"),
                 hashlib.sha1).digest()).decode()

    if debug:
        sys.stderr.write("[oss] PUT %s\n%s\n" % (url, string_to_sign))

    req = urllib.request.Request(url, data=data, method="PUT", headers={
        "Date": date,
        "Content-Type": content_type,
        "Content-Length": str(len(data)),
        "x-oss-security-token": token,
        "Authorization": "OSS %s:%s" % (ak, sig),
    })
    try:
        with _DIRECT_OPENER.open(req, timeout=timeout) as r:
            return r.status
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        raise ZhongYuError(
            "OSS 上传失败 HTTP %s：%s\n对象：%s" % (e.code, body[:400], remote_file))
    except urllib.error.URLError as e:
        # DNS/TLS/超时等连接层失败：把域名和原因带上，否则上层只剩 "URLError"。
        raise ZhongYuError(
            "OSS 上传连接失败：%s（%s）\n对象：%s"
            % (url, getattr(e, "reason", e), remote_file))
    except OSError as e:
        raise ZhongYuError(
            "OSS 上传连接失败：%s（%s: %s）\n对象：%s"
            % (url, type(e).__name__, e, remote_file))



def _post_raw(cli, path, raw_body, timeout=90):
    """POST 一段**已经是密文**的原始字符串（AddOrUpdate 要求 body 就是密文）。

    2026-10-18：加了 401 自动重登 —— 现在 token 会缓存 2 小时，
    过期后第一发必然是 401，不重试的话上传会直接失败。
    """
    for attempt in (0, 1):
        req = urllib.request.Request(
            cli.api_base + path, data=raw_body.encode("utf-8"), method="POST",
            headers={"Authorization": "Bearer " + (cli.token or ""),
                     "Content-Type": "application/json; charset=UTF-8"})
        try:
            with _DIRECT_OPENER.open(req, timeout=timeout) as r:
                return r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code == 401 and attempt == 0:
                cli.login()
                cli.persist_token()
                continue
            return e.code, e.read().decode("utf-8", "replace")


def save_resource_list(cli, resource_list):
    raw = cli.enc(json.dumps(resource_list, ensure_ascii=False))
    status, text = _post_raw(cli, "/CloudNotes/api/Resources/AddOrUpdate", raw)
    try:
        data = json.loads(text)
    except Exception:
        raise ZhongYuError("保存资源返回非 JSON HTTP %s：%s" % (status, text[:300]))
    if data.get("code") != 0:
        raise ZhongYuError("保存资源失败：" + text[:400])
    return data


def save_note(cli, user_id, file_id, file_name, oss_root, parent_id="0"):
    today = service_stamp()   # 与 OSS key 一致，按北京时间
    file_url = "%snote_v2/res/%s/%s/%s/" % (oss_root, user_id, today, file_id)
    payload = {
        "fileId": file_id,
        "fileName": file_name,
        "parentId": parent_id,
        "type": "12",
        "fileUrl": file_url,
    }
    raw = cli.enc(json.dumps(payload, ensure_ascii=False))
    status, text = _post_raw(cli, "/CloudNotes/api/Notes/AddOrUpdate", raw)
    try:
        data = json.loads(text)
    except Exception:
        raise ZhongYuError("保存笔记返回非 JSON HTTP %s：%s" % (status, text[:300]))
    if data.get("code") != 0:
        raise ZhongYuError("保存笔记失败：" + text[:400])
    _forget_children(cli)
    return data



class HelperClientAdapter:
    """把 CloudNotesClient 适配成上面这些函数需要的接口。

    只暴露"拿 token / 加密 / 发请求 / 重登"四件事，并在 `_request` 里强制校验
    目标地址与当前官方 API 同源、且必须是 HTTPS。
    """

    def __init__(self, client):
        self.client = client
        self.api_base = client.api_base
        self.user_name = client.username

    @property
    def token(self) -> str:
        return self.client.access_token

    def enc(self, value: str) -> str:
        from .crypto import encrypt_text

        return encrypt_text(value)

    def login(self) -> None:
        self.client._password_login()

    def persist_token(self) -> None:
        self.client._save_tokens()

    def _request(
        self,
        url: str,
        method: str = "GET",
        body: object = None,
        headers: dict[str, str] | None = None,
        timeout: float = 30,
    ) -> tuple[int, str]:
        import httpx

        requested = urlsplit(url)
        expected = urlsplit(self.api_base)
        if (
            requested.scheme.lower() != "https"
            or requested.hostname != expected.hostname
            or requested.port != expected.port
            or requested.username is not None
            or requested.password is not None
        ):
            raise ZhongYuError("上传器请求地址与当前 HTTPS 官方 API 不匹配")
        path = requested.path
        if requested.query:
            path += "?" + requested.query
        try:
            response = self.client._request(
                method, path, json=body if body is not None else None, timeout=timeout
            )
        except httpx.HTTPError as exc:
            raise ZhongYuError(
                f"上传器请求失败：{method} {requested.scheme}://{requested.netloc}{path}"
                f"（{type(exc).__name__}: {exc}）"
            ) from exc
        return response.status_code, response.text
