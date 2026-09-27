#!/usr/bin/env python3
"""对比 GitHub 上主流分流规则集项目"""
import json
import urllib.request

REPOS = [
    # (repo, 说明)
    ("blackmatrix7/ios_rule_script", "全平台规则集，格式最全"),
    ("MetaCubeX/meta-rules-dat", "mihomo 官方规则数据集"),
    ("Loyalsoldier/clash-rules", "Clash 规则集，老牌"),
    ("ACL4SSR/ACL4SSR", "经典 ACL4SSR 分流"),
    ("SagerNet/sing-geosite", "sing-box 官方 geosite"),
    ("SagerNet/sing-geoip", "sing-box 官方 geoip"),
    ("MetaCubeX/ClashX.RuleSet", "ClashX 规则集"),
    ("dler-io/Rules", "dler 规则集"),
    ("217heidai/adblockfilters", "去广告规则（合并 20+ 上游）"),
    ("Hackl0us/GeoIP2-CN", "中国 IP 库"),
    ("Loyalsoldier/geoip", "GeoIP 数据（高星）"),
    ("VirgilClyne/GetSomeFries", "代理规则集"),
    ("Koolson/Qure", "图标+规则"),
    ("chengaopan/AutoMergePublicNodes", "节点自动合并"),
    ("Johnshall/Shadowrocket-ADBlock-Rules-Forever", "小火箭规则"),
]


def api(path):
    req = urllib.request.Request(
        "https://api.github.com" + path,
        headers={"User-Agent": "rule-compare", "Accept": "application/vnd.github+json"},
    )
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.loads(r.read())


rows = []
for repo, note in REPOS:
    try:
        d = api(f"/repos/{repo}")
        stars = d.get("stargazers_count", 0)
        pushed = (d.get("pushed_at") or "")[:10]
        updated = (d.get("updated_at") or "")[:10]
        size = d.get("size", 0)
        archived = d.get("archived", False)
        rows.append({
            "repo": repo, "stars": stars, "pushed": pushed,
            "updated": updated, "size_kb": size, "archived": archived, "note": note,
        })
    except Exception as e:
        rows.append({"repo": repo, "stars": -1, "pushed": "ERR", "note": f"{note} [{e}]"})

rows.sort(key=lambda x: -x["stars"])
print(f"{'项目':<48} {'★':>7}  {'最后提交':<12} {'大小':>9}  备注")
print("-" * 110)
for r in rows:
    flag = " [已归档]" if r.get("archived") else ""
    print(f"{r['repo']:<48} {r['stars']:>7}  {r['pushed']:<12} {r.get('size_kb', 0):>7} KB  {r['note']}{flag}")
