#!/usr/bin/env bash
# zy-note-sync 在 Linux 上的环境安装 / 定时配置 / 卸载脚本。
#
#   ./deploy/bootstrap.sh install      # python3 -m venv .venv + pip install -e . + 渲染自检
#   ./deploy/bootstrap.sh configure    # 交互选「时段 → 间隔 → 随机抖动 → 请求间隔 → 静默期」，写 systemd unit+timer
#   ./deploy/bootstrap.sh status       # 看定时状态、下次触发、任务配置、急停标记
#   ./deploy/bootstrap.sh log          # 查看运行日志（journalctl -u zy-note-sync）
#   ./deploy/bootstrap.sh uninstall    # 停用并删除 timer/unit（--purge 连数据一起删）
#   ./deploy/bootstrap.sh check        # 只检查环境（Python ≥3.11、venv 可用）
#
# 本脚本只负责**环境**和**定时**；账号密码、AI provider、任务参数（源/目标目录、
# 正则、每轮页数）由 venv 里的 zy-note-sync 自行配置：
#   zy-note-sync setup ... / ai-provider ... / task set ... / run --login-check
#
# 为什么必须用 venv：Debian/Ubuntu 的系统 Python 受 PEP 668 保护，直接 pip 会报
# `externally-managed-environment`；加 --break-system-packages 又要 root 且污染发行版包。
#
# 常用参数：
#   --user NAME           运行用户（默认当前用户；sudo 安装 unit 时写成 User=NAME）
# 仅 `log` 使用的参数：
#   -f, --follow          持续跟踪新日志（Ctrl+C 退出）
#   -n, --lines N         显示最近 N 行（默认 200）
#       --since SPEC      起始时间，例如 "today" / "1 hour ago" / "2026-12-19 08:00"
#       --timer           改看 timer 单元自身的日志（默认看 service）
#   --active-hours H-H    运行时段（默认 07:00-23:00；支持跨零点，24:00 表示当天结束）
#   --interval SPEC       运行间隔（默认 30m；可写 10m / 1h / 2h 等）
#   --jitter SPEC         随机抖动上限（默认 5m；0 表示不抖动）
#   --request-delay SEC   每个 API 请求前随机等 0.5~SEC 秒（默认 10；0 表示不延迟）
#   --settle-seconds SEC  源笔记最近修改后等待多少秒才处理（默认 120；0 表示关闭）
#   --active-tz TZ        时段按哪个时区算（默认 Asia/Shanghai，写进 OnCalendar 后缀）
#   --mirror NAME         pip 镜像源：auto（默认）/ tuna / aliyun / ustc / huawei /
#                         tencent / official / 任意 URL；失败自动回退官方 PyPI
#   --secret-backend B    keyring | file | env（写进 unit 的 ZY_NOTE_SYNC_SECRET_BACKEND）
#   --dry-run             configure/uninstall 只打印将要做的事，不改系统
#   --purge               uninstall 时同时删除状态库、凭据文件与 .venv
#   --yes                 跳过确认
#   -q, --quiet           只打步骤结果，不打印每项细节与 pip 输出
set -euo pipefail

# 服务器上 LANG 常是 POSIX/C；强制 Python 输出 UTF-8，避免打印中文和 ✓ 时抛
# UnicodeEncodeError（bash 自己写的是字节，不受影响）
export PYTHONIOENCODING=utf-8
export PYTHONUTF8=1

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="$ROOT/.venv"
UNIT_DIR="/etc/systemd/system"
SERVICE="zy-note-sync.service"
TIMER="zy-note-sync.timer"
APP="zy-note-sync"

COMMAND=""
RUN_USER="$(id -un)"
WINDOW="07:00-23:00"
INTERVAL="30m"
JITTER="5m"
REQUEST_DELAY="10"
SETTLE_SECONDS="120"
ACTIVE_TZ="Asia/Shanghai"
MIRROR="${ZY_NOTE_SYNC_PYPI_MIRROR:-auto}"
SECRET_BACKEND=""
DRY_RUN=0
PURGE=0
ASSUME_YES=0
LOG_FOLLOW=0
LOG_LINES=200
LOG_SINCE=""
LOG_UNIT="service"

QUIET=0
STEP_INDEX=0
STEP_TOTAL=0
START_TS=$(date +%s)

log() { printf '[zy-note-sync] %s\n' "$*"; }
warn() { printf '[zy-note-sync] 警告：%s\n' "$*" >&2; }
die() { printf '[zy-note-sync] 错误：%s\n' "$*" >&2; exit 1; }

# 分步骤标题：有 STEP_TOTAL 时编号，否则只打标题
step() {
  STEP_INDEX=$((STEP_INDEX + 1))
  if [[ "$STEP_TOTAL" -gt 0 ]]; then
    printf '\n[zy-note-sync] [%d/%d] %s\n' "$STEP_INDEX" "$STEP_TOTAL" "$1"
  else
    printf '\n[zy-note-sync] %s\n' "$1"
  fi
}
# 缩进详情（--quiet 时不打）
item() {
  if [[ "$QUIET" -eq 0 ]]; then printf '              %s\n' "$*"; fi
}
ok() { printf '            ✓ %s\n' "$*"; }

elapsed() { printf '%ss' "$(( $(date +%s) - START_TS ))"; }

usage() {
  # 只打印文件开头连续的注释块（第一行 shebang 之后）
  awk 'NR>1 && /^#/ { sub(/^# ?/, ""); print; next } NR>1 && !/^#/ { exit }' \
    "${BASH_SOURCE[0]}"
  exit "${1:-0}"
}

# ---------------------------------------------------------------- 参数解析

