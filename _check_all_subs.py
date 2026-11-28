"""只读体检：对当前全部订阅抽样存量节点做真实延迟探测（不写库）。

判定口径（用户 2026-11-28 确认）：存量节点有 ≥1 个可连 = 该订阅有效，
与源站是否还能拉取无关。
"""
import asyncio
import json
import sqlite3
import sys
import time

sys.path.insert(0, "/opt/subs-bot")

import speed_real as SPR  # noqa: E402

DB = "/opt/subs-bot/data/subs.db"
LIMIT = 8


def rows():
    c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=5000")
    return c.execute(
        "select id,name,url,nodes_json from subscriptions order by id"
    ).fetchall()


async def probe_one(r):
    try:
        nodes = json.loads(r["nodes_json"] or "[]")
    except Exception:
        nodes = []
    total = len(nodes)
    sample = nodes[:LIMIT]
    base = dict(id=r["id"], name=r["name"], url=(r["url"] or "")[:80], total=total,
                probed=0, alive=0, best=None, err="")
    if not sample:
        base["err"] = "无存量节点"
        return base
    t0 = time.time()
    try:
        res = await SPR.latency_probe(sample, timeout=4, batch=8, samples=1)
    except Exception as e:  # noqa: BLE001
        base.update(probed=len(sample), err=f"探测异常 {type(e).__name__}")
        return base
    ok = [x for x in res if x.ok]
    best = min((x.latency_ms for x in ok if x.latency_ms), default=None)
    base.update(probed=len(sample), alive=len(ok), best=best,
                err="" if ok else (res[0].error if res else "无结果")[:36],
                sec=round(time.time() - t0, 1))
    return base


async def main():
    rs = rows()
    print(f"总订阅 {len(rs)} 条 · 每条抽样 ≤{LIMIT} 个存量节点 · 真实延迟（国内源）", flush=True)
    out = []
    for i, r in enumerate(rs, 1):
        d = await probe_one(r)
        out.append(d)
        b = f"{d['best']:.0f}ms" if d.get("best") else "-"
        print(f"[{i}/{len(rs)}] #{d['id']} {d['name'][:20]} 存量{d['total']} 探{d['probed']} 活{d['alive']} 最低{b} {d.get('err','')}",
              flush=True)
    good = [d for d in out if d["alive"]]
    bad = [d for d in out if not d["alive"]]
    print("\n=== 汇总 ===", flush=True)
    print(f"有活节点（有效）：{len(good)} 条", flush=True)
    print(f"无活节点：{len(bad)} 条", flush=True)
    for d in bad:
        print(f"  ✗ #{d['id']} {d['name']} 存量{d['total']} {d.get('err', '')}", flush=True)
    with open("/tmp/all_subs_check.json", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)


asyncio.run(main())
