"""SB-28 端到端（Python bot，库副本）：迁移 → 刷新计数 → 判定 → 一键删除 → 回收站恢复。

用法（VPS）：DB_PATH=<副本库> BOT_ROOT=<补丁后代码目录> .venv/bin/python tests/test_health_db_flow.py
拉取订阅用假函数替换，不访问网络、不发 Telegram。
"""
import asyncio
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(os.environ["BOT_ROOT"])
DB = os.environ["DB_PATH"]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("BOT_TOKEN", "123:TEST")

import bot as B  # noqa: E402

PASS = FAIL = 0
UID = 990000001  # 测试专用用户，不和真实数据混
NOW = int(time.time())


def ck(cond, label, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS", label)
    else:
        FAIL += 1
        print("  FAIL", label, extra)


NODES = [{"name": "HK 01", "server": "1.2.3.4", "port": 443, "type": "ss", "password": "x", "cipher": "aes-128-gcm"}]
SCRIPT: dict[str, list] = {}


async def fake_fetch(url, timeout=25):
    seq = SCRIPT[url]
    item = seq.pop(0) if len(seq) > 1 else seq[0]
    if item == "ok":
        return list(NODES), {"traffic_used": 1.0, "traffic_total": 100.0, "expire_at": NOW + 30 * 86400,
                             "profile_name": None}, None
    return [], {"traffic_used": None, "traffic_total": None, "expire_at": None, "profile_name": None}, item


B.fetch_subscription = fake_fetch


async def main():
    store = B.store
    await store.init()

    print("\n[1] 迁移")
    cols = {r[1] for r in sqlite3.connect(DB).execute("PRAGMA table_info(subscriptions)")}
    ck({"fail_streak", "last_ok_at", "err_kind"} <= cols, "subscriptions 新增 3 列", str(sorted(cols)))
    real = sqlite3.connect(DB).execute(
        "SELECT count(*) FROM subscriptions WHERE user_id!=?", (UID,)).fetchone()[0]
    ck(real > 0, f"原有订阅还在（{real} 条）")

    async def add(name, url, script):
        SCRIPT[url] = list(script)
        await store.add_sub(UID, name, url) if hasattr(store, "add_sub") else None
        subs = await store.list_subs(UID)
        return next(s for s in subs if s["url"] == url)

    # 清理上次残留
    for s in await store.list_subs(UID):
        await store.delete_sub(UID, int(s["id"]))

    print("\n[2] 刷新计数")
    a = await add("dead404", "https://t.test/a", ["HTTP 404"])
    b = await add("flaky429", "https://t.test/b", ["HTTP 429"])
    c = await add("dns-gone", "https://t.test/c", ["[dns] 域名解析失败：x"])
    d = await add("recover", "https://t.test/d", ["HTTP 404", "HTTP 404", "ok"])
    ids = {x["name"]: int(x["id"]) for x in (a, b, c, d)}
    for _ in range(3):
        for name in ids:
            cur = await store.get_sub(UID, ids[name])
            await B.refresh_sub(UID, cur)
    got = {n: await store.get_sub(UID, i) for n, i in ids.items()}
    ck(got["dead404"]["fail_streak"] == 3, "404 刷 3 次 → 计数 3", str(got["dead404"]["fail_streak"]))
    ck(got["dns-gone"]["err_kind"] == "dns", "错误类型存下来了（dns）", str(got["dns-gone"]["err_kind"]))
    ck(got["recover"]["fail_streak"] == 0 and got["recover"]["last_ok_at"], "恢复成功 → 计数清零并记成功时间",
       str((got["recover"]["fail_streak"], got["recover"]["last_ok_at"])))
    ck(not got["recover"]["last_error"], "恢复后错误清空")

    print("\n[3] 判定与可删范围")
    subs = await store.list_subs(UID)
    deletable = sorted(s["name"] for s in subs if B.subscription_deletable(s))
    ck(deletable == ["dead404", "dns-gone"], "只有 404×3 和 DNS×3 可删", str(deletable))
    ck(B.subscription_health(got["flaky429"])[0] == "temporary", "429 永远是暂时失败")

    print("\n[4] 一键删除走回收站")
    before = len(await store.list_deleted(UID))
    doomed = [x for x in subs if B.subscription_deletable(x)]
    for x in doomed:
        await store.delete_sub(UID, int(x["id"]))
    left = sorted(s["name"] for s in await store.list_subs(UID))
    ck(left == ["flaky429", "recover"], "删完剩 429 和已恢复的", str(left))
    trash = await store.list_deleted(UID)
    ck(len(trash) - before == 2, "2 条进回收站", str(len(trash) - before))

    print("\n[5] 从回收站恢复")
    item = next(t for t in trash if t["name"] == "dead404")
    restored = await store.restore_deleted(UID, int(item["id"]))
    names = sorted(s["name"] for s in await store.list_subs(UID))
    ck(restored is not None and "dead404" in names, "恢复回列表", str(names))
    back = next(s for s in await store.list_subs(UID) if s["name"] == "dead404")
    ck(int(back.get("fail_streak") or 0) == 0, "恢复后计数从 0 重新累计（不会一恢复就被判可删）")
    ck(not B.subscription_deletable(back), "恢复后不立即进可删列表")

    # 收尾：测试用户全部清掉
    for s in await store.list_subs(UID):
        await store.delete_sub(UID, int(s["id"]))
    con = sqlite3.connect(DB)
    con.execute("DELETE FROM deleted_subs WHERE user_id=?", (UID,))
    con.commit()


asyncio.run(main())
print(f"\n=== health db flow: {PASS} passed, {FAIL} failed ===")
sys.exit(1 if FAIL else 0)