while [[ $# -gt 0 ]]; do
  case "$1" in
    check|install|configure|uninstall|status|log) COMMAND="$1"; shift ;;
    --user) RUN_USER="$2"; shift 2 ;;
    --active-hours) WINDOW="$2"; shift 2 ;;
    --interval) INTERVAL="$2"; shift 2 ;;
    --jitter) JITTER="$2"; shift 2 ;;
    --request-delay) REQUEST_DELAY="$2"; shift 2 ;;
    --settle-seconds) SETTLE_SECONDS="$2"; shift 2 ;;
    --active-tz) ACTIVE_TZ="$2"; shift 2 ;;
    --mirror) MIRROR="$2"; shift 2 ;;
    --secret-backend) SECRET_BACKEND="$2"; shift 2 ;;
    -f|--follow) LOG_FOLLOW=1; shift ;;
    -n|--lines) LOG_LINES="$2"; shift 2 ;;
    --since) LOG_SINCE="$2"; shift 2 ;;
    --timer) LOG_UNIT="timer"; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    --purge) PURGE=1; shift ;;
    --yes) ASSUME_YES=1; shift ;;
    -q|--quiet) QUIET=1; shift ;;
    -h|--help) usage 0 ;;
    *) die "未知参数：$1（--help 看用法）" ;;
  esac
done
[[ -n "$COMMAND" ]] || COMMAND="install"

require_linux() {
  [[ "$(uname -s)" == "Linux" ]] || die "此脚本只支持 Linux；Windows 请用 README 里的 PowerShell 命令"
}

# ---------------------------------------------------------------- pip 镜像

OFFICIAL_INDEX="https://pypi.org/simple"
# 探测顺序：国内常用镜像，谁先响应就用谁
MIRROR_CANDIDATES=(tuna aliyun ustc huawei tencent)

url_for() {
  case "$1" in
    tuna|tsinghua) echo "https://pypi.tuna.tsinghua.edu.cn/simple" ;;
    aliyun) echo "https://mirrors.aliyun.com/pypi/simple" ;;
    ustc) echo "https://mirrors.ustc.edu.cn/pypi/simple" ;;
    huawei) echo "https://repo.huaweicloud.com/repository/pypi/simple" ;;
    tencent) echo "https://mirrors.cloud.tencent.com/pypi/simple" ;;
    official|pypi|none) echo "$OFFICIAL_INDEX" ;;
    http://*|https://*) echo "$1" ;;
    *) die "未知镜像：$1（可选 tuna / aliyun / ustc / huawei / tencent / official / auto，或直接给 URL）" ;;
  esac
}

label_for() {
  case "$1" in
    tuna|tsinghua) echo "清华 TUNA" ;;
    aliyun) echo "阿里云" ;;
    ustc) echo "中科大 USTC" ;;
    huawei) echo "华为云" ;;
    tencent) echo "腾讯云" ;;
    official|pypi|none) echo "官方 PyPI" ;;
    auto) echo "自动探测" ;;
    *) echo "$1" ;;
  esac
}

# 用 pip 自己的 HTTP 栈探一次「能不能真的查到包」——比 URL 可达更准，
# 因为镜像被劫持/半通时 urllib 会误判为可用
probe_index() {
  "$VENV_PY" -m pip index versions pip --index-url "$1" \
    --timeout 5 --retries 0 --disable-pip-version-check --quiet >/dev/null 2>&1
}

# MIRROR=auto 时按候选顺序挑第一个可用的；都不行就回官方源。
# 结果放在 RESOLVED_MIRROR / RESOLVED_INDEX（不靠子 shell 传值）
RESOLVED_MIRROR=""
RESOLVED_INDEX=""

resolve_mirror() {
  if [[ "$MIRROR" != "auto" ]]; then
    RESOLVED_MIRROR="$MIRROR"
    RESOLVED_INDEX="$(url_for "$MIRROR")"
    return 0
  fi
  local name url
  for name in "${MIRROR_CANDIDATES[@]}"; do
    url="$(url_for "$name")"
    if probe_index "$url"; then
      RESOLVED_MIRROR="$name"
      RESOLVED_INDEX="$url"
      item "自动选择    $(label_for "$name")（$url 响应正常）"
      return 0
    fi
    item "跳过        $(label_for "$name")（探测超时/不可达）"
  done
  warn "所有国内镜像都探不通，改用官方 PyPI（可用 --mirror NAME 手动指定）"
  RESOLVED_MIRROR="official"
  RESOLVED_INDEX="$OFFICIAL_INDEX"
}

# 把镜像写进 venv 内的 pip.conf，之后手动 pip install 也走镜像
write_pip_conf() {
  local url="$1"
  local conf="$VENV/pip.conf"
  if [[ "$url" == "$OFFICIAL_INDEX" ]]; then
    rm -f "$conf"
    return 0
  fi
  {
    echo "[global]"
    echo "index-url = $url"
    echo "timeout = 60"
    echo "retries = 3"
  } >"$conf"
}

# 镜像装失败自动换官方源重试（镜像抽风时不至于卡死）
# 用 tee 保留流式输出，同时按 PIPESTATUS[0] 取 pip 的真实退出码
_pip_run() {
  local url="$1"
  shift
  local log
  log="$(mktemp)"
  set +e
  "$VENV_PY" -m pip install --index-url "$url" --progress-bar off "$@" 2>&1 \
    | tee "$log" | sed 's/^/              /'
  local status=${PIPESTATUS[0]}
  set -e
  rm -f "$log"
  return "$status"
}

pip_install() {
  local url="$1"
  shift
  if _pip_run "$url" "$@"; then
    return 0
  fi
  if [[ "$url" == "$OFFICIAL_INDEX" ]]; then
    return 1
  fi
  warn "镜像 $url 装不上，改用官方 PyPI 重试"
  _pip_run "$OFFICIAL_INDEX" "$@"
}

# ---------------------------------------------------------------- Python / venv

PYTHON=""
pick_python() {
  for candidate in python3 python3.14 python3.13 python3.12 python3.11; do
    command -v "$candidate" >/dev/null 2>&1 || continue
    # Windows 上的 python3 可能是应用商店占位程序：探测失败就跳过
    version="$("$candidate" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null)" || continue
    [[ -n "$version" ]] || continue
    major="${version%%.*}"
    minor="${version##*.}"
    if [[ "$major" -eq 3 && "$minor" -ge 11 ]]; then
      PYTHON="$candidate"
      return 0
    fi
    warn "$candidate 是 $version，需要 ≥3.11"
  done
  return 1
}

