"""去广告 + 客户端深链 —— @haohan_chatBot 扩展模块

设计原则：不改动原有渲染逻辑，只做「后处理」：
  1. 去广告：在最终生成的配置里插入远程规则集引用
  2. 深链：按客户端生成一键导入 URL

规则源：217heidai/adblockfilters（合并 AdGuard / EasyList / OISD / StevenBlack 等 20+ 上游）。
采用「引用远程规则集」而非展开——Lite 版也有 5000+ 行，写进配置会让文件暴涨，
且客户端无法跟随上游自动更新。
"""

from __future__ import annotations

import json
import os
from typing import Any

# ── 规则源 ──
AD_RULE_REPO = "https://raw.githubusercontent.com/217heidai/adblockfilters/main/rules"

# 本机规则集代理前缀（国内客户端可直连，避免 GitHub 超时）。
# 由 nginx 的 /adrules/ 路由提供（当前指向 Node 版 bot 的规则集缓存服务）。
# 留空则直连 GitHub。默认留空而不是占位域名：生成 example.com 的规则集地址，
# 用户配置里会变成永远 404 的引用，比直连上游更难发现。
AD_RULE_PROXY = os.environ.get("AD_RULE_PROXY", "").rstrip("/")

# 各格式对应的规则集文件。lite=仅国内域名（体积小）；full=全量
AD_RULE_FILES: dict[str, dict[str, str]] = {
    "clash":    {"lite": "adblockmihomolite.yaml", "full": "adblockmihomo.yaml", "kind": "clash"},
    "surge":    {"lite": "adblocksurgelite.list",  "full": "adblocksurge.list",  "kind": "surge"},
    "surfboard": {"lite": "adblocksurgelite.list", "full": "adblocksurge.list",  "kind": "surge"},
    "loon":     {"lite": "adblockloonlite.list",   "full": "adblockloon.list",   "kind": "loon"},
    "qx":       {"lite": "adblockqxlite.conf",     "full": "adblockqx.conf",     "kind": "qx"},
    "singbox":  {"lite": "adblocksingboxlite.json","full": "adblocksingbox.json", "kind": "singbox"},
    # Stash 是 Clash 系，吃同一份 mihomo 规则集
    # （Node 版一直支持，Python 侧此前漏登记 → Stash 用户拿不到去广告）
    "stash":    {"lite": "adblockmihomolite.yaml", "full": "adblockmihomo.yaml", "kind": "clash"},
    # Egern：上游（217heidai）没有 Egern 原生格式，改用 Repcz/EgernRules
    # （blackmatrix7 的自动转换，规则集本身就是 Egern 原生 YAML）。
    # Advertising.yaml 781 条关键词（16KB）；Advertising_Domain.yaml 28 万条域名（6.6MB）。
    "egern":    {"lite": "adblockegernlite.yaml",  "full": "adblockegern.yaml",  "kind": "egern"},
}

# Egern 专用规则源（格式与其他格式不同，单列）
# ⚠️ full 必须用 Advertising_All.yaml：它 = Advertising_Domain（域名集）
#    ∪ Advertising（关键词集）。只用 Domain 版会漏掉 umeng 这类**关键词**规则
#    （实测 Advertising_Domain.yaml 里没有 umeng，而 lite 版靠 domain_keyword_set 能拦到）。
EGERN_AD_REPO = "https://raw.githubusercontent.com/Repcz/EgernRules/X/Rules/Advertising"
EGERN_AD_FILES: dict[str, str] = {
    "adblockegernlite.yaml": f"{EGERN_AD_REPO}/Advertising.yaml",
    "adblockegern.yaml": f"{EGERN_AD_REPO}/Advertising_All.yaml",
}

