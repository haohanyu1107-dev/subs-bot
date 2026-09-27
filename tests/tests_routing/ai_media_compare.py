#!/usr/bin/env python3
"""AI / 媒体 分类：候选规则集横向对比，选出覆盖最优的组合"""
import subprocess
import re

AI_PROBES = [
    "chat.openai.com", "api.openai.com", "chatgpt.com", "sora.com", "oaistatic.com",
    "api.anthropic.com", "claude.ai", "claude.com", "anthropic.com",
    "gemini.google.com", "ai.google.dev", "makersuite.google.com", "bard.google.com",
    "copilot.microsoft.com", "api.githubcopilot.com", "githubcopilot.com",
    "perplexity.ai", "poe.com", "midjourney.com", "huggingface.co",
    "character.ai", "x.ai", "groq.com", "civitai.com", "aiXcoder.com",
    "cohere.ai", "replicate.com", "stability.ai", "runwayml.com", "notion.so",
]
MEDIA_PROBES = [
    "netflix.com", "nflxvideo.net", "nflximg.net",
    "youtube.com", "googlevideo.com", "ytimg.com", "youtu.be", "youtube-nocookie.com",
    "disneyplus.com", "hotstar.com", "disney.com",
    "hbo.com", "max.com", "hbomax.com",
    "spotify.com", "scdn.co", "spotifycdn.com",
    "twitch.tv", "ttvnw.net",
    "hulu.com", "primevideo.com", "amazonprimevideo.com", "amazonvideo.com",
    "tiktok.com", "tiktokcdn.com",
    "music.apple.com", "tv.apple.com", "dazn.com", "viu.com", "abema.tv",
    "bilibili.com", "iqiyi.com", "youku.com",   # 这几个是「不该被媒体组抓」的对照
]

CANDIDATES = {
    "MetaCubeX category-ai-!cn": "https://raw.githubusercontent.com/MetaCubeX/meta-rules-dat/meta/geo/geosite/category-ai-!cn.yaml",
    "MetaCubeX category-ai-chat-!cn": "https://raw.githubusercontent.com/MetaCubeX/meta-rules-dat/meta/geo/geosite/category-ai-chat-!cn.yaml",
    "MetaCubeX openai": "https://raw.githubusercontent.com/MetaCubeX/meta-rules-dat/meta/geo/geosite/openai.yaml",
    "bm7 OpenAI": "https://raw.githubusercontent.com/blackmatrix7/ios_rule_script/master/rule/Clash/OpenAI/OpenAI.yaml",
    "bm7 Claude": "https://raw.githubusercontent.com/blackmatrix7/ios_rule_script/master/rule/Clash/Claude/Claude.yaml",
    "bm7 Gemini": "https://raw.githubusercontent.com/blackmatrix7/ios_rule_script/master/rule/Clash/Gemini/Gemini.yaml",
    "bm7 Copilot": "https://raw.githubusercontent.com/blackmatrix7/ios_rule_script/master/rule/Clash/Copilot/Copilot.yaml",
    "bm7 Anthropic": "https://raw.githubusercontent.com/blackmatrix7/ios_rule_script/master/rule/Clash/Anthropic/Anthropic.yaml",
    "ACL4SSR AI": "https://raw.githubusercontent.com/ACL4SSR/ACL4SSR/master/Clash/Ruleset/AI.list",
}

MEDIA_CANDIDATES = {
    "MetaCubeX category-entertainment": "https://raw.githubusercontent.com/MetaCubeX/meta-rules-dat/meta/geo/geosite/category-entertainment.yaml",
    "bm7 GlobalMedia_Domain": "https://raw.githubusercontent.com/blackmatrix7/ios_rule_script/master/rule/Clash/GlobalMedia/GlobalMedia_Domain.yaml",
    "ACL4SSR ProxyMedia": "https://raw.githubusercontent.com/ACL4SSR/ACL4SSR/master/Clash/ProxyMedia.list",
    "ACL4SSR Netflix": "https://raw.githubusercontent.com/ACL4SSR/ACL4SSR/master/Clash/Ruleset/Netflix.list",
}


def fetch(url, timeout=60):
    try:
        r = subprocess.run(["curl", "-s", "--max-time", str(timeout), url],
                           capture_output=True, timeout=timeout + 10)
        return r.stdout.decode("utf-8", "ignore")
    except Exception:
        return ""


