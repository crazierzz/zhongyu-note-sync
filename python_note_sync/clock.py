"""服务端时钟。

云笔记服务端按**北京时间**（UTC+8，无夏令时）做日期相关的判断，最典型的两处：

* 请求密文的当日密钥（`crypto.daily_key`）；
* OSS 对象 key 里的日期前缀 `note_v2/res/<userId>/<YYYYMMDD>/...` ——
  STS 临时凭证的策略只授权当天的前缀，日期对不上就是 `403 AccessDenied`
  （`PolicyType: SessionPolicy`）。

所以所有「和服务器对时间」的地方都要用这里的函数，不能用 `date.today()` /
`datetime.now()`：服务器常配 UTC，跨零点后会算成前一天。本地开发机多半是
UTC+8，于是这个问题只在服务器上暴露。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

SERVICE_TZ = timezone(timedelta(hours=8), "UTC+8")


def service_now() -> datetime:
    """服务端「现在」（北京时间）。"""
    return datetime.now(SERVICE_TZ)


def service_today() -> date:
    """服务端「今天」（北京时间）。"""
    return service_now().date()


def service_stamp(fmt: str = "%Y%m%d") -> str:
    """服务端日期字符串，默认 `YYYYMMDD`（OSS key 前缀用）。"""
    return service_now().strftime(fmt)


