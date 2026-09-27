#!/usr/bin/env python3
"""最终决策：VPSDance(AI专项) vs MetaCubeX 对比 + 媒体侧最优解"""
import subprocess
import re
import itertools

AI_PROBES = [
    # OpenAI
    "chat.openai.com", "api.openai.com", "chatgpt.com", "sora.com", "oaistatic.com", "platform.openai.com",
    # Anthropic
    "api.anthropic.com", "claude.ai", "claude.com", "anthropic.com", "console.anthropic.com",
    # Google
    "gemini.google.com", "ai.google.dev", "makersuite.google.com", "bard.google.com", "aistudio.google.com",
    # Microsoft
    "copilot.microsoft.com", "api.githubcopilot.com", "githubcopilot.com",
    # 其他热门
    "perplexity.ai", "poe.com", "midjourney.com", "huggingface.co", "character.ai",
    "x.ai", "groq.com", "civitai.com", "cohere.ai", "replicate.com", "stability.ai",
    "runwayml.com", "cursor.com", "cursor.sh", "deepseek.com", "openrouter.ai",
    "together.xyz", "elevenlabs.io", "suno.com", "leonardo.ai", "v0.dev", "bolt.new",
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
    "music.apple.com", "tv.apple.com", "dazn.com", "viu.com", "abema.tv", "bilibili.tv",
]


def fetch(url, timeout=45):
    try:
        r = subprocess.run(["curl", "-s", "--max-time", str(timeout), url],
                           capture_output=True, timeout=timeout + 10)
        return r.stdout.decode("utf-8", "ignore")
    except Exception:
        return ""


def parse(text):
    doms, kws = set(), []
    for line in text.split("\n"):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        m = re.match(r"^-\s+(.+)$", s)
        body = (m.group(1) if m else s).strip().strip("'\"")
        m = re.match(r"^(DOMAIN|DOMAIN-SUFFIX|HOST|HOST-SUFFIX),([^,\s]+)", body, re.I)
        if m:
            doms.add(m.group(2).strip().lower()); continue
        m = re.match(r"^(DOMAIN-KEYWORD|HOST-KEYWORD),([^,\s]+)", body, re.I)
        if m:
            kws.append(m.group(2).strip().lower()); continue
        m = re.match(r"^\+\.(.+)$", body)
        if m:
            doms.add(m.group(1).strip().lower()); continue
        if re.match(r"^[a-z0-9][a-z0-9._-]*\.[a-z]{2,}$", body, re.I):
            doms.add(body.lower())
    return doms, kws


def hit(p, doms, kws):
    p = p.lower()
    if p in doms:
        return True
    parts = p.split(".")
    for i in range(len(parts) - 1):
        if ".".join(parts[i:]) in doms:
            return True
    return any(k in p for k in kws)


def score(probes, doms, kws):
    h = [p for p in probes if hit(p, doms, kws)]
    return len(h), [p for p in probes if p not in h]


META = "https://raw.githubusercontent.com/MetaCubeX/meta-rules-dat/meta/geo"
BM7 = "https://raw.githubusercontent.com/blackmatrix7/ios_rule_script/master/rule"
VPS = "https://raw.githubusercontent.com/VPSDance/ai-proxy-rules/main/rules"
LOY = "https://raw.githubusercontent.com/Loyalsoldier/surge-rules/release"

CAND = {
    "VPSDance global(AI)": f"{VPS}/clash/global.yaml",
    "VPSDance all(AI)": f"{VPS}/clash/all.yaml",
    "MetaCubeX category-ai-!cn": f"{META}/geosite/category-ai-!cn.yaml",
    "Loyalsoldier proxy": f"{LOY}/proxy.txt",
    "bm7 GlobalMedia+AI5": None,  # 占位，下面单独合并
}

print("下载…")
data = {}
for name, url in CAND.items():
    if not url:
        continue
    d, k = parse(fetch(url))
    data[name] = (d, k)
    n, _ = score(AI_PROBES, d, k)
    print(f"  {name:<30} {len(d):>6} 域名 → AI 覆盖 {n}/{len(AI_PROBES)}")

