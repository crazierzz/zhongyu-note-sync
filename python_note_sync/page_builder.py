"""页面构建与上传：把渲染好的图片打成官方 App 接受的 legacy 页面。

一页 = 7 个对象（全部经 E1–F5 实测于官方客户端）：

```
{versionId}/page_router.bin                     ← 页表（PageRouter）
{versionId}/{pageId}/header.bin                 ← 画布/纸张
{versionId}/{pageId}/snapshot.bin               ← 内容树（1 个 IMAGE 节点）
{versionId}/{pageId}/router.bin                 ← 记录索引（只留 file）
{versionId}/{pageId}/{uuid}_file.bin            ← FileInfo（name/width/height/sha256）
{versionId}/{pageId}/screenshot.png             ← 缩略图（1920×1092 视口取景）
{versionId}/res/image/{IMG_NAME}                ← 正文图（OSS key 扁平）
```

刻意不做的两件事（都有实测依据）：

* **不上传 `command.bin` / `matrix.bin`**：纯编辑历史，渲染不依赖；E2 实测删除后
  页面与编辑均正常，且官方 App 迁移后也不会补回来。
* **不写 `data.mdb`**：App 首次打开会自动生成并接管（E1 实测）。

几何规则见 `page_geometry`。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from PIL import Image

from . import page_geometry as geo
from . import transport
from .clock import service_now, service_stamp
from .client import CloudNotesError

# ---------------------------------------------------------------- 定稿参数

TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"
TEMPLATE_PAGE_ID = "a888b5fb-e65d-4611-a3af-1f80a0fb6ced"

#: 实测设备视口（官方样本与全部实验一致）。缩略图按这个尺寸取景。
VIEWPORT = (1920, 1092)

#: 图片盒：outRect 只给尺寸，位置写在 matrix 平移里（F4 判别）。
IMAGE_BOX = (2000.0, 1047.0)
IMAGE_TRANSLATION = (100.0, 131.0)
IMAGE_RECT = (0.0, 0.0, IMAGE_BOX[0], IMAGE_BOX[1])

#: 纸张：纯白 + 不画网格（E8 实测被官方 App 完整继承）。
BACKGROUND_ARGB = 0xFFFFFFFF
LINE_COLOR_ARGB = 0

TEMPLATE_HEADER = f"{TEMPLATE_PAGE_ID}/header.bin"
TEMPLATE_SNAPSHOT = f"{TEMPLATE_PAGE_ID}/snapshot.bin"
TEMPLATE_ROUTER = f"{TEMPLATE_PAGE_ID}/router.bin"
TEMPLATE_FILE = f"{TEMPLATE_PAGE_ID}/a2b4fb47-3623-45be-9fe9-57fc62e66651_file.bin"
PAGE_ROUTER = "page_router.bin"
SCREENSHOT = f"{TEMPLATE_PAGE_ID}/screenshot.png"

ROUTER_FIELD_FILE = 5
ROUTER_FIELDS_DROPPED = (1, 4)   # 1=command, 4=matrix（编辑历史，不上传）


class PageBuildError(CloudNotesError):
    pass


# ---------------------------------------------------------------- 几何换算


def zoom_for(canvas: tuple[int, int]) -> float:
    """画布在视口里的显示比例：按**高度**适配（实测行为）。"""
    return VIEWPORT[1] / canvas[1]


def body_pixel_size(canvas: tuple[int, int]) -> tuple[int, int]:
    """正文图应有的像素尺寸 = 图片盒 × zoom（F2：源图=显示尺寸才不会发虚）。"""
    zoom = zoom_for(canvas)
    return (
        round((IMAGE_RECT[2] - IMAGE_RECT[0]) * zoom),
        round((IMAGE_RECT[3] - IMAGE_RECT[1]) * zoom),
    )


def thumbnail_geometry(canvas: tuple[int, int]) -> tuple[float, float, float, float, float]:
    """返回 (zoom, offset_x, offset_y, box_w, box_h)：缩略图里图片应贴的位置/尺寸。"""
    zoom = zoom_for(canvas)
    offset_x = (VIEWPORT[0] - canvas[0] * zoom) / 2.0
    offset_y = (VIEWPORT[1] - canvas[1] * zoom) / 2.0
    box_w = (IMAGE_RECT[2] - IMAGE_RECT[0]) * zoom
    box_h = (IMAGE_RECT[3] - IMAGE_RECT[1]) * zoom
    return zoom, offset_x, offset_y, box_w, box_h


# ---------------------------------------------------------------- 模板


def _normalise(data: bytes) -> bytes:
    # 模板里的 protobuf 对 \r\n 敏感（git autocrlf 会在 Windows 上注入）
    return data.replace(b"\r\n", b"\n")


def load_base_templates() -> dict[str, bytes]:
    """读取打包模板中我们仍然需要的 5 个文件。"""
    wanted = (TEMPLATE_HEADER, TEMPLATE_SNAPSHOT, TEMPLATE_ROUTER, TEMPLATE_FILE,
              PAGE_ROUTER)
    files: dict[str, bytes] = {}
    for rel in wanted:
        # 一律按 POSIX 风格拼接：Path 在 Windows/Linux 上都能正确处理 "/"
        path = TEMPLATE_DIR / rel
        if not path.is_file():
            raise PageBuildError(f"模板文件缺失：{path}")
        files[rel] = _normalise(path.read_bytes())
    return files


def snapshot_image_filename(snapshot: bytes) -> str:
    """取出模板 snapshot 里图片节点引用的文件名（正文图必须同名）。"""
    tree = geo.parse(snapshot)
    graph = geo._find(tree, 2, geo._BYTES_WIRE)          # noqa: SLF001 (同包内部使用)
    if graph is None:
        raise PageBuildError("snapshot.bin 缺少 graphSnapshot")
    for node in geo.parse(graph[2]):
        if node[0] != 5 or node[1] != geo._BYTES_WIRE:   # noqa: SLF001
            continue
        child = geo.parse(node[2])
        kind = geo._find(child, 2, geo._INT_WIRE)        # noqa: SLF001
        if kind is None or int(kind[2]) != geo.GRAPH_IMAGE:
            continue
        path = geo._find(child, 12, geo._BYTES_WIRE)     # noqa: SLF001
        if path is None:
            raise PageBuildError("图片节点缺少 filePath")
        return path[2].decode("utf-8")
    raise PageBuildError("snapshot.bin 缺少图片节点")


# ---------------------------------------------------------------- 记录打包


def _str(field: int, value: str) -> list:
    return [field, geo._BYTES_WIRE, value.encode("utf-8")]  # noqa: SLF001


def _raw(field: int, value: bytes) -> list:
    return [field, geo._BYTES_WIRE, value]  # noqa: SLF001


def build_file_record(name: str, width: int, height: int, sha256_hex: str) -> bytes:
    """FileSource{ 1: FileInfo{ 1 name, 2 width, 3 height, 4 validate } }"""
    info = geo.serialize([
        _str(1, name),
        [2, geo._INT_WIRE, int(width)],       # noqa: SLF001
        [3, geo._INT_WIRE, int(height)],      # noqa: SLF001
        _str(4, sha256_hex),
    ])
    return geo.serialize([_raw(1, info)])


def patch_router(router: bytes, file_sha256: str) -> bytes:
    """删掉 command/matrix 条目，并把 file 条目的 validate 换成新 file.bin 的 sha256。"""
    kept: list = []
    file_entries = 0
    for node in geo.parse(router):
        if node[1] == geo._BYTES_WIRE and node[0] in ROUTER_FIELDS_DROPPED:  # noqa: SLF001
            continue
        if node[1] == geo._BYTES_WIRE and node[0] == ROUTER_FIELD_FILE:      # noqa: SLF001
            entry = geo.parse(node[2])
            for item in entry:
                if item[0] == 2 and item[1] == geo._BYTES_WIRE:              # noqa: SLF001
                    item[2] = file_sha256.encode("utf-8")
            node[2] = geo.serialize(entry)
            file_entries += 1
        kept.append(node)
    if file_entries != 1:
        raise PageBuildError(f"router.bin 里 file 条目应为 1 条，实际 {file_entries} 条")
    return geo.serialize(kept)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------- 缩略图


def compose_thumbnail(body_png: bytes, canvas: tuple[int, int]) -> bytes:
    """按官方取景规则生成缩略图：白底 + 正文图缩到显示尺寸后贴到视口里。

    正文图已经是"显示尺寸"，这里的缩小比例只有 `1/zoom`（约 0.84），
    用 BOX（面积平均）避免薄线被锐化成摩尔纹（§10.3）。
    """
    zoom, offset_x, offset_y, box_w, box_h = thumbnail_geometry(canvas)
    with Image.open(BytesIO(body_png)) as decoded:
        body = decoded.convert("RGB")
    target = (max(1, round(box_w)), max(1, round(box_h)))
    fitted = body.resize(target, Image.BOX)
    page = Image.new("RGB", VIEWPORT, "white")
    page.paste(fitted, (round(offset_x + IMAGE_TRANSLATION[0] * zoom),
                        round(offset_y + IMAGE_TRANSLATION[1] * zoom)))
    buffer = BytesIO()
    page.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


# ---------------------------------------------------------------- 单页


@dataclass(frozen=True)
class PageSpec:
    files: dict[str, bytes]     # rel -> bytes（6 个模板对象）
    body: bytes                 # 正文图 PNG
    body_name: str              # 正文图文件名（与 snapshot 的 filePath 一致）
    canvas: tuple[int, int]


def build_page(body_png: bytes, *, canvas: tuple[int, int] | None = None) -> PageSpec:
    """把一张正文图打成完整的一页对象集合（含摘要链与缩略图）。"""
    templates = load_base_templates()
    canvas = canvas or geo.read_page_size(templates[TEMPLATE_HEADER])

    try:
        body_width, body_height = geo.image_size(body_png)
    except geo.PageGeometryError as exc:
        raise PageBuildError(f"正文图无法识别：{exc}") from exc

    expected = body_pixel_size(canvas)
    if (body_width, body_height) != expected:
        raise PageBuildError(
            f"正文图尺寸 {body_width}×{body_height} 与显示尺寸 {expected[0]}×{expected[1]} 不一致；"
            "源图必须等于盒尺寸×zoom，否则官方 App 会二次重采样导致发虚（F2）"
        )

    box_aspect = (IMAGE_RECT[2] - IMAGE_RECT[0]) / (IMAGE_RECT[3] - IMAGE_RECT[1])
    body_aspect = body_width / body_height
    if abs(box_aspect - body_aspect) / box_aspect > 2e-3:
        raise PageBuildError(
            f"正文图比例 {body_aspect:.5f} 与图片盒 {box_aspect:.5f} 不符，会被拉伸"
        )

    header = geo.patch_header_paper(
        templates[TEMPLATE_HEADER],
        background_argb=BACKGROUND_ARGB,
        line_color_argb=LINE_COLOR_ARGB,
    )
    snapshot = geo.patch_image_box(
        templates[TEMPLATE_SNAPSHOT],
        width=IMAGE_RECT[2],
        height=IMAGE_RECT[3],
        translate_x=IMAGE_TRANSLATION[0],
        translate_y=IMAGE_TRANSLATION[1],
    )
    body_name = snapshot_image_filename(snapshot)
    file_record = build_file_record(
        body_name, body_width, body_height, sha256_hex(body_png)
    )
    router = patch_router(templates[TEMPLATE_ROUTER], sha256_hex(file_record))

    files = {
        TEMPLATE_HEADER: header,
        TEMPLATE_SNAPSHOT: snapshot,
        TEMPLATE_ROUTER: router,
        TEMPLATE_FILE: file_record,
        PAGE_ROUTER: templates[PAGE_ROUTER],
        SCREENSHOT: compose_thumbnail(body_png, canvas),
    }
    return PageSpec(files=files, body=body_png, body_name=body_name, canvas=canvas)


# ---------------------------------------------------------------- 资源条目


def resource_entries(
    page: PageSpec,
    *,
    user_id: str,
    file_id: str,
    page_hash: str,
    page_index: int,
    base_oss: str,
    stamp: str,
) -> list[dict]:
    page_base = (
        f"/storage/emulated/0/Android/data/com.friday.cloudsnote/userNote/"
        f"{user_id}/note/{file_id}/{page_hash}"
    )
    types = {SCREENSHOT: 2}
    entries: list[dict] = []
    for rel, blob in sorted(page.files.items()):
        entries.append({
            "id": f"{page_base}/{rel}",
            "fileId": file_id,
            "pageName": page_base,
            "pageIndex": page_index,
            "md5": transport.md5_upper(blob),
            "resourceType": types.get(rel, 1),
            "ossImageUrl": f"{base_oss}/{rel}",
            "createTimeStamp": stamp,
            "updateTimeStamp": stamp,
            "toBeUploaded": False,
            "wasDeleted": False,
        })
    # 正文图：OSS key 扁平（与上游一致），本地 id 落在 res/image/ 下
    entries.append({
        "id": f"{page_base}/res/image/{page.body_name}",
        "fileId": file_id,
        "pageName": page_base,
        "pageIndex": page_index,
        "md5": transport.md5_upper(page.body),
        "resourceType": 0,
        "ossImageUrl": f"{base_oss}/{page.body_name}",
        "createTimeStamp": stamp,
        "updateTimeStamp": stamp,
        "toBeUploaded": False,
        "wasDeleted": False,
    })
    return entries


# ---------------------------------------------------------------- 上传


def upload_pages(
    cli,
    *,
    user_id: str,
    file_id: str,
    pages: list[PageSpec],
    note_name: str,
    parent_id: str,
    progress=print,
) -> dict:
    """一次上传 N 页为**一条**笔记（N 个 versionId，pageIndex 依次递增）。"""
    if not pages:
        raise PageBuildError("至少需要 1 页")
    # OSS key 前缀与 STS 策略都按北京时间算日期，不能用本机时区
    today = service_stamp()
    stamp = service_now().strftime("%Y-%m-%d %H:%M:%S")

    sts, _nonce = transport.generate_sts_token(cli, user_id, "note_v2", nonce=file_id)
    bucket = sts.get("bucket")
    region = sts.get("region") or "oss-cn-shenzhen"
    endpoint = sts.get("endpoint") or f"https://{bucket}.{region}.aliyuncs.com"
    oss_root = endpoint.rstrip("/") + "/"

    resources: list[dict] = []
    objects = 0
    for index, page in enumerate(pages):
        page_hash = transport.page_hash_for(file_id, index)
        base_oss = f"{oss_root}note_v2/res/{user_id}/{today}/{file_id}/{page_hash}"
        for rel, blob in sorted(page.files.items()):
            remote = f"note_v2/res/{user_id}/{today}/{file_id}/{page_hash}/{rel}"
            transport.oss_put(sts, remote, blob, content_type=_content_type(rel, blob))
            objects += 1
            progress(f"第{index + 1}页 上传对象 {rel}")
        body_remote = (
            f"note_v2/res/{user_id}/{today}/{file_id}/{page_hash}/{page.body_name}"
        )
        transport.oss_put(sts, body_remote, page.body, content_type="image/png")
        objects += 1
        progress(f"第{index + 1}页 上传正文图 {page.body_name}")
        resources.extend(resource_entries(
            page, user_id=user_id, file_id=file_id, page_hash=page_hash,
            page_index=index, base_oss=base_oss, stamp=stamp,
        ))

    transport.save_resource_list(cli, resources)
    progress(f"资源清单已写入：{len(resources)} 条 / {len(pages)} 页")
    transport.save_note(cli, user_id, file_id, note_name, oss_root, parent_id)
    progress(f"笔记已创建：{note_name}")

    return {
        "fileId": file_id,
        "fileName": note_name,
        "fileUrl": f"{oss_root}note_v2/res/{user_id}/{today}/{file_id}/",
        "pageCount": len(pages),
        "objects": objects,
        "resources": len(resources),
    }


def _content_type(rel: str, blob: bytes) -> str:
    if rel.endswith(".png"):
        return "image/png"
    return "application/octet-stream"
