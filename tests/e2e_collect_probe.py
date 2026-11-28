#!/usr/bin/env python3
"""E2E 模拟：用户加节点 → 测速 → 清理死节点（隔离库，不碰生产）。"""
import asyncio
import importlib.util
import os
import shutil
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix="e2e-")
os.environ["DB_PATH"] = os.path.join(TMP, "t.db")
os.environ["DATA_DIR"] = TMP
os.environ.setdefault("BOT_TOKEN", "TEST:NO-SEND")
os.environ.setdefault("ALLOWED_USER_IDS", "8599860611")
sys.path.insert(0, "/opt/subs-bot")
spec = importlib.util.spec_from_file_location("bot", "/opt/subs-bot/bot.py")
bot = importlib.util.module_from_spec(spec)
sys.modules["bot"] = bot
spec.loader.exec_module(bot)


async def main():
    uid = 8599860611
    print("=== Step 1: 用户粘贴 3 个节点（1 可达 + 2 不可达）===")
    links = [
        "vless://u1@1.1.1.1:443?type=tcp#可达节点",
        "vless://u2@192.0.2.1:443?type=tcp#不可达1",
        "vless://u3@192.0.2.2:443?type=tcp#不可达2",
    ]
    added, dup = await bot.add_nodes_to_collect(uid, links)
    print("  added=%d dup=%d" % (added, dup))
    sub = await bot.ensure_collect_sub(uid)
    print("  合集订阅已创建: id=%s" % sub["id"])

    print()
    print("=== Step 2: 用户点「📶 延迟测试/清理」===")
    nodes = await bot.collect_nodes(uid)
    print("  待测节点: %d 个" % len(nodes))
    results = await bot.run_latency_test(nodes, timeout=2.0)
    bot._remember_probe(sub, results)
    for r in results:
        print("    %s: ok=%s err=%r" % (r.node_name, r.ok, r.error))
    dead = bot._recent_dead(sub)
    print("  死节点缓存: %d 个 → 应显示「🧹 清理死节点」按钮" % len(dead))

    print()
    print("=== Step 3: 用户点「🧹 清理死节点」===")
    removed = await bot.clean_collect_dead(uid)
    print("  已清理: %d 个" % removed)
    remain = await bot.collect_nodes(uid)
    print("  剩余节点: %s" % [n["name"] for n in remain])

    assert removed == 2, "预期清理 2 个，实际 %d" % removed
    assert len(remain) == 1 and remain[0]["name"] == "可达节点", "剩余应为可达节点"
    print()
    print("=== E2E 通过 ===")


asyncio.run(main())
shutil.rmtree(TMP, ignore_errors=True)
