"""入口/出口探测扩展（Python bot · 2026-10-27 移植自 Node bot 的 exitprobe）。

链路与 Node 版一致：mihomo 起临时内核，每个节点一个 socks listener，
curl 走各 listener 查 cloudflare trace 出口 IP；入口 IP 用 DoH 解析（失败回退系统 DNS）；
ip-api 批量富化 ASN/地区；最后渲染成可左右滑动的等宽文本表格。

与 Node 版互不干扰：监听端口 22000+（Node 用 21000+），配置目录 probe-py（Node 用 probe）。
"""
from __future__ import annotations

import asyncio
import html
import json
import re
import socket
import subprocess
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

import aiohttp

from convert import dedup_names, sanitize_nodes
from convert import ss2022_key_error


MIHOMO_BIN = "/opt/mihomo-core/mihomo"
PROBE_DIR = "/opt/mihomo-core/probe-py"
PROBE_LISTEN_BASE = 22000
PROBE_MAX_NODES = 60
PROBE_CONC = 12
PROBE_TIMEOUT_S = 8.0
PROBE_ECHO = "https://www.cloudflare.com/cdn-cgi/trace"
IP_API_BATCH = (
    "http://ip-api.com/batch?fields=status,country,countryCode,regionName,"
    "city,isp,org,as,query,mobile,proxy,hosting&lang=zh-CN"
)
DOH_LIST = ["https://1.1.1.1/dns-query", "https://dns.google/resolve"]

CDN_ORG_RX = re.compile(
    r"cloudflare|fastly|cloudfront|akamai|jsdelivr|incapsula|imperva|stackpath|bunny"
    r"|gcore|cdn77|keycdn|azure.*front|google.*front",
    re.I,
)
RESIDENTIAL_RX = re.compile(
    r"broadband|telecom|telekom|mobile|cellular|unicom|chinanet|ctcc|cucc|cmcc"
    r"|comcast|verizon|at&t|kddi|softbank|ntt|hkt|hkbn|pccw|chunghwa|hinet|seednet"
    r"|sonet|sk ?broadband|kt |lg |skt|rakuten|biglobe|ocn|iij|sony|starhub|singtel"
    r"|myrepublic|time |cable|fiber|fibre|dsl|dial|residential|家庭|家宽",
    re.I,
)
BANNER_NAME_RX = re.compile(
    r"(?:^|[|;；·\-–—]\s*)(?:到期|剩余流量|剩余|总流量|官网|公告|通知|订阅|套餐|购买|续费|重置|Expire|Traffic)\s*[:：]",
    re.I,
)

# 地区 key → 该地区应有的国家码（判定「落地与名称不符」）
REGION_TO_CC: dict[str, list[str]] = {
    "HK": ["HK"], "MO": ["MO"], "TW": ["TW"], "JP": ["JP"], "SG": ["SG"], "US": ["US"],
    "KR": ["KR"], "CN": ["CN"], "MY": ["MY"], "TH": ["TH"], "VN": ["VN"], "PH": ["PH"],
    "ID": ["ID"], "IN": ["IN"], "AE": ["AE"], "TR": ["TR"], "DE": ["DE"], "GB": ["GB", "UK"],
    "FR": ["FR"], "NL": ["NL"], "IT": ["IT"], "ES": ["ES"], "BR": ["BR"], "AR": ["AR"],
    "CA": ["CA"], "AU": ["AU"], "RU": ["RU"], "UA": ["UA"], "PL": ["PL"], "SE": ["SE"],
    "CH": ["CH"], "AT": ["AT"], "PT": ["PT"], "DK": ["DK"], "NO": ["NO"], "FI": ["FI"],
    "IE": ["IE"], "BE": ["BE"], "CZ": ["CZ"], "RO": ["RO"], "GR": ["GR"], "IL": ["IL"],
    "SA": ["SA"], "ZA": ["ZA"], "MX": ["MX"], "CL": ["CL"], "NZ": ["NZ"], "EG": ["EG"],
    "PK": ["PK"], "BD": ["BD"], "LK": ["LK"], "KH": ["KH"], "LA": ["LA"], "MM": ["MM"],
    "MN": ["MN"], "KZ": ["KZ"], "IR": ["IR"], "IQ": ["IQ"], "AM": ["AM"], "GE": ["GE"],
    "AZ": ["AZ"], "BY": ["BY"], "LT": ["LT"], "LV": ["LV"], "EE": ["EE"], "BG": ["BG"],
    "HR": ["HR"], "SI": ["SI"], "SK": ["SK"], "HU": ["HU"], "LU": ["LU"], "IS": ["IS"],
    "MT": ["MT"], "CY": ["CY"], "RS": ["RS"], "MD": ["MD"],
}

