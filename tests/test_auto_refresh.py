#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""@haohan_chatBot 自动刷新（/auto 变化提醒）回归测试。

背景（PY-08 BUG A）：auto_refresh_summary 里 `nodes_with_rules` 漏了 await →
运行时 `'coroutine' object is not iterable` → 该功能从未成功运行过
（生产库 09-19 唯一一条运行记录即该报错）。py_compile 查不出这类错。
本测试锁死修复：调用不抛异常 + 变化检测/通知逻辑正确 + /auto 设置路径可用。

隔离：临时目录建库、假 token、不发网络（url 为空 → 抓取失败 → 保留旧节点，路径完整）。
用法: cd /opt/subs-bot && .venv/bin/python tests/test_auto_refresh.py
"""
import asyncio
import json
import os
import shutil
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix="auto-refresh-")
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


UID = 8599860611


async def main():
    print("module under test:", getattr(bot, "__file__", "?"))
    sub = await bot.store.add_sub(UID, "auto-refresh-fixture", "")
    sid = int(sub["id"])
    nodes = [
        {"name": "n1", "type": "vless", "server": "a.example.com", "port": 443, "uuid": "u1"},
        {"name": "n2", "type": "ss", "server": "b.example.com", "port": 8388,
         "cipher": "aes-256-gcm", "password": "p"},
    ]
    await bot.store.update_sub(UID, sid, nodes_json=json.dumps(nodes))
    sub = await bot.store.get_sub(UID, sid)

    # [1] 调用不抛异常（修复前: TypeError 'coroutine' object is not iterable）
    print("\n[1] auto_refresh_summary 基本调用")
    try:
        summary, changed = await bot.auto_refresh_summary(sub, None)
        ok(True, "正常返回（无 missing-await 崩溃）")
        ok("已自动刷新" in summary, "摘要含刷新标题", summary[:100])
        ok(changed is False, "节点未变 → changed=False", changed)
    except TypeError as e:
        ok(False, "正常返回（无 missing-await 崩溃）", f"TypeError: {e}")

    # [2] 变化检测：传入与当前不同的旧快照 → changed=True 且列出增删
    print("\n[2] 变化检测（/auto 通知的核心）")
    prev = {"ss|old.example.com|1|pwd||": "old-node"}
    try:
        summary2, changed2 = await bot.auto_refresh_summary(sub, prev)
        ok(changed2 is True, "旧快照不同 → changed=True", changed2)
        ok("新增" in summary2 or "删除" in summary2, "摘要列出增删节点",
           summary2.replace("\n", " | ")[:160])
    except TypeError as e:
        ok(False, "变化检测正常返回", f"TypeError: {e}")

    # [3] /auto 设置路径（写表 → 到期列表 → 会被循环处理）
    print("\n[3] /auto 设置与到期调度")
    await bot.store.set_subscription_refresh(UID, sid, True, 30, True)
    row = await bot.store.get_subscription_refresh(UID, sid)
    ok(row and row.get("enabled") == 1 and row.get("interval_minutes") == 30,
       "refresh 设置写入/读取", row)
    due = await bot.store.list_due_subscriptions(limit=10)
    ok(any(int(r["sub_id"]) == sid for r in due), "订阅进入到期列表（会被自动处理）",
       [r.get("sub_id") for r in due])

    print(f"\n=== auto refresh: {PASS} passed, {FAIL} failed ===")
    return 1 if FAIL else 0


if __name__ == "__main__":
    try:
        rc = asyncio.run(main())
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(rc)
