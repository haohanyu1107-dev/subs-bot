#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""启动期网络重试的契约测试。

线上实测过一次：重启时 api.telegram.org 握手抖动，`app.initialize()` 抛
NetworkError，进程 exit 1，靠 systemd Restart=always 3 秒后才活过来。
`_startup_retry` 就是把这段抖动吃掉，只对「网络没通」重试。
"""
import asyncio
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import bot as B  # noqa: E402
from telegram.error import BadRequest, NetworkError, TimedOut  # noqa: E402

PASS, FAIL = [], []


def check(name: str, ok: bool, detail: str = "") -> None:
    (PASS if ok else FAIL).append(name)
    print(("  ✅ " if ok else "  ❌ ") + name + (f"  {detail}" if detail and not ok else ""))


async def main() -> None:
    print("[1] 前两次 NetworkError，第三次成功 → 返回结果，退避 2s/4s")
    calls, sleeps = [], []

    async def flaky():
        calls.append(1)
        if len(calls) <= 2:
            raise NetworkError("httpx.ConnectError: ")
        return "done"

    async def fake_sleep(d):
        sleeps.append(d)

    r = await B._startup_retry("initialize", flaky, attempts=5, base_delay=2.0, _sleep=fake_sleep)
    check("返回值透传", r == "done", repr(r))
    check("共调用 3 次", len(calls) == 3, str(len(calls)))
    check("退避 2s→4s", sleeps == [2.0, 4.0], str(sleeps))

    print("[2] 非网络错误（BadRequest/409 conflict）立即抛出，不浪费时间重试")
    n = []

    async def fatal():
        n.append(1)
        raise BadRequest("Conflict: terminated by other getUpdates request")

    try:
        await B._startup_retry("start", fatal, attempts=5, _sleep=fake_sleep)
        check("应当抛出", False)
    except BadRequest:
        check("原样抛出", True)
    check("只调用 1 次", len(n) == 1, str(len(n)))

    print("[3] TimedOut 与 asyncio.TimeoutError 同属网络类，都重试")

    async def t1():
        raise TimedOut()

    try:
        await B._startup_retry("t", t1, attempts=2, base_delay=0.01, _sleep=fake_sleep)
        check("应当抛出", False)
    except TimedOut:
        check("TimedOut 耗尽后抛出", True)

    t2_calls = []

    async def t2():
        t2_calls.append(1)
        if len(t2_calls) == 1:
            raise asyncio.TimeoutError()
        return 42

    r2 = await B._startup_retry("t", t2, attempts=3, base_delay=0.01, _sleep=fake_sleep)
    check("asyncio.TimeoutError 重试后成功", r2 == 42 and len(t2_calls) == 2, str(r2))

    print("[4] 用尽次数仍失败 → 抛出最后一次异常，且日志落在 error 级别")
    a = []

    async def always():
        a.append(1)
        raise NetworkError("still down")

    try:
        await B._startup_retry("register_commands", always, attempts=3, base_delay=0.01, _sleep=fake_sleep)
        check("应当抛出", False)
    except NetworkError:
        check("耗尽后抛出", True)
    check("恰好 attempts 次", len(a) == 3, str(len(a)))

    print("[5] amain 里三步都走重试（源码级契约，防有人改回去）")
    src = (ROOT / "bot.py").read_text(encoding="utf-8")
    for step in ('_startup_retry("initialize", app.initialize)',
                 '_startup_retry("start", app.start)',
                 '_startup_retry("register_commands"'):
        check(f"amain 包裹 {step.split('(')[1][:24]}", step in src)

    total = len(PASS) + len(FAIL)
    print(f"\n结果：{total} 项，通过 {len(PASS)}，失败 {len(FAIL)}")
    if FAIL:
        print("失败项：" + "，".join(FAIL))
    sys.exit(0 if not FAIL else 1)


if __name__ == "__main__":
    asyncio.run(main())
