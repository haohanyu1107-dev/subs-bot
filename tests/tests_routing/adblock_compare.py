#!/usr/bin/env python3
"""去广告规则源横向对比 —— 当前用 217heidai(聚合)，对比其它高星方案"""
import subprocess
import re

# 广告/追踪域名探针（真实存在的常见广告域）
PROBES = [
    # 国内广告
    "doubleclick.net", "googleadservices.com", "googlesyndication.com",
    "ads.doubleclick.net", "pagead2.googlesyndication.com",
    "umeng.com", "umengcloud.com", "cnzz.com", "alianalytics.com",
    "tanx.com", "alimama.com", "mmstat.com", "simba.taobao.com",
    "app-measurement.com", "adjust.com", "appsflyer.com", "branch.io",
    "talkingdata.com", "talkingdata.net", "growingio.com", "sensorsdata.cn",
    "miui.com.pcdn.co", "ad.xiaomi.com", "ad.mi.com",
    "s1.music.126.net", "iadmat.nosdn.127.net", "iadmusicmat.music.126.net",
    "cpro.baidu.com", "pos.baidu.com", "hm.baidu.com",
    "admaster.com.cn", "miaozhen.com", "adchina.com",
    # 国际广告/追踪
    "ads.google.com", "adservice.google.com", "googletagmanager.com",
    "google-analytics.com", "analytics.google.com",
    "facebook.com/tr", "connect.facebook.net", "graph.facebook.com",
    "ads.yahoo.com", "advertising.com", "adnxs.com", "rubiconproject.com",
    "pubmatic.com", "openx.net", "criteo.com", "criteo.net",
    "taboola.com", "outbrain.com", "scorecardresearch.com",
    "moatads.com", "adsafeprotected.com", "doubleverify.com",
    "hotjar.com", "mixpanel.com", "segment.io", "amplitude.com",
    "chartbeat.com", "quantserve.com", "quantcount.com",
    "sentry.io", "bugsnag.com", "newrelic.com",
    "ads.tiktok.com", "analytics.tiktok.com",
    # 隐私/挖矿
    "coinhive.com", "crypto-loot.com", "coin-hive.com",
    # 对照：不该被拦的正规站
    "baidu.com", "qq.com", "taobao.com", "github.com", "openai.com",
]

CANDIDATES = {
    "217heidai/adblockfilters(当前) 7574★": "https://raw.githubusercontent.com/217heidai/adblockfilters/main/rules/adblockmihomo.yaml",
    "hagezi/dns-blocklists 26700★": "https://raw.githubusercontent.com/hagezi/dns-blocklists/main/adblock/pro.mini.txt",
    "StevenBlack/hosts 31083★": "https://raw.githubusercontent.com/StevenBlack/hosts/master/hosts",
    "AWAvenue-Ads-Rule 6513★": "https://raw.githubusercontent.com/TG-Twilight/AWAvenue-Ads-Rule/main/AWAvenue-Ads-Rule.txt",
    "AdGuard Base 361★+官方": "https://raw.githubusercontent.com/AdguardTeam/FiltersRegistry/master/filters/filter_2_Base/filter.txt",
    "AdGuard Chinese": "https://raw.githubusercontent.com/AdguardTeam/FiltersRegistry/master/filters/filter_224_Chinese/filter.txt",
    "Cats-Team/AdRules 3644★": "https://raw.githubusercontent.com/Cats-Team/AdRules/main/dns.txt",
    "anti-AD 10764★": "https://raw.githubusercontent.com/privacy-protection-tools/anti-AD/master/anti-ad-domains.txt",
    "Johnshall 小火箭 30388★": "https://raw.githubusercontent.com/Johnshall/Shadowrocket-ADBlock-Rules-Forever/main/sr_top500_banlist_ad.conf",
    "xinggsf mv 2407★": "https://raw.githubusercontent.com/xinggsf/Adblock-Plus-Rule/master/mv.txt",
}


def fetch(url, timeout=90):
    try:
        r = subprocess.run(["curl", "-sL", "--max-time", str(timeout), url],
                           capture_output=True, timeout=timeout + 10)
        return r.stdout.decode("utf-8", "ignore")
    except Exception:
        return ""


