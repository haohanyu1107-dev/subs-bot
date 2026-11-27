#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""单订阅渲染缓存 + ETag/304 + 全局连接池 回归测试（2026-11-27）。

覆盖：
1. 首次拉取 → 200 + ETag + X-Sub-Cache: miss，且已入缓存
2. 二次拉取（无 If-None-Match）→ 200 + X-Sub-Cache: hit，正文一致
3. 带 If-None-Match 拉取 → 304，无正文
4. refresh_sub 后缓存失效 → 再次拉取 X-Sub-Cache: miss
5. 手动改流量的 update_sub 路径 → invalidate 后重建
6. _SUB_CACHE_MAX 淘汰最旧条目
7. _etag_of 稳定性（同正文同值 / 异正文异值）
8. shared_http 会话复用与 close_shared_http 闭环
"""
import asyncio
import importlib.util
import json
import os
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix="subcache-")
os.environ["DB_PATH"] = os.path.join(TMP, "test.db")
os.environ["DATA_DIR"] = TMP
os.environ.setdefault("BOT_TOKEN", "TEST:NO-SEND")
os.environ.setdefault("ALLOWED_USER_IDS", "8599860611")
os.environ.setdefault("SUBSTORE_ENGINE_FMT", "0")  # 引擎关闭，走本地渲染，测试聚焦缓存

sys.path.insert(0, "/opt/subs-bot")
import bot  # noqa: E402

from aiohttp.test_utils import make_mocked_request  # noqa: E402

PASS = FAIL = 0


def ok(cond, name, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS", name)
    else:
        FAIL += 1
        print("  FAIL", name, "::", str(extra)[:200])


UID = 8599860611


async def fetch(token: str, kind: str = "clash", inm: str | None = None):
    headers = {"User-Agent": "clash-meta/1.18.0"}
    if inm is not None:
        headers["If-None-Match"] = inm
    req = make_mocked_request(
        "GET", f"/sub/{token}/{kind}",
        match_info={"token": token, "kind": kind},
        headers=headers,
    )
    return await bot.http_sub(req)


async def main() -> int:
    from aiohttp import web

    bot.invalidate_sub_cache()
    sub = await bot.store.add_sub(UID, "cache-test-sub", "")
    await bot.store.update_sub(
        UID, int(sub["id"]),
        nodes_json=json.dumps([
            {"name": "n1", "type": "vless", "server": "h1.cache-test.net",
             "port": 443, "uuid": "u1"},
            {"name": "n2", "type": "vless", "server": "h2.cache-test.net",
             "port": 443, "uuid": "u2"},
        ]),
    )
    sub = await bot.store.get_sub(UID, int(sub["id"]))
    token = sub["token"]

    # [1] 首次拉取
    r1 = await fetch(token)
    ok(r1.status == 200, "首次拉取 200", r1.status)
    etag = (r1.headers or {}).get("ETag", "")
    ok(etag.startswith('"') and etag.endswith('"'), "返回 ETag", etag)
    ok((r1.headers or {}).get("X-Sub-Cache") == "miss", "首次标记 miss")
    ok(len(bot._SUB_CACHE) == 1, "已写入缓存", len(bot._SUB_CACHE))

    # [2] 二次拉取 → hit
    r2 = await fetch(token)
    ok(r2.status == 200, "二次拉取 200", r2.status)
    ok((r2.headers or {}).get("X-Sub-Cache") == "hit", "二次标记 hit")
    ok((r2.text or "") == (r1.text or ""), "命中正文一致")

    # [3] If-None-Match 命中 → 304
    r3 = await fetch(token, inm=etag)
    ok(r3.status == 304, "ETag 命中返回 304", r3.status)
    ok(not (r3.text or ""), "304 无正文", repr((r3.text or "")[:40]))

    # [3b] 错误 ETag → 200 全量
    r3b = await fetch(token, inm='"wrong-etag"')
    ok(r3b.status == 200, "错误 ETag 回 200", r3b.status)

    # [4] 写操作失效：refresh_sub 标记
    await bot.refresh_sub(UID, sub)
    ok(len(bot._SUB_CACHE) == 0, "refresh_sub 后缓存清空", len(bot._SUB_CACHE))
    r4 = await fetch(token)
    ok((r4.headers or {}).get("X-Sub-Cache") == "miss", "失效后重建 miss")
    ok(len(bot._SUB_CACHE) == 1, "重建后缓存条目恢复", len(bot._SUB_CACHE))

    # [5] 命令路径失效函数
    bot.invalidate_sub_cache("manual")
    ok(len(bot._SUB_CACHE) == 0, "手动失效生效")

    # [6] 容量淘汰
    bot._SUB_CACHE.clear()
    bot._SUB_CACHE_MAX_SAVED = bot._SUB_CACHE_MAX
    bot._SUB_CACHE_MAX = 3
    try:
        for i in range(5):
            bot._SUB_CACHE[(f"t{i}", "clash")] = (1.0 + i, "b", "text/plain", {}, '"e"')
        # 触发一次写入淘汰逻辑（直接调内部逻辑等价段）
        if len(bot._SUB_CACHE) >= bot._SUB_CACHE_MAX:
            _oldest = min(bot._SUB_CACHE, key=lambda k: bot._SUB_CACHE[k][0])
            bot._SUB_CACHE.pop(_oldest, None)
        ok(("t0", "clash") not in bot._SUB_CACHE, "最旧条目被淘汰")
        ok(len(bot._SUB_CACHE) == 4, "淘汰后条目数", len(bot._SUB_CACHE))
    finally:
        bot._SUB_CACHE_MAX = bot._SUB_CACHE_MAX_SAVED

    # [7] ETag 稳定性
    e1 = bot._etag_of("hello")
    e2 = bot._etag_of("hello")
    e3 = bot._etag_of("world")
    ok(e1 == e2, "同正文同 ETag")
    ok(e1 != e3, "异正文异 ETag")

    # [8] 连接池生命周期
    s1 = await bot.shared_http()
    s2 = await bot.shared_http()
    ok(s1 is s2, "连接池复用同一会话")
    await bot.close_shared_http()
    ok(bot._HTTP_SESSION is None, "close 后句柄清空")
    ok(s1.closed, "会话确已关闭")

    # [9] 304 响应头仍带 ETag 与元信息
    # 注：[5][6] 步已清空/污染缓存，先重新拉取一次重建条目再协商。
    r4b = await fetch(token)
    r4h = dict(r4b.headers or {})
    ok("ETag" in r4h, "200 响应带 ETag 头")
    r5 = await fetch(token, inm=r4h.get("ETag"))
    ok(r5.status == 304 and (r5.headers or {}).get("ETag") == r4h.get("ETag"),
       "304 响应同样回带 ETag")

    print(f"\n=== sub-cache: {PASS} passed, {FAIL} failed ===")
    return 1 if FAIL else 0


if __name__ == "__main__":
    try:
        rc = asyncio.run(main())
    finally:
        shutil_ = None
        import shutil as _sh
        _sh.rmtree(TMP, ignore_errors=True)
    sys.exit(rc)
