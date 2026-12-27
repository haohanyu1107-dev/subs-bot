"""2026-12-25：周报「需要检查 / 可检查后删除」要跳过存量节点还活着的订阅。

爸爸原话：「订阅里面有节点是活的就不用管」。
在 VPS 上用 .venv/bin/python 跑（需要 bot 依赖）。只调纯函数 + monkeypatch 探测，不连 Telegram、不写库。
"""
import asyncio
import os
import sys
import time
from pathlib import Path

ROOT = Path(os.environ.get("BOT_ROOT") or Path(__file__).resolve().parent.parent)
sys.path.insert(0, str(ROOT))
os.environ.setdefault("BOT_TOKEN", "123:TEST")

import bot as B  # noqa: E402

PASS = FAIL = 0
DAY = 86400
NOW = int(time.time())
NODES = '[{"name":"HK 01","server":"1.2.3.4","port":443,"type":"ss"}]'


def ck(cond, label, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS", label)
    else:
        FAIL += 1
        print("  FAIL", label, extra)


def bad(sid, name, err, streak=1, ok_days=1):
    return {
        "id": sid, "name": name, "url": f"https://{name}.test/sub", "last_error": err,
        "fail_streak": streak, "last_ok_at": NOW - ok_days * DAY,
        "err_kind": None, "nodes_json": NODES,
        "expire_at": None, "traffic_used": None, "traffic_total": None,
    }


subs = [
    {"id": 1, "name": "alive404", "url": "https://a.test/sub", "last_error": "HTTP 404", "fail_streak": 1,
     "last_ok_at": NOW - 7 * DAY, "err_kind": None, "nodes_json": NODES},
    {"id": 2, "name": "dead403", "url": "https://b.test/sub", "last_error": "HTTP 403", "fail_streak": 12,
     "last_ok_at": NOW - 27 * DAY, "err_kind": None, "nodes_json": NODES},
    {"id": 3, "name": "alive403", "url": "https://c.test/sub", "last_error": "HTTP 403", "fail_streak": 12,
     "last_ok_at": NOW - 27 * DAY, "err_kind": None, "nodes_json": NODES},
    {"id": 4, "name": "reset5xx", "url": "https://d.test/sub", "last_error": "[reset] 连接被重置：Server disconnected",
     "fail_streak": 10, "last_ok_at": NOW - 21 * DAY, "err_kind": "reset", "nodes_json": NODES},
    {"id": 5, "name": "goodone", "url": "https://e.test/sub", "last_error": None, "fail_streak": 0,
     "last_ok_at": NOW, "err_kind": None, "nodes_json": NODES},
]

# 1/3/4 号节点能连（alive），2 号测不通（unknown）
CALLED = []


async def fake_alive(sub, **kw):
    CALLED.append(int(sub.get("id") or 0))
    if int(sub.get("id") or 0) in (1, 3, 4):
        return "alive", 1
    return "unknown", 0


B.sub_nodes_alive = fake_alive

print("\n[1] weekly_update_notice 跳过「有活节点」的订阅")
text, kb = asyncio.run(B.weekly_update_notice(subs, 5))
ck("alive404" not in text, "1a 404 但节点活 → 不列进需要检查", text)
ck("alive403" not in text, "1b 403 连续 12 次但节点活 → 不列进可删除", text)
ck("reset5xx" not in text, "1c 连接重置但节点活 → 不列", text)
ck("dead403" in text, "1d 节点测不通的那条仍在清单里", text)
ck("已忽略" in text and "3 条" in text, "1e 写明忽略了 3 条", text[-200:])
ck("goodone" not in text, "1f 正常订阅不出现")
flat = [b.callback_data for row in kb.inline_keyboard for b in row if getattr(b, "callback_data", None)]
ck(not any("sub:open:1:" in c or "sub:open:3:" in c or "sub:open:4:" in c for c in flat), "1g 活节点订阅的按钮也没了", flat)
ck(any("sub:open:2:" in c for c in flat), "1h 死的那条还有按钮", flat)

print("\n[2] 探测异常/超时 → 保留（宁可多报）")
async def boom(sub, **kw):
    raise RuntimeError("probe exploded")


B.sub_nodes_alive = boom
text2, _kb2 = asyncio.run(B.weekly_update_notice(subs, 5))
ck("alive404" in text2 and "dead403" in text2, "2a 探测异常时全部保留", text2)
ck("已忽略" not in text2, "2b 不写忽略提示")

print("\n[3] sub_alive_ids：只收 alive 的 id")
B.sub_nodes_alive = fake_alive
ids = asyncio.run(B.sub_alive_ids(subs))
ck(ids == {1, 3, 4}, "3a 只返回 alive 的 id", ids)

print("\n[4] 空列表 / 全部正常")
B.sub_nodes_alive = fake_alive
text3, _kb3 = asyncio.run(B.weekly_update_notice([subs[4]], 1))
ck("没有发现失效订阅" in text3, "4a 全正常时的文案", text3)

print(f"\n=== weekly alive: {PASS} passed, {FAIL} failed ===")
sys.exit(1 if FAIL else 0)