def parse(text):
    """抽出被拦截的域名 / 关键词"""
    doms, kws = set(), []
    for line in text.split("\n"):
        s = line.strip()
        if not s or s.startswith(("#", "!", "[")):
            continue
        # hosts 格式: 0.0.0.0 domain
        m = re.match(r"^0\.0\.0\.0\s+([a-z0-9][a-z0-9._-]*\.[a-z]{2,})", s, re.I)
        if m:
            doms.add(m.group(1).lower()); continue
        m = re.match(r"^\|\|([a-z0-9][a-z0-9._*-]*\.[a-z]{2,})\^?", s, re.I)
        if m:
            doms.add(m.group(1).lower().lstrip("*.")); continue
        # AdGuard 语法 @@ 是放行，跳过
        if s.startswith("@@"):
            continue
        # Clash yaml / 纯域名
        m = re.match(r"^-\s*'?\"?(\+\.)?([a-z0-9][a-z0-9.*_-]*\.[a-z]{2,})'?\"?", s, re.I)
        if m:
            doms.add(m.group(2).lower()); continue
        m = re.match(r"^(DOMAIN|DOMAIN-SUFFIX),(.+)$", s, re.I)
        if m:
            doms.add(m.group(2).strip().lower()); continue
        if re.match(r"^[a-z0-9][a-z0-9._-]*\.[a-z]{2,}$", s, re.I):
            doms.add(s.lower())
    return doms


def hit(p, doms):
    if "/" in p and not p.startswith("/"):
        p = p.split("/")[0]
    p = p.lower()
    if p in doms:
        return True
    parts = p.split(".")
    for i in range(len(parts) - 1):
        if ".".join(parts[i:]) in doms:
            return True
    return False


AD_PROBES = [p for p in PROBES if p not in
             ("baidu.com", "qq.com", "taobao.com", "github.com", "openai.com")]
CLEAN_PROBES = ["baidu.com", "qq.com", "taobao.com", "github.com", "openai.com"]

print("下载规则文件…")
data = {}
for name, url in CANDIDATES.items():
    t = fetch(url)
    d = parse(t)
    data[name] = d
    hits = sum(1 for p in AD_PROBES if hit(p, d))
    print(f"  {name:<42} {len(d):>8} 条  拦截 {hits}/{len(AD_PROBES)}")

print()
print("=" * 108)
print(f"【拦截率对比】（{len(AD_PROBES)} 个广告域名探针）")
print("=" * 108)
rows = []
for name, d in data.items():
    hits = [p for p in AD_PROBES if hit(p, d)]
    miss = [p for p in AD_PROBES if p not in hits]
    rows.append((len(hits), name, miss))
rows.sort(reverse=True)
for n, name, miss in rows:
    pct = n / len(AD_PROBES) * 100
    print(f"  {name:<42} {n:>2}/{len(AD_PROBES)} {pct:>5.1f}% {'█'*int(pct/3.3)}")
    if miss:
        print(f"      漏: {', '.join(miss[:8])}{' …' if len(miss)>8 else ''}")

print()
print("=" * 108)
print("【误拦检查】正规站被广告规则命中的数量（越少越好）")
print("=" * 108)
for name, d in data.items():
    fp = [p for p in CLEAN_PROBES if hit(p, d)]
    print(f"  {name:<42} {len(fp)}/{len(CLEAN_PROBES)}"
          + (f"  ← 误拦: {', '.join(fp)}" if fp else "  ✓ 干净"))

# 当前方案 + 最优方案并集
cur = data.get("217heidai/adblockfilters(当前) 7574★", set())
best_name, best_d = max(((n, d) for n, d in data.items()), key=lambda kv: sum(1 for p in AD_PROBES if hit(p, kv[1])))
union = cur | best_d
n_u = sum(1 for p in AD_PROBES if hit(p, union))
print()
print(f"【并集】当前 + {best_name} = {n_u}/{len(AD_PROBES)} ({n_u/len(AD_PROBES)*100:.1f}%)")