# ── anti-AD（补充规则源）──
# privacy-protection-tools/anti-AD（10764★）
# 与 217heidai 互补性最好：70 个广告域探针，单独 85.7% vs 84.3%，并集 87.1%。
# ⚠️ 各格式分属两个仓库：文本格式在主仓库，二进制 .srs 在 github.io 仓库。
ANTIAD_REPO = "https://raw.githubusercontent.com/privacy-protection-tools/anti-AD/master"
ANTIAD_BIN = "https://raw.githubusercontent.com/privacy-protection-tools/anti-ad.github.io/master/docs"

# kind → 代理文件名 / 上游地址
ANTIAD_FILES: dict[str, dict[str, str]] = {
    "clash":   {"file": "antiad-clash.yaml",  "url": f"{ANTIAD_REPO}/anti-ad-clash.yaml"},
    "surge":   {"file": "antiad-surge.list",  "url": f"{ANTIAD_REPO}/anti-ad-surge.txt"},
    "loon":    {"file": "antiad-surge.list",  "url": f"{ANTIAD_REPO}/anti-ad-surge.txt"},
    "qx":      {"file": "antiad-quanx.conf",  "url": f"{ANTIAD_REPO}/anti-ad-quanx.txt"},
    "singbox": {"file": "antiad-singbox.srs", "url": f"{ANTIAD_BIN}/anti-ad-sing-box.srs"},
}


def anti_ad_supported(kind: str) -> bool:
    spec = AD_RULE_FILES.get((kind or "").lower())
    return bool(spec and ANTIAD_FILES.get(spec["kind"]))


def anti_ad_rule_url(kind: str) -> str:
    """anti-AD 规则集地址：同样走本机 /adrules/ 代理（国内可直连）。"""
    spec = AD_RULE_FILES.get((kind or "").lower())
    if not spec:
        return ""
    f = ANTIAD_FILES.get(spec["kind"])
    if not f:
        return ""
    if not AD_RULE_PROXY:
        return f["url"]
    return f"{AD_RULE_PROXY.rstrip('/')}/adrules/antiad/{f['file']}"


def inject_anti_ad(body: str, kind: str, mode: str) -> str:
    """在 217heidai 主源之外再挂一份 anti-AD（两者互补，并集覆盖率更高）。

    独立函数 + 独立 tag（antiad），不改动已验证的 inject_ad_rules 主逻辑。
    """
    if not body or mode not in ("lite", "full"):
        return body
    spec = AD_RULE_FILES.get((kind or "").lower())
    if not spec:
        return body
    flavor = spec["kind"]
    if not ANTIAD_FILES.get(flavor):
        return body
    url = anti_ad_rule_url(kind)
    if not url or url in body:
        return body                      # 已注入过

    if flavor == "clash":
        return _antiad_clash(body, url)
    if flavor == "qx":
        return _antiad_qx(body, url)
    if flavor == "singbox":
        return _antiad_singbox(body, url)
    return _antiad_rule_section(body, url)     # surge / loon


def _antiad_clash(body: str, url: str) -> str:
    """Clash 系：追加 antiad provider + RULE-SET（用 YAML 解析避免手写缩进出错）。"""
    try:
        import yaml
        data = yaml.safe_load(body)
    except Exception:  # noqa: BLE001
        return body
    if not isinstance(data, dict) or "proxies" not in data:
        return body
    providers = data.get("rule-providers")
    if not isinstance(providers, dict):
        providers = {}
        data["rule-providers"] = providers
    providers["antiad"] = {
        "type": "http",
        "behavior": "domain",
        "format": "yaml",
        "url": url,
        "path": "./ruleset/antiad.yaml",
        "interval": 86400,
    }
    rules = data.get("rules")
    if not isinstance(rules, list):
        rules = []
        data["rules"] = rules
    line = "RULE-SET,antiad,REJECT"
    # 紧跟主源规则之后（都靠前，广告拦截优先于分流）
    idx = next((i for i, r in enumerate(rules) if isinstance(r, str) and "adblock" in r), -1)
    if idx >= 0:
        rules.insert(idx + 1, line)
    else:
        rules.insert(0, line)
    # 保持 rule-providers 在 rules 之前
    ordered: dict = {}
    for k in ("mixed-port", "port", "socks-port", "allow-lan", "mode", "log-level",
              "dns", "proxies", "proxy-groups", "proxy-providers", "rule-providers", "rules"):
        if k in data:
            ordered[k] = data.pop(k)
    ordered.update(data)
    try:
        return yaml.safe_dump(ordered, allow_unicode=True, sort_keys=False)
    except Exception:  # noqa: BLE001
        return body


