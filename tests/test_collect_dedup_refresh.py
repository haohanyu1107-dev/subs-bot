#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""单节点合集「🔄 刷新去重」回归测试（PY-13）。

覆盖：dedupe_collect 语义去重 / 保留首见 / 无法解析条目 raw 判重 /
      面板按钮与 handler 注册 / 与入库去重的互补性。
用法: cd /opt/subs-bot && .venv/bin/python tests/test_collect_dedup_refresh.py
本地: BOT_MODULE_PATH=/path/to/bot.py python3 tests/test_collect_dedup_refresh.py
"""
import asyncio
import os
import shutil
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix="collect-refresh-dedup-")
os.environ["DB_PATH"] = os.path.join(TMP, "test.db")
os.environ["DATA_DIR"] = TMP
os.environ.setdefault("BOT_TOKEN", "TEST:NO-SEND")
os.environ.setdefault("ALLOWED_USER_IDS", "8599860611")
os.environ.setdefault("SUBSTORE_URL", "http://127.0.0.1:18990")   # mock，不碰生产

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

_mod = os.environ.get("BOT_MODULE_PATH")
if _mod:
    import importlib.util
    _moddir = os.path.dirname(os.path.abspath(_mod))
    sys.path.insert(0, _moddir)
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


UID = 8599860611
U1 = 'vless://e0c2f334-30e4-4413-ac9b-071a85db3ad5@us1.probe-host.net:443?encryption=none&security=reality&sni=x.com&fp=chrome&pbk=KEY1&sid=AB12&type=tcp#名字A'
U2 = 'vless://e0c2f334-30e4-4413-ac9b-071a85db3ad5@us1.probe-host.net:443?encryption=none&security=reality&sni=x.com&fp=chrome&pbk=KEY1&sid=AB12&type=tcp#完全不同的名字'
U3 = 'vless://e0c2f334-30e4-4413-ac9b-071a85db3ad5@us1.probe-host.net:443?security=reality&sni=x.com&fp=chrome&pbk=KEY1&sid=AB12&type=tcp&encryption=none#乱序'
U4 = 'vless://e0c2f334-30e4-4413-ac9b-071a85db3ad5@us2.probe-host.net:443?type=tcp#另一个'


async def insert_raw(uid, urls):
    """绕过入库去重，直接插 temp_nodes（模拟存量重复数据）。"""
    for u in urls:
        p = bot.parse_share_link(u)
        name = (p.get("name") if p else "") or "x"
        await bot.store.add_temp(uid, u, name)


async def main():
    print("module under test:", getattr(bot, "__file__", "?"))

    # ── [1] 核心去重：换名/乱序判重，保留首见 ──
    print("\n[1] dedupe_collect 语义去重")
    await insert_raw(UID, [U1, U2, U3, U4])
    before = await bot.store.list_temp(UID)
    ok(len(before) == 4, "插入 4 条（含 3 个同节点变体）", len(before))
    removed = await bot.dedupe_collect(UID)
    after = await bot.store.list_temp(UID)
    ok(removed == 2, "移除 2 条重复", removed)
    ok(len(after) == 2, "剩 2 条（2 个不同节点）", len(after))
    ok(after[0]["url"].endswith("#名字A"), "保留首见（名字A）", after[0]["url"][-12:])
    ok(after[1]["url"].endswith("#另一个"), "不同节点保留", after[1]["url"][-12:])

    # ── [2] 幂等：再跑一次无移除 ──
    print("\n[2] 幂等性")
    removed2 = await bot.dedupe_collect(UID)
    ok(removed2 == 0, "重复执行 → 0 移除", removed2)

    # ── [3] 无法解析条目：raw URL 判重（直接 SQL 插入，模拟历史遗留）──
    # 注：add_temp 层已挡「完全相同 URL」的重复，这里绕过它测试存量清理能力
    print("\n[3] 无法解析条目")
    await bot.store.clear_temp(UID)
    async with bot.store.connection() as db:
        for u_ in ("not-a-valid-uri", "not-a-valid-uri", "another-bad-entry"):
            await db.execute(
                "INSERT INTO temp_nodes(user_id,url,name,created_at) VALUES(?,?,?,?)",
                (UID, u_, "x", 0),
            )
        await db.commit()
    pre3 = await bot.store.list_temp(UID)
    ok(len(pre3) == 3, "SQL 插入 3 条（2 条相同坏值）", len(pre3))
    removed3 = await bot.dedupe_collect(UID)
    after3 = await bot.store.list_temp(UID)
    ok(removed3 == 1, "相同坏条目判重", removed3)
    ok(len(after3) == 2, "不同坏条目保留", len(after3))

    # ── [4] 空合集安全 ──
    print("\n[4] 边界")
    await bot.store.clear_temp(UID)
    ok(await bot.dedupe_collect(UID) == 0, "空合集 → 0 移除")

    # 单条
    await insert_raw(UID, [U1])
    ok(await bot.dedupe_collect(UID) == 0, "单条 → 0 移除")

    # ── [5] 面板与 handler 注册 ──
    print("\n[5] 面板与 handler")
    src = open(getattr(bot, "__file__"), encoding="utf-8").read()
    ok('"🔄 刷新去重", callback_data="collect:dedup"' in src, "面板按钮已加", )
    ok('if action == "dedup":' in src, "dedup handler 存在")
    ok("async def dedupe_collect" in src, "dedupe_collect 函数存在")

    # ── [6] 真实链路：add（入库去重）→ dedupe（存量）互补 ──
    print("\n[6] 与入库去重互补")
    await bot.store.clear_temp(UID)
    # 先用正常入库（会自动判重）
    await bot.add_nodes_to_collect(UID, [U1, U2])
    remaining = await bot.store.list_temp(UID)
    ok(len(remaining) == 1, "入库去重生效（U2 被抢在入库前跳过）", len(remaining))
    # 再手动塞一条重复的（模拟旧数据）
    await insert_raw(UID, [U3])
    rows = await bot.store.list_temp(UID)
    ok(len(rows) == 2, "手动塞入重复 → 2 条")
    removed6 = await bot.dedupe_collect(UID)
    ok(removed6 == 1, "存量去重收拾旧数据", removed6)

    print(f"\n=== collect refresh dedup: {PASS} passed, {FAIL} failed ===")
    return 1 if FAIL else 0


if __name__ == "__main__":
    try:
        rc = asyncio.run(main())
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(rc)
