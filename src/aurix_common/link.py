"""执行器 → 运行时内部接口（转交 Agent 令牌）的签名。

两个进程共享 `INTERNAL_LINK_KEY`（只用于这条内部链路，签不出任何确认或凭证）。
执行器对请求体签名：`HMAC-SHA256(key, ts \\n nonce \\n sha256(body))`；运行时校验签名、
时间窗口（±30 秒）与 nonce 不重复。这样本机其它进程、或借 DNS rebinding 打进来的网页，
都没法把运行时的凭据换成别人的 Agent 令牌。

时间戳用本机墙钟 `time.time()`：这是两个本地进程之间的新鲜度检查，与银行（可被拨动的）
业务时钟无关，所以不走 `Clock`。
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from collections.abc import Callable, Mapping

from pydantic import SecretStr

TS_HEADER = "x-aurix-link-ts"
NONCE_HEADER = "x-aurix-link-nonce"
SIG_HEADER = "x-aurix-link-signature"
WINDOW_SECONDS = 30.0

WallClock = Callable[[], float]


def _mac(key: SecretStr, ts: str, nonce: str, body: bytes) -> str:
    msg = f"{ts}\n{nonce}\n{hashlib.sha256(body).hexdigest()}".encode()
    return hmac.new(key.get_secret_value().encode(), msg, hashlib.sha256).hexdigest()


def sign(key: SecretStr, body: bytes, *, wall: WallClock = time.time) -> dict[str, str]:
    ts = f"{wall():.3f}"
    nonce = secrets.token_hex(16)
    return {TS_HEADER: ts, NONCE_HEADER: nonce, SIG_HEADER: _mac(key, ts, nonce, body)}


class LinkVerifier:
    def __init__(self, key: SecretStr, *, wall: WallClock = time.time) -> None:
        self._key = key
        self._wall = wall
        self._seen: dict[str, float] = {}

    def verify(self, headers: Mapping[str, str], body: bytes) -> bool:
        ts, nonce, sig = (headers.get(h, "") for h in (TS_HEADER, NONCE_HEADER, SIG_HEADER))
        try:
            sent = float(ts)
        except ValueError:
            return False
        now = self._wall()
        if abs(now - sent) > WINDOW_SECONDS or not nonce or len(nonce) > 64:
            return False
        if not hmac.compare_digest(_mac(self._key, ts, nonce, body), sig):
            return False
        self._seen = {n: t for n, t in self._seen.items() if now - t <= 2 * WINDOW_SECONDS}
        if nonce in self._seen:  # 重放
            return False
        self._seen[nonce] = now
        return True