def _antiad_qx(body: str, url: str) -> str:
    line = f"{url}, tag=antiad, force-policy=reject, enabled=true"
    if "[filter_remote]" in body:
        return body.replace("[filter_remote]", f"[filter_remote]\n{line}", 1)
    if "[filter_local]" in body:
        return body.replace("[filter_local]", f"[filter_remote]\n{line}\n\n[filter_local]", 1)
    return f"[filter_remote]\n{line}\n\n{body}"


def _antiad_singbox(body: str, url: str) -> str:
    """sing-box：anti-AD 只提供二进制 .srs（与主源的 source json 不同）。"""
    try:
        data = json.loads(body)
    except Exception:  # noqa: BLE001
        return body
    if not isinstance(data, dict):
        return body
    route = data.setdefault("route", {})
    rule_set = route.setdefault("rule_set", [])
    if isinstance(rule_set, list) and not any(
        isinstance(x, dict) and x.get("tag") == "antiad" for x in rule_set
    ):
        rule_set.append({
            "tag": "antiad",
            "type": "remote",
            "format": "binary",                 # .srs 二进制
            "url": url,
            "update_interval": "24h",
        })
    rules = route.setdefault("rules", [])
    if isinstance(rules, list):
        rule = {"rule_set": ["antiad"], "action": "reject"}
        idx = next((i for i, r in enumerate(rules)
                    if isinstance(r, dict) and "adblock" in str(r.get("rule_set", ""))), -1)
        if idx >= 0:
            rules.insert(idx + 1, rule)
        else:
            rules.insert(0, rule)
    return json.dumps(data, ensure_ascii=False, indent=2)


def _antiad_rule_section(body: str, url: str) -> str:
    """Surge / Loon：[Rule] 段插一行。"""
    line = f"RULE-SET,{url},REJECT"
    if "[Rule]" in body:
        return body.replace("[Rule]", f"[Rule]\n{line}", 1)
    return f"{body.rstrip()}\n\n[Rule]\n{line}\nGEOIP,CN,DIRECT\nFINAL,Proxy\n"

# 小火箭的广告模块（需单独安装，不随订阅注入）
SR_AD_MODULE = f"{AD_RULE_REPO}/adblockshadowrocketlite.sgmodule"

# 去广告模式
AD_MODES = ("off", "lite", "full")


def ad_rule_url(kind: str, full: bool = False) -> str:
    """给定格式的远程规则集地址。"""
    k = (kind or "").lower()
    spec = AD_RULE_FILES.get(k)
    if not spec:
        return ""
    filename = spec["full"] if full else spec["lite"]
    if AD_RULE_PROXY:
        return f"{AD_RULE_PROXY.rstrip('/')}/adrules/{spec['kind']}/{filename}"
    # 未配置代理时：Egern 的规则在另一个仓库，不能用 AD_RULE_REPO 拼
    if spec["kind"] == "egern":
        return EGERN_AD_FILES.get(filename, "")
    return f"{AD_RULE_REPO}/{filename}"


def ad_supported(kind: str) -> bool:
    return (kind or "").lower() in AD_RULE_FILES


# ── 去广告注入 ──