ensure_python() {
  pick_python || die "找不到 Python ≥3.11。Debian/Ubuntu: sudo apt install -y python3 python3-venv；RHEL/Fedora: sudo dnf install -y python3"
  "$PYTHON" -m venv --help >/dev/null 2>&1 \
    || die "$PYTHON 缺少 venv 模块。Debian/Ubuntu: sudo apt install -y python3-venv；RHEL/Fedora: sudo dnf install -y python3"
  # Debian/Ubuntu 把 ensurepip 拆在 python3-venv 里；缺了会建出没有 pip 的空 venv
  "$PYTHON" -c 'import ensurepip' >/dev/null 2>&1 \
    || warn "$PYTHON 缺少 ensurepip（python3-venv 没装全？）。若新环境里没有 pip，请先：sudo apt install -y python3-venv"
  log "Python: $("$PYTHON" -V)（$PYTHON）"
}

home_of_user() {
  if command -v getent >/dev/null 2>&1; then
    local home
    home="$(getent passwd "$1" | cut -d: -f6)"
    if [[ -n "$home" ]]; then echo "$home"; return 0; fi
  fi
  echo "$HOME"
}

# 保证 $VENV 里有可用的 pip：依次尝试 ensurepip → 重建虚拟环境 → 报错给命令
ensure_pip() {
  local venv_py="$VENV/bin/python"
  if "$venv_py" -m pip --version >/dev/null 2>&1; then
    # 用 Python 自己判断 pip 是否属于本环境（比字符串比对稳，符号链接/路径拼写都不影响）
    if "$venv_py" -c 'import pathlib, sys, pip
sys.exit(0 if pathlib.Path(pip.__file__).resolve().is_relative_to(pathlib.Path(sys.prefix).resolve()) else 2)' 2>/dev/null; then
      return 0
    fi
    die "pip 安装在 $("$venv_py" -c 'import pip; print(pip.__file__)' 2>/dev/null)，不属于 $VENV；请删除该目录后重试"
  fi

  # 基础解释器没有 ensurepip（Debian 上 python3-venv 没装全）：重建也没用，别动现有环境
  if ! "$PYTHON" -c 'import ensurepip' >/dev/null 2>&1; then
    die "$PYTHON 缺少 ensurepip，无法在 $VENV 里安装 pip（未改动现有目录）。
  Debian/Ubuntu: sudo apt install -y python3-venv
  RHEL/Fedora:   sudo dnf install -y python3
  然后重新运行：./deploy/bootstrap.sh install"
  fi

  log "虚拟环境里没有 pip，尝试 ensurepip 修复"
  if "$venv_py" -m ensurepip --upgrade --default-pip >/dev/null 2>&1 \
    && "$venv_py" -m pip --version >/dev/null 2>&1; then
    log "已通过 ensurepip 装上 pip"
    return 0
  fi

  warn "ensurepip 不可用，重建虚拟环境（$VENV）"
  rm -rf "$VENV"
  "$PYTHON" -m venv "$VENV" || true
  if [[ -x "$venv_py" ]] && "$venv_py" -m pip --version >/dev/null 2>&1; then
    log "重建后 pip 可用"
    return 0
  fi

  die "无法在 $VENV 里获得 pip。Debian/Ubuntu: sudo apt install -y python3-venv（python3-dev 亦可）；RHEL/Fedora: sudo dnf install -y python3；然后重新运行：./deploy/bootstrap.sh install"
}

cmd_check() {
  STEP_TOTAL=0
  step "Python 解释器"
  ensure_python
  item "路径        $("$PYTHON" -c 'import sys; print(sys.executable)')"
  item "版本        $("$PYTHON" -c 'import sys; print(sys.version.split()[0])')"
  if "$PYTHON" -c 'import ensurepip' >/dev/null 2>&1; then
    ok "ensurepip 可用（能建出带 pip 的 venv）"
  else
    warn "缺少 ensurepip：sudo apt install -y python3-venv"
  fi

  step "虚拟环境"
  item "目标        $VENV"
  if [[ -x "$VENV/bin/python" ]]; then
    ok "已存在      $("$VENV/bin/python" -V 2>&1)"
    if "$VENV/bin/python" -m pip --version >/dev/null 2>&1; then
      item "pip         $("$VENV/bin/python" -m pip --version 2>/dev/null)"
    else
      warn "该环境里没有 pip（install 会自动用 ensurepip/重建修复）"
    fi
    if [[ -x "$VENV/bin/$APP" ]]; then
      ok "入口脚本    $VENV/bin/$APP"
    else
      warn "入口脚本缺失：$VENV/bin/$APP（还没 install 过？）"
    fi
  else
    item "不存在      install 时会执行：$PYTHON -m venv $VENV"
  fi

  step "系统"
  if command -v systemctl >/dev/null 2>&1; then
    ok "systemctl   可用（configure 会写 unit + timer）"
  else
    warn "没有 systemctl：configure 不可用，只能用 cron"
  fi
  item "运行用户    $(id -un)（家目录 $HOME）"
  item "状态目录    $HOME/.zhongyu-note-sync"

  printf '\n[zy-note-sync] 体检完成，未修改任何文件\n'
}

# ---------------------------------------------------------------- install

