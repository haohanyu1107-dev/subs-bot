#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""refresh_sub 单飞（single-flight）回归测试。

覆盖：同一订阅并发刷新只抓一次源站 / 后到调用复用同一结果 /
      刷新结束后再调用会重新抓 / 带 fetch_result 的调用绕过单飞。
用法: cd /opt/subs-bot && .venv/bin/python tests/test_refresh_singleflight.py
"""
import asyncio
import os
import sys
import tempfile
import time

TMP = tempfile.mkdtemp(prefix="refresh-singleflight-")
os.environ["DB_PATH"] = os.path.join(TMP, "test.db")
os.environ["DATA_DIR"] = TMP
os.environ.setdefault("BOT_TOKEN", "TEST:NO-SEND")
os.environ.setdefault("ALLOWED_USER_IDS", "8599860611")
os.environ.setdefault("SUBSTORE_URL", "http://127.0.0.1:18990")  # mock，不碰生产

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import bot  # noqa: E402

PASS = FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name} {detail}")


async def main():
    await bot.store.init()
    uid = 8599860611
    sub = await bot.store.add_sub(uid, "单飞测试", "https://example.com/sub?token=x")

    calls = {"n": 0}
    real_fetch = bot.fetch_subscription

    async def slow_fetch(url, timeout=25):
        calls["n"] += 1
        await asyncio.sleep(0.25)
        return (
            [{"name": f"节点{calls['n']}", "type": "ss", "server": "1.2.3.4", "port": 443}],
            {"traffic_used": 1_000_000 + calls["n"], "traffic_total": 9_000_000_000},
            None,
        )

    bot.fetch_subscription = slow_fetch
    try:
        got = await asyncio.gather(*[bot.refresh_sub(uid, sub) for _ in range(5)])
        check("并发 5 次只抓 1 次源站", calls["n"] == 1, f"calls={calls['n']}")
        ids = {int(r["id"]) for r in got}
        check("5 个调用方拿到同一条订阅", ids == {int(sub["id"])}, str(ids))
        used = {int(r.get("traffic_used") or 0) for r in got}
        check("5 个调用方拿到同一份结果", len(used) == 1, str(used))

        again = await bot.refresh_sub(uid, got[0])
        check("刷新结束后再调用会重新抓", calls["n"] == 2, f"calls={calls['n']}")
        check("刷新后 traffic 更新", int(again.get("traffic_used") or 0) == 1_000_002,
              str(again.get("traffic_used")))

        shared = ([{"name": "预抓", "type": "ss", "server": "5.6.7.8", "port": 443}],
                  {"traffic_used": 42}, None)
        before = calls["n"]
        res = await bot.refresh_sub(uid, again, fetch_result=shared)
        check("带 fetch_result 不触发源站请求", calls["n"] == before, f"calls={calls['n']}")
        check("fetch_result 生效", int(res.get("traffic_used") or 0) == 42, str(res.get("traffic_used")))
    finally:
        bot.fetch_subscription = real_fetch

    # 失败路径：源站报错也不能把并在途中的调用方一起拖垮
    async def boom(url, timeout=25):
        await asyncio.sleep(0.05)
        raise RuntimeError("network down")

    bot.fetch_subscription = boom
    try:
        results = await asyncio.gather(
            bot.refresh_sub(uid, again), bot.refresh_sub(uid, again), return_exceptions=True
        )
        check("源站异常时两个调用方都收到异常（共享同一个 Task）",
              all(isinstance(r, Exception) for r in results), str(results))
    finally:
        bot.fetch_subscription = real_fetch

    await bot.store.close() if hasattr(bot.store, "close") else None


if __name__ == "__main__":
    t0 = time.time()
    asyncio.run(main())
    print(f"\n{'✅ 全部通过' if not FAIL else '❌ 有失败'} ({PASS} 通过 / {FAIL} 失败, {time.time()-t0:.1f}s)")
    sys.exit(1 if FAIL else 0)
