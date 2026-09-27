#!/usr/bin/env python3
"""分流规则齐全性核验

检查三个维度：
  A. 格式覆盖 —— bot 输出的每种客户端格式，是否有分流注入
  B. 规则源覆盖 —— 每个 (格式 × 规则组) 组合，上游是否可用
  C. 线上端点 —— 本机 /rules/ 代理是否全部可服务
"""
import subprocess
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'py'))
import routing_ext as RT  # noqa: E402

OK = "✅"
NG = "❌"
WARN = "⚠️ "

# A. bot 支持的全部输出格式（Node 版 TARGETS + Python 版 render_nodes）
ALL_FORMATS = {
    # 格式名: (分类, 是否配置文件型)
    "Clash":        ("clash", True),
    "ClashMeta":    ("clash", True),
    "Stash":        ("clash", True),
    "Surge":        ("surge", True),
    "SurgeMac":     ("surge", True),
    "Surfboard":    ("surge", True),
    "Loon":         ("loon", True),
    "QX":           ("qx", True),
    "sing-box":     ("singbox", True),
    "Egern":        ("egern", True),        # 也是配置型，需单独确认
    "Shadowrocket": ("shadowrocket", False),  # base64 节点列表
    "URI":          ("uri", False),
    "V2Ray":        ("v2ray", False),
    "JSON":         ("json", False),
}

print("=" * 100)
print("A. 格式覆盖核验 —— 哪些格式支持分流注入")
print("=" * 100)
injectable, non_injectable, unsupported_config = [], [], []
for fmt, (kind, is_config) in ALL_FORMATS.items():
    sup = RT.route_supported(kind)
    if sup:
        injectable.append(fmt)
        print(f"  {OK} {fmt:<14} kind={kind:<10} 支持分流")
    elif is_config:
        unsupported_config.append(fmt)
        print(f"  {NG} {fmt:<14} kind={kind:<10} 是配置型但未支持  ← 缺口")
    else:
        non_injectable.append(fmt)
        print(f"    {fmt:<14} kind={kind:<10} 节点列表型（无法注入，设计如此）")

print(f"\n  可注入 {len(injectable)} 种 · 配置型缺口 {len(unsupported_config)} 种 · 设计不支持 {len(non_injectable)} 种")

# B. 规则源覆盖
print()
print("=" * 100)
print("B. 规则源覆盖核验 —— (格式 × 规则组) 上游可用性")
print("=" * 100)
KINDS = ["clash", "singbox", "surge", "loon", "qx"]
GROUPS = RT.ROUTE_ORDER
missing = []
print(f"  {'规则组':<12}", end="")
for k in KINDS:
    print(f"{k:<12}", end="")
print()
print("  " + "-" * 70)
for g in GROUPS:
    print(f"  {g:<12}", end="")
    for k in KINDS:
        url = RT.route_upstream(g, k)
        if url:
            print(f"{OK:<12}", end="")
        else:
            print(f"{NG:<12}", end="")
            missing.append((g, k))
    print()
if missing:
    print(f"\n  缺失 {len(missing)} 处：")
    for g, k in missing:
        print(f"    - {g} × {k}")
else:
    print(f"\n  {OK} 全部 {len(GROUPS) * len(KINDS)} 个组合均有上游源")

# 实际下载验证（抽样：每个源都试一遍太重，只验证 404）
print()
print("=" * 100)
print("C. 上游源实际可达性（HTTP 状态）")
print("=" * 100)


def head(url, timeout=25):
    try:
        r = subprocess.run(
            ["curl", "-sL", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", str(timeout), url],
            capture_output=True, timeout=timeout + 10)
        return r.stdout.decode().strip()
    except Exception:
        return "ERR"


bad = []
for g in GROUPS:
    for k in KINDS:
        url = RT.route_upstream(g, k)
        if not url:
            continue
        code = head(url)
        mark = OK if code == "200" else NG
        if code != "200":
            bad.append((g, k, code, url))
        print(f"  {mark} {g:<12} {k:<9} {code}  …{url[-58:]}")
if bad:
    print(f"\n  {NG} {len(bad)} 个源不可用")
else:
    print(f"\n  {OK} 全部源返回 200")

# D. 规则类别完整性讨论
print()
print("=" * 100)
print("D. 规则类别完整性 —— 覆盖了哪些场景")
print("=" * 100)
CATEGORIES = {
    "private": "局域网 / 内网地址直连",
    "cn-ai":   "国产 AI 服务直连（DeepSeek/Qwen/Kimi/豆包…）",
    "ai":      "海外 AI 服务走代理（OpenAI/Claude/Gemini/Cursor…）",
    "cn":      "国内站点直连（补 GEOIP 盲区）",
    "media":   "海外流媒体（Netflix/YouTube/Disney+/Spotify…）",
    "telegram": "Telegram 全系",
}
for g in GROUPS:
    print(f"  · {g:<10} {CATEGORIES.get(g, ''):<52} 出口: {RT.ROUTE_GROUPS[g]['policy']}")
