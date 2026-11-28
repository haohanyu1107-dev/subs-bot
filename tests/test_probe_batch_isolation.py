#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""回归：坏节点不许拖累同批的好节点。

现场 bug：订阅首条是「剩余流量：987.15 GB」公告节点，mihomo 拒绝整份配置 →
整批 4 个节点全被标「内核不可用」，另外三个其实能测（317ms / 505ms）。
"""
import asyncio
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import speed_real as SPR  # noqa: E402
import subs_features as F  # noqa: E402

PASS, FAIL = [], []


def ok(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✅ " if cond else "  ❌ ") + name + (f"  {detail}" if detail and not cond else ""))


def main():
    calls = []
    bad = {"name": "剩余流量：987.15 GB", "type": "vless", "server": "a.example", "port": 443}
    good1 = {"name": "日本", "type": "vless", "server": "b.example", "port": 443}
    good2 = {"name": "新加坡", "type": "vless", "server": "c.example", "port": 443}

    async def fake_batch(chunk, timeout, samples=3):
        calls.append([n["name"] for n in chunk])
        if any(n["name"] == bad["name"] for n in chunk):
            raise RuntimeError("mihomo: config invalid")
        return [F.ProbeResult(n["name"], n["type"], n["server"], n["port"], True, 120.0, "")
                for n in chunk]

    saved = SPR._probe_batch
    SPR._probe_batch = fake_batch
    try:
        out = asyncio.run(SPR.latency_probe([bad, good1, good2], batch=3))
    finally:
        SPR._probe_batch = saved

    by = {r.node_name: r for r in out}
    ok("结果不丢节点（3 个）", len(out) == 3, str(len(out)))
    ok("坏节点标成配置问题", not by[bad["name"]].ok and "配置" in by[bad["name"]].error, str(by[bad["name"]]))
    ok("好节点仍然测到延迟", by["日本"].ok and by["日本"].latency_ms == 120.0, str(by["日本"]))
    ok("第二批好节点也在", by["新加坡"].ok, str(by["新加坡"]))
    ok("整批先试一次，失败后才逐个重试", calls[0] == [bad["name"], "日本", "新加坡"] and len(calls) == 4, str(calls))

    print(f"\n=== 坏节点隔离：{len(PASS)} 通过 / {len(FAIL)} 失败 ===")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
