#!/usr/bin/env python3
"""三层策略组专项测试（Node + Python 共用逻辑验证）"""
import sys
import os
import json

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _paths  # noqa: E402

_py = _paths.py_dir()
if _py:
    sys.path.insert(0, _py)
else:
    # 退化：尝试同级目录
    sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
import routing_ext as RT  # noqa: E402

results = []


def t(name, cond, extra=''):
    results.append((name, bool(cond)))
    print(f"{'✅' if cond else '❌'} {name}" + (f"  → {extra}" if extra and not cond else ''))


print("=" * 90)
print("A. 地区识别（Python 侧）")
print("=" * 90)
CASES = [
    ("🇭🇰 香港01", "HK"), ("香港节点", "HK"), ("HK-01", "HK"), ("Hong Kong 2", "HK"),
    ("🇺🇸 美国01", "US"), ("美国 洛杉矶", "US"), ("US-01", "US"), ("Los Angeles", "US"),
    ("🇯🇵 日本01", "JP"), ("东京 01", "JP"), ("Tokyo", "JP"),
    ("🇸🇬 新加坡01", "SG"), ("狮城 01", "SG"), ("Singapore", "SG"),
    ("🇹🇼 台湾01", "TW"), ("台湾 台北", "TW"), ("Taiwan", "TW"),
    ("🇩🇪 德国01", "DE"), ("法兰克福", "DE"),
    ("🇬🇧 英国01", "GB"), ("伦敦", "GB"),
    ("🇦🇷 阿根廷01", "AR"), ("🇲🇴 澳门01", "MO"), ("🇰🇷 韩国01", "KR"),
    ("随便一个名字", ""), ("", ""),
]
for name, expect in CASES:
    got = RT.region_of(name)
    t(f"识别 {name or '(空)'} → {expect or '(无)'}", got == expect, f"实际 {got}")

print()
print("=" * 90)
print("B. 地区分组")
print("=" * 90)
ns = ["🇭🇰 香港01", "🇭🇰 香港02", "🇭🇰 香港03", "🇺🇸 美国01", "🇺🇸 美国02",
      "🇯🇵 日本01", "🇸🇬 新加坡01", "🇩🇪 德国01", "未识别节点"]
gs = RT.build_region_groups(ns)
t("分组数正确（8 地区上限内）", len(gs) == 5, str(len(gs)))
t("香港组 3 个节点", next(g for g in gs if g['key'] == 'HK')['nodes'] == ["🇭🇰 香港01", "🇭🇰 香港02", "🇭🇰 香港03"])
t("按节点数降序（香港最前）", gs[0]['key'] == 'HK')
t("未识别节点不进组", all(g['key'] != 'XX' for g in gs))
t("组名格式正确", gs[0]['cn'] == '香港' and gs[0]['flag'] == '🇭🇰')

print()
print("=" * 90)
print("C. AI 组排除受限地区")
print("=" * 90)
t("AI 排除表含 HK", 'HK' in RT.AI_BLOCKED_REGIONS)
t("AI 排除表含 CN", 'CN' in RT.AI_BLOCKED_REGIONS)
t("AI 排除表含 RU", 'RU' in RT.AI_BLOCKED_REGIONS)
t("AI 排除表不含 US", 'US' not in RT.AI_BLOCKED_REGIONS)
t("AI 排除表不含 JP", 'JP' not in RT.AI_BLOCKED_REGIONS)
t("AI 排除表不含 SG", 'SG' not in RT.AI_BLOCKED_REGIONS)
ai_ok = [g for g in gs if g['key'] not in RT.AI_BLOCKED_REGIONS]
t("香港被排除出 AI 可用地区", all(g['key'] != 'HK' for g in ai_ok))