# 分两段调用：assets 校验随包资源与依赖版本，render 用 Typst 真编译一页
run_selfcheck() {
  local stage="$1"
  "$VENV_PY" - "$stage" <<'PY'
import sys
import tempfile
import time
from pathlib import Path

import importlib.metadata as metadata

try:  # 终端不是 UTF-8 时也不要崩，宁可显示成问号
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import python_note_sync
from PIL import Image
from python_note_sync import page_builder, secrets, typst_render

IND = "              "
ITEM = IND + "  "


def item(text):
    print(ITEM + text)


def ok(text):
    print("            ✓ " + text)


def bad(text):
    print("            ✗ " + text)


def human(size):
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            return f"{int(value)} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GiB"


def describe(path: Path) -> str:
    if path.is_dir():
        files = [f for f in path.rglob("*") if f.is_file()]
        version = ""
        manifests = sorted(path.rglob("typst.toml"))
        if manifests:
            for line in manifests[0].read_text(encoding="utf-8").splitlines():
                if line.strip().startswith("version"):
                    version = " v" + line.split("=", 1)[1].strip().strip('"')
                    break
        return f"{len(files)} 个文件 / {human(sum(f.stat().st_size for f in files))}{version}"
    return human(path.stat().st_size)


ASSETS = [
    ("正文字体   SourceHanSerifCN", typst_render.FONT_DIR / "SourceHanSerifCN-Regular.otf"),
    ("代码字体   NotoSansMonoCJKsc", typst_render.FONT_DIR / "NotoSansMonoCJKsc-Regular.otf"),
    ("Typst 包   cmarker", typst_render.PACKAGE_DIR / "preview" / "cmarker"),
    ("Typst 包   mitex", typst_render.PACKAGE_DIR / "preview" / "mitex"),
    ("Typst 包   merman", typst_render.PACKAGE_DIR / "preview" / "merman"),
    ("页面模板   header.bin", page_builder.TEMPLATE_DIR / page_builder.TEMPLATE_HEADER),
]

stage = sys.argv[1] if len(sys.argv) > 1 else "assets"
failures = 0

if stage == "assets":
    for label, path in ASSETS:
        if path.exists():
            ok(f"{label}  {describe(path)}")
        else:
            bad(f"缺少 {label}：{path}")
            failures += 1

    print()
    item("依赖版本")
    for name in ("httpx", "pycryptodome", "Pillow", "keyring", "mistune", "typst"):
        try:
            item(f"{name} {metadata.version(name)}")
        except metadata.PackageNotFoundError:
            item(f"{name} 未安装")
            failures += 1
    sys.exit(1 if failures else 0)

# ---- render ----
layout = typst_render.Layout(
    page=(1668, 873), margin_left=36, margin_top=32, margin_bottom=32, font_size=30
)
sample = (
    "# 自检\n\n"
    "中文正文，行内公式 $x^2+y^2=z^2$。\n\n"
    "| 列 A | 列 B |\n|---|---|\n| 1 | 2 |\n\n"
    "```mermaid\nflowchart LR\n  A --> B\n```\n"
)
started = time.perf_counter()
with tempfile.TemporaryDirectory() as temporary:
    pages = typst_render.render_reply_pages(
        sample, "bootstrap 自检", Path(temporary), layout, stem="check"
    )
    with Image.open(pages[0]) as image:
        size = image.size
        item(f"样例输出 {pages[0]}")
        item(f"像素模式 {image.mode}，{human(pages[0].stat().st_size)}")
took = (time.perf_counter() - started) * 1000

if size != tuple(layout.page):
    bad(f"页面尺寸异常：{size} != {tuple(layout.page)}")
    sys.exit(1)
ok(f"Typst 渲染正常：{len(pages)} 页，{size[0]}x{size[1]}，用时 {took:.0f} ms")

item(f"凭据后端 {secrets.backend()} — {secrets.describe()}")
item(f"安装位置 {Path(python_note_sync.__file__).parent}")
PY
}

cmd_install() {
  require_linux
  local pip_flags=()
  if [[ "$QUIET" -eq 1 ]]; then pip_flags+=(--quiet); fi

  printf '[zy-note-sync] 安装 zy-note-sync\n'
  printf '              项目目录  %s\n' "$ROOT"
  printf '              开始时间  %s\n' "$(date '+%Y-%m-%d %H:%M:%S')"

  STEP_TOTAL=6

  # ---------------------------------------------------------------- 1
  step "检查 Python 与 venv 支持"
  ensure_python
  item "解释器      $("$PYTHON" -c 'import sys; print(sys.executable)')"
  item "版本        $("$PYTHON" -c 'import sys; print(sys.version.split()[0], "on", sys.platform)')"
  if "$PYTHON" -c 'import ensurepip' >/dev/null 2>&1; then
    ok "ensurepip 可用"
  else
    warn "缺少 ensurepip（python3-venv 没装全？）"
    item "修一下      sudo apt install -y python3-venv"
  fi

  # ---------------------------------------------------------------- 2
  step "准备虚拟环境"
  item "目标        $VENV"
  if [[ ! -x "$VENV/bin/python" ]]; then
    item "执行        $PYTHON -m venv $VENV"
    "$PYTHON" -m venv "$VENV"
    ok "已创建新环境"
  else
    ok "复用已有环境  $("$VENV/bin/python" -V 2>&1)"
  fi
  VENV_PY="$VENV/bin/python"
  item "解释器      $VENV_PY"

  # ---------------------------------------------------------------- 3
  step "确保 pip 可用并配置镜像"
  ensure_pip
  item "pip         $("$VENV_PY" -m pip --version)"
  resolve_mirror
  local index_url="$RESOLVED_INDEX"
  write_pip_conf "$index_url"
  if [[ "$index_url" == "$OFFICIAL_INDEX" ]]; then
    ok "使用官方 PyPI（未写 pip.conf）"
  else
    ok "镜像源 $(label_for "$RESOLVED_MIRROR")  $index_url"
    item "已写入      $VENV/pip.conf（之后手动 pip install 也走这个源）"
    item "换源        --mirror aliyun|ustc|huawei|tencent|official"
  fi

  # ---------------------------------------------------------------- 4
  step "安装依赖与本项目"
  item "源          $(label_for "$RESOLVED_MIRROR")  $index_url"
  item "升级 pip / setuptools / wheel"
  pip_install "$index_url" ${pip_flags[@]+"${pip_flags[@]}"} --upgrade pip setuptools wheel \
    || warn "pip/setuptools/wheel 升级失败，继续用现有版本"
  item "安装项目（可编辑模式，-e $ROOT）"
  pip_install "$index_url" ${pip_flags[@]+"${pip_flags[@]}"} -e "$ROOT" \
    || die "pip install 失败，检查上面的输出与网络"
  ok "依赖安装完成"
  item "程序入口    $VENV/bin/$APP"

  # ---------------------------------------------------------------- 5
  step "校验随包资源与依赖版本"
  item "字体、Typst 包、页面模板均为离线随包分发"
  run_selfcheck assets

  # ---------------------------------------------------------------- 6
  step "渲染自检（表格 / 公式 / 流程图）"
  run_selfcheck render

  # ---------------------------------------------------------------- 汇总
  local home_dir
  home_dir="$(home_of_user "$RUN_USER")"
  printf '\n[zy-note-sync] 安装完成，用时 %s\n' "$(elapsed)"
  printf '              虚拟环境  %s\n' "$VENV"
  printf '              程序入口  %s\n' "$VENV/bin/$APP"
  printf '              状态目录  %s\n' "$home_dir/.zhongyu-note-sync"
  printf '              Python    %s\n' "$("$VENV_PY" -c 'import sys; print(sys.version.split()[0])')"
  printf '              pip 源    %s\n' "$(label_for "$RESOLVED_MIRROR")  $index_url"
  cat <<EOF

下一步：
  1) ./deploy/bootstrap.sh configure      # 配定时（时段/间隔/抖动/请求间隔/静默期）
  2) $VENV/bin/$APP setup --school <学校代码> --username <账号>
  3) $VENV/bin/$APP ai-provider add-provider --id ds --base-url https://api.deepseek.com
     $VENV/bin/$APP ai-provider set-alias 快 --provider ds --model <模型ID> --default
  4) $VENV/bin/$APP task set --school <学校代码> --username <账号> \
       --source <源目录> --target <目标目录> --pattern ".*"