def inject_ad_rules(body: str, kind: str, mode: str) -> str:
    """把广告规则集引用注入到配置体里。

    只对「配置文件型」输出有效（clash / surge / loon / qx / singbox）。
    base64（V2Ray 通用）是节点列表，不是配置，无法注入。
    """
    if not body or mode not in ("lite", "full"):
        return body
    spec = AD_RULE_FILES.get((kind or "").lower())
    if not spec:
        return body
    ad_url = ad_rule_url(kind, full=(mode == "full"))
    if not ad_url or ad_url in body:
        return body                      # 已注入过

    tag = "AdBlock" if mode == "full" else "AdBlock-Lite"
    flavor = spec["kind"]

    if flavor == "clash":
        return _inject_clash(body, ad_url, mode)
    if flavor == "qx":
        return _inject_qx(body, ad_url, tag)
    if flavor == "singbox":
        return _inject_singbox(body, ad_url, mode)
    if flavor == "egern":
        return _inject_egern_ad(body, ad_url)
    # surge / loon → [Rule] 段
    return _inject_rule_section(body, ad_url)


def _inject_egern_ad(body: str, ad_url: str) -> str:
    """Egern：在 rules 段最前插入 rule_set 引用（REJECT）。

    Egern 的规则语法（官方文档）：
      rules:
        - rule_set:
            match: "<url>"
            policy: REJECT
            update_interval: 86400

    ⚠️ 两条规则都要插在 rules 段**最前**，顺序与 Clash 侧保持一致：
      1. 本机域名 DIRECT —— 规则集自身必须能拉到。客户端拉 rule_set 时会套用
         规则表，若命中 default 就会走代理；代理不通时规则集永远拉不下来。
      2. 广告规则集 REJECT —— 国内广告域（umeng.com 等）也在 route-cn 名单里，
         分流在前会让广告先命中直连，去广告永远轮不到。
    最终：本机 DIRECT → 去广告 REJECT → 分流 → 原规则
    """
    try:
        import yaml
        data = yaml.safe_load(body)
    except Exception:  # noqa: BLE001
        return body
    if not isinstance(data, dict):
        return body

    rules = data.get("rules")
    if not isinstance(rules, list):
        rules = []
    # 幂等：已引用同一地址就不再插
    if any(ad_url in str(r) for r in rules):
        return body

    host = ""
    try:
        from urllib.parse import urlparse
        host = urlparse(ad_url).hostname or ""
    except Exception:  # noqa: BLE001
        pass

    # ⚠️ 分流注入器（routing_ext）也会加「本机域名 DIRECT」规则。
    #    这里把它抽出来重新排在第一位，避免出现重复行，同时保证
    #    最终顺序与 Clash 侧一致：本机 DIRECT → 去广告 REJECT → 其余规则。
    rest = []
    domain_rule = None
    for r in rules:
        if (isinstance(r, dict) and isinstance(r.get("domain"), dict)
                and r["domain"].get("match") == host and host):
            if domain_rule is None:
                domain_rule = r
            continue          # 重复的直接丢掉
        rest.append(r)

    injected: list[dict[str, Any]] = []
    if domain_rule is not None:
        injected.append(domain_rule)
    injected.append({"rule_set": {"match": ad_url, "policy": "REJECT", "update_interval": 86400}})
    data["rules"] = injected + rest
    try:
        return yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
    except Exception:  # noqa: BLE001
        return body



def _sub_host_policy(data: dict) -> str:
    """订阅域名规则走哪个出口（2026-12-25）。

    不再写死 DIRECT：用户本地直连 Cloudflare 443 会被 TLS 重置
    （浏览器 ERR_CONNECTION_CLOSED / Clash Verge 导入 tls handshake eof），
    写死 DIRECT 等于把订阅链接掐死。改成跟随配置里 MATCH 的出口（代理组），
    没有 MATCH 就用主组「🚀 节点选择」，都没有才退回 DIRECT。
    """
    for r in data.get("rules") or []:
        if isinstance(r, str) and r.strip().upper().startswith("MATCH,"):
            pol = r.split(",", 1)[1].strip()
            if pol and pol.upper() != "DIRECT":
                return pol
    for g in data.get("proxy-groups") or []:
        if isinstance(g, dict) and g.get("name") == "🚀 节点选择":
            return "🚀 节点选择"
    return "DIRECT"


