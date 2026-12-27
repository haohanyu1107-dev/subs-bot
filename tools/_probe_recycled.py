#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""回收站体检：存量节点还能连的，就该留在订阅列表里（用户口径 2026-11-28）。

判据只有一条：库里的存量节点做国内源真实延迟探测，≥1 个通 → 恢复。
**不看源站**：源站 403/410/token 失效只说明拉不到新节点，节点还活着就仍然可用。

用法：
  .venv/bin/python _probe_recycled.py                # 只看（默认 dry-run）
  .venv/bin/python _probe_recycled.py --apply        # 有活节点的恢复回列表
  .venv/bin/python _probe_recycled.py --limit 5      # 只体检最近 5 条
  .venv/bin/python _probe_recycled.py --ids 52,53    # 指定 deleted_subs.id
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import sys
import time

import bot as B

DB = "/opt/subs-bot/data/subs.db"
SAMPLES = 1
TIMEOUT = 3.0
BATCH = 8
PROBE_MAX_NODES = 12          # 单条最多探 12 个，控制总时长


def load_recycled(ids: list[int] | None, limit: int) -> list[dict]:
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    if ids:
        q = f"select * from deleted_subs where id in ({','.join('?' * len(ids))}) order by id"
        rows = [dict(r) for r in con.execute(q, ids)]
    else:
        rows = [dict(r) for r in con.execute(
            "select * from deleted_subs order by deleted_at desc limit ?", (limit,))]
    con.close()
    return rows


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="把存量节点还活着的恢复回列表")
    ap.add_argument("--limit", type=int, default=10, help="默认体检最近 N 条")
    ap.add_argument("--ids", default="", help="指定 deleted_subs.id，逗号分隔")
    args = ap.parse_args()

    ids = [int(x) for x in args.ids.split(",") if x.strip().isdigit()] or None
    rows = load_recycled(ids, args.limit)
    admin = sorted(getattr(B, "ADMIN_IDS", ()) or ())
    uid = int(admin[0]) if admin else 8599860611
    print(f"回收站待检 {len(rows)} 条（管理员 {uid}）· dry-run={'否' if args.apply else '是'}\n")

    restore, stay = [], []
    for i, r in enumerate(rows, 1):
        name = (r.get("name") or "")[:24]
        head = f"[{i}/{len(rows)}] 回收站#{r['id']} {name}"
        try:
            nodes = json.loads(r.get("nodes_json") or "[]")
        except Exception:  # noqa: BLE001
            nodes = []
        if not nodes:
            print(f"{head} → 无存量节点，无从验证 → 保持删除")
            stay.append((r, "无存量节点"))
            continue

        sample = nodes[:PROBE_MAX_NODES]
        t0 = time.time()
        try:
            results = await B.SPR.latency_probe(sample, timeout=TIMEOUT, batch=BATCH, samples=SAMPLES)
        except Exception as e:  # noqa: BLE001
            print(f"{head} → 探测出错 {type(e).__name__}: {e} → 保守保持删除")
            stay.append((r, "探测异常"))
            continue
        alive = [x for x in results if x.ok and x.latency_ms]
        cost = time.time() - t0
        if alive:
            best = min(x.latency_ms for x in alive)
            print(f"{head} → ✅ 存量 {len(nodes)} 个，探 {len(sample)} 个活 {len(alive)} 个"
                  f"（最低 {best:.0f} ms）· {cost:.1f}s → 应保留")
            restore.append(r)
        else:
            errs: dict[str, int] = {}
            for x in results:
                k = (x.error or "未知")[:30]
                errs[k] = errs.get(k, 0) + 1
            print(f"{head} → 🔴 探 {len(sample)} 个全不通 · {cost:.1f}s → 可按失效删除 "
                  f"{sorted(errs.items(), key=lambda kv: -kv[1])[:2]}")
            stay.append((r, "节点全不通"))

    print("\n" + "=" * 64)
    print(f"应保留（有活节点）{len(restore)} 条 · 可删（节点全死/无节点）{len(stay)} 条")
    for r in restore:
        print(f"  KEEP    回收站#{r['id']} {(r['name'] or '')[:24]}")
    for r, why in stay:
        print(f"  DELETABLE 回收站#{r['id']} {(r['name'] or '')[:24]} ← {why}")

    if not args.apply:
        print("\n[dry-run] 未改动数据；确认后加 --apply（只恢复 KEEP 那些）")
        return 0
    if not restore:
        return 0
    for r in restore:
        res = await B.store.restore_deleted(uid, int(r["id"]))
        print(f"  {'✅ 已恢复' if res else '❌ 恢复失败'} 回收站#{r['id']} → 新 id {(res or {}).get('id', '?')}")
    subs = await B.store.list_subs(uid, with_nodes=False)
    print(f"\n恢复后订阅总数：{len(subs)}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