EOF
}

# ---------------------------------------------------------------- 时段 / 间隔 / 抖动 → 定时

parse_hhmm() {
  local value="$1" hours minutes
  [[ "$value" =~ ^([0-9]{1,2}):([0-9]{2})$ ]] || die "时间格式应为 HH:MM：$value"
  hours=$((10#${BASH_REMATCH[1]}))
  minutes=$((10#${BASH_REMATCH[2]}))
  (( minutes < 60 && hours <= 24 )) || die "时间越界：$value"
  (( hours == 24 && minutes != 0 )) && die "24 点只能写成 24:00：$value"
  echo $(( hours * 60 + minutes ))
}

parse_interval_minutes() {
  local value="$1" number unit
  value="${value// /}"
  if [[ "$value" =~ ^([0-9]+)(m|min|h|hr|hour)?$ ]]; then
    number=$((10#${BASH_REMATCH[1]}))
    unit="${BASH_REMATCH[2]:-m}"
    (( number > 0 )) || die "间隔必须大于 0：$1"
    case "$unit" in
      m|min) echo "$number" ;;
      h|hr|hour) echo $(( number * 60 )) ;;
    esac
    return 0
  fi
  die "间隔格式应为 30m / 1h（或纯数字=分钟）：$1"
}

parse_duration_seconds() {
  # 接受：0 / 300 / 300s / 5m / 5min；纯数字按秒
  local value="$1" number unit
  value="${value// /}"
  if [[ "$value" =~ ^([0-9]+)(s|sec|m|min)?$ ]]; then
    number=$((10#${BASH_REMATCH[1]}))
    unit="${BASH_REMATCH[2]:-s}"
    case "$unit" in
      s|sec) echo "$number" ;;
      m|min) echo $(( number * 60 )) ;;
    esac
    return 0
  fi
  die "时长格式应为 5m / 300s / 0：$1"
}

fmt_seconds() {
  local seconds="$1"
  if (( seconds == 0 )); then echo "0"; return; fi
  if (( seconds % 60 == 0 )); then echo "$(( seconds / 60 )) 分钟"; else echo "${seconds} 秒"; fi
}

# 把窗口（START/END）与间隔（INTERVAL_MIN）合成为若干条 OnCalendar。
# 做法：把窗口内每个槽位枚举出来，按「分钟数 → 出现的小时集合」分组，
# 每组压缩成一条 `*-*-* 小时:分钟:00 时区`。这样跨零点、任意间隔（含除不尽 60 的
# 45m / 7m）、非整点结束（23:30）都能精确表达，不依赖 systemd 的步进语法。
build_calendar_lines() {
  local start_min end_min interval t hour minute
  local hours_line spec minute_of_hour
  start_min=$(parse_hhmm "${WINDOW%%-*}")
  end_min=$(parse_hhmm "${WINDOW##*-}")
  if [[ "$start_min" -eq 0 && ( "$end_min" -eq 0 || "$end_min" -eq 1440 ) ]]; then
    start_min=0
    end_min=1440
  elif [[ "$end_min" -le "$start_min" ]]; then
    end_min=$(( end_min + 1440 ))
  fi
  interval=$(parse_interval_minutes "$INTERVAL")
  (( end_min - start_min >= interval )) || die "时段 ${WINDOW} 比间隔 ${INTERVAL} 还短，排不下任何一次"

  local -A bucket=()
  t=$start_min
  while [[ "$t" -lt "$end_min" ]]; do
    hour=$(( (t / 60) % 24 ))
    minute=$(( t % 60 ))
    if [[ -n "${bucket[$minute]+x}" ]]; then
      bucket[$minute]="${bucket[$minute]} $hour"
    else
      bucket[$minute]="$hour"
    fi
    t=$(( t + interval ))
  done

  while IFS= read -r minute_of_hour; do
    [[ -n "$minute_of_hour" ]] || continue
    hours_line=$(printf '%s\n' ${bucket[$minute_of_hour]} | sort -n -u | compress_hours)
    printf 'OnCalendar=*-*-* %s:%02d:00 %s\n' "$hours_line" "$minute_of_hour" "$ACTIVE_TZ"
  done < <(printf '%s\n' "${!bucket[@]}" | sort -n)
}

# 输入：排序去重后的小时列表（每行一个 0..23）；输出 systemd 小时表达式
compress_hours() {
  local hour start prev
  local -a hours=() ranges=()
  while IFS= read -r hour; do
    [[ -n "$hour" ]] && hours+=("$((10#$hour))")
  done
  [[ "${#hours[@]}" -gt 0 ]] || return 0
  start="${hours[0]}"
  prev="${hours[0]}"
  for hour in "${hours[@]:1}"; do
    if [[ "$hour" -eq $(( prev + 1 )) ]]; then
      prev="$hour"
      continue
    fi
    if [[ "$start" == "$prev" ]]; then
      ranges+=("$(printf '%02d' "$start")")
    else
      ranges+=("$(printf '%02d..%02d' "$start" "$prev")")
    fi
    start="$hour"
    prev="$hour"
  done
  if [[ "$start" == "$prev" ]]; then
    ranges+=("$(printf '%02d' "$start")")
  else
    ranges+=("$(printf '%02d..%02d' "$start" "$prev")")
  fi
  local IFS=','
  printf '%s' "${ranges[*]}"
}

# ---------------------------------------------------------------- 交互选择

pick_window() {
  local choice custom
  printf '\n[1/5] 运行时段（当前 %s）\n' "$WINDOW"
  printf '  1) 07:00-23:00（推荐）\n'
  printf '  2) 08:00-22:00\n'
  printf '  3) 全天（00:00-24:00）\n'
  printf '  4) 自定义（HH:MM-HH:MM，支持跨零点）\n'
  read -r -p '  请选择 [1-4，回车=保持当前]: ' choice
  case "${choice:-}" in
    "") ;;
    1) WINDOW="07:00-23:00" ;;
    2) WINDOW="08:00-22:00" ;;
    3) WINDOW="00:00-24:00" ;;
    4)
      read -r -p '  时段（例如 09:00-18:00）: ' custom
      [[ -n "$custom" ]] && WINDOW="$custom"
      ;;
    *) warn "没有这个选项：$choice"; pick_window ;;
  esac
}