def _inject_clash(body: str, ad_url: str, mode: str) -> str:
    """Clash 系：rule-providers + rules。

    用 YAML 解析再序列化，避免手写缩进出错（原配置可能来自 PyYAML 顶格风格，
    也可能来自手写 2 空格风格；混用会导致 "did not find expected key"）。
    """
    try:
        import yaml
        data = yaml.safe_load(body)
    except Exception:
        return body
    if not isinstance(data, dict) or "proxies" not in data:
        return body

    prov_name = "adblock-full" if mode == "full" else "adblock-lite"
    providers = data.get("rule-providers")
    if not isinstance(providers, dict):
        providers = {}
        data["rule-providers"] = providers
    providers[prov_name] = {
        "type": "http",
        "behavior": "domain",
        "format": "yaml",
        "url": ad_url,
        "path": f"./ruleset/{prov_name}.yaml",
        "interval": 86400,
    }

    host = ""
    try:
        from urllib.parse import urlparse
        host = urlparse(ad_url).hostname or ""
    except Exception:
        pass

    rules = data.get("rules")
    if not isinstance(rules, list):
        rules = []
        data["rules"] = rules
    # 插到最前（域名类规则优先），并让规则集自身走直连：
    # mihomo 拉 rule-provider 时会套用规则表，命中 MATCH 就会走代理，
    # 既浪费流量，代理不通时还会拉不到规则。
    injected = []
    if host:
        injected.append(f"DOMAIN,{host},{_sub_host_policy(data)}")
    injected.append(f"RULE-SET,{prov_name},REJECT")
    data["rules"] = injected + [r for r in rules if r not in injected]

    # rule-providers 必须排在 rules 之前（部分内核对此敏感）
    ordered = {}
    for k in ("mixed-port", "port", "socks-port", "allow-lan", "mode", "log-level",
              "dns", "proxies", "proxy-groups", "proxy-providers", "rule-providers", "rules"):
        if k in data:
            ordered[k] = data.pop(k)
    ordered.update(data)
    try:
        return yaml.safe_dump(ordered, allow_unicode=True, sort_keys=False)
    except Exception:
        return body


def _inject_qx(body: str, ad_url: str, tag: str) -> str:
    """Quantumult X：[filter_remote] 段（必须在 [filter_local] 之前）。"""
    line = f"{ad_url}, tag={tag}, force-policy=reject, enabled=true"
    if "[filter_remote]" in body:
        # 已有该段，追加一行
        return body.replace("[filter_remote]", f"[filter_remote]\n{line}", 1)
    if "[filter_local]" in body:
        return body.replace("[filter_local]", f"[filter_remote]\n{line}\n\n[filter_local]", 1)
    return f"[filter_remote]\n{line}\n\n{body}"


def _inject_singbox(body: str, ad_url: str, mode: str) -> str:
    """sing-box：route.rule_set + route.rules（reject 规则要排在最前）。"""
    try:
        data = json.loads(body)
    except Exception:
        return body
    if not isinstance(data, dict):
        return body
    set_name = "adblock-full" if mode == "full" else "adblock-lite"
    route = data.setdefault("route", {})
    rule_set = route.setdefault("rule_set", [])
    if isinstance(rule_set, list) and not any(
        isinstance(s, dict) and s.get("tag") == set_name for s in rule_set
    ):
        rule_set.append({
            "tag": set_name,
            "type": "remote",
            "format": "source",
            "url": ad_url,
            "update_interval": "24h",
        })
    rules = route.setdefault("rules", [])
    if isinstance(rules, list):
        rules.insert(0, {"rule_set": set_name, "action": "reject"})
    return json.dumps(data, ensure_ascii=False, indent=2)


