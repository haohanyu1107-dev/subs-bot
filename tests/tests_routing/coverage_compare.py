#!/usr/bin/env python3
"""对比各规则集项目在关键分类上的实际覆盖度

用法: python3 coverage_compare.py
输出: 每个分类下，各项目对探针域名的命中情况
"""
import re
import subprocess
import sys

# 探针域名：按分类
PROBES = {
    "ai": [
        "chat.openai.com", "api.openai.com", "chatgpt.com", "sora.com",
        "api.anthropic.com", "claude.ai", "claude.com",
        "gemini.google.com", "ai.google.dev", "makersuite.google.com",
        "copilot.microsoft.com", "api.githubcopilot.com",
        "perplexity.ai", "poe.com", "midjourney.com",
        "huggingface.co", "character.ai", "x.ai", "groq.com",
    ],
    "media": [
        "netflix.com", "www.netflix.com", "nflxvideo.net",
        "youtube.com", "www.youtube.com", "googlevideo.com", "ytimg.com",
        "disneyplus.com", "hotstar.com",
        "hbo.com", "max.com",
        "spotify.com", "open.spotify.com", "scdn.co",
        "twitch.tv", "hulu.com", "primevideo.com", "amazonprimevideo.com",
        "tiktok.com", "music.apple.com", "tv.apple.com",
    ],
    "telegram": [
        "telegram.org", "t.me", "web.telegram.org", "api.telegram.org",
        "telegram.me", "telegra.ph", "telesco.pe", "tg.dev",
        "cdn-telegram.org", "telegram-cdn.org",
    ],
    "cn": [
        "baidu.com", "www.baidu.com", "qq.com", "taobao.com", "tmall.com",
        "weibo.com", "bilibili.com", "zhihu.com", "163.com", "jd.com",
        "douyin.com", "kuaishou.com", "iqiyi.com", "youku.com", "mgtv.com",
        "12306.cn", "alipay.com", "alicdn.com", "baidupcs.com",
    ],
    "private": [
        "192.168.1.1", "10.0.0.1", "172.16.0.1", "127.0.0.1", "100.64.0.1",
    ],
    # 反向探针：这些不该被 CN 规则命中（否则会误直连）
    "foreign_must_not_be_cn": [
        "google.com", "youtube.com", "telegram.org", "chat.openai.com",
        "github.com", "twitter.com", "x.com",
    ],
}


def fetch(url, timeout=60):
    """下载内容（走 curl，避免 python ssl 问题）"""
    try:
        r = subprocess.run(
            ["curl", "-s", "--max-time", str(timeout), url],
            capture_output=True, timeout=timeout + 10,
        )
        return r.stdout.decode("utf-8", "ignore")
    except Exception as e:
        return f"__ERR__{e}"


def parse_domains(text):
    """从各种格式里抽出域名/IP 条目

    支持的写法（实测于四个项目）：
      Clash/MetaCubeX yaml:  - 'domain'  ·  - +.domain  ·  - ip/cidr
      blackmatrix7 yaml:     - DOMAIN,xxx  ·  - DOMAIN-SUFFIX,xxx  ·  - IP-CIDR,xxx
      Surge/ACL4SSR list:    DOMAIN,xxx    ·  DOMAIN-SUFFIX,xxx
      plain txt:             纯域名 / CIDR
    """
    doms = set()
    for line in text.split("\n"):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        # yaml 列表项去掉前缀 "  - " / "- "
        m = re.match(r"^-\s+(.+)$", s)
        body = m.group(1).strip() if m else s
        body = body.strip("'\"")
        # 内联类型前缀：DOMAIN,xxx / DOMAIN-SUFFIX,xxx / IP-CIDR,xxx / HOST,xxx
        m = re.match(r"^(DOMAIN|DOMAIN-SUFFIX|DOMAIN-KEYWORD|HOST|HOST-SUFFIX|HOST-KEYWORD|IP-CIDR6?|IP6-CIDR|GEOIP),([^,]+)", body, re.I)
        if m:
            doms.add(m.group(2).strip().strip("'\"").lower())
            continue
        # MetaCubeX 的 "+.domain" 后缀写法
        m = re.match(r"^\+\.(.+)$", body)
        if m:
            doms.add(m.group(1).strip().lower())
            continue
        # 纯域名 / CIDR
        body = body.lstrip(".")
        if re.match(r"^[a-z0-9][a-z0-9.*_-]*\.[a-z]{2,}$", body, re.I) or re.match(r"^[0-9a-f.:]+/\d+$", body, re.I):
            doms.add(body.lower())
    return doms


def hit(probe, doms):
    """判断探针是否被规则集覆盖（支持域名后缀匹配 + CIDR 匹配）"""
    p = probe.lower()
    if p in doms:
        return True
    # 域名后缀匹配：www.youtube.com 命中 youtube.com
    if "." in p and not re.match(r"^[0-9.]+$", p) and ":" not in p:
        parts = p.split(".")
        for i in range(len(parts) - 1):
            if ".".join(parts[i:]) in doms:
                return True
    # CIDR 匹配
    if re.match(r"^[0-9.]+$", p):
        import ipaddress
        try:
            ip = ipaddress.ip_address(p)
            for d in doms:
                if "/" in d and re.match(r"^[0-9.]+/", d):
                    try:
                        if ip in ipaddress.ip_network(d, strict=False):
                            return True
                    except ValueError:
                        pass
        except ValueError:
            pass
    return False


