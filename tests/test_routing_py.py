#!/usr/bin/env python3
"""Python 分流模块测试 —— routing_ext.py"""
import json
import sys
sys.path.insert(0, '/opt/subs-bot')
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'py'))
import routing_ext as RT  # noqa: E402

results = []
def t(name, cond, extra=''):
    results.append((name, bool(cond)))
    print(f"{'✅' if cond else '❌'} {name}" + (f"  → {extra}" if extra and not cond else ''))

# ── 1. 支持格式 ──
t('supported: clash', RT.route_supported('clash'))
t('supported: surge', RT.route_supported('surge'))
t('supported: qx', RT.route_supported('qx'))
t('supported: singbox', RT.route_supported('singbox'))
t('supported: loon', RT.route_supported('loon'))
t('supported: egern', RT.route_supported('egern'))
t('supported: base64 ✗', not RT.route_supported('base64'))
t('supported: v2ray ✗', not RT.route_supported('v2ray'))

# ── 2. 规则顺序（设计约束）──
t('order 私有最前', RT.ROUTE_ORDER[0] == 'private')
t('order 国产AI在AI之前', RT.ROUTE_ORDER.index('cn-ai') < RT.ROUTE_ORDER.index('ai'))
t('order AI在媒体之前', RT.ROUTE_ORDER.index('ai') < RT.ROUTE_ORDER.index('media'))
t('order 国内域名在媒体之前', RT.ROUTE_ORDER.index('cn') < RT.ROUTE_ORDER.index('media'))
t('order 共 18 组', len(RT.ROUTE_ORDER) == 18, len(RT.ROUTE_ORDER))

# ── 3. 策略组 ──
t('策略组 13 个', len(RT.ROUTE_GROUP_NAMES) == 13, len(RT.ROUTE_GROUP_NAMES))
t('AI 服务组名', '🤖 AI 服务' in RT.ROUTE_GROUP_NAMES)
t('国外媒体组名', '🌍 国外媒体' in RT.ROUTE_GROUP_NAMES)
t('Telegram 组名', '📲 Telegram' in RT.ROUTE_GROUP_NAMES)
for k in RT.ROUTE_ORDER:
    g = RT.ROUTE_GROUPS[k]
    if g['policy'] != 'DIRECT':
        t(f'policy 引用有效: {k}', g['policy'] in RT.ROUTE_GROUP_NAMES, g['policy'])

# ── 4. 规则源（VPSDance 为 AI 主源）──
t('AI 源用 VPSDance', 'VPSDance' in RT.route_upstream('ai', 'clash'))
t('AI 源含 all.yaml', 'all.yaml' in RT.route_upstream('ai', 'clash'))
t('国产AI 用 VPSDance cn', 'VPSDance' in RT.route_upstream('cn-ai', 'clash'))
t('Telegram 用 MetaCubeX', 'MetaCubeX' in RT.route_upstream('telegram', 'clash'))
t('sing-box 用 sing 分支', '/sing/' in RT.route_upstream('telegram', 'singbox'))
t('媒体用 MetaCubeX/entertainment', 'entertainment' in RT.route_upstream('media', 'clash'))
t('Surge 侧国内域名用 Loyalsoldier', 'Loyalsoldier' in RT.route_upstream('cn', 'surge'))
# 全组合覆盖：6 组 × 6 格式 都要有源
_missing = [(g, k) for g in RT.ROUTE_ORDER for k in ('clash', 'singbox', 'surge', 'loon', 'qx', 'egern')
            if not RT.route_upstream(g, k)]
t('规则源全覆盖(36 组合)', not _missing, str(_missing))
t('private 有 loon 源', bool(RT.route_upstream('private', 'loon')))
t('private 有 qx 源', bool(RT.route_upstream('private', 'qx')))
t('AI 用 VPSDance egern 格式', 'VPSDance' in RT.route_upstream('ai', 'egern'))
t('Egern 媒体用 Repcz', 'Repcz' in RT.route_upstream('media', 'egern'))

