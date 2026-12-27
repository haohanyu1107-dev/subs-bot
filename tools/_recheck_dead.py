"""对首轮 0 活口的订阅做加密复检：按等距抽样扩大样本，避免"前 8 个恰好都死"。

用法: .venv/bin/python _recheck_dead.py 64 68 75 ...
"""
import asyncio
import json
import sqlite3
import sys
import time

sys.path.insert(0, "/opt/subs-bot")

import speed_real as SPR

DB = "/opt/subs-bot/data/subs.db"
LIMIT = 24


def rows(ids):
    c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    q = "select id,name,url,nodes_json from subscriptions where id in (%s) order by id" % ",".join("?" * len(ids))
    return c.execute(q, ids).fetchall()


def spread(nodes, k):
    if len(nodes) <= k:
        return list(range(len(nodes)))
    step = len(nodes) / k
    return sorted({int(i * step) for i in range(k)})


async def one(r):
    nodes = json.loads(r["nodes_json"] or "[]")
    idx = spread(nodes, LIMIT)
    sample = [nodes[i] for i in idx]
    if not sample:
        return f"#{r['id']} {r['name']} 无存量节点"
    t0 = time.time()
    try:
        res = await SPR.latency_probe(sample, timeout=4, batch=8, samples=1)
    except Exception as e:  # noqa: BLE001
        return f"#{r['id']} {r['name']} 探测异常 {type(e).__name__}: {e} ({time.time()-t0:.0f}s)"
    ok = [x for x in res if x.ok]
    best = min((x.latency_ms for x in ok if x.latency_ms), default=None)
    errs = {}
    for x in res:
        if not x.ok:
            key = (x.error or "?")[:24]
            errs[key] = errs.get(key, 0) + 1
    top = "、".join(f"{k}×{v}" for k, v in sorted(errs.items(), key=lambda kv: -kv[1])[:3])
    b = f"{best:.0f}ms" if best else "-"
    return (f"#{r['id']} {r['name']} 存量{len(nodes)} 探{len(sample)} 活{len(ok)} 最低{b} "
            f"{('失败: ' + top) if top else ''} ({time.time()-t0:.0f}s)")


async def main():
    ids = [int(x) for x in sys.argv[1:]]
    for r in rows(ids):
        print(await one(r), flush=True)


asyncio.run(main())