# 节点名 → 地区 key（轻量版 regionOf：国旗 emoji + 常见中英文关键词；短码走词边界）
REGION_KEYWORDS: list[tuple[str, str, tuple[str, ...]]] = [
    ("HK", "🇭🇰", ("香港", "港", "hong kong", "hongkong", "hkg", "hk")),
    ("MO", "🇲🇴", ("澳门", "澳門", "macau", "macao", "mo")),
    ("TW", "🇹🇼", ("台湾", "臺灣", "台北", "新北", "彰化", "taiwan", "taipei", "tw")),
    ("JP", "🇯🇵", ("日本", "东京", "東京", "大阪", "埼玉", "japan", "tokyo", "osaka", "jp")),
    ("SG", "🇸🇬", ("新加坡", "狮城", "singapore", "sgp", "sg")),
    ("US", "🇺🇸", ("美国", "美國", "洛杉矶", "聖何塞", "圣何塞", "西雅图", "纽约", "凤凰城",
                  "费利蒙", "弗里蒙特", "硅谷", "矽谷", "usa", "united states", "los angeles",
                  "san jose", "seattle", "new york", "america", "us")),
    ("KR", "🇰🇷", ("韩国", "韓國", "首尔", "首爾", "korea", "seoul", "kr")),
    ("CN", "🇨🇳", ("中国", "中國", "回国", "大陆", "上海", "北京", "广州", "深圳", "china")),
    ("MY", "🇲🇾", ("马来西亚", "馬來西亞", "吉隆坡", "马来", "malaysia", "kuala", "kul", "my")),
    ("TH", "🇹🇭", ("泰国", "泰國", "thailand", "bangkok", "th")),
    ("VN", "🇻🇳", ("越南", "vietnam", "viet nam", "vn")),
    ("PH", "🇵🇭", ("菲律宾", "菲律賓", "philippines", "ph")),
    ("ID", "🇮🇩", ("印尼", "印度尼西亚", "indonesia", "id")),
    ("IN", "🇮🇳", ("印度", "india", "mumbai", "in")),
    ("AE", "🇦🇪", ("阿联酋", "阿聯酋", "迪拜", "dubai", "emirates", "ae")),
    ("TR", "🇹🇷", ("土耳其", "turkey", "istanbul", "tr")),
    ("DE", "🇩🇪", ("德国", "德國", "法兰克福", "germany", "frankfurt", "de")),
    ("GB", "🇬🇧", ("英国", "英國", "伦敦", "united kingdom", "london", "britain", "uk")),
    ("FR", "🇫🇷", ("法国", "法國", "巴黎", "france", "paris", "fr")),
    ("NL", "🇳🇱", ("荷兰", "荷蘭", "阿姆斯特丹", "netherlands", "amsterdam", "nl")),
    ("IT", "🇮🇹", ("意大利", "義大利", "italy", "milan", "it")),
    ("ES", "🇪🇸", ("西班牙", "spain", "madrid", "es")),
    ("BR", "🇧🇷", ("巴西", "brazil", "paulo", "br")),
    ("AR", "🇦🇷", ("阿根廷", "argentina", "ar")),
    ("CA", "🇨🇦", ("加拿大", "canada", "toronto", "ca")),
    ("AU", "🇦🇺", ("澳大利亚", "澳洲", "悉尼", "australia", "sydney", "au")),
    ("RU", "🇷🇺", ("俄罗斯", "俄羅斯", "moscow", "russia", "ru")),
    ("UA", "🇺🇦", ("乌克兰", "烏克蘭", "ukraine", "ua")),
    ("PL", "🇵🇱", ("波兰", "波蘭", "poland", "warsaw", "pl")),
    ("SE", "🇸🇪", ("瑞典", "sweden", "stockholm", "se")),
    ("CH", "🇨🇭", ("瑞士", "switzerland", "zurich", "ch")),
]