# bm7 合并（AI 5 件套）
bm7_ai = ["Clash/OpenAI/OpenAI.yaml", "Clash/Claude/Claude.yaml", "Clash/Gemini/Gemini.yaml",
          "Clash/Copilot/Copilot.yaml", "Clash/Anthropic/Anthropic.yaml", "Clash/BardAI/BardAI.yaml"]
d_all, k_all = set(), []
for p in bm7_ai:
    d, k = parse(fetch(f"{BM7}/{p}"))
    d_all |= d; k_all += k
data["bm7 AI六件套"] = (d_all, k_all)
n, _ = score(AI_PROBES, d_all, k_all)
print(f"  {'bm7 AI六件套':<30} {len(d_all):>6} 域名 → AI 覆盖 {n}/{len(AI_PROBES)}")

print()
print("=" * 100)
print("【AI 最终对比】" + f"（{len(AI_PROBES)} 个探针）")
print("=" * 100)
rows = []
for name, (d, k) in data.items():
    n, miss = score(AI_PROBES, d, k)
    rows.append((n, name, miss))
rows.sort(reverse=True)
for n, name, miss in rows:
    pct = n / len(AI_PROBES) * 100
    print(f"  {name:<30} {n:>2}/{len(AI_PROBES)} {pct:>5.1f}% {'█'*int(pct/3.4)}")
    if miss:
        print(f"      缺: {', '.join(miss[:10])}{' …' if len(miss)>10 else ''}")

# VPSDance + MetaCubeX 并集
vd, vk = data["VPSDance all(AI)"]
md, mk = data["MetaCubeX category-ai-!cn"]
ud, uk = vd | md, vk + mk
n_u, miss_u = score(AI_PROBES, ud, uk)
print(f"\n  【并集】VPSDance all + MetaCubeX = {n_u}/{len(AI_PROBES)} ({n_u/len(AI_PROBES)*100:.1f}%)")
print(f"      缺: {', '.join(miss_u) if miss_u else '（全覆盖）'}")

print()
print("=" * 100)
print(f"【媒体对比】（{len(MEDIA_PROBES)} 个探针）")
print("=" * 100)
MEDIA_CAND = {
    "VPSDance media": f"{VPS}/clash/media.yaml",
    "MetaCubeX category-entertainment": f"{META}/geosite/category-entertainment.yaml",
    "bm7 GlobalMedia_Domain": f"{BM7}/Clash/GlobalMedia/GlobalMedia_Domain.yaml",
}
mdata = {}
for name, url in MEDIA_CAND.items():
    d, k = parse(fetch(url))
    mdata[name] = (d, k)
    n, _ = score(MEDIA_PROBES, d, k)
    print(f"  {name:<34} {len(d):>6} 域名 → {n}/{len(MEDIA_PROBES)}")

mrows = []
for name, (d, k) in mdata.items():
    n, miss = score(MEDIA_PROBES, d, k)
    mrows.append((n, name, miss))
mrows.sort(reverse=True)
print()
for n, name, miss in mrows:
    pct = n / len(MEDIA_PROBES) * 100
    print(f"  {name:<34} {n:>2}/{len(MEDIA_PROBES)} {pct:>5.1f}% {'█'*int(pct/3.4)}")
    if miss:
        print(f"      缺: {', '.join(miss[:10])}{' …' if len(miss)>10 else ''}")

# 媒体并集
me = mdata["MetaCubeX category-entertainment"]
gm = mdata["bm7 GlobalMedia_Domain"]
um = (me[0] | gm[0], me[1] + gm[1])
n_m, miss_m = score(MEDIA_PROBES, um[0], um[1])
print(f"\n  【并集】MetaCubeX + bm7 GlobalMedia = {n_m}/{len(MEDIA_PROBES)} ({n_m/len(MEDIA_PROBES)*100:.1f}%)")
print(f"      缺: {', '.join(miss_m) if miss_m else '（全覆盖）'}")
