#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""刷新失败保护回归测试（PY-08 BUG B）。

背景：fetch_subscription 异常分支返回 str(e)，而 aiohttp 的 TimeoutError /
InvalidUrlClientError 的 str(e) 是【空串】→ refresh_sub 的 `if err:` 误判为成功
→ 节点被写空、流量/到期清 None（实测复现）。
修复：convert.py 异常返回 `str(e) or type(e).__name__`。

本测试：真实触发超时（本地挂起服务器）→ 断言 last_error 非空 + 节点/流量保留。
用法: cd /opt/subs-bot && .venv/bin/python tests/test_refresh_guard.py
"""
import asyncio
import json
import os
import shutil
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix="refresh-guard-")
os.environ["DB_PATH"] = os.path.join(TMP, "test.db")
os.environ["DATA_DIR"] = TMP
os.environ.setdefault("BOT_TOKEN", "TEST:NO-SEND")
os.environ.setdefault("ALLOWED_USER_IDS", "8599860611")

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

_mod = os.environ.get("BOT_MODULE_PATH")
if _mod:
    import importlib.util
    _moddir = os.path.dirname(os.path.abspath(_mod))
    sys.path.insert(0, _moddir)  # 让 bot.py 内的 `from convert import ...` 也解析到同目录
    spec = importlib.util.spec_from_file_location("bot", _mod)
    bot = importlib.util.module_from_spec(spec)
    sys.modules["bot"] = bot
    spec.loader.exec_module(bot)
else:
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


async def main():
    print("module under test:", getattr(bot, "__file__", "?"))
    uid = 8599860611

    # 本地挂起服务器：接受连接但永不响应 → 触发真实超时
    async def hang(reader, writer):
        await asyncio.sleep(3600)

    srv = await asyncio.start_server(hang, "127.0.0.1", 0)
    port = srv.sockets[0].getsockname()[1]
    url = f"http://127.0.0.1:{port}/x"

    # 把 fetch 的超时缩短到 1 秒（仍走真实 fetch_subscription 代码路径）
    orig_fetch = bot.fetch_subscription

    async def fast_fetch(u, timeout=25):
        return await orig_fetch(u, timeout=1)

    bot.fetch_subscription = fast_fetch

    sub = await bot.store.add_sub(uid, "guard-test", url)
    sid = int(sub["id"])
    nodes = [{"name": "n1", "type": "vless", "server": "a.example.com", "port": 443, "uuid": "u1"}]
    await bot.store.update_sub(uid, sid, nodes_json=json.dumps(nodes),
                               traffic_total=100.0, traffic_used=50.0)
    sub = await bot.store.get_sub(uid, sid)

    print("\n[1] 超时 → 错误信息非空（修复前是空串 → 误判成功）")
    r = await bot.refresh_sub(uid, sub)
    ok(bool(r.get("last_error")), "last_error 非空", repr(r.get("last_error")))

    print("\n[2] 超时 → 节点保留（修复前被写空）")
    kept = json.loads(r.get("nodes_json") or "[]")
    ok(len(kept) == 1 and kept[0].get("server") == "a.example.com",
       "节点未被清空", kept)

    print("\n[3] 超时 → 流量/到期保留（修复前清 None）")
    ok(r.get("traffic_total") == 100.0 and r.get("traffic_used") == 50.0,
       "流量数值保留", (r.get("traffic_total"), r.get("traffic_used")))

    print("\n[4] 空 URL（InvalidUrlClientError）同样受保护")
    sub2 = await bot.store.add_sub(uid, "empty-url", "")
    sid2 = int(sub2["id"])
    await bot.store.update_sub(uid, sid2, nodes_json=json.dumps(nodes))
    sub2 = await bot.store.get_sub(uid, sid2)
    bot.fetch_subscription = orig_fetch  # 恢复真实超时设置
    r2 = await bot.refresh_sub(uid, sub2)
    ok(bool(r2.get("last_error")), "空 URL → last_error 非空", repr(r2.get("last_error")))
    kept2 = json.loads(r2.get("nodes_json") or "[]")
    ok(len(kept2) == 1, "空 URL → 节点保留", kept2)

    srv.close()
    print(f"\n=== refresh guard: {PASS} passed, {FAIL} failed ===")
    return 1 if FAIL else 0


if __name__ == "__main__":
    try:
        rc = asyncio.run(main())
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(rc)