# ip-api 国家码 → 中文短名（表格「地区」列）
CC_ZH: dict[str, str] = {
    "HK": "香港", "MO": "澳门", "TW": "台湾", "JP": "日本", "SG": "新加坡", "US": "美国",
    "KR": "韩国", "CN": "中国", "MY": "马来", "TH": "泰国", "VN": "越南", "PH": "菲律宾",
    "ID": "印尼", "IN": "印度", "AE": "阿联酋", "TR": "土耳其", "DE": "德国", "GB": "英国",
    "FR": "法国", "NL": "荷兰", "IT": "意大利", "ES": "西班牙", "BR": "巴西", "AR": "阿根廷",
    "CA": "加拿大", "AU": "澳洲", "RU": "俄罗斯", "UA": "乌克兰", "PL": "波兰", "SE": "瑞典",
    "CH": "瑞士", "AT": "奥地利", "PT": "葡萄牙", "DK": "丹麦", "NO": "挪威", "FI": "芬兰",
    "IE": "爱尔兰", "BE": "比利时", "CZ": "捷克", "RO": "罗马尼亚", "GR": "希腊", "IL": "以色列",
    "SA": "沙特", "ZA": "南非", "MX": "墨西哥", "CL": "智利", "NZ": "新西兰", "EG": "埃及",
    "PK": "巴基斯坦", "BD": "孟加拉", "LK": "斯里兰卡", "KH": "柬埔寨", "LA": "老挝",
    "MM": "缅甸", "MN": "蒙古", "KZ": "哈萨克", "IR": "伊朗", "IQ": "伊拉克", "AM": "亚美尼亚",
    "GE": "格鲁吉亚", "AZ": "阿塞拜疆", "BY": "白俄", "LT": "立陶宛", "LV": "拉脱维亚",
    "EE": "爱沙尼亚", "BG": "保加利亚", "HR": "克罗地亚", "SI": "斯洛文尼亚", "SK": "斯洛伐克",
    "HU": "匈牙利", "LU": "卢森堡", "IS": "冰岛", "MT": "马耳他", "CY": "塞浦路斯",
    "RS": "塞尔维亚", "MD": "摩尔多瓦",
}

PROBE_LOCK = asyncio.Lock()

# ────────── 基础工具 ──────────