def _inject_rule_section(body: str, ad_url: str) -> str:
    """Surge / Loon：在 [Rule] 段首行插入 RULE-SET。"""
    rule_line = f"RULE-SET,{ad_url},REJECT"
    if "[Rule]" in body:
        return body.replace("[Rule]", f"[Rule]\n{rule_line}", 1)
    return f"{body.rstrip()}\n\n[Rule]\n{rule_line}\nGEOIP,CN,DIRECT\nFINAL,Proxy\n"


# ── 客户端深链 ──
# 均已核对官方文档：
#   Surge/Stash 官方、Loon 官方（sub 导入配置）、QX 官方（add-resource）、
#   ClashMetaForAndroid 官方、Surfboard 官方、Egern 官方
DL_TEMPLATES: dict[str, str] = {
    # Clash 系 / Mihomo 系
    "clash":    "clash://install-config?url={url}&name={name}",
    "clashverge": "clash://install-config?url={url}&name={name}",
    "mihomoparty": "clash://install-config?url={url}&name={name}",
    "cmfa":     "clashmeta://install-config?url={url}&name={name}",
    "flclash":  "flclash://install-config?url={url}&name={name}",
    "flclashpc": "flclash://install-config?url={url}&name={name}",
    "bettbox":  "bettbox://install-config?url={url}&name={name}",
    "nekobox":  "sn://subscription?url={url}&name={name}",
    "karing":   "karing://install-config?url={url}",
    "stash":    "stash://install-config?url={url}",
    # sing-box / 通用
    "singbox":  "sing-box://import-remote-profile?url={url}#{name}",
    "hiddify":  "hiddify://import-remote-profile?url={url}#{name}",
    "json":     "sing-box://import-remote-profile?url={url}#{name}",
    "anywhere": "anywhere://add-proxy?link={rawurl}",
    # Surge 系
    "surge":    "surge://install-config?url={url}",
    "surge-mac": "surge://install-config?url={url}",
    "surfboard": "surfboard:///install-config?url={url}",
    # 其它客户端
    "loon":     "loon://import?sub={url}",
    "qx":       "quantumult-x:///add-resource?remote-resource={qxres}",
    "shadowrocket": "shadowrocket://add/sub://{b64}",
    "egern":    "egern:/profiles/new?name={name}&url={url}",
    "v2ray":    "v2rayng://install-config?url={url}#{name}",
    "v2rayn":   "v2rayng://install-config?url={url}#{name}",
    "uri":      "shadowrocket://add/sub://{b64}",
}


def client_deeplink(kind: str, url: str, name: str = "订阅") -> str:
    """生成客户端一键导入链接。不支持时返回空串。"""
    from urllib.parse import quote

    tpl = DL_TEMPLATES.get((kind or "").lower())
    if not tpl:
        return ""
    import base64 as _b64
    b64 = _b64.b64encode(url.encode("utf-8")).decode("ascii")
    # QX 官方格式：remote-resource 是 URL 编码的 JSON
    qx_payload = json.dumps({
        "server_remote": [f"{url}, tag={name}, update-interval=86400"],
    }, ensure_ascii=False)
    return (
        tpl.replace("{url}", quote(url, safe=""))
        .replace("{rawurl}", url)
        .replace("{name}", quote(name, safe=""))
        .replace("{qxres}", quote(qx_payload, safe=""))
        .replace("{b64}", quote(b64, safe=""))
    )


