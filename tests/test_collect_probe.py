#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""合集测速 + 死节点清理 —— 回归测试（PY-10）。

覆盖：
  1) is_collect_sub / nodes_for_probe：合集节点取 temp_nodes（修复"合集测不了"盲区）
  2) 测速缓存 _remember_probe / _recent_dead（15 分钟 TTL）
  3) clean_collect_dead：按测速结果删除死节点（server:port 匹配）
  4) delete_temp_by_id：单条删除
  5) 合集虚拟订阅盲区修复：show_detail/sub:open/sub:refresh/sub:vn/自动循环不误刷
  6) 面板按钮与回调注册

隔离：临时目录建库、假 token、不发网络。可安全在生产机运行。
用法: cd /opt/subs-bot && .venv/bin/python tests/test_collect_probe.py
本地开发: BOT_MODULE_PATH=/path/to/bot.py .venv/bin/python tests/test_collect_probe.py
"""
import asyncio
import json
import os
import shutil
import sys
import tempfile
import time

TMP = tempfile.mkdtemp(prefix="collect-probe-")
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
    sys.path.insert(0, _moddir)
    spec = importlib.util.spec_from_file_location("bot", _mod)
    bot = importlib.util.module_from_spec(spec)
    sys.modules["bot"] = bot
    spec.loader.exec_module(bot)
else:
    import bot

from subs_features import ProbeResult  # noqa: E402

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

    # ── [1] 合集识别与取节点 ──
    print("\n[1] is_collect_sub / nodes_for_probe")
    await bot.add_nodes_to_collect(UID, [mk(1), mk(2), mk(3)])
    sub = await bot.ensure_collect_sub(UID)
    ok(bot.is_collect_sub(sub), "合集识别")
    nodes = await bot.nodes_for_probe(UID, sub)
    ok(len(nodes) == 3, "合集取节点 = 3（修复前是 0）", len(nodes))

    other = await bot.store.add_sub(UID, "normal", "")
    await bot.store.update_sub(UID, int(other["id"]),
                               nodes_json=json.dumps([{"name": "x", "type": "vless", "server": "a", "port": 1, "uuid": "u"}]))
    other = await bot.store.get_sub(UID, int(other["id"]))
    ok(not bot.is_collect_sub(other), "普通订阅不误判")
    ok(len(await bot.nodes_for_probe(UID, other)) == 1, "普通订阅走原路径")

    # ── [2] 测速缓存 ──
    print("\n[2] _remember_probe / _recent_dead")
    fake = [
        ProbeResult("n1", "vless", "h1.probe-host.net", 443, True, 10.0),
        ProbeResult("n2", "vless", "h2.probe-host.net", 443, False, error="超时"),
        ProbeResult("n3", "vless", "h3.probe-host.net", 443, False, error="超时"),
    ]
    bot._remember_probe(sub, fake)
    dead = bot._recent_dead(sub)
    ok(dead is not None and len(dead) == 2, "缓存死节点 = 2", dead)

    # ── [3] 清理死节点（真实数据链路）──
    print("\n[3] clean_collect_dead")
    real_nodes = await bot.collect_nodes(UID)
    dead_results = [
        ProbeResult(n["name"], n["type"], n["server"], int(n["port"]), False, error="超时")
        for n in real_nodes if n.get("server") in ("h2.probe-host.net", "h3.probe-host.net")
    ]
    bot._LAST_PROBE["collect"] = {"dead": dead_results, "ts": time.time(), "total": 3}
    removed = await bot.clean_collect_dead(UID)
    ok(removed == 2, "清理 2 条死节点", removed)
    remain = await bot.store.list_temp(UID)
    ok(len(remain) == 1 and remain[0]["url"].endswith("#n1"), "只剩 n1", [r["url"][-12:] for r in remain])

    print("\n[4] 无缓存 / 过期缓存 → -1")
    bot._LAST_PROBE.clear()
    ok(await bot.clean_collect_dead(UID) == -1, "无缓存 → -1")
    bot._LAST_PROBE["collect"] = {"dead": [], "ts": time.time() - bot.PROBE_CACHE_TTL - 10, "total": 1}
    ok(await bot.clean_collect_dead(UID) == -1, "过期缓存 → -1")

    # ── [5] delete_temp_by_id ──
    print("\n[5] delete_temp_by_id")
    await bot.add_nodes_to_collect(UID, [mk(9)])
    rows = await bot.store.list_temp(UID)
    ok(len(rows) == 2, "现有 2 条", len(rows))
    ok(await bot.store.delete_temp_by_id(UID, int(rows[0]["id"])) is True, "删除成功")
    ok(len(await bot.store.list_temp(UID)) == 1, "剩 1 条")
    ok(await bot.store.delete_temp_by_id(UID, 999999) is False, "不存在的 id → False")

    # ── [6] 合集虚拟订阅盲区（源码级检查）──
    print("\n[6] 合集盲区修复检查")
    src = open(getattr(bot, "__file__"), encoding="utf-8").read()
    ok("合集无需刷新" in src, "sub:refresh 对合集短路")
    ok("if is_collect_sub(sub):" in src and "# 合集是虚拟订阅" in src, "自动循环跳过合集")
    ok('"collect:probe"' in src and 'action == "probe"' in src, "collect:probe 回调")
    ok('"collect:clean"' in src and 'action == "clean"' in src, "collect:clean 回调")
    ok("🚀 测速/清理" in src, "面板按钮已加")

    # ── [7] 合集详情不挂错误 ──
    print("\n[7] 合集详情页状态")
    fresh = await bot.store.get_sub(UID, int(sub["id"]))
    ok(fresh.get("last_error") is None, "last_error 干净（未被刷新污染）", fresh.get("last_error"))

    print(f"\n=== collect probe: {PASS} passed, {FAIL} failed ===")
    return 1 if FAIL else 0


if __name__ == "__main__":
    try:
        rc = asyncio.run(main())
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(rc)