pick_interval() {
  local choice custom
  printf '\n[2/5] 运行间隔（当前 %s）\n' "$INTERVAL"
  printf '  1) 30 分钟（推荐）\n'
  printf '  2) 10 分钟\n'
  printf '  3) 1 小时\n'
  printf '  4) 2 小时\n'
  printf '  5) 自定义（例如 45m / 3h）\n'
  read -r -p '  请选择 [1-5，回车=保持当前]: ' choice
  case "${choice:-}" in
    "") ;;
    1) INTERVAL="30m" ;;
    2) INTERVAL="10m" ;;
    3) INTERVAL="1h" ;;
    4) INTERVAL="2h" ;;
    5)
      read -r -p '  间隔（例如 45m / 3h）: ' custom
      [[ -n "$custom" ]] && INTERVAL="$custom"
      ;;
    *) warn "没有这个选项：$choice"; pick_interval ;;
  esac
}

pick_jitter() {
  local choice custom
  printf '\n[3/5] 随机抖动（每次触发后再随机等 0~N，当前 %s）\n' "$JITTER"
  printf '  1) 5 分钟（推荐）\n'
  printf '  2) 不抖动\n'
  printf '  3) 自定义（分钟，或 30s）\n'
  read -r -p '  请选择 [1-3，回车=保持当前]: ' choice
  case "${choice:-}" in
    "") ;;
    1) JITTER="5m" ;;
    2) JITTER="0" ;;
    3)
      read -r -p '  抖动（例如 3m / 30s）: ' custom
      [[ -n "$custom" ]] && JITTER="$custom"
      ;;
    *) warn "没有这个选项：$choice"; pick_jitter ;;
  esac
}

pick_request_delay() {
  local choice custom
  printf '\n[4/5] 请求间隔（API 请求前随机等 0.5~N 秒，当前 %s）\n' "$REQUEST_DELAY"
  printf '  1) 10 秒（推荐）\n'
  printf '  2) 关闭（不延迟）\n'
  printf '  3) 自定义（秒）\n'
  read -r -p '  请选择 [1-3，回车=保持当前]: ' choice
  case "${choice:-}" in
    "") ;;
    1) REQUEST_DELAY="10" ;;
    2) REQUEST_DELAY="0" ;;
    3)
      read -r -p '  延迟上限（秒，0 = 关闭）: ' custom
      [[ -n "$custom" ]] && REQUEST_DELAY="$custom"
      ;;
    *) warn "没有这个选项：$choice"; pick_request_delay ;;
  esac
}

pick_settle_seconds() {
  local choice custom
  printf '\n[5/5] 静默期（源笔记最近修改后等待 N 秒再处理，当前 %s）\n' "$SETTLE_SECONDS"
  printf '  1) 120 秒（推荐）\n'
  printf '  2) 300 秒\n'
  printf '  3) 关闭（不等待）\n'
  printf '  4) 自定义（秒）\n'
  read -r -p '  请选择 [1-4，回车=保持当前]: ' choice
  case "${choice:-}" in
    "") ;;
    1) SETTLE_SECONDS="120" ;;
    2) SETTLE_SECONDS="300" ;;
    3) SETTLE_SECONDS="0" ;;
    4)
      read -r -p '  静默期（秒，0 = 关闭）: ' custom
      [[ -n "$custom" ]] && SETTLE_SECONDS="$custom"
      ;;
    *) warn "没有这个选项：$choice"; pick_settle_seconds ;;
  esac
}

confirm() {
  if [[ "$ASSUME_YES" -eq 1 ]]; then return 0; fi
  read -r -p "$1 [y/N] " answer
  [[ "$answer" =~ ^[Yy]$ ]]
}

# ---------------------------------------------------------------- configure