# ── 5. Clash 注入 ──
CLASH_BODY = """proxies:
  - name: "n1"
    type: ss
    server: 1.1.1.1
    port: 443
proxy-groups:
  - name: 🚀 节点选择
    type: select
  - name: ♻️ 自动选择
    type: url-test
    proxies: [A]
rules:
  - GEOIP,CN,DIRECT
  - MATCH,🐟 漏网之鱼
"""
c = RT.inject_route_rules(CLASH_BODY, 'clash', 'on')
t('clash: 有 rule-providers', 'rule-providers:' in c)
t('clash: 6 个 provider', c.count('route-') >= 6, f"count={c.count('route-')}")
t('clash: 三个策略组注入', all(g in c for g in RT.ROUTE_GROUP_NAMES))
t('clash: private 是 ipcidr', 'behavior: ipcidr' in c)
t('clash: ai 是 classical', 'route-ai' in c and 'classical' in c)
t('clash: cn 走 DIRECT', 'RULE-SET,route-cn,DIRECT' in c)
t('clash: ai 走 AI 组', 'RULE-SET,route-ai,🤖 AI 服务' in c)
t('clash: 保留原规则', 'MATCH,🐟 漏网之鱼' in c)
t('clash: 幂等', RT.inject_route_rules(c, 'clash', 'on') == c)

# ── 6. sing-box 注入 ──
SB_BODY = json.dumps({
    "log": {"level": "info"},
    "outbounds": [{"type": "direct", "tag": "direct"}],
    "route": {"rules": [{"ip_is_private": True, "outbound": "direct"}], "final": "proxy"},
}, ensure_ascii=False, indent=2)
sb = RT.inject_route_rules(SB_BODY, 'singbox', 'on')
sj = json.loads(sb)
t('singbox: rule_set 存在', isinstance(sj['route'].get('rule_set'), list))
_rs = sj['route'].get('rule_set', [])
t('singbox: 至少 6 个 rule_set', len(_rs) >= 6, str(len(_rs)))
t('singbox: format=source', all(s['format'] == 'source' for s in sj['route']['rule_set']))
t('singbox: 用 .json', all(s['url'].endswith('.json') for s in sj['route']['rule_set']))
t('singbox: 三个策略组出站', all(g in [o.get('tag') for o in sj['outbounds']] for g in RT.ROUTE_GROUP_NAMES))
t('singbox: 补 CN 直连', any(r.get('geoip') == 'cn' or r.get('rule_set') == ['geoip-cn']
                            for r in sj['route']['rules']))
t('singbox: 保留原规则', any(r.get('ip_is_private') for r in sj['route']['rules']))
t('singbox: 幂等', RT.inject_route_rules(sb, 'singbox', 'on') == sb)
t('singbox: 坏 JSON 原样', RT.inject_route_rules('not json', 'singbox', 'on') == 'not json')

# ── 7. Surge 注入 ──
SURGE_BODY = """[General]
loglevel = notify

[Proxy]
n1 = ss, 1.1.1.1, 443

[Proxy Group]
🚀 节点选择 = select, n1

[Rule]
GEOIP,CN,DIRECT
FINAL,🚀 节点选择
"""
g = RT.inject_route_rules(SURGE_BODY, 'surge', 'on')
t('surge: 有 RULE-SET', 'RULE-SET,https' in g)
t('surge: 18 条规则', g.count('RULE-SET,https') == 18, str(g.count('RULE-SET,https')))
t('surge: 插在 [Rule] 首行', '[Rule]\nRULE-SET' in g or '[Rule]\nDOMAIN' in g)
t('surge: 补了策略组', '🤖 AI 服务 = select' in g)
t('surge: cn 走 DIRECT', 'route-cn.list,DIRECT' in g or 'direct.txt,DIRECT' in g)
t('surge: 保留原规则', 'FINAL,🚀 节点选择' in g)
t('surge: 幂等', RT.inject_route_rules(g, 'surge', 'on') == g)

# ── 8. QX 注入 ──
QX_BODY = """[server_local]
shadowsocks=1.1.1.1:443, method=aes-256-gcm, password=x, tag=n1

[policy]
static=🚀 节点选择, n1

[filter_local]
geoip=cn, direct
final, 🚀 节点选择
"""
q = RT.inject_route_rules(QX_BODY, 'qx', 'on')
t('qx: 有 filter_remote', '[filter_remote]' in q)
t('qx: 18 条 remote', q.count('tag=route-') == 18, str(q.count('tag=route-')))
t('qx: filter_remote 在 filter_local 前', q.index('[filter_remote]') < q.index('[filter_local]'))
t('qx: cn 用 direct 小写', 'tag=route-cn, force-policy=direct' in q)
t('qx: ai 策略名原样', 'tag=route-ai, force-policy=🤖 AI 服务' in q)
t('qx: 保留原内容', 'geoip=cn, direct' in q)
t('qx: 幂等', RT.inject_route_rules(q, 'qx', 'on') == q)

