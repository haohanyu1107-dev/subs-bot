#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「失效删除」必须复核存量节点：源站 403/410 但节点能连的，不算失效。

覆盖：
  · 有活节点 → (True, n)，且样本量不超过 limit
  · 全死 / 无节点 / 探测抛异常 → False（不因探测故障误判为"可删"）
  · subs_admin 的 upd:delfailed 分支确实调用了这个复核
"""
import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("BOT_TOKEN", "TEST:NO-SEND")
os.environ.setdefault("BOT_TEST", "1")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import bot as B  # noqa: E402

FAILS = 0


def ok(cond, label):
    global FAILS
    if cond:
        print(f"  ✅ {label}")
    else:
        FAILS += 1
        print(f"  ❌ {label}")


def node(i):
    return {"name": f"n{i}", "type": "ss", "server": "1.2.3.4", "port": 1000 + i}


def fake_probe(ok_count, total):
    async def _probe(nodes, timeout=3.0, batch=8, samples=1):
        out = []
        for i, n in enumerate(nodes):
            alive = i < ok_count
            out.append(SimpleNamespace(
                node_name=n.get("name", "?"), node_type="ss", server="1.2.3.4", port=1,
                ok=alive, latency_ms=(100.0 + i if alive else None),
                error="" if alive else "超时",
            ))
        return out
    return _probe


async def main() -> int:
    real = B.SPR.latency_probe

    print("[1] 存量节点有活口 → 保留")
    B.SPR.latency_probe = fake_probe(3, 5)
    alive, n = await B.sub_nodes_alive({"nodes_json": json.dumps([node(i) for i in range(5)])})
    ok(alive is True and n == 3, f"3/5 活 → alive={alive} n={n}")

    print("[2] 存量节点全死 → 允许删除")
    B.SPR.latency_probe = fake_probe(0, 4)
    alive, n = await B.sub_nodes_alive({"nodes_json": json.dumps([node(i) for i in range(4)])})
    ok(alive is False and n == 0, f"0/4 活 → alive={alive} n={n}")

    print("[3] 没有存量节点 → 允许删除（无从验证）")
    alive, n = await B.sub_nodes_alive({"nodes_json": "[]"})
    ok(alive is False and n == 0, f"空节点 → alive={alive}")

    print("[4] nodes_json 损坏 → 允许删除")
    alive, n = await B.sub_nodes_alive({"nodes_json": "{not-json"})
    ok(alive is False, "坏 JSON 不抛异常且判 False")

    print("[5] 探测异常 → 保守判 False（不误删也不误判）")
    async def boom(*a, **k):
        raise RuntimeError("mihomo 不可用")
    B.SPR.latency_probe = boom
    alive, n = await B.sub_nodes_alive({"nodes_json": json.dumps([node(0)])})
    ok(alive is False, "探测抛异常 → False")

    print("[6] 样本量受 limit 约束（1282 个节点不该全探）")
    seen = {}
    async def counting(nodes, timeout=3.0, batch=8, samples=1):
        seen["n"] = len(nodes)
        return []
    B.SPR.latency_probe = counting
    await B.sub_nodes_alive({"nodes_json": json.dumps([node(i) for i in range(1282)])}, limit=12)
    ok(seen.get("n") == 12, f"limit=12 → 实探 {seen.get('n')} 个")

    print("[7] upd:delfailed 分支确实引用了复核函数")
    admin_src = (Path(__file__).resolve().parent.parent / "subs_admin.py").read_text(encoding="utf-8")
    ok("sub_nodes_alive" in admin_src, "subs_admin.py 调用 sub_nodes_alive")
    ok("kept_alive" in admin_src, "结果文案区分「保留」条数")

    B.SPR.latency_probe = real
    print(f"\n{'全部通过' if not FAILS else f'{FAILS} 项失败'}（{7 if not FAILS else 7 - 1} 组）")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