print()
print("=" * 90)
print("D. Clash 三层结构")
print("=" * 90)
BODY = """proxies:
- {name: "🇭🇰 香港01", type: ss, server: 1.1.1.1, port: 443}
- {name: "🇭🇰 香港02", type: ss, server: 1.1.1.2, port: 443}
- {name: "🇺🇸 美国01", type: ss, server: 1.1.1.3, port: 443}
- {name: "🇯🇵 日本01", type: ss, server: 1.1.1.4, port: 443}
proxy-groups:
- {name: "🚀 节点选择", type: select, proxies: ["♻️ 自动选择", DIRECT]}
rules:
- MATCH,🐟 漏网之鱼
"""
import yaml  # noqa: E402
d = yaml.safe_load(RT.inject_route_rules(BODY, 'clash', 'on'))
names = [g['name'] for g in d['proxy-groups']]
t("含主控组 🚀 节点选择", '🚀 节点选择' in names)
t("含 ⚡ 延迟最低", '⚡ 延迟最低' in names)
t("含地区组 香港", '🇭🇰 香港节点' in names)
t("含地区组 美国", '🇺🇸 美国节点' in names)
t("含用途组 AI/媒体/TG", all(g in names for g in RT.ROUTE_GROUP_NAMES))
t("主控组含地区入口", '🇭🇰 香港节点' in [g for g in d['proxy-groups'] if g['name'] == '🚀 节点选择'][0]['proxies'])
ai = [g for g in d['proxy-groups'] if g['name'] == RT.RG_AI][0]
t("AI 组含美国", '🇺🇸 美国节点' in ai['proxies'])
t("AI 组含日本", '🇯🇵 日本节点' in ai['proxies'])
t("AI 组不含香港 ★", '🇭🇰 香港节点' not in ai['proxies'], str(ai['proxies']))
media = [g for g in d['proxy-groups'] if g['name'] == RT.RG_MEDIA][0]
t("媒体组含香港（不排除）", '🇭🇰 香港节点' in media['proxies'])
t("地区组是 url-test", [g for g in d['proxy-groups'] if g['name'] == '🇭🇰 香港节点'][0]['type'] == 'url-test')
t("幂等", RT.inject_route_rules(RT.inject_route_rules(BODY, 'clash', 'on'), 'clash', 'on')
  == RT.inject_route_rules(BODY, 'clash', 'on'))

print()
print("=" * 90)
print("E. Surge 三层结构")
print("=" * 90)
SB = """[General]
x=1

[Proxy]
🇭🇰 香港01 = ss, 1.1.1.1, 443
🇭🇰 香港02 = ss, 1.1.1.2, 443
🇺🇸 美国01 = ss, 1.1.1.3, 443

[Proxy Group]
Proxy = select, 🇭🇰 香港01

[Rule]
FINAL,Proxy
"""
sg = RT.inject_route_rules(SB, 'surge', 'on')
t("Surge 含 ⚡ 延迟最低", '⚡ 延迟最低 = url-test' in sg)
t("Surge 含 香港节点组", '🇭🇰 香港节点 = url-test' in sg)
t("Surge AI 组不含香港 ★", '🤖 AI 服务 = select' in sg and '🇭🇰 香港节点' not in
  sg.split('🤖 AI 服务 = select,')[1].split('\n')[0])
t("Surge 媒体组含香港", '🇭🇰 香港节点' in sg.split('🌍 国外媒体 = select,')[1].split('\n')[0])

print()
print("=" * 90)
print("F. QX 三层结构")
print("=" * 90)
QX = """[server_local]
vmess=1.1.1.1:443, method=none, password=x, tag=🇭🇰 香港01
vmess=1.1.1.2:443, method=none, password=x, tag=🇭🇰 香港02
vmess=1.1.1.3:443, method=none, password=x, tag=🇺🇸 美国01

[filter_local]
geoip=cn, direct
final, direct
"""
qx = RT.inject_route_rules(QX, 'qx', 'on')
t("QX 含地区组", 'url-latency-benchmark=🇭🇰 香港节点' in qx)
t("QX 含 ⚡ 延迟最低", '⚡ 延迟最低' in qx)
t("QX AI 组不含香港 ★", '🇭🇰 香港节点' not in qx.split('static=🤖 AI 服务,')[1].split('\n')[0])
t("QX 段序正确", qx.index('[filter_remote]') < qx.index('[filter_local]'))

print()
print("=" * 90)
print("G. sing-box 三层结构")
print("=" * 90)
sbo = json.dumps({
    "outbounds": [
        {"type": "direct", "tag": "direct"},
        {"type": "selector", "tag": "proxy", "outbounds": ["🇭🇰 香港01"]},
        {"type": "ss", "tag": "🇭🇰 香港01"},
        {"type": "ss", "tag": "🇭🇰 香港02"},
        {"type": "ss", "tag": "🇺🇸 美国01"},
    ],
    "route": {"rules": [], "final": "proxy"},
})
sj = json.loads(RT.inject_route_rules(sbo, 'singbox', 'on'))
tags = [o.get('tag') for o in sj['outbounds']]
t("singbox 含地区组", '🇭🇰 香港节点' in tags)
t("singbox 含 ⚡ 延迟最低", '⚡ 延迟最低' in tags)
t("singbox 含用途组", all(g in tags for g in RT.ROUTE_GROUP_NAMES))
ai_o = next(o for o in sj['outbounds'] if o.get('tag') == RT.RG_AI)
t("singbox AI 组不含香港 ★", '🇭🇰 香港节点' not in ai_o['outbounds'], str(ai_o['outbounds']))
t("singbox AI 组含美国", '🇺🇸 美国节点' in ai_o['outbounds'])

print()
ok = sum(1 for _, v in results if v)
bad = [n for n, v in results if not v]
print(f"总计 {len(results)} 项，通过 {ok}，失败 {len(bad)}")
if bad:
    for n in bad:
        print('  ❌', n)
    sys.exit(1)