# ── 8b. Egern 注入 ──
EGERN_BODY = """proxies:
  - {\"shadowsocks\":{\"name\":\"n1\",\"method\":\"aes-256-gcm\",\"server\":\"1.1.1.1\",\"port\":443,\"password\":\"x\"}}
proxy_groups:
  - name: Proxy
    type: select
    policies: [n1, DIRECT]
rules:
  - domain: { match: "example.com" }
    policy: Proxy
"""
e = RT.inject_route_rules(EGERN_BODY, 'egern', 'on')
t('egern: 有 rule_set', 'rule_set:' in e)
t('egern: ≥6 个规则集', e.count('match: http') >= 6, str(e.count('match: http')))
t('egern: 补了策略组', '🤖 AI 服务' in e)
t('egern: 有 update_interval', 'update_interval' in e)
t('egern: 保留原规则', 'example.com' in e)
t('egern: 幂等', RT.inject_route_rules(e, 'egern', 'on') == e)

# ── 8c. Loon 注入（与 Surge 同语法，但路径不同）──
LOON_BODY = """[General]
loglevel = notify

[Proxy]
n1 = ss, 1.1.1.1, 443

[Proxy Group]
Proxy = select, n1

[Rule]
GEOIP,CN,DIRECT
FINAL,Proxy
"""
ln = RT.inject_route_rules(LOON_BODY, 'loon', 'on')
t('loon: 有 RULE-SET', 'RULE-SET,https' in ln)
t('loon: 18 条规则', ln.count('RULE-SET,https') == 18, str(ln.count('RULE-SET,https')))
t('loon: 走 loon 目录', '/rules/loon/' in ln)
t('loon: 补了策略组', '🤖 AI 服务 = select' in ln)
t('loon: 幂等', RT.inject_route_rules(ln, 'loon', 'on') == ln)

# ── 9. 总入口 ──
t('入口: off 不注入', RT.inject_route_rules(CLASH_BODY, 'clash', 'off') == CLASH_BODY)
t('入口: 不支持格式原样', RT.inject_route_rules(CLASH_BODY, 'base64', 'on') == CLASH_BODY)
t('入口: 空内容原样', RT.inject_route_rules('', 'clash', 'on') == '')

# ── 10. 与去广告共存 ──
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'py'))
import adblock_ext as AB  # noqa: E402
both = RT.inject_route_rules(AB.inject_ad_rules(CLASH_BODY, 'clash', 'lite'), 'clash', 'on')
t('共存: 广告 provider 在', 'adblock-lite' in both)
t('共存: 分流 provider 在', 'route-cn' in both)
bj = __import__('yaml').safe_load(both)
t('共存: YAML 可解析', isinstance(bj, dict), str(type(bj)))
t('共存: rule-providers 合并为一处', isinstance(bj.get('rule-providers'), dict)
  and len(bj['rule-providers']) == 19, str(len(bj.get('rule-providers', {}))))
t('共存: rules 含广告与分流', any('adblock' in str(r) for r in bj['rules'])
  and any('route-cn' in str(r) for r in bj['rules']))

# ── 11. 面板文本 ──
panel = RT.route_panel_text('off')
t('面板: 含标题', '分流规则' in panel)
t('面板: 含三策略组', all(g in panel for g in RT.ROUTE_GROUP_NAMES))
t('面板: 列出全部 6 组', all(RT.ROUTE_GROUPS[k]['label'] in panel for k in RT.ROUTE_ORDER))
t('面板: 提到 VPSDance', 'VPSDance' in panel)

print()
ok = sum(1 for _, v in results if v)
bad = [n for n, v in results if not v]
print(f"总计 {len(results)} 项，通过 {ok}，失败 {len(bad)}")
if bad:
    for n in bad:
        print('  ❌', n)
    sys.exit(1)
