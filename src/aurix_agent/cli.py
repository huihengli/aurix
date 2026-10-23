"""命令行对话适配器（开发期用）：python -m aurix_agent.cli [--url …] [--session …]

只和运行时的对话接口通信。需要确认时，确认框出现在确认执行器的确认 UI 里
（另开一个终端运行 `python -m aurix_executor.cli`），在那里点确认、输入验证码；
这里的对话会等到你在确认框里操作完再给出结果。聊天里说"确认"、发验证码都不算确认。
主动提醒（定时提醒、AA 进度、异常交易……）由后台线程定时取，到了就显示，不用先说一句话。
"""

from __future__ import annotations

import argparse
import sys
import threading
from collections.abc import Callable
from typing import Any

import httpx

# 确认框最多等 5 分钟（操作有效期），再留一点余量
CHAT_TIMEOUT_SECONDS = 360.0
# 取主动提醒的间隔：运行时每 5 秒轮询一次银行事件并跑提醒引擎
OUTBOX_POLL_SECONDS = 2.0
PROMPT = "你："


Out = Callable[[str], None]


def _print_reply(body: dict[str, Any], out: Out) -> None:
    out(f"Aurix：{body.get('reply', '')}")
    for i, option in enumerate(body.get("options") or [], start=1):
        out(f"  [{i}] {option}")


def _outbox(http: httpx.Client, session: str, out: Out) -> None:
    try:
        r = http.get(f"/sessions/{session}/outbox")
        u = http.get("/outbox")
    except httpx.HTTPError:
        return
    if r.status_code == 200:
        for msg in r.json().get("messages", []):
            out(f"Aurix（提醒）：{msg}")
    if u.status_code == 200:
        for msg in u.json().get("messages", []):
            out(f"Aurix（提醒）：{msg.get('text', '')}")
            for i, option in enumerate(msg.get("options") or [], start=1):
                out(f"  [{i}] {option}")


def watch_outbox(
    http: httpx.Client,
    session: str,
    out: Out,
    stop: threading.Event,
    interval: float = OUTBOX_POLL_SECONDS,
) -> threading.Thread:
    """后台定时取主动提醒。以前只在用户回车之后才取，用户停在输入提示时提醒一直显示不出来
    （真实端到端：定时提醒、AA 收齐都要等用户先说一句话）。"""

    def loop() -> None:
        while not stop.wait(interval):
            _outbox(http, session, out)

    t = threading.Thread(target=loop, name="aurix-outbox", daemon=True)
    t.start()
    return t


def _interrupting(line: str) -> None:
    """在输入提示中途插一行提醒，再把提示补回来。"""
    print(f"\r{line}\n{PROMPT}", end="", flush=True)


def run(
    http: httpx.Client, session: str, *, read: Callable[[str], str] = input, out: Out = print
) -> int:
    out("Aurix 命令行对话。输入 exit 退出。需要确认的操作请在确认执行器的确认框里完成。")
    while True:
        _outbox(http, session, out)
        try:
            text = read(PROMPT).strip()
        except (EOFError, KeyboardInterrupt):
            out("")
            return 0
        if text.lower() in ("exit", "quit"):
            return 0
        if not text:
            continue
        try:
            r = http.post("/chat", json={"session_id": session, "text": text})
        except httpx.HTTPError as e:
            out(f"（连不上运行时：{type(e).__name__}）")
            continue
        body = r.json()
        if r.status_code != 200:
            out(f"（{body.get('code')}：{body.get('message')}）")
            continue
        _print_reply(body, out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m aurix_agent.cli", description="Aurix 命令行对话"
    )
    parser.add_argument("--url", default="http://127.0.0.1:8100", help="运行时地址")
    parser.add_argument("--session", default="cli", help="会话编号")
    args = parser.parse_args(argv)
    stop = threading.Event()
    with (
        httpx.Client(base_url=args.url, timeout=CHAT_TIMEOUT_SECONDS) as http,
        httpx.Client(base_url=args.url, timeout=10) as poller,
    ):
        watch_outbox(poller, args.session, _interrupting, stop)
        try:
            return run(http, args.session)
        finally:
            stop.set()


if __name__ == "__main__":
    sys.exit(main())
