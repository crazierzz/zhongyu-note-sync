from __future__ import annotations

import base64
from datetime import date

from Crypto.Cipher import AES
from Crypto.Util.Padding import pad, unpad

from .clock import service_today

_KEY_SOURCE = ":F0wKU!Qg3}UkbW+w[:9|D3-5h=:T;7t#_GZ4#G;~ZNSq{8;}QIP>'{q.lje"

# 当日密钥按服务端（北京时间）的日期生成，见 clock.py：
# 用 date.today() 会在 UTC 服务器上算出前一天的密钥，服务端解不开直接 500。
def daily_key(day: date | None = None) -> bytes:
    current = day or service_today()
    year, month, day_of_month = current.year, current.month, current.day
    first = chr(((33 + day_of_month * month * 33) % 94) + 33)
    last = _KEY_SOURCE[day_of_month + month]
    offset = (year * month * day_of_month) % len(_KEY_SOURCE)
    rotated = (_KEY_SOURCE[offset:] + _KEY_SOURCE[:offset])[:14]
    return (first + rotated + last).encode("utf-8")


def encrypt_text(value: str, day: date | None = None) -> str:
    cipher = AES.new(daily_key(day), AES.MODE_ECB)
    return base64.b64encode(cipher.encrypt(pad(value.encode("utf-8"), AES.block_size))).decode("ascii")


def decrypt_text(value: str, day: date | None = None) -> str:
    cipher = AES.new(daily_key(day), AES.MODE_ECB)
    raw = base64.b64decode(value, validate=True)
    return unpad(cipher.decrypt(raw), AES.block_size).decode("utf-8")
