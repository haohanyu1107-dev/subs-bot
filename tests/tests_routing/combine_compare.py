#!/usr/bin/env python3
"""组合方案测试：多个规则集合并后能否覆盖最优 + Surge/QX 侧怎么补"""
import subprocess
import re
import itertools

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
]

META = "https://raw.githubusercontent.com/MetaCubeX/meta-rules-dat/meta/geo"
BM7 = "https://raw.githubusercontent.com/blackmatrix7/ios_rule_script/master/rule"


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


def score(probes, doms):
    h = [p for p in probes if hit(p, doms)]
    return len(h), [p for p in probes if p not in h]


print("下载…")
AI_SETS = {
    "MetaCubeX category-ai-!cn": f"{META}/geosite/category-ai-!cn.yaml",
    "MetaCubeX category-ai-chat-!cn": f"{META}/geosite/category-ai-chat-!cn.yaml",
    "bm7 OpenAI": f"{BM7}/Clash/OpenAI/OpenAI.yaml",
    "bm7 Claude": f"{BM7}/Clash/Claude/Claude.yaml",
    "bm7 Gemini": f"{BM7}/Clash/Gemini/Gemini.yaml",
    "bm7 Copilot": f"{BM7}/Clash/Copilot/Copilot.yaml",
    "bm7 Anthropic": f"{BM7}/Clash/Anthropic/Anthropic.yaml",
    "bm7 BardAI": f"{BM7}/Clash/BardAI/BardAI.yaml",
    "meta-rules OpenAI": f"{META}/geosite/openai.yaml",
}
MEDIA_SETS = {
    "MetaCubeX category-entertainment": f"{META}/geosite/category-entertainment.yaml",
    "bm7 GlobalMedia_Domain": f"{BM7}/Clash/GlobalMedia/GlobalMedia_Domain.yaml",
    "meta Netflix": f"{META}/geosite/netflix.yaml",
    "meta YouTube": f"{META}/geosite/youtube.yaml",
    "meta Disney": f"{META}/geosite/disney.yaml",
    "meta HBO": f"{META}/geosite/hbo.yaml",
    "meta Spotify": f"{META}/geosite/spotify.yaml",
    "meta PrimeVideo": f"{META}/geosite/primevideo.yaml",
    "meta Twitch": f"{META}/geosite/twitch.yaml",
    "meta TikTok": f"{META}/geosite/tiktok.yaml",
    "meta AppleTV": f"{META}/geosite/appletv.yaml",
}

ai_data, media_data = {}, {}
for n, u in AI_SETS.items():
    ai_data[n] = parse(fetch(u)); print(f"  AI {n}: {len(ai_data[n])}")
for n, u in MEDIA_SETS.items():
    media_data[n] = parse(fetch(u)); print(f"  M  {n}: {len(media_data[n])}")

print()
print("=" * 96)
print("【AI 组合】挑选最优并集")
print("=" * 96)
best_single = max(ai_data.items(), key=lambda kv: len([p for p in AI_PROBES if hit(p, kv[1])]))
print(f"  单集最优: {best_single[0]} = {score(AI_PROBES, best_single[1])[0]}/30")

# 尝试各种组合
names = list(ai_data.keys())
results = []
for r in range(2, min(5, len(names)) + 1):
    for combo in itertools.combinations(names, r):
        merged = set()
        for c in combo:
            merged |= ai_data[c]
        n_hit, miss = score(AI_PROBES, merged)
        results.append((n_hit, len(merged), combo, miss))
results.sort(key=lambda x: (-x[0], x[1]))
print("\n  Top 5 组合:")
for n_hit, nsize, combo, miss in results[:5]:
    print(f"    {n_hit}/30 ({n_hit/30*100:.0f}%)  {nsize} 条  ← {' + '.join(combo)}")
    if miss:
        print(f"        缺: {', '.join(miss)}")

print()
print("=" * 96)
print("【媒体 组合】挑选最优并集")
print("=" * 96)
best_single_m = max(media_data.items(), key=lambda kv: len([p for p in MEDIA_PROBES if hit(p, kv[1])]))
print(f"  单集最优: {best_single_m[0]} = {score(MEDIA_PROBES, best_single_m[1])[0]}/33")
mnames = list(media_data.keys())
mresults = []
for r in range(2, min(6, len(mnames)) + 1):
    for combo in itertools.combinations(mnames, r):
        merged = set()
        for c in combo:
            merged |= media_data[c]
        n_hit, miss = score(MEDIA_PROBES, merged)
        mresults.append((n_hit, len(merged), combo, miss))
mresults.sort(key=lambda x: (-x[0], x[1]))
print("\n  Top 5 组合:")
for n_hit, nsize, combo, miss in mresults[:5]:
    print(f"    {n_hit}/33 ({n_hit/33*100:.0f}%)  {nsize} 条  ← {' + '.join(combo)}")
    if miss:
        print(f"        缺: {', '.join(miss)}")
