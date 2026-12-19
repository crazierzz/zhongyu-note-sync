"""离线上传通路测试：请求序列、STS 签名、OSS 签名、密文内容。

不联网：STS 走假 client，OSS PUT 与两个 AddOrUpdate 走假 urllib opener。
所有签名都在本地按同样规则**独立重算**，与实现比对。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import unittest
from io import BytesIO
from unittest.mock import patch
from urllib.parse import urlsplit

from PIL import Image

from python_note_sync import page_builder as pb
from python_note_sync import transport
from python_note_sync.crypto import decrypt_text

USER_ID = "101"
FILE_ID = "h" + "z" * 32
STS = {
    "bucket": "demo-bucket",
    "region": "oss-cn-shenzhen",
    "endpoint": "https://demo-bucket.oss-cn-shenzhen.aliyuncs.com",
    "accessKeyId": "AK_TEST",
    "accessKeySecret": "SK_TEST",
    "securityToken": "TOKEN_TEST",
}


def fake_jwt(sub: str = USER_ID) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"none"}').decode().rstrip("=")
    payload = base64.urlsafe_b64encode(
        json.dumps({"sub": sub}).encode()
    ).decode().rstrip("=")
    return f"{header}.{payload}.sig"


class FakeResponse:
    def __init__(self, status: int = 200, body: bytes = b'{"code":0}') -> None:
        self.status = status
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *_exc) -> None:
        return None


class FakeOpener:
    """记录所有 PUT/POST，并按 OSS 签名规则校验。"""

    def __init__(self) -> None:
        self.requests: list[dict] = []

    def open(self, request, timeout=None):  # noqa: ANN001
        self.requests.append({
            "method": request.get_method(),
            "url": request.full_url,
            "headers": {k.lower(): v for k, v in request.header_items()},
            "body": request.data,
        })
        return FakeResponse()

    def puts(self) -> list[dict]:
        return [r for r in self.requests if r["method"] == "PUT"]

    def posts(self) -> list[dict]:
        return [r for r in self.requests if r["method"] == "POST"]

    def decrypted(self) -> list[dict]:
        return [json.loads(decrypt_text(r["body"].decode())) for r in self.posts()]


class FakeClient:
    """满足 HelperClientAdapter 需要的极小实现；只处理 STS。"""

    api_base = "https://school.example"
    username = "user"

    def __init__(self) -> None:
        self.access_token = fake_jwt()
        self.calls: list[dict] = []

    def _password_login(self) -> None:
        pass

    def _save_tokens(self) -> None:
        pass

    def _request(self, method, path, json=None, timeout=30):  # noqa: ANN001, A002
        self.calls.append({"method": method, "path": path, "body": json})
        payload = {"result": STS, "code": 0}
        return type("R", (), {"status_code": 200, "text": json_module.dumps(payload)})()


import json as json_module  # noqa: E402  (避免与参数名 json 冲突)


def make_body(seed: int = 0) -> bytes:
    size = pb.body_pixel_size(_canvas())
    image = Image.new("RGB", size, "white" if seed == 0 else (250, 250, 252))
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _canvas() -> tuple[int, int]:
    from python_note_sync import page_geometry as geo

    return geo.read_page_size(
        (pb.TEMPLATE_DIR / pb.TEMPLATE_HEADER).read_bytes()
    )


class UploadWireTests(unittest.TestCase):
    def setUp(self) -> None:
        self.opener = FakeOpener()
        self.client = FakeClient()
        self.adapter = transport.HelperClientAdapter(self.client)
        self.bodies = [make_body(0), make_body(1)]
        self.pages = [pb.build_page(body) for body in self.bodies]
        with patch.object(transport, "_DIRECT_OPENER", self.opener):
            self.result = pb.upload_pages(
                self.adapter,
                user_id=USER_ID,
                file_id=FILE_ID,
                pages=self.pages,
                note_name="测试笔记",
                parent_id="parent-id",
                progress=lambda _message: None,
            )

    # -------------------------------------------------- 序列

    def test_request_sequence_two_pages(self) -> None:
        # 1 次 STS（client）+ 每页 7 个 PUT + 2 次密文 POST
        self.assertEqual(len(self.client.calls), 1)
        self.assertEqual(len(self.opener.puts()), 14)
        self.assertEqual(len(self.opener.posts()), 2)
        methods = [request["method"] for request in self.opener.requests]
        self.assertEqual(methods.count("PUT"), 14)
        self.assertEqual(methods[-2:], ["POST", "POST"])

    def test_put_keys_layout(self) -> None:
        keys = [urlsplit(request["url"]).path.lstrip("/").split("/", 1)[1]
                for request in self.opener.puts()]
        for index, page_hash in enumerate(
            transport.page_hash_for(FILE_ID, i) for i in range(2)
        ):
            page_keys = [key for key in keys if f"/{page_hash}/" in key]
            self.assertEqual(len(page_keys), 7)
        # 正文图 key 扁平，不带 res/image
        body_keys = [key for key in keys if key.endswith(self.pages[0].body_name)]
        self.assertEqual(len(body_keys), 2)
        self.assertNotIn("res/image", body_keys[0])

    # -------------------------------------------------- STS

    def test_sts_signature_and_body(self) -> None:
        call = self.client.calls[0]
        self.assertEqual(
            call["path"], "/api/services/app/ObjectStorage/GenerateTokenV2Async"
        )
        body = call["body"]
        self.assertEqual(body["fc"], 1, "body 里 fc 必须是数字 1")
        expected_sign = hashlib.md5(
            f"{USER_ID}+note_v2+res+2++0+{body['nonce']}+{body['ts']}".encode()
        ).hexdigest().upper()
        self.assertEqual(body["sign"], expected_sign)
        self.assertEqual(body["nonce"], FILE_ID)

    # -------------------------------------------------- OSS 签名

    def test_each_put_is_signed_over_verbatim_headers(self) -> None:
        for request in self.opener.puts():
            headers = request["headers"]
            parsed = urlsplit(request["url"])
            resource = f"/{STS['bucket']}{parsed.path}"
            string_to_sign = "\n".join([
                "PUT",
                "",
                headers["content-type"],
                headers["date"],
                "x-oss-security-token:" + headers["x-oss-security-token"],
                resource,
            ])
            expected = base64.b64encode(
                hmac.new(
                    STS["accessKeySecret"].encode(),
                    string_to_sign.encode(),
                    hashlib.sha1,
                ).digest()
            ).decode()
            self.assertEqual(
                headers["authorization"], f"OSS {STS['accessKeyId']}:{expected}"
            )
            # 不允许出现多余的 x-oss-*（除了 security-token）
            self.assertEqual(
                sorted(k for k in headers if k.startswith("x-oss-")),
                ["x-oss-security-token"],
            )

    def test_content_type_follows_actual_bytes(self) -> None:
        body_names = {page.body_name for page in self.pages}
        for request in self.opener.puts():
            name = request["url"].rsplit("/", 1)[-1]
            expect_png = name == "screenshot.png" or name in body_names
            expected = "image/png" if expect_png else "application/octet-stream"
            self.assertEqual(request["headers"]["content-type"], expected, name)

    # -------------------------------------------------- 资源清单

    def test_resource_payload(self) -> None:
        resources, note = self.opener.decrypted()
        self.assertEqual(len(resources), 14, "2 页 × 7 条")
        self.assertEqual(sorted({r["pageIndex"] for r in resources}), [0, 1])
        for entry in resources:
            self.assertEqual(entry["fileId"], FILE_ID)
            self.assertFalse(entry["wasDeleted"])
            self.assertEqual(entry["toBeUploaded"], False)
            self.assertTrue(entry["ossImageUrl"].startswith("https://"))

    def test_resource_md5_matches_uploaded_bytes(self) -> None:
        resources, _note = self.opener.decrypted()
        # 两页的正文图同名，必须用「versionId/文件名」区分
        uploaded = {
            urlsplit(request["url"]).path: request["body"]
            for request in self.opener.puts()
        }
        for entry in resources:
            path = urlsplit(entry["ossImageUrl"]).path
            self.assertIn(path, uploaded, entry["id"])
            self.assertEqual(
                entry["md5"], hashlib.md5(uploaded[path]).hexdigest().upper()
            )

    def test_body_entry_is_the_page_image(self) -> None:
        resources, _note = self.opener.decrypted()
        bodies = [entry for entry in resources if entry["resourceType"] == 0]
        self.assertEqual(len(bodies), 2)
        for entry, body in zip(bodies, self.bodies):
            self.assertIn("/res/image/", entry["id"])
            self.assertEqual(entry["md5"], hashlib.md5(body).hexdigest().upper())

    def test_page_names_are_distinct_version_directories(self) -> None:
        resources, _note = self.opener.decrypted()
        names = {entry["pageName"] for entry in resources}
        self.assertEqual(len(names), 2)
        for name in names:
            self.assertTrue(name.startswith(
                f"/storage/emulated/0/Android/data/com.friday.cloudsnote/userNote/"
                f"{USER_ID}/note/{FILE_ID}/"
            ))

    # -------------------------------------------------- 笔记

    def test_note_payload(self) -> None:
        _resources, note = self.opener.decrypted()
        self.assertEqual(note["fileId"], FILE_ID)
        self.assertEqual(note["fileName"], "测试笔记")
        self.assertEqual(note["parentId"], "parent-id")
        self.assertEqual(note["type"], "12")
        self.assertTrue(note["fileUrl"].startswith("https://"))
        self.assertTrue(note["fileUrl"].endswith(f"/{FILE_ID}/"))

    def test_result_summary(self) -> None:
        self.assertEqual(self.result["pageCount"], 2)
        self.assertEqual(self.result["objects"], 14)
        self.assertEqual(self.result["resources"], 14)


class FailureTests(unittest.TestCase):
    def test_plaintext_non_aliyun_endpoint_is_refused(self) -> None:
        with self.assertRaises(transport.ZhongYuError):
            transport._secure_oss_base("http://evil.example", "bucket")  # noqa: SLF001

    def test_aliyun_plaintext_is_upgraded(self) -> None:
        secured = transport._secure_oss_base(  # noqa: SLF001
            "http://bucket.oss-cn-shenzhen.aliyuncs.com", "bucket"
        )
        self.assertTrue(secured.startswith("https://"))

    def test_empty_page_list_is_rejected(self) -> None:
        with self.assertRaises(pb.PageBuildError):
            pb.upload_pages(
                object(), user_id=USER_ID, file_id=FILE_ID, pages=[],
                note_name="x", parent_id="0", progress=lambda _m: None,
            )


if __name__ == "__main__":
    unittest.main()
