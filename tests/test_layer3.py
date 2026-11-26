#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""合集盲区第三层测试：取链/导出/下载端点对合集的支持（PY-10 附加）。"""
import asyncio
import json
import os
import shutil
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix="layer3-")
os.environ["DB_PATH"] = os.path.join(TMP, "test.db")
os.environ["DATA_DIR"] = TMP
os.environ.setdefault("BOT_TOKEN", "TEST:NO-SEND")
os.environ.setdefault("ALLOWED_USER_IDS", "8599860611")

_mod = os.environ.get("BOT_MODULE_PATH")
import importlib.util
if _mod:
    _moddir = os.path.dirname(os.path.abspath(_mod))
    sys.path.insert(0, _moddir)
    spec = importlib.util.spec_from_file_location("bot", _mod)
    bot = importlib.util.module_from_spec(spec)
    sys.modules["bot"] = bot
    spec.loader.exec_module(bot)
else:
    sys.path.insert(0, "/opt/subs-bot")
    import bot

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
mk = lambda n: f"vless://u{n}@h{n}.probe-host.net:443?type=tcp#n{n}"


async def main():
    print("module under test:", getattr(bot, "__file__", "?"))

    await bot.add_nodes_to_collect(UID, [mk(1), mk(2)])
    sub = await bot.ensure_collect_sub(UID)
    token = sub["token"]

    print("\n[1] render_sub_content 对合集")
    body = await bot.render_sub_content(UID, sub, "clash")
    ok("proxies:" in body and "h1.probe-host.net" in body, "合集渲染出节点", body[:80])

    print("\n[2] http_sub 下载端点（合集 token）")
    from aiohttp.test_utils import make_mocked_request
    for kind in ("clash", "singbox", "base64"):
        req = make_mocked_request(
            "GET", f"/sub/{token}/{kind}",
            match_info={"token": token, "kind": kind},
            headers={"User-Agent": "clash-meta/1.18.0"},
        )
        try:
            resp = await bot.http_sub(req)
            body = resp.text or ""
            ok(resp.status == 200 and len(body) > 50, f"http_sub {kind} 返回内容", f"status={resp.status} len={len(body)}")
        except Exception as exc:
            ok(False, f"http_sub {kind}", f"{type(exc).__name__}: {exc}")

    print("\n[3] 普通订阅不受影响（回归）")
    normal = await bot.store.add_sub(UID, "normal-sub", "")
    await bot.store.update_sub(UID, int(normal["id"]),
                               nodes_json=json.dumps([{"name": "x", "type": "vless", "server": "a.probe-host.net", "port": 443, "uuid": "u"}]))
    normal = await bot.store.get_sub(UID, int(normal["id"]))
    body2 = await bot.render_sub_content(UID, normal, "clash")
    ok("a.probe-host.net" in body2, "普通订阅渲染正常")
    req2 = make_mocked_request(
        "GET", f"/sub/{normal['token']}/clash",
        match_info={"token": normal["token"], "kind": "clash"},
        headers={"User-Agent": "clash-meta/1.18.0"},
    )
    resp2 = await bot.http_sub(req2)
    ok(resp2.status == 200 and "a.probe-host.net" in (resp2.text or ""), "普通订阅 http_sub 正常")

    print(f"\n=== layer3: {PASS} passed, {FAIL} failed ===")
    return 1 if FAIL else 0


if __name__ == "__main__":
    try:
        rc = asyncio.run(main())
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(rc)