render_service() {
  local env_lines="Environment=PYTHONUNBUFFERED=1
Environment=LANG=C.UTF-8"
  if [[ -n "$SECRET_BACKEND" ]]; then
    env_lines+=$'\n'"Environment=ZY_NOTE_SYNC_SECRET_BACKEND=$SECRET_BACKEND"
  fi
  local exec_extra=" --settle-seconds $SETTLE_SECONDS"
  if [[ -n "$REQUEST_DELAY_SECONDS" && "$REQUEST_DELAY_SECONDS" != "0" ]]; then
    exec_extra+=" --request-delay $REQUEST_DELAY_SECONDS"
  fi
  cat <<EOF
[Unit]
Description=zy-note-sync 单轮同步
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User=$RUN_USER
Group=$(id -gn "$RUN_USER" 2>/dev/null || echo "$RUN_USER")
WorkingDirectory=$ROOT
$env_lines

ExecStart=$VENV/bin/$APP run$exec_extra

TimeoutStartSec=3600

NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=$(home_of_user "$RUN_USER")/.zhongyu-note-sync
EOF
}

render_timer() {
  local calendar_lines="$1"
  cat <<EOF
[Unit]
Description=zy-note-sync 定时触发（$WINDOW / 每 $INTERVAL）

[Timer]
$calendar_lines
Persistent=true
EOF
  if [[ -n "$JITTER_SECONDS" && "$JITTER_SECONDS" != "0" ]]; then
    printf 'RandomizedDelaySec=%s\n' "$JITTER_SECONDS"
  fi
  cat <<EOF

[Install]
WantedBy=timers.target
EOF
}

cmd_configure() {
  require_linux
  [[ -x "$VENV/bin/$APP" ]] || die "还没安装，先运行：./deploy/bootstrap.sh install"

  # 交互：终端里依次选时段、间隔、抖动、请求延迟；非交互直接用参数/默认值
  if [[ -t 0 ]]; then
    pick_window
    pick_interval
    pick_jitter
    pick_request_delay
    pick_settle_seconds
  fi

  INTERVAL_MIN=$(parse_interval_minutes "$INTERVAL")
  INTERVAL_SECONDS=$(( INTERVAL_MIN * 60 ))
  JITTER_SECONDS=$(parse_duration_seconds "$JITTER")
  [[ "$REQUEST_DELAY" =~ ^[0-9]+([.][0-9]+)?$ ]] || die "请求延迟应为秒数（0 = 关闭）：$REQUEST_DELAY"
  REQUEST_DELAY_SECONDS="$REQUEST_DELAY"
  [[ "$SETTLE_SECONDS" =~ ^[0-9]+$ ]] || die "静默期应为非负整数秒（0 = 关闭）：$SETTLE_SECONDS"

  # 校验
  if (( JITTER_SECONDS > INTERVAL_SECONDS / 2 )); then
    warn "抖动 ${JITTER} 超过间隔的一半（$INTERVAL），触发时刻会很不规律"
  fi
  local calendar_lines
  calendar_lines=$(build_calendar_lines)

  log "运行用户：$RUN_USER（家目录 $(home_of_user "$RUN_USER")）"
  log "工作目录：$ROOT"
  if command -v git >/dev/null 2>&1 && [[ -d "$ROOT/.git" ]]; then
    item "代码版本    $(git -C "$ROOT" log -1 --format='%h %s' 2>/dev/null)"
  fi
  log "定时：时段 $WINDOW，间隔 $INTERVAL，抖动 $JITTER，请求延迟 $(fmt_seconds "$REQUEST_DELAY_SECONDS")，静默期 $(fmt_seconds "$SETTLE_SECONDS")"
  while IFS= read -r line; do
    [[ -n "$line" ]] && item "$line"
  done <<<"$calendar_lines"

  local service_file timer_file
  service_file="$(mktemp)"
  timer_file="$(mktemp)"
  render_service >"$service_file"
  render_timer "$calendar_lines" >"$timer_file"

  if [[ "$DRY_RUN" -eq 1 ]]; then
    log "--dry-run，以下内容不会写入系统"
    echo "----- $UNIT_DIR/$SERVICE -----"
    cat "$service_file"
    echo "----- $UNIT_DIR/$TIMER -----"
    cat "$timer_file"
    rm -f "$service_file" "$timer_file"
    return 0
  fi

  confirm "写入 $UNIT_DIR/$SERVICE 与 $TIMER 并启用定时器？" \
    || { rm -f "$service_file" "$timer_file"; die "已取消"; }
  sudo install -m 644 "$service_file" "$UNIT_DIR/$SERVICE"
  sudo install -m 644 "$timer_file" "$UNIT_DIR/$TIMER"
  rm -f "$service_file" "$timer_file"
  sudo systemctl daemon-reload
  sudo systemctl enable --now "$TIMER"
  ok "定时器已启用（$WINDOW / 每 $INTERVAL）"

  local next
  next="$(systemctl show -p NextElapseUSecRealtime --value "$TIMER" 2>/dev/null || true)"
  if [[ -n "$next" && "$next" != "n/a" ]]; then
    local beijing
    beijing="$(TZ=Asia/Shanghai date -d "$next" '+%Y-%m-%d %H:%M' 2>/dev/null || true)"
    if [[ -n "$beijing" ]]; then
      log "下次触发：$beijing（北京时间）；服务器本地 $(date -d "$next" '+%Y-%m-%d %H:%M %Z' 2>/dev/null)"
    else
      log "下次触发：$next"
    fi
  else
    log "下次触发：见 systemctl list-timers $TIMER"
  fi

  cat <<EOF

定时配好了。账号、模型、任务参数请用 venv 里的命令自行配置（只需配一次）：

  $VENV/bin/$APP setup --school <学校代码> --username <官方账号>
  $VENV/bin/$APP ai-provider add-provider --id ds --base-url https://api.deepseek.com
  $VENV/bin/$APP ai-provider set-alias 快 --provider ds --model <模型ID> --default
  $VENV/bin/$APP task set --school <学校代码> --username <官方账号> \\
      --source <源目录，如 c/i> --target <目标目录，如 c/o> --pattern ".*"
  $VENV/bin/$APP run --login-check
EOF
}

# ---------------------------------------------------------------- uninstall

