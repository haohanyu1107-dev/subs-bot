#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""@haohan_chatBot（Python 版）单节点合集去重与渲染名称唯一化 —— 回归测试。

覆盖三层去重链：
  1) 入库层  add_nodes_to_collect —— 连接身份去重（换名/参数乱序/花名均判重）
  2) 读取层  collect_nodes        —— 二次身份去重
  3) 渲染层  render_nodes         —— 名称唯一化（singbox/surge/qx/egern/clash）
  修复背景：sing-box 对重复 outbound tag 直接 FATAL 拒绝整份配置（内核实测）。

隔离：临时目录建库、假 token、不发网络请求；可安全在生产机运行。
内核级校验（可选）：找到 sing-box / mihomo 二进制时追加 check。
本地红/绿验证：BOT_MODULE_PATH=/path/to/bot.py-patched.py 覆盖被测模块。
用法: cd /opt/subs-bot && .venv/bin/python tests/verify_collect_dedup.py
"""
import asyncio
import base64 as _b64
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix="collect-dedup-")
os.environ["DB_PATH"] = os.path.join(TMP, "test.db")
os.environ["DATA_DIR"] = TMP
os.environ.setdefault("BOT_TOKEN", "TEST:NO-SEND")
os.environ.setdefault("ALLOWED_USER_IDS", "8599860611")

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

_mod = os.environ.get("BOT_MODULE_PATH")
if _mod:
    spec = importlib.util.spec_from_file_location("bot", _mod)
    bot = importlib.util.module_from_spec(spec)
    sys.modules["bot"] = bot
    spec.loader.exec_module(bot)
else:
    import bot

print("module under test:", getattr(bot, "__file__", _mod))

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


def mk(i):
    return (f"vless://e2c33459-30e4-4413-ac9b-071a85db3ad5@us{i}.probe-host.net:443"
            f"?encryption=none&security=reality&sni=x.com&fp=chrome&type=tcp#node-{i}")


def names_in(kind, body):
    """从渲染结果里抽出节点名（仅节点区；strip 引号/空白）。"""
    if kind == "singbox":
        d = json.loads(body)
        builtin = {"proxy", "auto", "direct", "block", "dns", "mixed-in"}
        raw = [o.get("tag", "") for o in d.get("outbounds", []) if o.get("tag") not in builtin]
    elif kind in ("clash", "egern"):
        head = body.split("proxy-groups:", 1)[0].split("policy_groups:", 1)[0]
        raw = re.findall(r'name:[ \t]*("(?:[^"\\]|\\.)*"|[^,}\r\n]+)', head)
    elif kind == "surge":
        raw = re.findall(r"^(.+?)[ \t]*=[ \t]*(?:ss|vmess|vless|trojan|hysteria2|tuic|anytls),", body, re.M)
    elif kind == "qx":
        raw = re.findall(r"tag=([^,\n]+)", body)
    else:
        raw = []
    return [str(x).strip().strip('"').strip("'") for x in raw]


def find_bin(name, extra=()):
    p = shutil.which(name)
    if p:
        return p
    for cand in extra:
        if os.path.exists(cand):
            return cand
    return None


async def main():
    # ── [1] 入库层：连接身份去重 ──
    print("\n[1] 入库层 add_nodes_to_collect")
    a, d = await bot.add_nodes_to_collect(UID, [mk(1), mk(1)])
    ok((a, d) == (1, 1), "相同链接 x2 → 进1 跳1", (a, d))

    renamed = mk(1).replace("#node-1", "#换个名字")
    a, d = await bot.add_nodes_to_collect(UID, [renamed])
    ok((a, d) == (0, 1), "换备注名 → 判重", (a, d))

    reordered = ("vless://e2c33459-30e4-4413-ac9b-071a85db3ad5@us1.probe-host.net:443"
                 "?security=reality&sni=x.com&fp=chrome&type=tcp&encryption=none#乱序")
    a, d = await bot.add_nodes_to_collect(UID, [reordered])
    ok((a, d) == (0, 1), "参数顺序不同 → 判重（语义解析）", (a, d))

    fancy = [f"vless://aaa@same.probe-host.net:443?type=tcp&security=tls#{n}"
             for n in ("🇺🇸 美国 01", "US-premium-gold", "美国-高倍率", "US Limited")]
    a, d = await bot.add_nodes_to_collect(UID, fancy)
    ok((a, d) == (1, 3), "同服务器 4 花名 → 进1 跳3", (a, d))

    a, d = await bot.add_nodes_to_collect(UID, [mk(2), mk(3)])
    ok((a, d) == (2, 0), "真实不同节点正常加入", (a, d))

    # ── [2] DB 层：URL 级去重（第二道闸） ──
    print("\n[2] DB 层 add_temp URL 去重")
    u = "vless://x@dup-check.probe-host.net:443#dup"
    r1 = await bot.store.add_temp(UID, u, "dup")
    r2 = await bot.store.add_temp(UID, u, "dup")
    ok(r1 is True and r2 is False, "同 URL 第二次写入返回 False", f"{r1}/{r2}")

    # ── [3] 读取层：collect_nodes 输出身份唯一 ──
    print("\n[3] 读取层 collect_nodes")
    import convert as C
    nodes = await bot.collect_nodes(UID)
    ok(len(nodes) == 5, "合集有效节点 = 5（1+1+2+1 DB测试）", len(nodes))
    ids = [C.node_identity(n) for n in nodes]
    ok(len(set(map(str, ids))) == len(ids), "连接身份无重复", ids)

    # ── [4] 渲染层：同名不同节点 → 各格式名称必须唯一 ──
    print("\n[4] 渲染层名称唯一化（同名不同节点）")
    dupes = [{"name": "🇯🇵 日本 Oracle 01", "type": "vless", "server": f"s{i}.ex.com",
              "port": 443, "uuid": f"0000000{i}-0000-0000-0000-000000000000", "network": "tcp"}
             for i in range(3)]
    for kind in ("clash", "singbox", "surge", "qx", "egern"):
        body = bot.render_nodes(dupes, kind)
        ns = names_in(kind, body)
        ok(len(ns) == 3 and len(set(ns)) == 3, f"{kind}: 3 节点名称唯一", ns)

    # ── [5] 内核级校验（可选：本机有 sing-box 才跑） ──
    print("\n[5] 内核级校验（sing-box check）")
    sb = find_bin("sing-box", ("/usr/local/bin/sing-box",
                               "/tmp/sing-box-1.12.9-linux-arm64/sing-box",
                               "/tmp/sing-box-1.12.9-linux-amd64/sing-box"))
    if sb:
        body = bot.render_nodes(dupes, "singbox")
        p = os.path.join(TMP, "dup-singbox.json")
        with open(p, "w") as f:
            f.write(body)
        r = subprocess.run([sb, "check", "-c", p], capture_output=True, text=True, timeout=60)
        ok(r.returncode == 0, f"sing-box check 通过（{os.path.basename(os.path.dirname(sb))}）",
           (r.stderr or r.stdout)[:160])
    else:
        print("  SKIP 未找到 sing-box 二进制")

    print(f"\n=== collect dedup: {PASS} passed, {FAIL} failed ===")
    return 1 if FAIL else 0


if __name__ == "__main__":
    try:
        rc = asyncio.run(main())
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(rc)
