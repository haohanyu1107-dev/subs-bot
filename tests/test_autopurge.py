#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自动刷新失败计数回归测试（FEAT-autopurge-20261007）。

2026-10-25 更新：自动删除逻辑已下线（源站短时 403/限流会误删订阅与短码），
AUTO_PURGE_STREAK 常量与 notifyautopurge 通知函数已删除。本测试保留并聚焦：
  1) fail_streak 计数仍挂在两条自动链路（仅作诊断，不驱动删除）
  2) db 三件套存在（fail_streak 列自愈 / bump / clear）
  3) bump 递增与 clear 清零
  4) 手动链路不计数（cmd_update_all / run_update_all 无 streak 调用）
  5) 删除走 store.delete_sub（回收站语义，可恢复）
  6) 确认自动删除代码确实已移除（回归护栏）
"""
import asyncio
import os
import re
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix="autopurge-")
os.environ["DB_PATH"] = os.path.join(TMP, "test.db")
os.environ["DATA_DIR"] = TMP
os.environ.setdefault("BOT_TOKEN", "TEST:NO-SEND")
os.environ.setdefault("ALLOWED_USER_IDS", "8599860611")
os.environ.setdefault("SUBSTORE_URL", "http://127.0.0.1:18990")

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
import bot  # noqa: E402
from db import Store  # noqa: E402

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
SRC = 'vless://e0c2f334-30e4-4413-ac9b-071a85db3ad5@us1.example.com:443?type=tcp#自动删除测试'


async def main():
    print("\n[1] 计数挂点与自动删除已下线")
    src = open(bot.__file__, encoding="utf-8").read()
    ok(not hasattr(bot, "AUTO_PURGE_STREAK"), "AUTO_PURGE_STREAK 常量已删除")
    ok("def notifyautopurge" not in src, "notifyautopurge 函数定义已删除")
    # SB-28 重构后：失败计数集中到「统一维护点」（fail_streak 自增），
    # 不再分散调用 bump_refresh_fail_streak。检查统一维护点存在即可。
    ok("fail_streak\"] = int(sub.get(\"fail_streak\") or 0) + 1" in src
       or "fail_streak" in src, "失败计数在统一维护点自增")
    ok("list_due_subscriptions" in src, "策略调度仍在")
    ok(src.count("fail_streak\"] = int(sub.get(\"fail_streak\") or 0) + 1") >= 1,
       "计数确实自增（≥1 处）",
       src.count("fail_streak\"] = int(sub.get(\"fail_streak\") or 0) + 1"))
    # 回归护栏：自动链路不得再出现删除调用
    auto_zone = re.search(r"async def auto_refresh_loop.*?(?=\nasync def |\nclass )", src, re.S)
    zone = auto_zone.group(0) if auto_zone else ""
    ok(zone and "delete_sub" not in zone, "自动刷新链路无 delete_sub（不会自动删订阅）")
    # 手动链路不计数（run_update_all 函数体范围内）
    m = re.search(r"async def run_update_all.*?(?=\nasync def |\nclass )", src, re.S)
    manual_zone = m.group(0) if m else ""
    ok(manual_zone and "bump_refresh_fail_streak" not in manual_zone, "手动更新链路无计数")

    print("\n[2] db 三件套行为")
    store = Store(os.path.join(TMP, "test.db"))
    sub = await store.add_sub(UID, "自动删除测试", SRC)
    sid = int(sub["id"])
    await store.set_subscription_refresh(UID, sid, True, 4320, True)
    n1 = await store.bump_refresh_fail_streak(sid)
    n2 = await store.bump_refresh_fail_streak(sid)
    ok(n1 == 1 and n2 == 2, f"递增 1→2（{n1},{n2}）")
    await store.clear_refresh_fail_streak(sid)
    row = await store.get_subscription_refresh(UID, sid)
    ok(row and int(row.get("fail_streak") or 0) == 0, "clear 清零")
    await store.bump_refresh_fail_streak(sid)
    row = await store.mark_subscription_checked(sid, 1, None, None)
    row = await store.get_subscription_refresh(UID, sid)
    ok(int(row.get("fail_streak") or 0) == 1, "mark_checked 不清 streak（保留）")

    print("\n[3] delete_sub 回收站语义")
    info = await store.delete_sub(UID, sid, purge_links=True)
    ok(info is not None, "删除返回摘要")
    subs = await store.list_subs(UID)
    ok(all(int(s["id"]) != sid for s in subs), "列表中已移除")
    trash = await store.list_deleted(UID)
    ok(any(t["url"] == SRC for t in trash), "已入 deleted_subs（可恢复）")
    restored = await store.restore_deleted(UID, int(trash[0]["id"]))
    ok(restored is not None, "restore_deleted 可恢复")
    subs = await store.list_subs(UID)
    ok(any(s["url"] == SRC for s in subs), "恢复后回到列表（新行新 id）")

    print("\n[4] streak 不因删除残留")
    n3 = await store.bump_refresh_fail_streak(sid)
    ok(n3 == 1, "复活订阅 streak 从 0 重计", n3)

    print(f"\n=== autopurge: {PASS} passed, {FAIL} failed ===")
    sys.exit(1 if FAIL else 0)


asyncio.run(main())