# ── 格式清单（供 UI 展示） ──
# 按「手机端（安卓 / iOS）× 电脑端 × 通用」分组，与 Node 版 bot 的 /formats 一致。
# FORMAT_PLATFORMS 是唯一数据源；FORMAT_GROUPS 由它派生，供网页/文字列表使用。
FORMAT_PLATFORMS: dict[str, tuple[str, list[tuple[str, str, str]]]] = {
    "android": ("📱 手机端 · 安卓", [
        ("cmfa", "Clash Meta 安卓", "ClashMetaForAndroid"),
        ("flclash", "FlClash", "安卓 Mihomo"),
        ("bettbox", "Bettbox", "安卓 Mihomo"),
        ("nekobox", "NekoBox", "多协议订阅"),
        ("karing", "Karing", "兼容性强"),
        ("hiddify", "Hiddify", "sing-box 内核"),
        ("v2ray", "v2rayNG", "Base64 订阅"),
        ("surfboard", "Surfboard", "Surge 兼容"),
    ]),
    "ios": ("📱 手机端 · iOS", [
        ("shadowrocket", "小火箭", "Shadowrocket · base64 订阅"),
        ("surge", "Surge", "分段配置"),
        ("qx", "Quantumult X", "圈X 分段配置"),
        ("loon", "Loon", "分段配置"),
        ("stash", "Stash", "Clash 系"),
        ("egern", "Egern", "高级客户端"),
        ("anywhere", "Anywhere", "sing-box 内核"),
    ]),
    "desktop": ("💻 电脑端", [
        ("clashverge", "Clash Verge", "Win/Mac/Linux"),
        ("mihomoparty", "Mihomo Party", "Win/Mac/Linux"),
        ("flclashpc", "FlClash 桌面", "Win/Mac/Linux"),
        ("surge-mac", "Surge Mac", "macOS"),
        ("v2rayn", "v2rayN", "Windows · Base64 订阅"),
    ]),
    "generic": ("🧩 通用格式", [
        ("clash", "Clash Meta", "Mihomo YAML"),
        ("singbox", "Sing-box", "JSON 结构"),
        ("base64", "Base64", "通用订阅"),
        ("uri", "URI 列表", "未编码节点链接"),
    ]),
}

FORMAT_GROUPS: list[tuple[str, list[tuple[str, str, str]]]] = [
    (name, items) for name, items in FORMAT_PLATFORMS.values()
]


def formats_text() -> str:
    """全部格式的说明文本（HTML）。"""
    lines = ["🧩 <b>可用格式</b>", "<i>点订阅 → 选格式按钮即可取链接</i>", ""]
    for group_name, items in FORMAT_GROUPS:
        lines.append(f"<b>{group_name}</b>")
        for _key, label, desc in items:
            lines.append(f"· <b>{label}</b> <i>{desc}</i>")
        lines.append("")
    lines.append("<i>去广告：/ad lite 开启后，配置会自动带上广告拦截规则</i>")
    return "\n".join(lines)


def ad_panel_text(mode: str) -> str:
    """去广告面板文本。"""
    label = {"off": "❌ 已关闭", "lite": "🛡 精简版（仅国内）", "full": "🛡🛡 全量版"}.get(mode, "❌ 已关闭")
    return (
        "🚫 <b>去广告</b>\n"
        f"当前：<b>{label}</b>\n\n"
        "<b>两种模式</b>\n"
        "· <code>/ad lite</code>  仅拦截国内广告域名（体积小，推荐）\n"
        "· <code>/ad full</code>  全量拦截（含海外）\n"
        "· <code>/ad off</code>   关闭\n\n"
        "<b>生效范围</b>\n"
        "<blockquote>Clash Meta · Stash · Surge · Loon · 圈X · Sing-box · Egern\n"
        "<i>这些格式的输出里会自动带上去广告规则</i></blockquote>\n\n"
        "<b>小火箭（需手动装模块）</b>\n"
        "把下面地址加到 配置 → 模块：\n"
        f"<code>{SR_AD_MODULE}</code>\n\n"
        "<b>规则来源</b>\n"
        "<i>217heidai/adblockfilters — 合并 AdGuard Base/Chinese/Mobile、EasyList、"
        "EasyPrivacy、DNS-Blocklists PRO、OISD Basic、StevenBlack hosts 等 20+ 上游，每 8 小时更新\n"
        "Egern 走 Repcz/EgernRules（blackmatrix7 自动转换的 Egern 原生规则集）</i>"
    )