def clean_name(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[\u200b-\u200f\u2028\u2029\ufeff]", "", str(s or ""))).strip()


def is_banner_node(n: dict[str, Any]) -> bool:
    sv = str(n.get("server") or "")
    if re.fullmatch(r"(127\.0\.0\.1|0\.0\.0\.0|localhost|::1)", sv, re.I):
        return True
    return bool(BANNER_NAME_RX.search(clean_name(n.get("name") or "")))


def region_of(name: str) -> tuple[str, str]:
    """节点名 → (地区key, flag)。key 为空表示无法识别。

    两级匹配：中文/长词直接子串命中；两字母短码（hk/us/…）用词边界
    正则，避免「ShenzhenMUS」这类连体词误命中。
    """
    s = clean_name(name)
    low = s.lower()
    short_words: list[tuple[str, str]] = []
    for key, flag, words in REGION_KEYWORDS:
        for w in words:
            if len(w) <= 2 and w.isascii() and w.isalpha():
                short_words.append((key, w))
                continue
            if w in low or w in s:
                return key, flag
    for key, w in short_words:
        if re.search(rf"(?<![a-z]){w}(?![a-z])", low):
            return key, ""
    return "", ""


def cell_width(s: str) -> int:
    w = 0
    for ch in str(s):
        c = ord(ch)
        wide = c >= 0x1100 and (
            c <= 0x115F or c == 0x2329 or c == 0x232A
            or (0x2E80 <= c <= 0xA4CF and c != 0x303F)
            or (0xAC00 <= c <= 0xD7A3)
            or (0xF900 <= c <= 0xFAFF)
            or (0xFE30 <= c <= 0xFE6F)
            or (0xFF00 <= c <= 0xFF60)
            or (0xFFE0 <= c <= 0xFFE6)
            or (0x1F000 <= c <= 0x1FAFF)
            or (0x20000 <= c <= 0x3FFFD)
        )
        w += 2 if wide else 1
    return w


def fit_cell(v: Any, width: int) -> str:
    s = re.sub(r"\s+", " ", str(v if v is not None else "")).strip()
    if cell_width(s) <= width:
        return s
    out, w = "", 0
    for ch in s:
        cw = cell_width(ch)
        if w + cw > width - 1:
            break
        out += ch
        w += cw
    return out + "…"


def asn_short(geo: dict[str, Any] | None) -> str:
    m = re.search(r"\bAS\d+\b", str((geo or {}).get("as") or ""), re.I)
    return m.group(0).upper() if m else "?"


def asn_org_text(geo: dict[str, Any] | None) -> str:
    if not geo:
        return "-"
    asn = asn_short(geo)
    org = re.sub(r"\s+", " ", str(geo.get("org") or geo.get("isp") or "")).strip()
    parts = [asn if asn != "?" else "", org]
    return " ".join(p for p in parts if p) or "-"


def region_zh(geo: dict[str, Any] | None) -> str:
    cc = str((geo or {}).get("countryCode") or "").upper()
    if cc in CC_ZH:
        return CC_ZH[cc]
    city = str((geo or {}).get("city") or "").strip()
    return city or "-"


def verdict_plain(r: dict[str, Any]) -> str:
    if not r.get("xIp"):
        return "失败"
    base = {"direct": "直连", "cdn": "CDN", "relay": "中转"}.get(r.get("kind"), "中转")
    return base + ("·家宽" if r.get("residential") else "")


# ────────── DoH 解析入口 IP ──────────

async def _doh_resolve(session: aiohttp.ClientSession, host: str, rtype: str) -> dict[str, Any] | None:
    for base in DOH_LIST:
        try:
            sep = "&" if "?" in base else "?"
            url = f"{base}{sep}name={host}&type={rtype}"
            async with session.get(url, headers={"accept": "application/dns-json"},
                                   timeout=aiohttp.ClientTimeout(total=4)) as resp:
                if resp.status != 200:
                    continue
                j = await resp.json(content_type=None)
            ips = [str(a.get("data")).strip() for a in (j.get("Answer") or [])
                   if a.get("type") in (1, 28) and a.get("data")]
            if ips:
                return {"ips": ips, "via": f"DoH {base.split('//')[-1]}"}
        except Exception:
            continue
    return None


async def resolve_entry_ips(session: aiohttp.ClientSession, host: str) -> dict[str, Any]:
    h = str(host or "").strip()
    if not h:
        return {"ips": [], "via": ""}
    if re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", h) or ":" in h:
        return {"ips": [h], "via": "literal"}
    doh = await _doh_resolve(session, h, "A") or await _doh_resolve(session, h, "AAAA")
    if doh:
        return doh
    loop = asyncio.get_running_loop()
    try:
        v4 = await loop.run_in_executor(None, lambda: socket.getaddrinfo(h, None, socket.AF_INET))
        ips = sorted({x[4][0] for x in v4})
        if ips:
            return {"ips": ips, "via": "系统 DNS"}
    except Exception:
        pass
    try:
        v6 = await loop.run_in_executor(None, lambda: socket.getaddrinfo(h, None, socket.AF_INET6))
        ips = sorted({x[4][0] for x in v6})
        if ips:
            return {"ips": ips, "via": "系统 DNS"}
    except Exception:
        pass
    return {"ips": [], "via": ""}


# ────────── mihomo 配置与探测 ──────────

async def _wait_probe_port(port: int, timeout_s: float) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout_s:
        try:
            _, w = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", port), timeout=0.8)
            w.close()
            return True
        except Exception:
            await asyncio.sleep(0.2)
    return False


async def _probe_exit_via_port(session: aiohttp.ClientSession, port: int) -> dict[str, Any]:
    try:
        async with session.get(
            PROBE_ECHO,
            proxy=f"socks5://127.0.0.1:{port}",
            timeout=aiohttp.ClientTimeout(total=PROBE_TIMEOUT_S),
        ) as resp:
            text = await resp.text()
        ip = ""
        loc = ""
        for line in text.splitlines():
            if line.startswith("ip="):
                ip = line[3:].strip()
            elif line.startswith("loc="):
                loc = line[4:].strip()
        if not ip:
            return {"err": "no ip in trace"}
        return {"ip": ip, "loc": loc}
    except Exception as exc:
        return {"err": str(exc)[:60]}


async def _ip_api_batch(session: aiohttp.ClientSession, ips: list[str]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    uniq = list(dict.fromkeys(ip for ip in ips if ip))
    for i in range(0, len(uniq), 100):
        chunk = uniq[i:i + 100]
        try:
            async with session.post(IP_API_BATCH, json=chunk,
                                    timeout=aiohttp.ClientTimeout(total=12)) as resp:
                if resp.status == 200:
                    arr = await resp.json(content_type=None)
                    for x in (arr if isinstance(arr, list) else []):
                        if isinstance(x, dict) and x.get("status") == "success" and x.get("query"):
                            out[x["query"]] = x
        except Exception:
            pass
        if i + 100 < len(uniq):
            await asyncio.sleep(1.2)  # 免费档 45 次/分钟
    return out


async def _validate_config(cfg: Path) -> tuple[bool, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            str(MIHOMO_BIN), "-t", "-d", str(cfg.parent), "-f", str(cfg),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=20)
        text = out.decode("utf-8", "replace")
        # 2026-10-28：and/or 混用没加括号。mihomo -t 失败时往往也会打印
        # "configuration file ..."，于是这条恒为真，配置校验形同虚设，坏配置照样往下跑。
        low = text.lower()
        ok = proc.returncode == 0 or ("successful" in low and "error" not in low and "invalid" not in low)
        return ok, text[-300:]
    except Exception as exc:
        return False, str(exc)[:200]


# ────────── curl 出口查询（aiohttp 不支持 socks 代理，用 curl --socks5-hostname）──────────

async def _probe_exit_via_port_curl(port: int) -> dict[str, Any]:
    loop = asyncio.get_running_loop()

    def _run() -> dict[str, Any]:
        try:
            r = subprocess.run(
                ["curl", "-sS", "--max-time", str(int(PROBE_TIMEOUT_S)),
                 "--socks5-hostname", f"127.0.0.1:{port}", PROBE_ECHO],
                capture_output=True, text=True, timeout=PROBE_TIMEOUT_S + 2)
            out = r.stdout or ""
            ip = loc = ""
            for line in out.splitlines():
                if line.startswith("ip="):
                    ip = line[3:].strip()
                elif line.startswith("loc="):
                    loc = line[4:].strip()
            if not ip:
                return {"err": (r.stderr or "no ip in trace").strip()[:60]}
            return {"ip": ip, "loc": loc}
        except Exception as exc:
            return {"err": str(exc)[:60]}

    return await loop.run_in_executor(None, _run)


# ────────── 探测主流程 ──────────

async def run_exit_probe(
    sub_name: str,
    nodes: list[dict[str, Any]],
    on_progress: Callable[[str], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """对一批节点做入口/出口探测，返回 {ok, rows, stat, ...} 或 {err}。

    rows 元素：{name, node, claimed, eIp, eGeo, xIp, xGeo, xCC, eVia, kind,
    mismatch, residential}。
    """
    async with PROBE_LOCK:  # 同一时间只跑一个探测（mihomo 端口段固定）
        real = [n for n in nodes if not is_banner_node(n)]
        if not real:
            return {"err": "⚠️ 订阅里全是占位/公告节点，没有可探测的真实节点。"}
        total = len(real)
        truncated = total > PROBE_MAX_NODES
        real = real[:PROBE_MAX_NODES]

        async def _prog(text: str) -> None:
            if on_progress:
                try:
                    await on_progress(text)
                except Exception:
                    pass

        await _prog(f"🔍 <b>探测入口/出口</b> · {html.escape(str(sub_name))}\n<i>生成探测配置…</i>")

        # 借用 convert 的字段消毒（sanitize 会剔除 server/port 缺失的畸形节点），
        # 再 1:1 生成每个节点的 Clash 单行 YAML —— 名称不变，与 items 严格对齐。
        clean = dedup_names(sanitize_nodes(real))
        if not clean:
            return {"err": "⚠️ 没有可探测的节点（都缺必填字段）。"}
        items: list[dict[str, Any]] = []
        dropped: list[dict[str, str]] = []
        for n in clean:
            # 2026-10-30：SS2022 密钥不合法会让 mihomo 拒载整份配置，
            # 一个坏节点就能废掉整批探测 —— 先剔除，报告里标注。
            why = ss2022_key_error(n)
            if why:
                dropped.append({"name": str(n.get("name") or n.get("server") or "?"), "why": why})
                continue
            y = _node_yaml(n)
            if not y:
                continue
            items.append({"name": str(n.get("name") or n.get("server") or ""), "node": n, "yaml": y})
        if not items:
            return {"err": "⚠️ 没有可探测的节点（都缺必填字段，或被内核规则剔除）。"}

        cfg = build_probe_config(items)

        ok, out = await _validate_config(cfg)
        if not ok:
            return {"err": f"❌ 探测配置被内核拒绝：\n<blockquote>{html.escape(out[-200:])}</blockquote>"}

        boot_err = ""
        proc = None
        # 2026-11-15：治理内核进程泄漏。早期 proc.kill() 之后没有 wait()，
        # 内核被 kill 但无人回收，ppid 落到 1 变孤儿，继续占端口吃内存
        # （实测线上累积 3 个 /opt/mihomo-core/probe-py 孤儿）。
        try:
            # 2026-11-27：pkill 最长 3s，别在事件循环里同步等。
            await asyncio.to_thread(
                subprocess.run, ["pkill", "-9", "-f", "mihomo -d /opt/mihomo-core/probe-py"],
                capture_output=True, timeout=3,
            )
        except Exception:  # noqa: BLE001
            pass
        try:
            proc = await asyncio.create_subprocess_exec(
                str(MIHOMO_BIN), "-d", str(cfg.parent), "-f", str(cfg),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        except Exception as exc:
            return {"err": f"❌ 探测内核启动失败：{html.escape(str(exc)[:120])}"}

        async def _drain() -> None:
            nonlocal boot_err
            try:
                data = await proc.stderr.read()
                boot_err = data.decode("utf-8", "replace")[-1500:]
            except Exception:
                pass

        drainer = asyncio.ensure_future(_drain())
        try:
            if not await _wait_probe_port(items[0]["port"], 10):
                tail = html.escape(boot_err[-120:]) if boot_err else ""
                return {"err": "❌ 探测内核启动失败" + (f"：{tail}" if tail else "")}

            await _prog(f"🔍 <b>探测入口/出口</b> · {html.escape(str(sub_name))}\n<i>{len(items)} 个节点，查出口 IP…</i>")

            done = 0
            sem = asyncio.Semaphore(PROBE_CONC)

            async def one(it: dict[str, Any]) -> dict[str, Any]:
                nonlocal done
                async with sem:
                    exit_res = await _probe_exit_via_port_curl(it["port"])
                done += 1
                if done % 10 == 0 and done < len(items):
                    await _prog(f"🔍 <b>探测中</b> · {done}/{len(items)}\n<i>查出口 IP…</i>")
                return {"name": it["name"], "node": it["node"], "exit": exit_res}

            results = list(await asyncio.gather(*(one(it) for it in items)))

            await _prog("🔍 <b>富化信息</b> · 解析入口 / 查 ASN / 地区…")

            entry_ips: dict[str, dict[str, Any]] = {}
            doh_via: list[str] = []
            sys_dns = 0
            unresolved = 0
            async with aiohttp.ClientSession() as session:
                for r in results:
                    res = await resolve_entry_ips(session, str(r["node"].get("server") or ""))
                    entry_ips[r["name"]] = res
                    via = str(res.get("via") or "")
                    if via.startswith("DoH"):
                        if via not in doh_via:
                            doh_via.append(via)
                    elif via == "系统 DNS":
                        sys_dns += 1
                    elif not via:
                        unresolved += 1
                all_ips: list[str] = []
                for r in results:
                    ex = r.get("exit") or {}
                    if ex.get("ip"):
                        all_ips.append(ex["ip"])
                    all_ips.extend((entry_ips.get(r["name"]) or {}).get("ips") or [])
                geo = await _ip_api_batch(session, all_ips)
        finally:
            drainer.cancel()
            if proc is not None:
                try:
                    proc.kill()
                except Exception:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5)
                except Exception:
                    pass
            try:
                cfg.unlink(missing_ok=True)
            except Exception:
                pass

        rows = _calc_rows(results, entry_ips, geo)
        stat = _calc_stat(rows)
        return {
            "ok": True,
            "rows": rows,
            "dropped": dropped,
            "stat": stat,
            "total": total,
            "truncated": truncated,
            "dns": {"doh": doh_via, "system": sys_dns, "unresolved": unresolved},
        }


def build_probe_config(items: list[dict[str, Any]]) -> Path:
    """每个节点一个 socks listener；items 携带各自的单行 YAML。"""
    d = Path(PROBE_DIR)
    d.mkdir(parents=True, exist_ok=True)
    lines = ["mode: global", "log-level: silent", "allow-lan: false", "", "proxies:"]
    lines.extend("  - " + it["yaml"] for it in items)
    lines.append("")
    lines.append("listeners:")
    for i, it in enumerate(items):
        port = PROBE_LISTEN_BASE + i
        it["port"] = port
        lines.append(
            f"  - {{name: probe{i}, type: socks, listen: 127.0.0.1, port: {port}, "
            f"proxy: {json.dumps(it['name'], ensure_ascii=False)}}}"
        )
    lines.append("")
    lines.append("rules:")
    lines.append("  - MATCH,DIRECT")
    cfg = d / "probe.yaml"
    cfg.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return cfg


def _node_yaml(n: dict[str, Any]) -> str | None:
    """节点 → Clash 单行 flow-style YAML（mihomo 兼容），字段缺失返回 None。"""
    if not n.get("server") or not n.get("port"):
        return None
    t = str(n.get("type") or "")
    if t in ("", "unknown"):
        return None
    fields: list[str] = []
    for k, v in n.items():
        if k in ("share", "raw") or v in ("", None):
            continue
        if isinstance(v, bool) or isinstance(v, int) or isinstance(v, float):
            fields.append(f"{k}: {str(v).lower() if isinstance(v, bool) else v}")
        elif isinstance(v, dict):
            fields.append(f"{k}: {json.dumps(v, ensure_ascii=False)}")
        elif isinstance(v, list):
            fields.append(f"{k}: [{', '.join(_yaml_scalar(str(x)) for x in v)}]")
        else:
            fields.append(f"{k}: {_yaml_scalar(str(v))}")
    if not fields:
        return None
    return "{" + ", ".join(fields) + "}"


def _yaml_scalar(s: str) -> str:
    if s == "":
        return '""'
    if any(ch in s for ch in ",{}[]#&*!|>'\"%@`") or s != s.strip() or ":" in s:
        return json.dumps(s, ensure_ascii=False)
    return s

# ────────── 表格渲染（Telegram <pre>，可左右滑动）──────────

EXIT_TBL_W = [18, 16, 6, 30, 16, 6, 30, 10]
EXIT_TBL_HEAD = ["节点", "入口 IP", "地区", "入口 ASN / 企业", "出口 IP", "地区", "出口 ASN / 企业", "判定"]
EXIT_TBL_BUDGET = 3700
EXIT_MSG_MAX = 4096


def table_border(widths: list[int], pos: str) -> str:
    if pos == "top":
        left, mid, right = "┌", "┬", "┐"
    elif pos == "bottom":
        left, mid, right = "└", "┴", "┘"
    else:
        left, mid, right = "├", "┼", "┤"
    return left + mid.join("─" * (w + 2) for w in widths) + right


def table_line(cells: list[str], widths: list[int]) -> str:
    out = []
    for c, w in zip(cells, widths):
        s = fit_cell(c, w)
        pad = w - cell_width(s)
        out.append(" " + s + " " * max(pad, 0) + " ")
    return "│" + "│".join(out) + "│"


def _probe_row_cells(r: dict[str, Any]) -> list[str]:
    name = str((r.get("node") or {}).get("name") or r.get("name") or "")
    return [
        ("!" if r.get("mismatch") else "") + name,
        r.get("eIp") or "解析失败",
        region_zh(r.get("eGeo")),
        asn_org_text(r.get("eGeo")),
        r.get("xIp") or "探测失败",
        region_zh(r.get("xGeo")),
        asn_org_text(r.get("xGeo")),
        verdict_plain(r),
    ]


def exit_table_messages(
    sub_name: str,
    data: dict[str, Any],
    opts: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """生成 1..N 条消息（每条 < 4096 字符）：统计头 + 分段等宽表格。"""
    opts = opts or {}
    rows = data.get("rows") or []
    stat = data.get("stat") or {}
    ok_n = sum(1 for r in rows if r.get("xIp"))
    meta = [f"{len(rows)} 个节点", f"成功 {ok_n}"]
    if data.get("truncated"):
        meta.append(f"原 {data.get('total')} 个 · 仅查前 {len(rows)}")
    if (opts.get("cachedAt")):
        meta.append(f"缓存 {time.strftime('%H:%M', time.localtime(opts['cachedAt']))}")
    dns = data.get("dns") or {}
    if dns.get("doh"):
        meta.append(dns["doh"][0])
    if dns.get("system"):
        meta.append(f"系统 DNS {dns['system']} 个")

    head = [
        f"🔍 <b>入口 / 出口探测</b> · {html.escape(str(sub_name))}",
        f"<i>{' · '.join(meta)}</i>",
        f"🔗 直连 <b>{stat.get('direct', 0)}</b> · ☁️ CDN <b>{stat.get('cdn', 0)}</b>"
        f" · 🔀 中转 <b>{stat.get('relay', 0)}</b> · ❌ 失败 <b>{stat.get('fail', 0)}</b>"
        + (f" · 🏠 家宽 <b>{stat['residential']}</b>" if stat.get("residential") else "")
        + (f" · ⚠️ 落地不符 <b>{stat['mismatch']}</b>" if stat.get("mismatch") else ""),
    ]

    top = table_border(EXIT_TBL_W, "top")
    mid = table_border(EXIT_TBL_W, "mid")
    bottom = table_border(EXIT_TBL_W, "bottom")
    head_row = table_line(EXIT_TBL_HEAD, EXIT_TBL_W)
    body = [table_line(_probe_row_cells(r), EXIT_TBL_W) for r in rows]

    fixed = len("\n".join(head)) + len(top) + len(head_row) + len(mid) + len(bottom) + 160
    chunks: list[list[str]] = []
    cur: list[str] = []
    length = 0
    for line in body:
        if cur and length + len(line) + 1 + fixed > EXIT_TBL_BUDGET:
            chunks.append(cur)
            cur = []
            length = 0
        cur.append(line)
        length += len(line) + 1
    if cur or not chunks:
        chunks.append(cur)

    total = len(chunks)
    msgs = []
    for i, lines in enumerate(chunks):
        parts = []
        if i == 0:
            parts.extend(head)
        parts.append(f"<pre>{html.escape(chr(10).join([top, head_row, mid, *lines, bottom]))}</pre>")
        if total > 1:
            parts.append(f"<i>第 {i + 1}/{total} 段</i>")
        if i == 0:
            parts.append("<i>← 左右滑动查看全部列 · 长按可复制 →</i>")
        msgs.append({
            "text": "\n".join(parts),
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
            "last": i == total - 1,
        })
    return msgs

# ────────── 行分类与统计 ──────────

def _calc_rows(
    results: list[dict[str, Any]],
    entry_ips: dict[str, dict[str, Any]],
    geo: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for r in results:
        n = r["node"]
        key, _flag = region_of(n.get("name") or "")
        claimed = {"key": key, "flag": _flag}
        e_raw = entry_ips.get(r["name"]) or {}
        e_list = e_raw.get("ips") or []
        e_ip = e_list[0] if e_list else ""
        e_geo = geo.get(e_ip) if e_ip else None
        ex = r.get("exit") or {}
        x_ip = ex.get("ip") or ""
        x_geo = geo.get(x_ip) if x_ip else None
        x_cc = str((x_geo or {}).get("countryCode") or ex.get("loc") or "").upper()

        kind = "fail"
        mismatch = False
        residential = False
        if x_ip:
            if e_ip and x_ip == e_ip:
                kind = "direct"
            elif e_geo and CDN_ORG_RX.search(f"{e_geo.get('as') or ''} {e_geo.get('isp') or ''}"):
                kind = "cdn"
            else:
                kind = "relay"
            if x_geo and RESIDENTIAL_RX.search(
                    f"{x_geo.get('isp') or ''} {x_geo.get('org') or ''} {x_geo.get('as') or ''}"):
                residential = True
            if key:
                want = REGION_TO_CC.get(key, [key])
                if x_cc and x_cc not in want:
                    mismatch = True
        rows.append({
            "name": r["name"], "node": n, "claimed": claimed,
            "eIp": e_ip, "eGeo": e_geo, "xIp": x_ip, "xGeo": x_geo, "xCC": x_cc,
            "eVia": e_raw.get("via") or "", "kind": kind,
            "mismatch": mismatch, "residential": residential,
        })
    return rows


def _calc_stat(rows: list[dict[str, Any]]) -> dict[str, int]:
    stat = {"direct": 0, "cdn": 0, "relay": 0, "mismatch": 0, "residential": 0, "fail": 0}
    for r in rows:
        if r.get("xIp"):
            stat[r["kind"]] = stat.get(r["kind"], 0) + 1
            if r.get("residential"):
                stat["residential"] += 1
            if r.get("mismatch"):
                stat["mismatch"] += 1
        else:
            stat["fail"] += 1
    return stat