def parse(text):
    doms = set()
    for line in text.split("\n"):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        m = re.match(r"^-\s+(.+)$", s)
        body = (m.group(1) if m else s).strip().strip("'\"")
        m = re.match(r"^(DOMAIN|DOMAIN-SUFFIX|HOST|HOST-SUFFIX),([^,]+)", body, re.I)
        if m:
            doms.add(m.group(2).strip().lower())
            continue
        m = re.match(r"^\+\.(.+)$", body)
        if m:
            doms.add(m.group(1).strip().lower())
            continue
        body = body.lstrip(".")
        if re.match(r"^[a-z0-9][a-z0-9.*_-]*\.[a-z]{2,}$", body, re.I):
            doms.add(body.lower())
    return doms


def hit(p, doms):
    p = p.lower()
    if p in doms:
        return True
    parts = p.split(".")
    for i in range(len(parts) - 1):
        if ".".join(parts[i:]) in doms:
            return True
    return False


def report(title, probes, candidates, exclude_from=None):
    print("=" * 96)
    print(title)
    print("=" * 96)
    data = {}
    for name, url in candidates.items():
        d = parse(fetch(url))
        data[name] = d
        hits = [p for p in probes if hit(p, d)]
        miss = [p for p in probes if p not in hits]
        pct = len(hits) / len(probes) * 100
        print(f"  {name:<34} {len(d):>6} 条  {len(hits):>2}/{len(probes)} {pct:>5.1f}%  {'█'*int(pct/5)}")
        if miss:
            print(f"     未覆盖: {', '.join(miss[:8])}{' …' if len(miss)>8 else ''}")
    # 并列最优
    best = max(len([p for p in probes if hit(p, d)]) for d in data.values())
    winners = [n for n, d in data.items() if len([p for p in probes if hit(p, d)]) == best]
    print(f"\n  → 最优: {', '.join(winners)}  ({best}/{len(probes)})")
    return data


ai_data = report("【AI 类候选对比】", AI_PROBES, CANDIDATES)
print()
media_data = report("【媒体类候选对比】", MEDIA_PROBES, MEDIA_CANDIDATES)

# 组合测试：bm7 多个 AI 集合并
print()
print("=" * 96)
print("【组合方案】blackmatrix7 AI 全家桶 = OpenAI+Claude+Gemini+Copilot+Anthropic+BardAI")
print("=" * 96)
bm7_ai_urls = {
    "OpenAI": "https://raw.githubusercontent.com/blackmatrix7/ios_rule_script/master/rule/Clash/OpenAI/OpenAI.yaml",
    "Claude": "https://raw.githubusercontent.com/blackmatrix7/ios_rule_script/master/rule/Clash/Claude/Claude.yaml",
    "Gemini": "https://raw.githubusercontent.com/blackmatrix7/ios_rule_script/master/rule/Clash/Gemini/Gemini.yaml",
    "Copilot": "https://raw.githubusercontent.com/blackmatrix7/ios_rule_script/master/rule/Clash/Copilot/Copilot.yaml",
    "Anthropic": "https://raw.githubusercontent.com/blackmatrix7/ios_rule_script/master/rule/Clash/Anthropic/Anthropic.yaml",
    "BardAI": "https://raw.githubusercontent.com/blackmatrix7/ios_rule_script/master/rule/Clash/BardAI/BardAI.yaml",
}
combined = set()
for n, u in bm7_ai_urls.items():
    d = parse(fetch(u))
    print(f"  + {n:<12} {len(d):>5} 条")
    combined |= d
hits = [p for p in AI_PROBES if hit(p, combined)]
miss = [p for p in AI_PROBES if p not in hits]
print(f"  = 合并后 {len(combined)} 条  {len(hits)}/{len(AI_PROBES)} {len(hits)/len(AI_PROBES)*100:.1f}%")
print(f"    未覆盖: {', '.join(miss) if miss else '（全覆盖）'}")

# 反向检查：媒体组是否会误抓国内流媒体
print()
print("=" * 96)
print("【反向检查】媒体组是否误抓国内流媒体（这些应走国内直连）")
print("=" * 96)
cn_media = ["bilibili.com", "iqiyi.com", "youku.com", "mgtv.com", "douyin.com"]
for name, d in media_data.items():
    false_hits = [p for p in cn_media if hit(p, d)]
    print(f"  {name:<34} 误抓 {len(false_hits)}/{len(cn_media)}"
          + (f"  ← {', '.join(false_hits)}" if false_hits else "  ✓ 干净"))
