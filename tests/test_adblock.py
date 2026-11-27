"""adblock_ext 单元测试"""
import json
import sys
sys.path.insert(0, '/opt/subs-bot')

import adblock_ext as A

passed = 0
failed = 0


def ck(cond, label):
    global passed, failed
    if cond:
        passed += 1
        print("  ✅", label)
    else:
        failed += 1
        print("  ❌", label)


print("\n【1】格式支持矩阵")
for k in ["clash", "surge", "surfboard", "loon", "qx", "singbox"]:
    ck(A.ad_supported(k), f"{k} 支持去广告")
    ck(A.ad_rule_url(k, False) != "", f"{k} 有规则集地址")
ck(not A.ad_supported("base64"), "base64 不支持（节点列表，非配置）")
u = A.ad_rule_url("clash", False)
ck(u.endswith("adblockmihomolite.yaml"), "lite 指向 lite 文件")
ck(A.ad_rule_url("clash", True).endswith("adblockmihomo.yaml"), "full 指向完整文件")
# 2026-11-27 P1#9：原断言写死「/adrules/」= 本机代理，但 AD_RULE_PROXY 为空时
# ad_rule_url 直接回上游 raw 仓库（线上 2026-11-27 实测就是 raw.githubusercontent.com）。
# 契约改为：配了代理必须走 /adrules/，没配就必须是上游直链，两种都合法。
if getattr(A, "AD_RULE_PROXY", ""):
    ck("/adrules/" in u, "已配代理 → 走本机规则集代理")
else:
    ck(u.startswith("http") and "adblockmihomolite.yaml" in u, "未配代理 → 上游直链")

print("\n【2】客户端深链")
url = "https://example.com/sub/tok123/clash"
for k, prefix in [
    ("clash", "clash://install-config?url="),
    ("surge", "surge://install-config?url="),
    ("loon", "loon://import?sub="),
    ("qx", "quantumult-x:///add-resource?remote-resource="),
    ("surfboard", "surfboard:///install-config?url="),
    ("stash", "stash://install-config?url="),
    ("shadowrocket", "shadowrocket://add/sub://"),
    ("egern", "egern:/profiles/new?"),
    ("singbox", "sing-box://import-remote-profile?url="),
]:
    dl = A.client_deeplink(k, url, "我的订阅")
    ck(dl.startswith(prefix), f"{k} 深链前缀正确")
ck(A.client_deeplink("base64", url, "x") == "", "base64 无深链（预期）")
# QX 的 JSON 结构
qx = A.client_deeplink("qx", url, "测试")
from urllib.parse import unquote, parse_qs, urlparse
q = parse_qs(urlparse(qx).query)
payload = json.loads(unquote(q["remote-resource"][0]))
ck("server_remote" in payload, "QX JSON 含 server_remote")
ck(url in payload["server_remote"][0], "QX 内嵌订阅地址")

print("\n【3】Clash 注入")
clash = """mixed-port: 7890
proxies:
  - {name: HK-1, type: ss, server: 1.2.3.4, port: 443}
proxy-groups:
  - name: 🚀 节点选择
    type: select
rules:
  - GEOIP,CN,DIRECT
  - MATCH,🚀 节点选择"""
out = A.inject_ad_rules(clash, "clash", "lite")
ck("rule-providers:" in out, "注入 rule-providers")
ck("RULE-SET,adblock-lite,REJECT" in out, "注入 RULE-SET 规则")
ck(out.index("rule-providers:") < out.index("rules:"), "providers 在 rules 之前")
ck("RULE-SET" in out.split("rules:")[1], "规则在 rules 段内")
ck("DOMAIN," in out, "含规则集直连规则")
ck(A.inject_ad_rules(out, "clash", "lite") == out, "重复注入幂等")
ck("adblock-full" in A.inject_ad_rules(clash, "clash", "full"), "full 模式生效")

print("\n【4】Surge 注入")
surge = "[Proxy]\nHK-1 = ss, 1.2.3.4, 443\n\n[Proxy Group]\nProxy = select, HK-1\n\n[Rule]\nFINAL,Proxy"
out = A.inject_ad_rules(surge, "surge", "lite")
ck("[Rule]" in out, "[Rule] 段保留")
ck("RULE-SET," in out, "注入 RULE-SET")
ck(out.index("RULE-SET") > out.index("[Rule]"), "规则在 [Rule] 段内")
ck("adblocksurgelite.list" in out, "指向 surge lite 规则集")
ck(A.inject_ad_rules(out, "surge", "lite") == out, "幂等")

print("\n【5】QX 注入")
qx_body = "[server_local]\nss=x:1, tag=A\n\n[filter_local]\ngeoip=cn, direct"
out = A.inject_ad_rules(qx_body, "qx", "lite")
ck("[filter_remote]" in out, "注入 filter_remote 段")
ck(out.index("[filter_remote]") < out.index("[filter_local]"), "filter_remote 在 filter_local 之前")
ck("force-policy=reject" in out, "含 reject 策略")

print("\n【6】sing-box 注入")
sb = json.dumps({
    "outbounds": [{"tag": "HK-1", "type": "shadowsocks"}],
    "route": {"rules": [{"geoip": ["cn"], "outbound": "direct"}], "final": "HK-1"},
})
out = A.inject_ad_rules(sb, "singbox", "lite")
d = json.loads(out)
ck(d["route"]["rule_set"][0]["tag"] == "adblock-lite", "rule_set 已注入")
ck(d["route"]["rules"][0].get("action") == "reject", "reject 规则排最前")
ck(len(d["outbounds"]) == 1, "原有 outbounds 未破坏")
ck(json.loads(A.inject_ad_rules(out, "singbox", "lite"))["route"]["rules"].count(
    {"rule_set": "adblock-lite", "action": "reject"}) == 1, "幂等（不重复插入）")

print("\n【7】边界")
ck(A.inject_ad_rules(clash, "clash", "off") == clash, "off 不修改")
ck(A.inject_ad_rules(clash, "base64", "lite") == clash, "不支持格式原样返回")
ck(A.inject_ad_rules("", "clash", "lite") == "", "空内容不崩")
ck(A.inject_ad_rules("not json", "singbox", "lite") == "not json", "非法 JSON 原样返回")

print("\n【8】面板文案")
t = A.ad_panel_text("lite")
ck("/ad lite" in t and "/ad off" in t, "面板含用法")
ck("精简版" in t, "显示当前模式")
ck("sgmodule" in t, "含小火箭模块地址")
ft = A.formats_text()
ck("安卓" in ft and ("苹果" in ft or "iOS" in ft) and "电脑" in ft, "格式清单含三个平台分组")

print(f"\n{'❌' if failed else '✅'} 通过 {passed} / {passed + failed}")
sys.exit(1 if failed else 0)
