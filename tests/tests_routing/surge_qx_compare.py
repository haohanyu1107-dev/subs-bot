#!/usr/bin/env python3
"""Surge/QX 侧：AI 与媒体覆盖补强方案对比

背景：MetaCubeX 不产 Surge/QX 格式，这两个客户端要用 blackmatrix7。
但 bm7 的单个 AI 文件覆盖很窄（OpenAI 13% / Claude 10%），需要多文件合并。
"""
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

BM7 = "https://raw.githubusercontent.com/blackmatrix7/ios_rule_script/master/rule/Surge"

# bm7 的 AI 相关文件（Surge 格式，QX 版本内容同源）
AI_FILES = {
    "OpenAI": "OpenAI/OpenAI.list",
    "Claude": "Claude/Claude.list",
    "Anthropic": "Anthropic/Anthropic.list",
    "Gemini": "Gemini/Gemini.list",
    "BardAI": "BardAI/BardAI.list",
    "Copilot": "Copilot/Copilot.list",
    "Civitai": "Civitai/Civitai.list",
    "aiXcoder": "aiXcoder/aiXcoder.list",
    "HuggingFace": "HuggingFace/HuggingFace.list",
    "Perplexity": "Perplexity/Perplexity.list",
    "Midjourney": "Midjourney/Midjourney.list",
    "Poe": "Poe/Poe.list",
    "CharacterAI": "CharacterAI/CharacterAI.list",
    "Grok": "Grok/Grok.list",
}
MEDIA_FILES = {
    "GlobalMedia": "GlobalMedia/GlobalMedia.list",
    "Netflix": "Netflix/Netflix.list",
    "YouTube": "YouTube/YouTube.list",
    "Disney": "Disney/Disney.list",
    "HBO": "HBO/HBO.list",
    "Spotify": "Spotify/Spotify.list",
    "Twitch": "Twitch/Twitch.list",
    "TikTok": "TikTok/TikTok.list",
    "Hulu": "Hulu/Hulu.list",
    "PrimeVideo": "PrimeVideo/PrimeVideo.list",
    "AppleTV": "AppleTV/AppleTV.list",
    "AppleMusic": "AppleMusic/AppleMusic.list",
    "DAZN": "DAZN/DAZN.list",
    "ViuTV": "ViuTV/ViuTV.list",
    "Abema": "Abema/Abema.list",
}


def fetch(url, timeout=45):
    try:
        r = subprocess.run(["curl", "-s", "--max-time", str(timeout), url],
                           capture_output=True, timeout=timeout + 10)
        return r.stdout.decode("utf-8", "ignore")
    except Exception:
        return ""


def parse(text):
    doms, keywords = set(), []
    for line in text.split("\n"):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        m = re.match(r"^(DOMAIN|DOMAIN-SUFFIX|HOST|HOST-SUFFIX),([^,\s]+)", s, re.I)
        if m:
            doms.add(m.group(2).strip().lower())
            continue
        m = re.match(r"^DOMAIN-KEYWORD,([^,\s]+)", s, re.I)
        if m:
            keywords.append(m.group(1).strip().lower())
            continue
        if re.match(r"^[a-z0-9][a-z0-9._-]*\.[a-z]{2,}$", s, re.I):
            doms.add(s.lower())
    return doms, keywords


def hit(p, doms, kws):
    p = p.lower()
    if p in doms:
        return True
    parts = p.split(".")
    for i in range(len(parts) - 1):
        if ".".join(parts[i:]) in doms:
            return True
    for kw in kws:
        if kw and kw in p:
            return True
    return False


print("探测 bm7 AI 文件可用性…")
ai_sets = {}
for name, path in AI_FILES.items():
    t = fetch(f"{BM7}/{path}")
    if len(t) < 20 or "404" in t[:20]:
        print(f"  {name:<14} ✗ 不存在")
        continue
    d, k = parse(t)
    ai_sets[name] = (d, k)
    n = len([p for p in AI_PROBES if hit(p, d, k)])
    print(f"  {name:<14} ✓ {len(d):>4} 域名 + {len(k)} 关键词 → 覆盖 {n}/30")

print("\n探测 bm7 媒体文件可用性…")
media_sets = {}
for name, path in MEDIA_FILES.items():
    t = fetch(f"{BM7}/{path}")
    if len(t) < 20 or "404" in t[:5]:
        print(f"  {name:<14} ✗ 不存在")
        continue
    d, k = parse(t)
    media_sets[name] = (d, k)
    n = len([p for p in MEDIA_PROBES if hit(p, d, k)])
    print(f"  {name:<14} ✓ {len(d):>5} 域名 + {len(k)} 关键词 → 覆盖 {n}/33")

print()
print("=" * 96)
print("【AI 最优组合】（bm7 侧）")
print("=" * 96)
names = list(ai_sets.keys())
results = []
for r in range(1, min(5, len(names)) + 1):
    for combo in itertools.combinations(names, r):
        doms, kws = set(), []
        for c in combo:
            d, k = ai_sets[c]
            doms |= d; kws += k
        h = [p for p in AI_PROBES if hit(p, doms, kws)]
        miss = [p for p in AI_PROBES if p not in h]
        results.append((len(h), len(doms), combo, miss))
results.sort(key=lambda x: (-x[0], x[1]))
for n_hit, nsize, combo, miss in results[:3]:
    print(f"  {n_hit}/30 ({n_hit/30*100:.0f}%)  {nsize} 条  ← {' + '.join(combo)}")
    if miss:
        print(f"      缺: {', '.join(miss)}")

print()
print("=" * 96)
print("【媒体最优组合】（bm7 侧）")
print("=" * 96)
mnames = list(media_sets.keys())
mres = []
for r in range(1, min(5, len(mnames)) + 1):
    for combo in itertools.combinations(mnames, r):
        doms, kws = set(), []
        for c in combo:
            d, k = media_sets[c]
            doms |= d; kws += k
        h = [p for p in MEDIA_PROBES if hit(p, doms, kws)]
        miss = [p for p in MEDIA_PROBES if p not in h]
        mres.append((len(h), len(doms), combo, miss))
mres.sort(key=lambda x: (-x[0], x[1]))
for n_hit, nsize, combo, miss in mres[:3]:
    print(f"  {n_hit}/33 ({n_hit/33*100:.0f}%)  {nsize} 条  ← {' + '.join(combo)}")
    if miss:
        print(f"      缺: {', '.join(miss)}")
