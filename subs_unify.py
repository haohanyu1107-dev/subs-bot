"""节点名统一：🇭🇰 香港 DMIT 01（国旗 + 国家 + 服务提供商 + 序号）— 2026-12-18

与 Node bot（@haohan_subbot）同一套规则：
- 地区关键词优先（REGION_WORDS），再看旗子；占位/官网节点不改名、不占编号
- 同地区按原顺序重新编号 01、02…（去掉 [高级]/【精品】/英文/杂项）
- 服务商来自 ip-api 的 as 字段（"AS54574 DMIT, Inc." → "DMIT"），缓存 data/asn_cache.json
- 没查到服务商就不带（不占位）
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import socket
import time
from typing import Any
from urllib.parse import quote

from config import DATA_DIR

# ── 地区表（与 Node bot REGION_FLAG / REGION_CN / REGION_WORDS 对齐）──
REGION_FLAG = {
    "HK": "🇭🇰", "MO": "🇲🇴", "TW": "🇹🇼", "JP": "🇯🇵", "SG": "🇸🇬", "US": "🇺🇸", "KR": "🇰🇷",
    "CN": "🇨🇳", "MY": "🇲🇾", "TH": "🇹🇭", "VN": "🇻🇳", "PH": "🇵🇭", "ID": "🇮🇩", "IN": "🇮🇳",
    "AE": "🇦🇪", "TR": "🇹🇷", "DE": "🇩🇪", "GB": "🇬🇧", "UK": "🇬🇧", "FR": "🇫🇷", "NL": "🇳🇱",
    "IT": "🇮🇹", "ES": "🇪🇸", "BR": "🇧🇷", "AR": "🇦🇷", "CA": "🇨🇦", "AU": "🇦🇺", "RU": "🇷🇺",
    "UA": "🇺🇦", "PL": "🇵🇱", "SE": "🇸🇪", "CH": "🇨🇭", "AT": "🇦🇹", "PT": "🇵🇹", "DK": "🇩🇰",
    "NO": "🇳🇴", "FI": "🇫🇮", "IE": "🇮🇪", "BE": "🇧🇪", "CZ": "🇨🇿", "RO": "🇷🇴", "GR": "🇬🇷",
    "IL": "🇮🇱", "SA": "🇸🇦", "EG": "🇪🇬", "ZA": "🇿🇦", "MX": "🇲🇽", "CL": "🇨🇱", "NZ": "🇳🇿",
    "PK": "🇵🇰", "BD": "🇧🇩", "KH": "🇰🇭", "NP": "🇳🇵", "KZ": "🇰🇿", "GE": "🇬🇪", "HU": "🇭🇺",
    # 2026-12-20：名字里没写地区、靠服务商缓存 countryCode 兜底时会用到（ip-api 实测出现过）
    "LV": "🇱🇻", "EE": "🇪🇪", "LT": "🇱🇹", "BG": "🇧🇬", "SK": "🇸🇰", "SI": "🇸🇮", "IS": "🇮🇸",
    "LU": "🇱🇺", "CO": "🇨🇴", "KG": "🇰🇬", "MD": "🇲🇩", "VE": "🇻🇪", "CY": "🇨🇾", "UZ": "🇺🇿",
    "ME": "🇲🇪", "AM": "🇦🇲", "TJ": "🇹🇯", "GT": "🇬🇹", "CM": "🇨🇲", "PE": "🇵🇪", "EC": "🇪🇨",
    "KE": "🇰🇪", "KP": "🇰🇵", "IR": "🇮🇷", "NE": "🇳🇪", "RS": "🇷🇸", "NG": "🇳🇬", "AL": "🇦🇱",
    "LY": "🇱🇾", "CR": "🇨🇷",
}

REGION_CN = {
    "HK": "香港", "MO": "澳门", "TW": "台湾", "JP": "日本", "SG": "新加坡", "US": "美国", "KR": "韩国",
    "CN": "中国", "MY": "马来西亚", "TH": "泰国", "VN": "越南", "PH": "菲律宾", "ID": "印尼", "IN": "印度",
    "AE": "阿联酋", "TR": "土耳其", "DE": "德国", "GB": "英国", "FR": "法国", "NL": "荷兰", "IT": "意大利",
    "ES": "西班牙", "BR": "巴西", "AR": "阿根廷", "CA": "加拿大", "AU": "澳洲", "RU": "俄罗斯",
    "UA": "乌克兰", "PL": "波兰", "SE": "瑞典", "CH": "瑞士", "NZ": "新西兰", "MX": "墨西哥",
    "ZA": "南非", "IL": "以色列", "EG": "埃及", "CL": "智利", "IE": "爱尔兰", "FI": "芬兰",
    "NO": "挪威", "DK": "丹麦", "PT": "葡萄牙", "AT": "奥地利", "CZ": "捷克", "RO": "罗马尼亚",
    "GR": "希腊", "KH": "柬埔寨", "PK": "巴基斯坦", "BD": "孟加拉", "NP": "尼泊尔", "KZ": "哈萨克",
    "GE": "格鲁吉亚", "HU": "匈牙利", "SA": "沙特",
    "LV": "拉脱维亚", "EE": "爱沙尼亚", "LT": "立陶宛", "BG": "保加利亚", "SK": "斯洛伐克",
    "SI": "斯洛文尼亚", "IS": "冰岛", "LU": "卢森堡", "CO": "哥伦比亚", "KG": "吉尔吉斯斯坦",
    "MD": "摩尔多瓦", "VE": "委内瑞拉", "CY": "塞浦路斯", "UZ": "乌兹别克斯坦", "ME": "黑山",
    "AM": "亚美尼亚", "TJ": "塔吉克斯坦", "GT": "危地马拉", "CM": "喀麦隆", "PE": "秘鲁",
    "EC": "厄瓜多尔", "KE": "肯尼亚", "KP": "朝鲜", "IR": "伊朗", "NE": "尼日尔", "RS": "塞尔维亚",
    "NG": "尼日利亚", "AL": "阿尔巴尼亚", "LY": "利比亚", "CR": "哥斯达黎加",
}

REGION_WORDS: list[tuple[str, list[str]]] = [
    ("HK", ["香港", "港岛", "hong kong", "hongkong", "hk"]),
    ("MO", ["澳门", "macau", "mo"]),
    ("TW", ["台湾", "台灣", "台北", "新北", "彰化", "高雄", "taiwan", "tw"]),
    ("JP", ["日本", "东京", "東京", "大阪", "埼玉", "名古屋", "横滨", "japan", "tokyo", "osaka", "jp"]),
    ("SG", ["新加坡", "狮城", "singapore", "sg"]),
    ("US", ["美国", "美國", "洛杉矶", "聖荷西", "圣何塞", "西雅图", "凤凰城", "芝加哥", "纽约", "达拉斯",
            "费城", "波特兰", "硅谷", "阿什本", "华盛顿", "united states", "los angeles", "san jose",
            "seattle", "chicago", "new york", "dallas", "phoenix", "ashburn", "washington", "silicon",
            "usa", "us"]),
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
    ("CN", ["中国", "中國", "回国", "回國", "china", "cn", "北京", "上海", "广州", "深圳", "杭州",
            "成都", "重庆", "南京", "武汉", "西安", "长沙", "厦门", "福州", "东莞", "宁波", "苏州", "天津",
            "青岛", "沈阳", "大连", "合肥", "郑州", "昆明", "贵阳", "南宁", "海口", "兰州", "太原", "济南",
            "南昌", "长春", "哈尔滨", "乌鲁木齐", "呼和浩特", "银川", "西宁", "拉萨", "石家庄", "电信",
            "联通", "移动", "铁通", "教育网"]),
    ("NZ", ["新西兰", "新西蘭", "惠灵顿", "new zealand", "wellington", "nz"]),
    ("CA", ["加拿大", "温哥华", "多伦多", "canada", "vancouver", "toronto", "ca"]),
    ("FR", ["法国", "法國", "巴黎", "france", "paris", "fr"]),
    ("NL", ["荷兰", "荷蘭", "阿姆斯特丹", "netherlands", "amsterdam", "nl"]),
    ("BR", ["巴西", "圣保罗", "brazil", "saopaulo", "br"]),
    ("TR", ["土耳其", "伊斯坦布尔", "turkey", "istanbul", "tr"]),
    ("PL", ["波兰", "华沙", "poland", "warsaw"]),
    ("SE", ["瑞典", "斯德哥尔摩", "sweden", "stockholm"]),
    ("CH", ["瑞士", "苏黎世", "switzerland", "zurich"]),
    ("MX", ["墨西哥", "mexico"]),
    ("ZA", ["南非", "south africa"]),
    ("IL", ["以色列", "israel", "tel aviv"]),
    ("EG", ["埃及", "egypt"]),
    ("CL", ["智利", "santiago", "chile"]),
    ("IE", ["爱尔兰", "ireland", "dublin"]),
    ("FI", ["芬兰", "finland", "helsinki"]),
    ("NO", ["挪威", "norway", "oslo"]),
    ("DK", ["丹麦", "denmark", "copenhagen"]),
    ("PT", ["葡萄牙", "portugal", "lisbon"]),
    ("AT", ["奥地利", "austria", "vienna"]),
    ("CZ", ["捷克", "czech"]),
    ("RO", ["罗马尼亚", "romania", "bucharest"]),
    ("GR", ["希腊", "greece", "athens"]),
    ("KH", ["柬埔寨", "cambodia"]),
    ("PK", ["巴基斯坦", "pakistan"]),
    ("BD", ["孟加拉", "bangladesh"]),
    ("NP", ["尼泊尔", "nepal"]),
    ("KZ", ["哈萨克", "kazakhstan"]),
    ("GE", ["格鲁吉亚", "georgia"]),
    ("HU", ["匈牙利", "hungary", "budapest"]),
    ("SA", ["沙特", "saudi"]),
    ("LV", ["拉脱维亚", "latvia"]),
    ("EE", ["爱沙尼亚", "estonia"]),
    ("LT", ["立陶宛", "lithuania"]),
    ("BG", ["保加利亚", "bulgaria"]),
    ("SK", ["斯洛伐克", "slovakia"]),
    ("SI", ["斯洛文尼亚", "slovenia"]),
    ("IS", ["冰岛", "iceland"]),
    ("LU", ["卢森堡", "luxembourg"]),
    ("CO", ["哥伦比亚", "colombia"]),
    ("KG", ["吉尔吉斯斯坦", "kyrgyz"]),
    ("MD", ["摩尔多瓦", "moldova"]),
    ("VE", ["委内瑞拉", "venezuela"]),
    ("CY", ["塞浦路斯", "cyprus"]),
    ("UZ", ["乌兹别克斯坦", "uzbekistan"]),
    ("ME", ["黑山", "montenegro"]),
    ("AM", ["亚美尼亚", "armenia"]),
    ("TJ", ["塔吉克斯坦", "tajikistan"]),
    ("GT", ["危地马拉", "guatemala"]),
    ("CM", ["喀麦隆", "cameroon"]),
    ("PE", ["秘鲁", "peru"]),
    ("EC", ["厄瓜多尔", "ecuador"]),
    ("KE", ["肯尼亚", "kenya"]),
    ("KP", ["朝鲜", "north korea"]),
    ("IR", ["伊朗", "iran"]),
    ("NE", ["尼日尔", "niger"]),
    ("RS", ["塞尔维亚", "serbia"]),
    ("NG", ["尼日利亚", "nigeria"]),
    ("AL", ["阿尔巴尼亚", "albania"]),
    ("LY", ["利比亚", "libya"]),
    ("CR", ["哥斯达黎加", "costa rica"]),
]


def _compile_region_rx():
    out = []
    for key, words in REGION_WORDS:
        cjk = [w for w in words if re.search(r"[\u4e00-\u9fff]", w)]
        asc = [w for w in words if not re.search(r"[\u4e00-\u9fff]", w)]
        rx = re.compile(r"\b(?:" + "|".join(re.escape(w) for w in asc) + r")\b", re.I) if asc else None
        out.append((key, cjk, rx))
    return out


_REGION_RX = _compile_region_rx()
FLAG_PAIR = re.compile(r"[\U0001F1E6-\U0001F1FF]{2}")
_ZW = re.compile(r"[\u200b-\u200f\u2028\u2029\ufeff]")

# 占位 / 公告 / 官网节点：不改名、不占编号
_SKIP_RX = re.compile(
    r"(?:^|[|;；·\-–—]\s*)(?:到期|剩余流量|剩余|总流量|官网|公告|通知|订阅|套餐|购买|续费|重置|Expire|Traffic)\s*[:：]"
    r"|下载次数|重新领取|请续费|已到期|已过期|流量.{0,8}(用完|用尽)|请购买|已失效|设备数|超限|维护中|停机"
    r"|公告|距离下次重置|剩余流量[：:]|^到期[：:]|^官网[：:]|^订阅[：:]|^通知[：:]|加入频道|加入群聊|客服"
    r"|(?:永久官网|官网地址|官网|发布页|website)\s*[:：]?\s*https?://"
    r"|https?://",
    re.I,
)


def clean_name(s: Any) -> str:
    return re.sub(r"\s+", " ", _ZW.sub("", str(s or ""))).strip()


def is_skip_name(name: str) -> bool:
    s = clean_name(name)
    if not s:
        return True
    return bool(_SKIP_RX.search(s))


def flag_key(name: str) -> str:
    m = FLAG_PAIR.search(str(name or ""))
    if not m:
        return ""
    letters = "".join(chr(ord(c) - 0x1F1E6 + 65) for c in m.group(0))
    return letters if letters in REGION_FLAG else ""


def unify_region_key(name: str) -> str:
    s = str(name or "")
    if not s or is_skip_name(s):
        return ""
    # 地区关键词优先（「🇨🇳 台湾 01」这种旗子与地名不一致的，按地名算）
    for key, cjk, rx in _REGION_RX:
        if any(w in s for w in cjk) or (rx is not None and rx.search(s)):
            return key
    return flag_key(s)


def node_region_cn(key: str) -> str:
    return REGION_CN.get(key) or key


# ── 服务提供商（ASN 组织短名）──
ASN_TTL_MS = 30 * 86400 * 1000
_ASN_CACHE_PATH = str(DATA_DIR / "asn_cache.json")
_asn_cache: dict[str, Any] | None = None
_asn_cache_mtime = 0.0

ASN_SHORT_OVERRIDE = {
    "AS3462": "中华电信", "AS46997": "BlackMesa", "AS400618": "Prime", "AS151407": "Hytron",
    "AS16509": "AWS", "AS396982": "Google", "AS45102": "阿里云", "AS37963": "阿里云",
    "AS2497": "IIJ", "AS7602": "SPT",
    # 2026-12-18 实测补充：首词不好读/纯 ASN 的，直接给可读短名
    "AS20473": "Vultr", "AS63949": "Akamai", "AS30058": "FDCservers", "AS31898": "Oracle",
    "AS63023": "GTHost", "AS202662": "Hytron", "AS16276": "OVH", "AS61112": "Akile",
    "AS401075": "Skyspark", "AS199524": "GCore", "AS4760": "HKT", "AS53667": "FranTech",
    "AS23470": "ReliableSite", "AS149513": "Vertex", "AS136258": "BrainStorm",
    "AS212238": "Datacamp", "AS36352": "HostPapa", "AS63737": "Vietserver",
    "AS979": "NetLab", "AS48266": "Catixs", "AS9848": "Sejong", "AS142002": "Scloud",
    "AS63286": "UTE", "AS9304": "HGC", "AS132203": "Tencent", "AS24429": "Alibaba",
    "AS45899": "VNPT", "AS7552": "Viettel", "AS131428": "DVTON", "AS58807": "ChinaUnicom",
    "AS13335": "Cloudflare", "AS25820": "IT7", "AS45090": "Tencent", "AS5650": "Verizon",
}


def _load_asn_cache() -> dict[str, Any]:
    global _asn_cache, _asn_cache_mtime
    try:
        st = os.stat(_ASN_CACHE_PATH)
        if _asn_cache is not None and st.st_mtime == _asn_cache_mtime:
            return _asn_cache
        with open(_ASN_CACHE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        _asn_cache = data if isinstance(data, dict) else {}
        _asn_cache_mtime = st.st_mtime
    except Exception:
        if _asn_cache is None:
            _asn_cache = {}
    return _asn_cache


def save_asn_cache() -> None:
    global _asn_cache_mtime
    try:
        tmp = _ASN_CACHE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_asn_cache or {}, f, ensure_ascii=False)
        os.replace(tmp, _ASN_CACHE_PATH)
        try:
            _asn_cache_mtime = os.stat(_ASN_CACHE_PATH).st_mtime
        except Exception:
            pass
    except Exception:
        pass


def provider_of_host(host: Any) -> dict[str, Any] | None:
    key = str(host or "").strip().lower()
    if not key:
        return None
    c = _load_asn_cache().get(key)
    if not isinstance(c, dict) or not c.get("p"):
        return None
    # 2026-12-20：p 只是 AS 号（"AS56971"）的旧缓存不算可读服务商 → 当作未查到
    if re.fullmatch(r"AS\d+", str(c.get("p")), re.I):
        return None
    if time.time() * 1000 - float(c.get("ts") or 0) >= ASN_TTL_MS:
        return None
    return c


def cc_region_key(host: Any) -> str:
    """名字里认不出地区时的兜底：服务商缓存里该 host 的 IP 国家码 → 地区键。

    2026-12-20：节点名只有「其他 Oracle 14」「其他 阿里云 08」这类没有国家的，
    用 ip-api 缓存的国家码补成真国旗 + 真国家（如 🇯🇵 日本 Oracle 12）。
    """
    key = str(host or "").strip().lower()
    if not key:
        return ""
    c = _load_asn_cache().get(key)
    if not isinstance(c, dict):
        return ""
    if time.time() * 1000 - float(c.get("ts") or 0) >= ASN_TTL_MS:
        return ""
    cc = str(c.get("cc") or "").upper()
    return cc if cc in REGION_FLAG else ""


def provider_short_of(geo: dict[str, Any]) -> str:
    asn = str(geo.get("as") or "").strip()
    m = re.search(r"AS\d+", asn, re.I)
    asn_key = m.group(0).upper() if m else ""
    if asn_key in ASN_SHORT_OVERRIDE:
        return ASN_SHORT_OVERRIDE[asn_key]
    s = re.sub(r"^AS\d+\s*", "", asn, flags=re.I).strip() or str(geo.get("org") or geo.get("isp") or "").strip()
    if not s:
        return ""
    s = s.split(",")[0].strip()
    s = re.sub(r"\.(com|net|org|io|co|jp|cn|info|xyz)$", "", s, flags=re.I)
    s = re.sub(
        r"\b(?:inc|ltd|llc|corp|corporation|limited|company|gmbh|s\.a\.|sas|plc|group|holdings?|"
        r"technologies|technology|services|network|networks|cloud|hosting|solutions|labs?|"
        r"communications|telecom)\b\.?",
        " ", s, flags=re.I,
    )
    s = re.sub(r"\s+", " ", s).strip()
    first = (s.split(" ") or [""])[0]
    # 2026-12-20：ip-api 偶尔只给 "AS56971"（无组织名）→ 不是可读服务商名，省略不显示
    if re.fullmatch(r"AS\d+", first, re.I):
        return ""
    return first[:16]


def rename_share_name(share: Any, new_name: str) -> str:
    """把节点自带分享链接里的节点名换成统一名 — 2026-12-20。

    subs-bot 部分订阅（如饭饭云）解析时带了原始 share 链接，to_share_links() 优先用它；
    不改的话 Sub-Store 引擎会按链接里的原始名渲染，统一名被覆盖。
    - vmess://：解 base64 JSON 改 ps 再编码（原样保留其它字段）；
    - 其它 scheme：替换 / 追加 #fragment（URL 编码）。
    """
    s = str(share or "")
    if not s:
        return ""
    if s.startswith("vmess://"):
        body = s[8:]
        frag = ""
        if "#" in body:
            body, frag = body.split("#", 1)
        try:
            pad = "=" * (-len(body) % 4)
            obj = json.loads(base64.urlsafe_b64decode(body + pad).decode("utf-8"))
            if isinstance(obj, dict):
                obj["ps"] = new_name
                raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                return "vmess://" + base64.b64encode(raw).decode("ascii")
        except Exception:
            pass
        if "#" in s:
            return s.split("#", 1)[0] + "#" + quote(new_name, safe="")
        return s + "#" + quote(new_name, safe="")
    if "#" in s:
        return s.split("#", 1)[0] + "#" + quote(new_name, safe="")
    return s + "#" + quote(new_name, safe="")


def proto_label_of(node: dict[str, Any]) -> str:
    """2026-12-20：节点协议类型标签（名字用）。hy2 归一为 hysteria2；unknown/空 省略。"""
    t = str((node or {}).get("type") or "").strip().lower()
    if t == "hy2":
        t = "hysteria2"
    if not t or t in ("unknown", "?"):
        return ""
    return t


def unify_node_names(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """输入节点列表 → 改名后的节点副本（🇭🇰 香港 DMIT 01）。"""
    counts: dict[str, int] = {}
    out: list[dict[str, Any]] = []
    for node in nodes or []:
        item = dict(node or {})
        old = str(item.get("name") or "")
        if is_skip_name(old):
            out.append(item)
            continue
        key = unify_region_key(old) or cc_region_key(item.get("server"))
        cn = node_region_cn(key) if key else "其他"
        fk = flag_key(old)
        # 2026-12-20：地区键优先于原旗标（「🇩🇪 新加坡 …」按地名定旗 → 🇸🇬）
        flag = REGION_FLAG.get(key) or REGION_FLAG.get(fk) or "🌐"
        ck = key or "XX"
        seq = counts.get(ck, 0) + 1
        counts[ck] = seq
        prov = provider_of_host(item.get("server"))
        prov_txt = f" {prov['p']}" if prov and prov.get("p") else ""
        proto = proto_label_of(item)
        proto_txt = f" {proto}" if proto else ""
        item["origName"] = item.get("origName") or old
        item["name"] = f"{flag} {cn}{prov_txt}{proto_txt} {seq:02d}"
        if item.get("share"):
            item["share"] = rename_share_name(item.get("share"), item["name"])
        out.append(item)
    return out


def renumber_node_names(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """整表全局重编号（聚合 / 合集用）— 2026-12-20。

    各订阅各自 unify 时都从 01 起号，合并后同一地区会出现多个「🇯🇵 日本 AWS 01」，
    以前靠 dedup_names 补「 (2)」后缀。这里按合并后的最终顺序，对每个地区桶
    整体重排 01、02…，与单订阅 / 合集样式一致。
    - 已统一的节点按 origName 重新判定地区（原旗标与地名不一致的也一并纠正）；
    - 占位 / 公告节点（is_skip_name）保持原名、不占号；
    - 被路径映射改过名的节点（名字带 " → "）保留用户备注、不占号。
    """
    counts: dict[str, int] = {}
    out: list[dict[str, Any]] = []
    for node in nodes or []:
        if not isinstance(node, dict):
            out.append(node)
            continue
        item = dict(node)
        cur = str(item.get("name") or "")
        if is_skip_name(cur) or " → " in cur:
            out.append(item)
            continue
        base = str(item.get("origName") or cur)
        key = unify_region_key(base) or cc_region_key(item.get("server"))
        cn = node_region_cn(key) if key else "其他"
        fk = flag_key(base)
        flag = REGION_FLAG.get(key) or REGION_FLAG.get(fk) or "🌐"
        ck = key or "XX"
        seq = counts.get(ck, 0) + 1
        counts[ck] = seq
        prov = provider_of_host(item.get("server"))
        prov_txt = f" {prov['p']}" if prov and prov.get("p") else ""
        proto = proto_label_of(item)
        proto_txt = f" {proto}" if proto else ""
        item["origName"] = item.get("origName") or cur
        item["name"] = f"{flag} {cn}{prov_txt}{proto_txt} {seq:02d}"
        if item.get("share"):
            item["share"] = rename_share_name(item.get("share"), item["name"])
        out.append(item)
    return out


# ── 服务商查询（DNS → ip-api 批量 → 缓存）──
IP_API_BATCH = "http://ip-api.com/batch?fields=status,countryCode,isp,org,as,query"


def _is_ip(h: str) -> bool:
    try:
        socket.inet_aton(h)
        return True
    except OSError:
        return ":" in h


async def warm_providers(nodes: list[dict[str, Any]], limit: int = 600) -> int:
    """给一批节点查服务商（DNS → ip-api → asn_cache.json）。失败不抛错。"""
    try:
        hosts = list(dict.fromkeys(
            str((n or {}).get("server") or "").strip().lower()
            for n in (nodes or [])
            if str((n or {}).get("server") or "").strip()
        ))
        if not hosts:
            return 0
        cache = _load_asn_cache()
        miss = []
        now_ms = time.time() * 1000
        for h in hosts:
            c = cache.get(h)
            if not (isinstance(c, dict) and c.get("p") and not re.fullmatch(r"AS\d+", str(c.get("p")), re.I)
                    and now_ms - float(c.get("ts") or 0) < ASN_TTL_MS):
                miss.append(h)
        miss = miss[:limit]
        if not miss:
            return 0
        loop = asyncio.get_event_loop()
        ip_of: dict[str, str] = {}

        async def resolve(h: str) -> None:
            if _is_ip(h):
                ip_of[h] = h
                return
            try:
                infos = await asyncio.wait_for(loop.getaddrinfo(h, None), timeout=2.0)
                for info in infos or []:
                    addr = (info[4] or [None])[0]
                    if addr:
                        ip_of[h] = str(addr)
                        break
            except Exception:
                pass

        await asyncio.gather(*[resolve(h) for h in miss])
        ips = list(dict.fromkeys(ip_of.values()))
        if not ips:
            return 0
        import aiohttp
        geo: dict[str, dict[str, Any]] = {}
        async with aiohttp.ClientSession() as session:
            for i in range(0, len(ips), 100):
                chunk = ips[i:i + 100]
                try:
                    async with session.post(IP_API_BATCH, json=chunk,
                                            timeout=aiohttp.ClientTimeout(total=12)) as resp:
                        if resp.status == 200:
                            arr = await resp.json(content_type=None)
                            for x in (arr if isinstance(arr, list) else []):
                                if isinstance(x, dict) and x.get("status") == "success" and x.get("query"):
                                    geo[x["query"]] = x
                except Exception:
                    pass
                if i + 100 < len(ips):
                    await asyncio.sleep(1.2)
        n_ok = 0
        for h in miss:
            ip = ip_of.get(h)
            g = geo.get(ip) if ip else None
            if not g:
                continue
            p = provider_short_of(g)
            if not p:
                continue
            cache[h] = {
                "p": p,
                "cc": str(g.get("countryCode") or "").upper(),
                "asn": (re.search(r"AS\d+", str(g.get("as") or ""), re.I) or [None])[0] if g.get("as") else "",
                "ts": int(time.time() * 1000),
            }
            n_ok += 1
        if n_ok:
            save_asn_cache()
        return n_ok
    except Exception:
        return 0