cmd_uninstall() {
  require_linux

  if [[ "$DRY_RUN" -eq 1 ]]; then
    log "--dry-run，将执行："
    echo "  sudo systemctl disable --now $TIMER"
    echo "  sudo rm -f $UNIT_DIR/$SERVICE $UNIT_DIR/$TIMER"
    echo "  sudo systemctl daemon-reload"
    if [[ "$PURGE" -eq 1 ]]; then
      echo "  rm -rf $VENV $(home_of_user "$RUN_USER")/.zhongyu-note-sync（--purge）"
    fi
    return 0
  fi

  if command -v systemctl >/dev/null 2>&1; then
    sudo systemctl disable --now "$TIMER" 2>/dev/null || warn "timer 未启用或不存在"
    sudo rm -f "$UNIT_DIR/$SERVICE" "$UNIT_DIR/$TIMER"
    sudo systemctl daemon-reload
    log "已移除 systemd unit"
  else
    warn "没有 systemctl，跳过 unit 清理"
  fi

  if [[ "$PURGE" -eq 1 ]]; then
    confirm "同时删除 $VENV 和 $(home_of_user "$RUN_USER")/.zhongyu-note-sync（状态库/凭据/缓存，不可恢复）？" \
      || { log "保留数据，仅完成 unit 清理"; return 0; }
    rm -rf "$VENV"
    rm -rf "$(home_of_user "$RUN_USER")/.zhongyu-note-sync"
    log "已删除虚拟环境与本地数据"
  else
    log "保留了 $VENV 与 ~/.zhongyu-note-sync（彻底清理用 --purge）"
  fi
}

# ---------------------------------------------------------------- log

cmd_log() {
  require_linux
  command -v journalctl >/dev/null 2>&1 \
    || die "没有 journalctl；可以直接看 systemctl status zy-note-sync.service"
  [[ "$LOG_LINES" =~ ^[0-9]+$ ]] || die "-n/--lines 需要非负整数：$LOG_LINES"
  local unit="$SERVICE"
  if [[ "$LOG_UNIT" == "timer" ]]; then unit="$TIMER"; fi
  local args=(--no-pager -u "$unit" -n "$LOG_LINES")
  if [[ -n "$LOG_SINCE" ]]; then args+=("--since" "$LOG_SINCE"); fi
  if [[ "$LOG_FOLLOW" -eq 1 ]]; then args+=(-f); fi
  if [[ "$LOG_FOLLOW" -eq 1 ]]; then
    log "跟踪 $unit 日志（Ctrl+C 退出）：journalctl ${args[*]}"
  else
    log "$unit 最近 $LOG_LINES 行日志：journalctl ${args[*]}"
  fi
  exec journalctl "${args[@]}"
}

# ---------------------------------------------------------------- status

cmd_status() {
  STEP_TOTAL=0
  local home_dir
  home_dir="$(home_of_user "$RUN_USER")"
  local task_file="$home_dir/.zhongyu-note-sync/task.json"
  local stop_file="$home_dir/.zhongyu-note-sync/stop"

  step "定时"
  if command -v systemctl >/dev/null 2>&1; then
    local enabled active
    enabled="$(systemctl is-enabled "$TIMER" 2>/dev/null || true)"
    active="$(systemctl is-active "$TIMER" 2>/dev/null || true)"
    if [[ -z "$enabled" && -z "$active" ]]; then
      item "timer      未安装（还没 configure 过）"
    else
      item "timer      $TIMER  enabled=${enabled:-unknown} active=${active:-unknown}"
    fi
    if [[ -f "$UNIT_DIR/$TIMER" ]]; then
      while IFS= read -r line; do
        [[ -n "$line" ]] && item "$line"
      done < <(grep -E '^(OnCalendar|RandomizedDelaySec)=' "$UNIT_DIR/$TIMER" 2>/dev/null || true)
    fi
    if [[ -f "$UNIT_DIR/$SERVICE" ]]; then
      item "服务命令   $(grep -E '^ExecStart=' "$UNIT_DIR/$SERVICE" 2>/dev/null | sed 's/^ExecStart=//')"
    fi
    if [[ "$active" == "active" ]]; then
      local next
      next="$(systemctl list-timers --no-pager "$TIMER" 2>/dev/null | sed -n 2p)"
      [[ -n "$next" ]] && item "下次触发   $(echo "$next" | awk '{print $1, $2, $3}')"
    fi
  else
    warn "没有 systemctl，无法查询 timer"
  fi

  step "任务配置"
  if [[ -f "$task_file" ]]; then
    ok "已配置：$task_file"
  else
    warn "尚未配置任务：$task_file"
    item "先执行   $VENV/bin/$APP task set --school ... --username ... --source ... --target ..."
  fi

  step "急停"
  if [[ -f "$stop_file" ]]; then
    ok "已急停（云端 c/stop 触发，标记存在）：$stop_file"
    item "触发时间   $(awk -F'"' '/triggeredAt/{print $4}' "$stop_file" 2>/dev/null)"
    item "解除       $VENV/bin/$APP run --resume"
  else
    item "未急停；云端出现 c/stop 笔记时，下一次运行会写入锁并立即停止"
  fi

  step "运行环境"
  if [[ -x "$VENV/bin/$APP" ]]; then
    ok "程序入口   $VENV/bin/$APP"
  else
    warn "未安装：先跑 ./deploy/bootstrap.sh install"
  fi
  item "状态库     $home_dir/.zhongyu-note-sync/state.sqlite3"
  item "运行用户   $RUN_USER"
  if command -v git >/dev/null 2>&1 && [[ -d "$ROOT/.git" ]]; then
    item "代码版本   $(git -C "$ROOT" log -1 --format='%h %s' 2>/dev/null)"
  fi
  printf '\n'
}

# ---------------------------------------------------------------- 入口

case "$COMMAND" in
  check) cmd_check ;;
  install) cmd_install ;;
  configure) cmd_configure ;;
  uninstall) cmd_uninstall ;;
  status) cmd_status ;;
  log) cmd_log ;;
  *) usage 1 ;;
esac