SOURCES = {
    "MetaCubeX/meta": {
        "label": "MetaCubeX(5204★)",
        "ai": "https://raw.githubusercontent.com/MetaCubeX/meta-rules-dat/meta/geo/geosite/category-ai-!cn.yaml",
        "media": "https://raw.githubusercontent.com/MetaCubeX/meta-rules-dat/meta/geo/geosite/category-entertainment.yaml",
        "telegram": "https://raw.githubusercontent.com/MetaCubeX/meta-rules-dat/meta/geo/geosite/telegram.yaml",
        "cn": "https://raw.githubusercontent.com/MetaCubeX/meta-rules-dat/meta/geo/geosite/cn.yaml",
        "private": "https://raw.githubusercontent.com/MetaCubeX/meta-rules-dat/meta/geo/geoip/private.yaml",
    },
    "blackmatrix7": {
        "label": "blackmatrix7(27961★)",
        "ai": "https://raw.githubusercontent.com/blackmatrix7/ios_rule_script/master/rule/Clash/OpenAI/OpenAI.yaml",
        "media": "https://raw.githubusercontent.com/blackmatrix7/ios_rule_script/master/rule/Clash/GlobalMedia/GlobalMedia_Domain.yaml",
        "telegram": "https://raw.githubusercontent.com/blackmatrix7/ios_rule_script/master/rule/Clash/Telegram/Telegram.yaml",
        "cn": "https://raw.githubusercontent.com/blackmatrix7/ios_rule_script/master/rule/Clash/ChinaMax/ChinaMax_Domain.yaml",
        "private": "https://raw.githubusercontent.com/blackmatrix7/ios_rule_script/master/rule/Clash/Lan/Lan_No_Resolve.yaml",
    },
    "Loyalsoldier": {
        "label": "Loyalsoldier(28506★)",
        # proxy.txt 实测含 AI(openai/claude/anthropic) + 媒体(youtube/netflix) 域名
        "ai": "https://raw.githubusercontent.com/Loyalsoldier/clash-rules/release/proxy.txt",
        "media": "https://raw.githubusercontent.com/Loyalsoldier/clash-rules/release/proxy.txt",
        "telegram": "https://raw.githubusercontent.com/Loyalsoldier/clash-rules/release/proxy.txt",
        "cn": "https://raw.githubusercontent.com/Loyalsoldier/clash-rules/release/direct.txt",
        "private": "https://raw.githubusercontent.com/Loyalsoldier/clash-rules/release/private.txt",
    },
    "ACL4SSR": {
        "label": "ACL4SSR(6709★)",
        "ai": "https://raw.githubusercontent.com/ACL4SSR/ACL4SSR/master/Clash/Ruleset/AI.list",
        "media": "https://raw.githubusercontent.com/ACL4SSR/ACL4SSR/master/Clash/Ruleset/ProxyMedia.list",
        "telegram": "https://raw.githubusercontent.com/ACL4SSR/ACL4SSR/master/Clash/Ruleset/Telegram.list",
        "cn": "https://raw.githubusercontent.com/ACL4SSR/ACL4SSR/master/Clash/ChinaDomain.list",
        "private": "https://raw.githubusercontent.com/ACL4SSR/ACL4SSR/master/Clash/LocalAreaNetwork.list",
    },
}

cache: dict[str, set] = {}
print("下载规则文件…")
for name, cfg in SOURCES.items():
    for cat, url in cfg.items():
        if cat == "label" or not url:
            continue
        print(f"  {name}/{cat} …", end=" ", flush=True)
        text = fetch(url)
        if text.startswith("__ERR__") or len(text) < 20:
            print("FAIL")
            continue
        d = parse_domains(text)
        cache[f"{name}/{cat}"] = d
        print(f"{len(d)} 条")

print()
print("=" * 100)
print("覆盖度对比（命中数 / 探针总数）")
print("=" * 100)

for cat, probes in PROBES.items():
    if cat == "foreign_must_not_be_cn":
        continue
    print(f"\n【{cat}】共 {len(probes)} 个探针")
    for name, cfg in SOURCES.items():
        doms = cache.get(f"{name}/{cat}")
        if doms is None:
            print(f"  {cfg['label']:<26} —（无对应文件）")
            continue
        hits = [p for p in probes if hit(p, doms)]
        pct = len(hits) / len(probes) * 100
        bar = "█" * int(pct / 5)
        miss = [p for p in probes if p not in hits]
        print(f"  {cfg['label']:<26} {len(hits):>2}/{len(probes)} {pct:>5.1f}% {bar}")
        if miss:
            print(f"     缺: {', '.join(miss[:6])}{' …' if len(miss) > 6 else ''}")

# 反向检查：CN 规则是否误抓国外域名
print(f"\n【反向检查】国外域名被 CN 规则误命中数（越少越好）")
for name, cfg in SOURCES.items():
    doms = cache.get(f"{name}/cn")
    if doms is None:
        continue
    false_hits = [p for p in PROBES["foreign_must_not_be_cn"] if hit(p, doms)]
    print(f"  {cfg['label']:<26} {len(false_hits)}/{len(PROBES['foreign_must_not_be_cn'])}"
          + (f"  误抓: {', '.join(false_hits)}" if false_hits else "  ✓"))
