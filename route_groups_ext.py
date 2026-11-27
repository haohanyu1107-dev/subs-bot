# 分流规则组扩充配置（2026-10-25）
# 设计原则：**不新造规则**，全部引用社区现成规则集。
#   blackmatrix7/ios_rule_script (28k★)  → Surge / Loon / QX / Clash
#   lonecale/Rules (47★)                → Egern（71 个原生类目，blackmatrix7 无 Egern 格式）
#   MetaCubeX/meta-rules-dat (5.4k★)     → sing-box / Clash geo 类
#   Repcz/EgernRules (119★)              → Egern 通用类（ChinaMax/GlobalMedia 等）
# 每个 URL 都已实测 200（详见记忆 VPS.md 的验证记录）。

BM7 = "https://raw.githubusercontent.com/blackmatrix7/ios_rule_script/master/rule"
LONE = "https://raw.githubusercontent.com/lonecale/Rules/main/Egern/Rules"

# 新增类目定义：(key, 显示名, 策略组名, blackmatrix7 目录名, Egern 文件名)
# 策略组名 = 输出配置里会生成的 proxy-group 名，必须与规则引用逐字一致
NEW_ROUTE_GROUPS = {
    "netflix": {
        "label": "🎥 Netflix", "policy": "🎥 Netflix",
        "bm7": "Netflix", "egern": f"{LONE}/Netflix.yaml",
    },
    "youtube": {
        "label": "📹 YouTube", "policy": "📹 YouTube",
        "bm7": "YouTube", "egern": f"{LONE}/YouTube.yaml",
    },
    "disney": {
        "label": "🏰 Disney+", "policy": "🏰 Disney+",
        "bm7": "Disney", "egern": f"{LONE}/Disney.yaml",
    },
    "spotify": {
        "label": "🎵 Spotify", "policy": "🎵 Spotify",
        "bm7": "Spotify", "egern": f"{LONE}/Spotify.yaml",
    },
    "bilibili": {
        "label": "📺 哔哩哔哩", "policy": "📺 哔哩哔哩",
        "bm7": "BiliBili", "egern": f"{LONE}/Bilibili.yaml",
    },
    "steam": {
        "label": "🎮 Steam", "policy": "🎮 游戏平台",
        "bm7": "Steam", "egern": f"{LONE}/Steam.yaml",
    },
    "epic": {
        "label": "🎮 Epic", "policy": "🎮 游戏平台",
        "bm7": "Epic", "egern": f"{LONE}/Epic.yaml",
    },
    "microsoft": {
        "label": "Ⓜ️ 微软服务", "policy": "Ⓜ️ 微软服务",
        "bm7": "Microsoft", "egern": f"{LONE}/Microsoft.yaml",
    },
    "apple": {
        "label": "🍎 苹果服务", "policy": "🍎 苹果服务",
        "bm7": "Apple", "egern": f"{LONE}/Apple.yaml",
    },
    "paypal": {
        "label": "💳 PayPal", "policy": "💳 PayPal",
        "bm7": "PayPal", "egern": f"{LONE}/PayPal.yaml",
    },
    "tiktok": {
        "label": "🎬 TikTok", "policy": "🎬 TikTok",
        "bm7": "TikTok", "egern": f"{LONE}/TikTok.yaml",
    },
    "openai": {
        "label": "🤖 OpenAI", "policy": "🤖 AI 服务",
        "bm7": "OpenAI", "egern": f"{LONE}/OpenAI.yaml",
    },
}
