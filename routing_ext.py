"""分流规则 —— @haohan_chatBot 扩展模块

设计原则与 adblock_ext 一致：不改动原有渲染逻辑，只做「后处理」——
在最终生成的配置里插入远程规则集引用 + 策略组。

规则源（经 GitHub 高星项目横向对比后选定，对比脚本见 tests/）：

  AI 服务  → VPSDance/ai-proxy-rules（448★，每日更新）
             专做 AI 分流，合并 v2fly / blackmatrix7 等上游并去重补全。
             实测 41 个 AI 探针覆盖率 100%（MetaCubeX 73% / bm7 34%）。
             覆盖 Clash · sing-box · Surge · Loon · QX · Stash · Egern · Shadowrocket 八种格式。
  Telegram → MetaCubeX/meta-rules-dat（5204★，mihomo 官方规则数据）
  CN 域名  → MetaCubeX geosite:cn
  私有网段 → MetaCubeX geoip:private
  国外媒体 → MetaCubeX geosite:category-entertainment（2123 条，实测 93.5%）

⚠️ 只有「配置文件型」输出能注入；base64（小火箭 / V2Ray）是节点列表，无法注入。
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

# 2026-10-25：YAML 走 convert 的 libyaml 加速版（纯 Python 处理 460KB
# 配置要 1.8s，C 实现 0.27s）。无 libyaml 时自动回退，不影响功能。
from convert import yaml_dump, yaml_load  # noqa: E402

# ── 规则源 ──
VPS_BASE = "https://raw.githubusercontent.com/VPSDance/ai-proxy-rules/main/rules"
# Egern 原生规则集（blackmatrix7 的自动转换，每日 UTC 0:30 更新）
EGERN_BASE = "https://raw.githubusercontent.com/Repcz/EgernRules/X/Rules"
BM7_BASE = "https://raw.githubusercontent.com/blackmatrix7/ios_rule_script/master/rule"
META_BASE = "https://raw.githubusercontent.com/MetaCubeX/meta-rules-dat/meta/geo"
# sing-box 的 .json 在 sing 分支（meta 分支只有 .yaml）
SING_BASE = "https://raw.githubusercontent.com/MetaCubeX/meta-rules-dat/sing/geo"
GEOSITE = "https://raw.githubusercontent.com/MetaCubeX/meta-rules-dat/sing/geo/geosite"

# 本机规则集代理（国内客户端可直连，避免 GitHub 超时）。
# 由 nginx 的 /rules/ 路由提供，指向 Node 版 bot 的规则集缓存服务。
#
# 2026-10-25 修复：以前默认值是 "https://example.com" 占位符 ——
# 一旦 .env 丢失或变量名写错，生成的配置里所有规则集 URL 会静默指向
# example.com（返回 404 HTML），客户端拉不到规则 → 分流全部失效，
# 而表面上配置能导入、能连，极难排查。
# 现在改为：**必须显式配置**，未配置或仍是占位符时直接走上游 GitHub 地址
# （能通就行，不通也至少是真实规则地址而不是 example.com）。
_PLACEHOLDER_HOSTS = {"example.com", "example.org", "localhost", "127.0.0.1:1"}
_route_proxy_raw = (os.environ.get("ROUTE_PROXY") or "").strip().rstrip("/")


def _is_placeholder(url: str) -> bool:
    """判断是不是占位符/明显无效的地址。"""
    if not url:
        return True
    try:
        from urllib.parse import urlparse
        host = (urlparse(url).hostname or "").lower()
    except Exception:  # noqa: BLE001
        return True
    return (not host) or host in _PLACEHOLDER_HOSTS or host.endswith(".example.com")


ROUTE_PROXY = "" if _is_placeholder(_route_proxy_raw) else _route_proxy_raw
if _route_proxy_raw and not ROUTE_PROXY:
    import logging as _logging
    _logging.getLogger("subs-bot").warning(
        "ROUTE_PROXY=%r 是占位符/无效地址，已忽略并改为直连上游 GitHub。"
        " 如需走本机代理，请配置真实域名（例: ROUTE_PROXY=https://your.domain）",
        _route_proxy_raw,
    )

# 2026-10-25：扩充的流媒体/游戏/大厂分流组（全部引用社区现成规则集，见 route_groups_ext.py）
from route_groups_ext import BM7, LONE, NEW_ROUTE_GROUPS  # noqa: E402

# 策略组名（必须与注入的 proxy-groups 名称逐字一致，否则内核报 proxy not found 拒绝加载）
RG_AI = "🤖 AI 服务"
RG_MEDIA = "🌍 国外媒体"
RG_TG = "📲 Telegram"
# 新增组用到的全部策略组名（去重保序）
_NEW_POLICIES = []
for _g in NEW_ROUTE_GROUPS.values():
    if _g["policy"] not in _NEW_POLICIES:
        _NEW_POLICIES.append(_g["policy"])
ROUTE_GROUP_NAMES = []
for _p in [RG_AI, RG_MEDIA, RG_TG] + _NEW_POLICIES:
    if _p not in ROUTE_GROUP_NAMES:
        ROUTE_GROUP_NAMES.append(_p)

# ── 策略组三层结构用的地区表 ──
# 地区中文名（用于「🇭🇰 香港节点」这种组名）
REGION_CN = {
    "HK": "香港", "MO": "澳门", "TW": "台湾", "JP": "日本", "SG": "狮城", "US": "美国",
    "KR": "韩国", "CN": "国内", "MY": "马来西亚", "TH": "泰国", "VN": "越南",
    "PH": "菲律宾", "ID": "印尼", "IN": "印度", "AE": "迪拜", "TR": "土耳其",
    "DE": "德国", "GB": "英国", "FR": "法国", "NL": "荷兰", "IT": "意大利",
    "ES": "西班牙", "BR": "巴西", "AR": "阿根廷", "CA": "加拿大", "AU": "澳洲",
    "RU": "俄罗斯", "UA": "乌克兰", "PL": "波兰", "SE": "瑞典", "CH": "瑞士",
    "NZ": "新西兰", "MX": "墨西哥", "ZA": "南非", "IL": "以色列", "EG": "埃及",
    "CL": "智利", "IE": "爱尔兰", "FI": "芬兰", "NO": "挪威", "DK": "丹麦",
    "PT": "葡萄牙", "AT": "奥地利", "CZ": "捷克", "RO": "罗马尼亚", "GR": "希腊",
    "KH": "柬埔寨", "PK": "巴基斯坦", "BD": "孟加拉", "NP": "尼泊尔", "KZ": "哈萨克",
    "GE": "格鲁吉亚", "HU": "匈牙利", "SA": "沙特",
}
# 国旗 emoji → 地区码（与 Node 侧一致）
REGION_FLAG = {
    "HK": "🇭🇰", "MO": "🇲🇴", "TW": "🇹🇼", "JP": "🇯🇵", "SG": "🇸🇬", "US": "🇺🇸",
    "KR": "🇰🇷", "CN": "🇨🇳", "MY": "🇲🇾", "TH": "🇹🇭", "VN": "🇻🇳", "PH": "🇵🇭",
    "ID": "🇮🇩", "IN": "🇮🇳", "AE": "🇦🇪", "TR": "🇹🇷", "DE": "🇩🇪", "GB": "🇬🇧",
    "FR": "🇫🇷", "NL": "🇳🇱", "IT": "🇮🇹", "ES": "🇪🇸", "BR": "🇧🇷", "AR": "🇦🇷",
    "CA": "🇨🇦", "AU": "🇦🇺", "RU": "🇷🇺", "UA": "🇺🇦", "PL": "🇵🇱", "SE": "🇸🇪",
    "CH": "🇨🇭", "NZ": "🇳🇿", "MX": "🇲🇽", "ZA": "🇿🇦", "IL": "🇮🇱", "EG": "🇪🇬",
    "CL": "🇨🇱", "IE": "🇮🇪", "FI": "🇫🇮", "NO": "🇳🇴", "DK": "🇩🇰", "PT": "🇵🇹",
    "AT": "🇦🇹", "CZ": "🇨🇿", "RO": "🇷🇴", "GR": "🇬🇷", "KH": "🇰🇭", "PK": "🇵🇰",
    "BD": "🇧🇩", "NP": "🇳🇵", "KZ": "🇰🇿", "GE": "🇬🇪", "HU": "🇭🇺", "SA": "🇸🇦",
}
# ⚠️ OpenAI / Claude 屏蔽的地区 —— AI 策略组必须排除，否则选中会报「地区不支持」
AI_BLOCKED_REGIONS = ["HK", "CN", "MO", "RU", "IR", "KP", "CU", "SY", "VE", "BY", "MM", "SD"]
# 地区组上限（按节点数降序取前 N）
REGION_GROUP_MAX = 8

# 地区关键词（与 Node 侧同源，用于从节点名识别地区）
_REGION_WORDS = [
    ("HK", ["香港", "港岛", "hong kong", "hongkong", "hk"]),
    ("MO", ["澳门", "macau", "mo"]),
    ("TW", ["台湾", "台灣", "台北", "新北", "彰化", "高雄", "taiwan", "tw"]),
    ("JP", ["日本", "东京", "東京", "大阪", "埼玉", "名古屋", "横滨", "japan", "tokyo", "osaka", "jp"]),
    ("SG", ["新加坡", "狮城", "singapore", "sg"]),
    ("US", ["美国", "美國", "洛杉矶", "圣何塞", "西雅图", "凤凰城", "芝加哥", "纽约",
            "达拉斯", "费城", "波特兰", "硅谷", "阿什本", "华盛顿", "united states",
            "los angeles", "san jose", "seattle", "chicago", "new york", "dallas",
            "phoenix", "ashburn", "washington", "silicon", "usa", "us"]),
    ("KR", ["韩国", "韓國", "首尔", "首爾", "korea", "seoul", "kr"]),
    ("MY", ["马来西亚", "馬來西亞", "吉隆坡", "malaysia", "kl"]),
    ("TH", ["泰国", "泰國", "曼谷", "thailand", "bangkok", "th"]),
    ("VN", ["越南", "胡志明", "vietnam", "vn"]),
    ("PH", ["菲律宾", "菲律賓", "马尼拉", "philippines", "manila", "ph"]),
    ("ID", ["印尼", "印度尼西亚", "雅加达", "indonesia", "jakarta"]),
    ("IN", ["印度", "孟买", "india", "mumbai"]),
    ("AE", ["迪拜", "阿联酋", "dubai", "uae", "ae"]),
    ("DE", ["德国", "德國", "法兰克福", "法蘭克福", "germany", "frankfurt", "de"]),
    ("GB", ["英国", "英國", "伦敦", "倫敦", "united kingdom", "london", "uk", "gb"]),
    ("IT", ["意大利", "義大利", "italy", "milan", "米兰"]),
    ("ES", ["西班牙", "马德里", "spain", "madrid"]),
    ("AR", ["阿根廷", "argentina"]),
    ("AU", ["澳大利亚", "澳洲", "悉尼", "墨尔本", "australia", "sydney", "melbourne", "au"]),
    ("RU", ["俄罗斯", "俄羅斯", "莫斯科", "russia", "moscow", "ru"]),
    ("UA", ["乌克兰", "烏克蘭", "ukraine"]),
    ("CN", ["中国", "中國", "回国", "回國", "中转", "china", "cn", "北京", "上海", "广州",
            "深圳", "杭州", "成都", "重庆", "南京", "武汉", "西安", "长沙", "厦门", "福州",
            "东莞", "宁波", "苏州", "天津", "青岛", "沈阳", "大连", "合肥", "郑州", "昆明",
            "贵阳", "南宁", "海口", "兰州", "太原", "济南", "南昌", "长春", "哈尔滨",
            "电信", "联通", "移动", "铁通", "教育网"]),
    ("NZ", ["新西兰", "新西蘭", "惠灵顿", "new zealand", "wellington", "nz"]),
    ("CA", ["加拿大", "温哥华", "多伦多", "canada", "vancouver", "toronto", "ca"]),
    ("FR", ["法国", "法國", "巴黎", "france", "paris", "fr"]),
    ("NL", ["荷兰", "荷蘭", "阿姆斯特丹", "netherlands", "amsterdam", "nl"]),
    ("BR", ["巴西", "圣保罗", "brazil", "saopaulo", "br"]),
    ("TR", ["土耳其", "伊斯坦布尔", "turkey", "istanbul", "tr"]),
]
# 国旗 emoji（区域指示符对）→ 两位地区码
_FLAG_PAIR = re.compile(r"[\U0001F1E6-\U0001F1FF]{2}")


def _flag_key(name: str) -> str:
    """从国旗 emoji 提取地区码。"""
    m = _FLAG_PAIR.search(name or "")
    if not m:
        return ""
    code = "".join(chr(ord(c) - 0x1F1E6 + 65) for c in m.group(0))
    return code if code in REGION_FLAG else ""


def region_of(name: str) -> str:
    """从节点名识别地区码（国旗 emoji 优先，其次中英文关键词）。"""
    s = str(name or "")
    k = _flag_key(s)
    if k:
        return k
    low = s.lower()
    for key, words in _REGION_WORDS:
        for w in words:
            if re.search(r"[\u4e00-\u9fff]", w):
                if w in s:
                    return key
            else:
                if re.search(r"\b" + re.escape(w) + r"\b", low):
                    return key
    return ""


def build_region_groups(names: list) -> list:
    """按地区归类节点 → [{key, cn, flag, nodes}]（节点数降序，最多 REGION_GROUP_MAX 个）。"""
    buckets: dict = {}
    for n in names:
        k = region_of(n) or "XX"
        buckets.setdefault(k, []).append(n)
    out = [{"key": k, "cn": REGION_CN.get(k, k), "flag": REGION_FLAG.get(k, "🌐"), "nodes": v}
           for k, v in buckets.items() if k != "XX"]
    out.sort(key=lambda g: -len(g["nodes"]))
    return out[:REGION_GROUP_MAX]

# 注入顺序 = 规则优先级（Clash 与 sing-box 均按顺序匹配）
# 2026-10-25 扩充：新增 12 个细分类目（流媒体/游戏/大厂），
# 全部放在 media 之前 —— 否则会被「国外媒体」兜底先抓走，细分组形同虚设。
# cn-ai 放最前：中国 AI 服务直连，不被「AI 服务」误抓；
# ai 在 media 之前：AI 域名优先归到 AI 组；
# cn 在 media 之前：国内站点直连，不被「国外媒体」误抓。
ROUTE_ORDER = [
    "private", "cn-ai", "ai",
    # 细分（必须在 media 之前）
    "netflix", "youtube", "disney", "spotify", "bilibili",
    "steam", "epic", "microsoft", "apple", "paypal", "tiktok", "openai",
    "cn", "media", "telegram",
]

#   upstream: 上游文件名（按格式）
#   policy:   命中后投向哪个出口
#   behavior: Clash rule-provider 的 behavior
ROUTE_GROUPS: dict[str, dict[str, Any]] = {
    "private": {
        "label": "私有网段", "policy": "DIRECT", "behavior": "ipcidr",
        "upstream": {"clash": f"{META_BASE}/geoip/private.yaml", "singbox": f"{SING_BASE}/geoip/private.json",
                     "surge": f"{BM7_BASE}/Surge/Lan/Lan.list", "loon": f"{BM7_BASE}/Loon/Lan/Lan.list",
                     "qx": f"{BM7_BASE}/QuantumultX/Lan/Lan.list",
                     "egern": f"{EGERN_BASE}/Lan/Lan.yaml"},
    },
    "cn-ai": {
        "label": "国产 AI 直连", "policy": "DIRECT", "behavior": "classical",
        "upstream": {"clash": f"{VPS_BASE}/clash/cn.yaml", "singbox": f"{VPS_BASE}/sing-box/cn.json",
                     "surge": f"{VPS_BASE}/surge/cn.list", "loon": f"{VPS_BASE}/loon/cn.list",
                     "qx": f"{VPS_BASE}/quantumult-x/cn.list",
                     "egern": f"{VPS_BASE}/egern/cn.yaml"},
    },
    "ai": {
        "label": "AI 服务", "policy": RG_AI, "behavior": "classical",
        "upstream": {"clash": f"{VPS_BASE}/clash/all.yaml", "singbox": f"{VPS_BASE}/sing-box/all.json",
                     "surge": f"{VPS_BASE}/surge/all.list", "loon": f"{VPS_BASE}/loon/all.list",
                     "qx": f"{VPS_BASE}/quantumult-x/all.list",
                     "egern": f"{VPS_BASE}/egern/all.yaml"},
    },
    "cn": {
        "label": "国内域名", "policy": "DIRECT", "behavior": "domain",
        "upstream": {"clash": f"{META_BASE}/geosite/cn.yaml", "singbox": f"{SING_BASE}/geosite/cn.json",
                     "surge": "https://raw.githubusercontent.com/Loyalsoldier/surge-rules/release/direct.txt",
                     "loon": "https://raw.githubusercontent.com/Loyalsoldier/surge-rules/release/direct.txt",
                     "qx": "https://raw.githubusercontent.com/Loyalsoldier/surge-rules/release/direct.txt",
                     "egern": f"{EGERN_BASE}/ChinaMax/ChinaMax_Domain.yaml"},
    },
    "media": {
        "label": "国外媒体", "policy": RG_MEDIA, "behavior": "domain",
        "upstream": {"clash": f"{META_BASE}/geosite/category-entertainment.yaml",
                     "singbox": f"{SING_BASE}/geosite/category-entertainment.json",
                     "surge": "https://raw.githubusercontent.com/blackmatrix7/ios_rule_script/master/rule/Surge/GlobalMedia/GlobalMedia.list",
                     "loon": "https://raw.githubusercontent.com/blackmatrix7/ios_rule_script/master/rule/Loon/GlobalMedia/GlobalMedia.list",
                     "qx": "https://raw.githubusercontent.com/blackmatrix7/ios_rule_script/master/rule/QuantumultX/GlobalMedia/GlobalMedia.list",
                     "egern": f"{EGERN_BASE}/GlobalMedia/GlobalMedia_Domain.yaml"},
    },
    "telegram": {
        "label": "Telegram", "policy": RG_TG, "behavior": "domain",
        "upstream": {"clash": f"{META_BASE}/geosite/telegram.yaml", "singbox": f"{SING_BASE}/geosite/telegram.json",
                     "surge": "https://raw.githubusercontent.com/blackmatrix7/ios_rule_script/master/rule/Surge/Telegram/Telegram.list",
                     "loon": "https://raw.githubusercontent.com/blackmatrix7/ios_rule_script/master/rule/Loon/Telegram/Telegram.list",
                     "qx": "https://raw.githubusercontent.com/blackmatrix7/ios_rule_script/master/rule/QuantumultX/Telegram/Telegram.list",
                     "egern": f"{EGERN_BASE}/Telegram/Telegram.yaml"},
    },
    # ── 2026-10-25 扩充：流媒体 / 游戏 / 大厂（全部引用社区现成规则集）──
    "netflix": {
        "label": "🎥 Netflix", "policy": "🎥 Netflix", "behavior": "domain",
        "upstream": {
            "clash": f"{BM7}/Clash/Netflix/Netflix.yaml",
            "singbox": f"{GEOSITE}/netflix.json",
            "surge": f"{BM7}/Surge/Netflix/Netflix.list",
            "loon": f"{BM7}/Loon/Netflix/Netflix.list",
            "qx": f"{BM7}/QuantumultX/Netflix/Netflix.list",
            "egern": f"{LONE}/Netflix.yaml",
        },
    },
    "youtube": {
        "label": "📹 YouTube", "policy": "📹 YouTube", "behavior": "domain",
        "upstream": {
            "clash": f"{BM7}/Clash/YouTube/YouTube.yaml",
            "singbox": f"{GEOSITE}/youtube.json",
            "surge": f"{BM7}/Surge/YouTube/YouTube.list",
            "loon": f"{BM7}/Loon/YouTube/YouTube.list",
            "qx": f"{BM7}/QuantumultX/YouTube/YouTube.list",
            "egern": f"{LONE}/YouTube.yaml",
        },
    },
    "disney": {
        "label": "🏰 Disney+", "policy": "🏰 Disney+", "behavior": "domain",
        "upstream": {
            "clash": f"{BM7}/Clash/Disney/Disney.yaml",
            "singbox": f"{GEOSITE}/disney.json",
            "surge": f"{BM7}/Surge/Disney/Disney.list",
            "loon": f"{BM7}/Loon/Disney/Disney.list",
            "qx": f"{BM7}/QuantumultX/Disney/Disney.list",
            "egern": f"{LONE}/Disney.yaml",
        },
    },
    "spotify": {
        "label": "🎵 Spotify", "policy": "🎵 Spotify", "behavior": "domain",
        "upstream": {
            "clash": f"{BM7}/Clash/Spotify/Spotify.yaml",
            "singbox": f"{GEOSITE}/spotify.json",
            "surge": f"{BM7}/Surge/Spotify/Spotify.list",
            "loon": f"{BM7}/Loon/Spotify/Spotify.list",
            "qx": f"{BM7}/QuantumultX/Spotify/Spotify.list",
            "egern": f"{LONE}/Spotify.yaml",
        },
    },
    "bilibili": {
        "label": "📺 哔哩哔哩", "policy": "📺 哔哩哔哩", "behavior": "domain",
        "upstream": {
            "clash": f"{BM7}/Clash/BiliBili/BiliBili.yaml",
            "singbox": f"{GEOSITE}/bilibili.json",
            "surge": f"{BM7}/Surge/BiliBili/BiliBili.list",
            "loon": f"{BM7}/Loon/BiliBili/BiliBili.list",
            "qx": f"{BM7}/QuantumultX/BiliBili/BiliBili.list",
            "egern": f"{LONE}/Bilibili.yaml",
        },
    },
    "steam": {
        "label": "🎮 Steam", "policy": "🎮 游戏平台", "behavior": "domain",
        "upstream": {
            "clash": f"{BM7}/Clash/Steam/Steam.yaml",
            "singbox": f"{GEOSITE}/steam.json",
            "surge": f"{BM7}/Surge/Steam/Steam.list",
            "loon": f"{BM7}/Loon/Steam/Steam.list",
            "qx": f"{BM7}/QuantumultX/Steam/Steam.list",
            "egern": f"{LONE}/Steam.yaml",
        },
    },
    "epic": {
        "label": "🎮 Epic", "policy": "🎮 游戏平台", "behavior": "domain",
        "upstream": {
            "clash": f"{BM7}/Clash/Epic/Epic.yaml",
            "singbox": f"{GEOSITE}/epicgames.json",
            "surge": f"{BM7}/Surge/Epic/Epic.list",
            "loon": f"{BM7}/Loon/Epic/Epic.list",
            "qx": f"{BM7}/QuantumultX/Epic/Epic.list",
            "egern": f"{LONE}/Epic.yaml",
        },
    },
    "microsoft": {
        "label": "Ⓜ️ 微软服务", "policy": "Ⓜ️ 微软服务", "behavior": "domain",
        "upstream": {
            "clash": f"{BM7}/Clash/Microsoft/Microsoft.yaml",
            "singbox": f"{GEOSITE}/microsoft.json",
            "surge": f"{BM7}/Surge/Microsoft/Microsoft.list",
            "loon": f"{BM7}/Loon/Microsoft/Microsoft.list",
            "qx": f"{BM7}/QuantumultX/Microsoft/Microsoft.list",
            "egern": f"{LONE}/Microsoft.yaml",
        },
    },
    "apple": {
        "label": "🍎 苹果服务", "policy": "🍎 苹果服务", "behavior": "domain",
        "upstream": {
            "clash": f"{BM7}/Clash/Apple/Apple.yaml",
            "singbox": f"{GEOSITE}/apple.json",
            "surge": f"{BM7}/Surge/Apple/Apple.list",
            "loon": f"{BM7}/Loon/Apple/Apple.list",
            "qx": f"{BM7}/QuantumultX/Apple/Apple.list",
            "egern": f"{LONE}/Apple.yaml",
        },
    },
    "paypal": {
        "label": "💳 PayPal", "policy": "💳 PayPal", "behavior": "domain",
        "upstream": {
            "clash": f"{BM7}/Clash/PayPal/PayPal.yaml",
            "singbox": f"{GEOSITE}/paypal.json",
            "surge": f"{BM7}/Surge/PayPal/PayPal.list",
            "loon": f"{BM7}/Loon/PayPal/PayPal.list",
            "qx": f"{BM7}/QuantumultX/PayPal/PayPal.list",
            "egern": f"{LONE}/PayPal.yaml",
        },
    },
    "tiktok": {
        "label": "🎬 TikTok", "policy": "🎬 TikTok", "behavior": "domain",
        "upstream": {
            "clash": f"{BM7}/Clash/TikTok/TikTok.yaml",
            "singbox": f"{GEOSITE}/tiktok.json",
            "surge": f"{BM7}/Surge/TikTok/TikTok.list",
            "loon": f"{BM7}/Loon/TikTok/TikTok.list",
            "qx": f"{BM7}/QuantumultX/TikTok/TikTok.list",
            "egern": f"{LONE}/TikTok.yaml",
        },
    },
    "openai": {
        "label": "🤖 OpenAI", "policy": "🤖 AI 服务", "behavior": "domain",
        "upstream": {
            "clash": f"{BM7}/Clash/OpenAI/OpenAI.yaml",
            "singbox": f"{GEOSITE}/openai.json",
            "surge": f"{BM7}/Surge/OpenAI/OpenAI.list",
            "loon": f"{BM7}/Loon/OpenAI/OpenAI.list",
            "qx": f"{BM7}/QuantumultX/OpenAI/OpenAI.list",
            "egern": f"{LONE}/OpenAI.yaml",
        },
    },

}

# /rules/ 代理文件名（同时充当白名单键）
ROUTE_PROXY_FILES = {
    "private": {"clash": "route-private.yaml", "singbox": "route-private.json", "legacy": "route-private.list", "egern": "route-private.yaml"},
    "cn-ai": {"clash": "route-cn-ai.yaml", "singbox": "route-cn-ai.json", "legacy": "route-cn-ai.list", "egern": "route-cn-ai.yaml"},
    "ai": {"clash": "route-ai.yaml", "singbox": "route-ai.json", "legacy": "route-ai.list", "egern": "route-ai.yaml"},
    "cn": {"clash": "route-cn.yaml", "singbox": "route-cn.json", "legacy": "route-cn.list", "egern": "route-cn.yaml"},
    "media": {"clash": "route-media.yaml", "singbox": "route-media.json", "legacy": "route-media.list", "egern": "route-media.yaml"},
    "telegram": {"clash": "route-telegram.yaml", "singbox": "route-telegram.json", "legacy": "route-telegram.list", "egern": "route-telegram.yaml"},
}

# 2026-10-25：新增的 12 个细分类目自动登记本机代理文件名
# （命名规则与旧组一致：route-<key>.{yaml,json,list}，由 node 端 /rules/ 服务提供）
for _k in NEW_ROUTE_GROUPS:
    ROUTE_PROXY_FILES.setdefault(_k, {
        "clash": f"route-{_k}.yaml",
        "singbox": f"route-{_k}.json",
        "legacy": f"route-{_k}.list",
        "egern": f"route-{_k}.yaml",
    })

# Surfboard 与 Surge 同语法（[Rule] / RULE-SET），此前漏登记导致它拿不到分流规则
ROUTE_KINDS = {"clash", "surge", "qx", "singbox", "loon", "egern", "surfboard"}


def route_supported(kind: str) -> bool:
    return (kind or "").lower() in ROUTE_KINDS


def route_upstream(group: str, kind: str) -> str:
    """上游真实地址（回源 / 排障用）。"""
    g = ROUTE_GROUPS.get(group)
    if not g:
        return ""
    return (g.get("upstream") or {}).get(kind, "")


def route_rule_url(group: str, kind: str) -> str:
    """规则集地址：默认走本机 /rules/（国内可达），未配置时回退上游。"""
    files = ROUTE_PROXY_FILES.get(group)
    if not files or kind not in ROUTE_KINDS:
        return ""
    if not ROUTE_PROXY:
        return route_upstream(group, kind)
    name = files.get(kind) or files["legacy"]
    return f"{ROUTE_PROXY.rstrip('/')}/rules/{kind}/{name}"


def _host_of(url: str) -> str:
    try:
        from urllib.parse import urlparse
        return urlparse(url).hostname or ""
    except Exception:  # noqa: BLE001
        return ""


# ── 注入：Clash 系 ──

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


def _inject_clash(body: str) -> str:
    try:
        data = yaml_load(body)
    except Exception:  # noqa: BLE001
        return body
    if not isinstance(data, dict) or "proxies" not in data:
        return body

    # 1) 策略组：三层结构（主控 → 地区 → 用途）
    #    地区组按节点名自动识别；AI 组排除被 OpenAI 屏蔽的地区（香港等）。
    groups = data.get("proxy-groups")
    if not isinstance(groups, list):
        groups = []
        data["proxy-groups"] = groups
    existing = {g.get("name") for g in groups if isinstance(g, dict)}

    proxies = data.get("proxies") or []
    node_names = [str(p.get("name")) for p in proxies
                  if isinstance(p, dict) and p.get("name")
                  and not is_placeholder_node(p.get("name"))]
    region_groups = build_region_groups(node_names)
    has_rg = bool(region_groups)

    def reg_name(g):
        return f"{g['flag']} {g['cn']}节点"

    # 2026-12-22: Sub-Store 引擎只吐 proxies 不带 proxy-groups，补齐主控组/自动选择组，
    # 否则下方用途组引用「🚀 节点选择」「♻️ 自动选择」指向不存在的组，内核拒载整份配置。
    if "🚀 节点选择" not in existing:
        groups.insert(0, {"name": "🚀 节点选择", "type": "select",
                          "proxies": (node_names + ["♻️ 自动选择", "DIRECT"]) if node_names else ["DIRECT"]})
        existing.add("🚀 节点选择")
    if "♻️ 自动选择" not in existing:
        groups.append({"name": "♻️ 自动选择", "type": "url-test",
                       "url": "http://www.gstatic.com/generate_204",
                       "interval": 300, "tolerance": 50,
                       "proxies": node_names or ["DIRECT"]})
        existing.add("♻️ 自动选择")

    # 主控组：补上地区组入口（不重建，避免覆盖用户自定义）
    main = next((g for g in groups if isinstance(g, dict) and g.get("name") == "🚀 节点选择"), None)
    if isinstance(main, dict) and has_rg:
        mp = main.get("proxies")
        if isinstance(mp, list):
            extras = []
            if "⚡ 延迟最低" not in mp:
                extras.append("⚡ 延迟最低")
            extras += [reg_name(g) for g in region_groups if reg_name(g) not in mp]
            for e in extras:
                mp.insert(max(len(mp) - 1, 0), e)      # 插到 DIRECT 之前

    # 延迟最低组
    if has_rg and "⚡ 延迟最低" not in existing:
        groups.append({"name": "⚡ 延迟最低", "type": "url-test",
                       "url": "http://www.gstatic.com/generate_204",
                       "interval": 120, "tolerance": 30, "proxies": node_names})

    # 地区组
    for g in region_groups:
        nm = reg_name(g)
        if nm in existing:
            continue
        groups.append({"name": nm, "type": "url-test",
                       "url": "http://www.gstatic.com/generate_204",
                       "interval": 300, "tolerance": 50, "proxies": g["nodes"]})

    # 用途组（AI 排除受限地区）
    refs = ["🚀 节点选择", "♻️ 自动选择"] + (["⚡ 延迟最低"] if has_rg else [])
    ai_refs = refs + [reg_name(g) for g in region_groups if g["key"] not in AI_BLOCKED_REGIONS] + ["DIRECT"]
    other_refs = refs + [reg_name(g) for g in region_groups] + ["DIRECT"]
    for gn in ROUTE_GROUP_NAMES:
        if gn in existing:
            continue
        groups.append({
            "name": gn,
            "type": "select",
            "proxies": ai_refs if gn == RG_AI else (other_refs if has_rg else refs + ["DIRECT"]),
        })

    # 2) rule-providers
    providers = data.get("rule-providers")
    if not isinstance(providers, dict):
        providers = {}
        data["rule-providers"] = providers
    host = _host_of(route_rule_url("cn", "clash"))
    for key in ROUTE_ORDER:
        g = ROUTE_GROUPS[key]
        url = route_rule_url(key, "clash")
        if not url:
            continue
        providers[f"route-{key}"] = {
            "type": "http",
            "behavior": g["behavior"],
            "format": "yaml",
            "url": url,
            "path": f"./ruleset/route-{key}.yaml",
            "interval": 86400,
        }

    # 3) rules：分流规则插到最前
    #    规则集自身走直连 —— mihomo 拉 rule-provider 时会套用规则表，
    #    命中 MATCH 就走代理（浪费流量，代理不通时还会拉不到规则）。
    injected: list[str] = []
    if host:
        injected.append(f"DOMAIN,{host},{_sub_host_policy(data)}")
    for key in ROUTE_ORDER:
        g = ROUTE_GROUPS[key]
        injected.append(f"RULE-SET,route-{key},{g['policy']}")
    rules = data.get("rules")
    if not isinstance(rules, list):
        rules = []
    data["rules"] = injected + [r for r in rules if r not in injected]

    # rule-providers 必须排在 rules 之前（部分内核对此敏感）
    ordered: dict[str, Any] = {}
    for k in ("mixed-port", "port", "socks-port", "allow-lan", "mode", "log-level",
              "dns", "proxies", "proxy-groups", "proxy-providers", "rule-providers", "rules"):
        if k in data:
            ordered[k] = data.pop(k)
    ordered.update(data)
    try:
        # 2026-10-25：hardened dump，防止 proxies 里 Reality short-id 被当 float
        from convert import yaml_dump_hardened
        return yaml_dump_hardened(ordered)
    except Exception:  # noqa: BLE001
        return body


# ── 注入：sing-box ──
def _inject_singbox(body: str) -> str:
    try:
        data = json.loads(body)
    except Exception:  # noqa: BLE001
        return body
    if not isinstance(data, dict):
        return body

    # 1) 策略组（selector 出站）
    outbounds = data.get("outbounds")
    if not isinstance(outbounds, list):
        outbounds = []
        data["outbounds"] = outbounds
    tags = {o.get("tag") for o in outbounds if isinstance(o, dict)}
    # 节点出站（排除内建与策略组）
    builtin = {"proxy", "auto", "direct", "block", "dns-out", "mixed-in",
               "🚀 节点选择", "♻️ 自动选择", "⚡ 延迟最低", "🐟 漏网之鱼", *ROUTE_GROUP_NAMES}
    node_tags = [o.get("tag") for o in outbounds
                 if isinstance(o, dict) and o.get("tag") and o["tag"] not in builtin
                 and not is_placeholder_node(o["tag"])]

    region_groups = build_region_groups(node_tags)
    has_rg = bool(region_groups)

    def reg_name(g):
        return f"{g['flag']} {g['cn']}节点"

    if has_rg and "⚡ 延迟最低" not in tags:
        outbounds.append({"type": "urltest", "tag": "⚡ 延迟最低", "outbounds": node_tags,
                          "url": "http://www.gstatic.com/generate_204", "interval": "2m", "tolerance": 30})
    for g in region_groups:
        if reg_name(g) in tags:
            continue
        outbounds.append({"type": "urltest", "tag": reg_name(g), "outbounds": g["nodes"],
                          "url": "http://www.gstatic.com/generate_204", "interval": "5m", "tolerance": 50})

    refs = ["proxy"] + (["⚡ 延迟最低"] if has_rg else [])
    ai_refs = refs + [reg_name(g) for g in region_groups if g["key"] not in AI_BLOCKED_REGIONS] + ["direct"]
    other_refs = refs + [reg_name(g) for g in region_groups] + ["direct"]
    for gn in ROUTE_GROUP_NAMES:
        if gn in tags:
            continue
        outbounds.append({"type": "selector", "tag": gn,
                          "outbounds": ai_refs if gn == RG_AI else (other_refs if has_rg else ["proxy", "direct"])})

    # 2) DNS：原来只有 servers，没有解析策略；补上避免 DNS 泄漏
    dns = data.get("dns")
    if isinstance(dns, dict) and "servers" in dns and "strategy" not in dns:
        dns["strategy"] = "prefer_ipv4"

    # 2b) inbounds：Sub-Store 输出的 sing-box 无入站 → 客户端无法接管流量
    if not isinstance(data.get("inbounds"), list) or not data["inbounds"]:
        data["inbounds"] = [
            {"type": "tun", "tag": "tun-in",
             "address": ["172.19.0.1/30", "fdfe:dcba:9876::1/126"],
             "mtu": 9000, "auto_route": True, "strict_route": True,
             "stack": "mixed", "sniff": True},
            {"type": "mixed", "tag": "mixed-in",
             "listen": "127.0.0.1", "listen_port": 2080, "sniff": True},
        ]

    # 2c) dns：空对象会导致 DNS 走系统（慢且泄漏）
    dns = data.get("dns")
    if not isinstance(dns, dict) or not dns.get("servers"):
        data["dns"] = {
            "servers": [
                {"tag": "dns_local", "type": "udp", "server": "223.5.5.5", "detour": "direct"},
                {"tag": "dns_local2", "type": "udp", "server": "119.29.29.29", "detour": "direct"},
                {"tag": "dns_remote", "type": "https", "server": "1.1.1.1", "detour": "proxy"},
            ],
            "rules": [
                {"rule_set": ["route-cn"], "server": "dns_local"},
                {"domain_suffix": [".cn"], "server": "dns_local"},
            ],
            "final": "dns_remote",
            "strategy": "prefer_ipv4",
            "independent_cache": True,
        }

    # 2d) 出站结构：无 selector 时 route.final 只能兜到 direct → 代理不生效
    obs = data.get("outbounds")
    if isinstance(obs, list):
        builtin_tags = {"direct", "block", "dns-out", "proxy", "auto"}
        node_tags = [o.get("tag") for o in obs
                     if isinstance(o, dict) and o.get("tag") and o["tag"] not in builtin_tags
                     and not is_placeholder_node(o["tag"])]
        have = {o.get("tag") for o in obs if isinstance(o, dict)}
        if node_tags and "auto" not in have:
            obs.append({"type": "urltest", "tag": "auto", "outbounds": node_tags,
                        "url": "http://www.gstatic.com/generate_204",
                        "interval": "5m", "tolerance": 50})
        if "proxy" not in have:
            obs.append({"type": "selector", "tag": "proxy",
                        "outbounds": (["auto"] + node_tags + ["direct"]) if node_tags else ["direct"]})
        if "direct" not in have:
            obs.append({"type": "direct", "tag": "direct"})

    # 3) rule_set + rules
    route = data.setdefault("route", {})
    rule_set = route.setdefault("rule_set", [])
    if not isinstance(rule_set, list):
        rule_set = []
        route["rule_set"] = rule_set
    have = {s.get("tag") for s in rule_set if isinstance(s, dict)}
    host = _host_of(route_rule_url("cn", "singbox"))

    injected: list[dict[str, Any]] = []
    if host:
        injected.append({"domain": [host], "outbound": "direct"})
    for key in ROUTE_ORDER:
        g = ROUTE_GROUPS[key]
        url = route_rule_url(key, "singbox")
        if not url:
            continue
        if f"route-{key}" not in have:
            rule_set.append({
                "tag": f"route-{key}",
                "type": "remote",
                "format": "source",          # .json（sing-box source 格式）
                "url": url,
                "update_interval": "24h",
            })
        injected.append({
            "rule_set": [f"route-{key}"],
            "outbound": "direct" if g["policy"] == "DIRECT" else g["policy"],
        })
    rules = route.get("rules")
    if not isinstance(rules, list):
        rules = []
    route["rules"] = injected + [r for r in rules if r not in injected]
    # CN 直连兜底：sing-box 1.12 起 `geoip` 规则被移除（内核直接报
    # "geoip database is deprecated ... removed in sing-box 1.12.0" 并拒绝加载），
    # 改用等价的 geoip 规则集（MetaCubeX 的 sing/geo/geoip/cn.json）。
    if not any(isinstance(r, dict) and ("geoip" in r or r.get("rule_set") == ["geoip-cn"])
               for r in route["rules"]):
        geo_url = f"{ROUTE_PROXY.rstrip('/')}/rules/singbox/geoip-cn.json" if ROUTE_PROXY \
            else f"{SING_BASE}/geoip/cn.json"
        if not any(s.get("tag") == "geoip-cn" for s in rule_set if isinstance(s, dict)):
            rule_set.append({
                "tag": "geoip-cn",
                "type": "remote",
                "format": "source",
                "url": geo_url,
                "update_interval": "24h",
            })
        route["rules"].append({"rule_set": ["geoip-cn"], "outbound": "direct"})
    # route.final 兜底：无此字段时未匹配流量的行为未定义
    if not route.get("final"):
        tags = {o.get("tag") for o in (data.get("outbounds") or []) if isinstance(o, dict)}
        route["final"] = "proxy" if "proxy" in tags else "direct"
    return json.dumps(data, ensure_ascii=False, indent=2)


# ── 注入：Surge / QX ──
def _inject_legacy(body: str, kind: str) -> str:
    """Surge / Loon：[Proxy Group] 补策略组 + [Rule] 段插规则（语法一致）。"""
    host = _host_of(route_rule_url("cn", kind))
    body = _surge_add_groups(body)
    lines = []
    if host:
        lines.append(f"DOMAIN,{host},DIRECT")
    for key in ROUTE_ORDER:
        g = ROUTE_GROUPS[key]
        url = route_rule_url(key, kind)          # surge / loon 各自的目录
        if not url:
            continue
        lines.append(f"RULE-SET,{url},{g['policy']}")
    if not lines:
        return body
    # 去重：若同一规则行已存在，跳过 —— 保证多次注入幂等（原先会重复堆叠）。
    existing = set(body.splitlines())
    lines = [ln for ln in lines if ln not in existing]
    if not lines:
        return body
    block = "\n".join(lines)
    if re.search(r"^\[Rule\]\s*$", body, re.M):
        return re.sub(r"^(\[Rule\]\s*\n)", lambda m: m.group(1) + block + "\n", body, count=1, flags=re.M)
    return body.rstrip() + f"\n\n[Rule]\n{block}\nGEOIP,CN,DIRECT\nFINAL,🚀 节点选择\n"


def _inject_egern(body: str, host: str) -> str:
    """Egern：规则集引用 + 策略组。

    Egern 的规则语法（官方文档）：
      rules:
        - rule_set:
            match: "<url>"
            policy: <策略名>
            update_interval: 86400

    规则集文件本身是 Egern 原生 YAML（domain_set / domain_suffix_set / …），
    由 Repcz/EgernRules 从 blackmatrix7 自动转换，以及 VPSDance 直接产出。
    """
    try:
        data = yaml_load(body)
    except Exception:  # noqa: BLE001
        return body
    if not isinstance(data, dict):
        return body

    # 1) 策略组
    #    ⚠️ Egern 的段名是 policy_groups（不是 proxy_groups），条目必须是
    #    「单键嵌套」写法 `- select: {name, policies}`，不是扁平的
    #    `{name, type, policies}` —— 扁平写法解析不出组类型，客户端会判为无效配置。
    #    此前两处都写错了，导致分流策略组不生效。
    pg = data.get("policy_groups")
    if not isinstance(pg, list):
        pg = []
        data["policy_groups"] = pg
    have = set()
    for g in pg:
        if not isinstance(g, dict):
            continue
        # 单键嵌套：{"select": {"name": "...", ...}}
        for v in g.values():
            if isinstance(v, dict) and v.get("name"):
                have.add(v["name"])
        # 兼容扁平写法（防御性，不该再产生）
        if g.get("name"):
            have.add(g["name"])
    # 引用的策略要先存在：优先跟随「🚀 节点选择」（convert.to_egern 产出），
    # 其次 DIRECT。组名不存在时 Egern 会忽略该组。
    top = "🚀 节点选择" if any(
        "🚀 节点选择" in str(g) for g in pg
    ) else "Proxy"
    for gn in ROUTE_GROUP_NAMES:
        if gn in have:
            continue
        pg.append({"select": {"name": gn, "policies": [top, "DIRECT"]}})

    # 2) rules：分流规则插到最前
    injected = []
    if host:
        injected.append({"domain": {"match": host}, "policy": "DIRECT"})
    for key in ROUTE_ORDER:
        g = ROUTE_GROUPS[key]
        url = route_rule_url(key, "egern")
        if not url:
            continue
        pol = "DIRECT" if g["policy"] == "DIRECT" else g["policy"]
        injected.append({"rule_set": {"match": url, "policy": pol, "update_interval": 86400}})

    rules = data.get("rules")
    if not isinstance(rules, list):
        rules = []
    # 去重：过滤掉已存在的等价规则（保证多次注入幂等，原先会重复堆叠）。
    def _sig(r):
        try:
            return json.dumps(r, ensure_ascii=False, sort_keys=True)
        except Exception:  # noqa: BLE001
            return str(r)

    _have = {_sig(r) for r in rules if isinstance(r, dict)}
    injected = [r for r in injected if _sig(r) not in _have]
    data["rules"] = injected + rules

    # 3) CN 兜底（Egern 官方示例用大写 CN）
    if not any(isinstance(r, dict) and "geoip" in str(r) for r in data["rules"]):
        data["rules"].append({"geoip": {"match": "CN"}, "policy": "DIRECT"})

    try:
        return yaml_dump(data)
    except Exception:  # noqa: BLE001
        return body


# 机场常把「到期时间」「剩余流量」伪装成节点塞进订阅 —— 不是真节点，
# 留着会污染地区分组、被测速组当真节点拖慢速度。
_PLACEHOLDER_RX = re.compile(
    r"(剩余流量|到期时间|套餐|官网|订阅地址|过期时间|重置|流量重置|"
    r"Expire|Traffic|官方网站|购买|续费)", re.I)


def is_placeholder_node(name: str) -> bool:
    return bool(_PLACEHOLDER_RX.search(str(name or "")))


def _surge_add_groups(body: str) -> str:
    """在 [Proxy Group] 段补三层策略组（主控 → 地区 → 用途）。

    Surge 里规则引用的策略组必须真实存在，否则整段规则会被忽略。
    地区组按已有节点行里的节点名自动识别；AI 组排除受限地区。
    """
    if re.search(r"^🤖 AI 服务\s*=", body, re.M):
        return body

    # 从 [Proxy] 段提取节点名（`名称 = 类型, ...`）
    sec = re.search(r"^\[Proxy\]\s*\n((?:.*\n)*?)(?=\n\[|\Z)", body, re.M)
    node_names = []
    if sec:
        for line in sec.group(1).split("\n"):
            m = re.match(r"^([^=\n#]+?)\s*=\s*(ss|trojan|vmess|vless|hysteria2|hy2|tuic|anytls|snell|http)\s*,", line.strip(), re.I)
            if m and not is_placeholder_node(m.group(1)):
                node_names.append(m.group(1).strip())

    region_groups = build_region_groups(node_names)
    has_rg = bool(region_groups)

    def reg_name(g):
        return f"{g['flag']} {g['cn']}节点"

    m = re.search(r"^(\S[^=\n]*?)\s*=\s*(select|url-test|fallback|load-balance)\s*,", body, re.M)
    upstream = m.group(1).strip() if m else "DIRECT"

    add_lines = []
    if has_rg and not re.search(r"^⚡ 延迟最低\s*=", body, re.M):
        add_lines.append(f"⚡ 延迟最低 = url-test, {', '.join(node_names)}, url = http://www.gstatic.com/generate_204, interval = 120, tolerance = 30")
    for g in region_groups:
        add_lines.append(f"{reg_name(g)} = url-test, {', '.join(g['nodes'])}, url = http://www.gstatic.com/generate_204, interval = 300, tolerance = 50")

    ai_refs = [upstream] + [reg_name(g) for g in region_groups if g["key"] not in AI_BLOCKED_REGIONS] + ["DIRECT"]
    other_refs = [upstream] + [reg_name(g) for g in region_groups] + ["DIRECT"]
    for gn in ROUTE_GROUP_NAMES:
        lst = ai_refs if gn == RG_AI else other_refs
        add_lines.append(f"{gn} = select, {', '.join(lst)}")

    add = "\n".join(add_lines)
    if re.search(r"^\[Proxy Group\]\s*$", body, re.M):
        block = re.search(r"^\[Proxy Group\]\s*\n((?:.*\n)*?)(?=\n\[|\Z)", body, re.M)
        if block:
            return body[:block.end(1)] + add + "\n" + body[block.end(1):]
    return body.rstrip() + f"\n\n[Proxy Group]\n{add}\n"


# QX 行的形态判别（按内容分类，比按位置可靠 ——
# adblock 注入会先塞一个 [filter_remote]，把裸节点行「罩」在它下面）
_QX_NODE_RE = re.compile(r"^(vmess|vless|shadowsocks|ss|trojan|hysteria2|hy2|tuic|http|socks5|anytls)\s*=", re.I)
_QX_POLICY_RE = re.compile(r"^(static|url-latency-benchmark|available|round-robin|dest-hash)\s*=", re.I)
_QX_REMOTE_RE = re.compile(r",\s*tag=[^,]+,\s*force-policy=", re.I)


def _qx_classify(line: str) -> str:
    """判断一行属于 QX 的哪个段。"""
    s = line.strip()
    if not s:
        return "blank"
    if _QX_NODE_RE.match(s):
        return "server_local"
    if _QX_POLICY_RE.match(s):
        return "policy"
    if _QX_REMOTE_RE.search(s):
        return "filter_remote"
    return "filter_local"


def _qx_sections(body: str) -> dict[str, list[str]]:
    """把 QX 配置按「行形态」归类成段字典。

    不看原始的段头位置，只看每行长什么样 —— 因为 adblock 的注入会打乱段边界
    （它把 [filter_remote] 插在最前面，后面的裸节点行会被误解为远程规则）。
    """
    secs: dict[str, list[str]] = {"server_local": [], "policy": [], "filter_remote": [], "filter_local": []}
    for line in body.split("\n"):
        if re.match(r"^\s*\[[^\]]+\]\s*$", line):
            continue                      # 段头丢弃，末尾统一重建
        kind = _qx_classify(line)
        if kind in ("blank",):
            continue
        secs[kind].append(line.strip())
    return secs


def _inject_qx(body: str, host: str) -> str:
    """Quantumult X：规整段结构 + 注入分流规则。

    QX 的段落顺序有硬性要求：[filter_remote] 必须排在 [filter_local] 之前，
    否则远程规则不生效。本 bot 的 QX 输出原本只有裸节点行，
    所以这里按行形态重新归类后，统一按 QX 要求的顺序重建。
    """
    secs = _qx_sections(body)

    # 主策略组：复用已有的 static 名（排除我们自己注入的）
    upstream = "direct"
    for line in secs["policy"]:
        m = re.match(r"^\s*static=\s*([^,\n]+)", line)
        if m and not any(m.group(1).strip() == gn for gn in ROUTE_GROUP_NAMES):
            upstream = m.group(1).strip()
            break

    remote_lines = []
    for key in ROUTE_ORDER:
        g = ROUTE_GROUPS[key]
        url = route_rule_url(key, "qx")
        if not url:
            continue
        pol = "direct" if g["policy"] == "DIRECT" else g["policy"]
        remote_lines.append(f"{url}, tag=route-{key}, force-policy={pol}, enabled=true")
    if not remote_lines:
        return body

    # ── 重组 ──
    server = secs["server_local"]
    policy = secs["policy"]

    # QX 三层策略组：从节点行提取名称 → 地区组 → 用途组
    node_names = []
    for ln in server:
        m = re.match(r"^\s*(?:vmess|vless|shadowsocks|ss|trojan|hysteria2|hy2|tuic|http|socks5|anytls)\s*=", ln, re.I)
        if m:
            tm = re.search(r",\s*tag=([^,]+?)\s*$", ln)
            if tm and not is_placeholder_node(tm.group(1)):
                node_names.append(tm.group(1).strip())

    region_groups = build_region_groups(node_names)
    has_rg = bool(region_groups)

    def reg_name(g):
        return f"{g['flag']} {g['cn']}节点"

    if has_rg:
        node_list = ", ".join(node_names)
        policy.append(f"url-latency-benchmark=⚡ 延迟最低, {node_list}, check-interval=120, tolerance=30")
        for g in region_groups:
            policy.append(f"url-latency-benchmark={reg_name(g)}, {', '.join(g['nodes'])}, check-interval=300, tolerance=50")

    refs = [upstream] + (["⚡ 延迟最低"] if has_rg else [])
    ai_refs = refs + [reg_name(g) for g in region_groups if g["key"] not in AI_BLOCKED_REGIONS]
    other_refs = refs + [reg_name(g) for g in region_groups]
    for gn in ROUTE_GROUP_NAMES:
        lst = ai_refs if gn == RG_AI else (other_refs if has_rg else [upstream])
        policy.append(f"static={gn}, {', '.join(lst)}")

    remote = secs["filter_remote"] + remote_lines
    local = secs["filter_local"]
    if host and not any(host in ln for ln in local):
        local.insert(0, f"host, {host}, direct")
    if not any(re.match(r"^\s*geoip\s*=\s*cn", ln, re.I) for ln in local):
        local.append("geoip=cn, direct")
    if not any(re.match(r"^\s*final\s*,", ln, re.I) for ln in local):
        local.append(f"final, {upstream}")

    blocks = []
    for name, rows in (("server_local", server), ("policy", policy),
                       ("filter_remote", remote), ("filter_local", local)):
        if not rows:
            continue
        blocks.append(f"[{name}]")
        blocks.extend(rows)
        blocks.append("")
    return "\n".join(blocks).rstrip() + "\n"


# ── 总入口 ──
def _already_injected(body: str, kind: str) -> bool:
    """幂等判断：各格式注入痕迹不同，逐类匹配。"""
    if kind == "clash":
        return bool(re.search(r"RULE-SET,route-cn,", body)) or bool(re.search(r"^  route-cn:", body, re.M))
    if kind == "qx":
        return "tag=route-cn," in body
    if kind == "singbox":
        return '"route-cn"' in body
    if kind == "egern":
        return "route-cn.yaml" in body or "route-cn," in body
    return bool(re.search(r"route-cn\.[a-z]+", body))


def inject_route_rules(body: str, kind: str, mode: str = "on") -> str:
    """把分流规则注入到配置体里。

    只对「配置文件型」输出有效（clash / surge / qx / singbox）。
    base64（V2Ray 通用）是节点列表，不是配置，无法注入。
    """
    if not body or mode != "on":
        return body
    k = (kind or "").lower()
    if k not in ROUTE_KINDS:
        return body
    if _already_injected(body, k):
        return body
    try:
        if k == "clash":
            return _inject_clash(body)
        if k == "singbox":
            return _inject_singbox(body)
        if k == "qx":
            return _inject_qx(body, _host_of(route_rule_url("cn", "qx")))
        if k == "egern":
            return _inject_egern(body, _host_of(route_rule_url("cn", "egern")))
        return _inject_legacy(body, k)          # surge / loon
    except Exception:  # noqa: BLE001
        return body


def route_panel_text(mode: str) -> str:
    """分流面板文本（HTML）。"""
    on = mode == "on"
    rows = "\n".join(
        f"· <b>{ROUTE_GROUPS[k]['label']}</b> → "
        f"{'直连' if ROUTE_GROUPS[k]['policy'] == 'DIRECT' else ROUTE_GROUPS[k]['policy']}"
        for k in ROUTE_ORDER
    )
    return (
        "🚦 <b>分流规则</b>\n"
        f"当前：<b>{'已开启' if on else '已关闭'}</b>\n\n"
        "<b>规则顺序</b>\n"
        f"{rows}\n\n"
        "<b>生效范围</b>\n"
        "<blockquote>Clash Meta · Surge · 圈X · Sing-box\n"
        "<i>这些格式的配置会自动带上前面的分流规则</i></blockquote>\n\n"
        "<b>策略组</b>\n"
        "输出配置里会多出 <b>🤖 AI 服务</b> · <b>🌍 国外媒体</b> · <b>📲 Telegram</b> 三个策略组，\n"
        "默认跟随 <b>🚀 节点选择</b>，可在客户端里分别指定不同节点（例如 AI 走特定地区）。\n\n"
        "<b>规则来源</b>\n"
        "<i>VPSDance/ai-proxy-rules（AI 服务，每日更新）+ "
        "MetaCubeX/meta-rules-dat（Telegram · 国内 · 媒体）+ "
        "Loyalsoldier/surge-rules（Surge 侧国内域名）</i>\n\n"
        "<i>规则集经本机域名分发（国内可直连），客户端自动拉取更新</i>"
    )
