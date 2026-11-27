"""入口/出口探测结果 → 可左右滑动的网页表格（2026-10-28）。

为什么用网页：Telegram 消息里的 <pre> 文字块没有横向滚动，超宽只会折行，
列一多必然散架；图片则会被客户端适配缩放。只有 HTML 容器（overflow-x:auto）
才能真正左右滑动。

页面缓存在内存 _PROBE_PAGES（30 分钟），由 bot 跑完探测后写入。
"""
from __future__ import annotations

import html
import time
from typing import Any

from probe_ext import _calc_stat, asn_short, clean_name, region_zh, verdict_plain

PAGE_TTL = 30 * 60          # 页面有效期 30 分钟
MAX_PAGES = 30              # 最多保留多少张

_EMOJI_FLAG = {
    "HK": "\U0001F1ED\U0001F1F0", "MO": "\U0001F1F2\U0001F1F4",
    "TW": "\U0001F1F9\U0001F1FC", "JP": "\U0001F1EF\U0001F1F5",
    "SG": "\U0001F1F8\U0001F1EC", "US": "\U0001F1FA\U0001F1F8",
    "KR": "\U0001F1F0\U0001F1F7", "CN": "\U0001F1E8\U0001F1F3",
    "MY": "\U0001F1F2\U0001F1FE", "TH": "\U0001F1F9\U0001F1ED",
    "VN": "\U0001F1FB\U0001F1F3", "PH": "\U0001F1F5\U0001F1ED",
    "ID": "\U0001F1EE\U0001F1E9", "IN": "\U0001F1EE\U0001F1F3",
    "AE": "\U0001F1E6\U0001F1EA", "TR": "\U0001F1F9\U0001F1F7",
    "DE": "\U0001F1E9\U0001F1EA", "GB": "\U0001F1EC\U0001F1E7",
    "FR": "\U0001F1EB\U0001F1F7", "NL": "\U0001F1F3\U0001F1F1",
    "IT": "\U0001F1EE\U0001F1F9", "ES": "\U0001F1EA\U0001F1F8",
    "BR": "\U0001F1E7\U0001F1F7", "CA": "\U0001F1E8\U0001F1E6",
    "AU": "\U0001F1E6\U0001F1FA", "RU": "\U0001F1F7\U0001F1FA",
}

_PAGES: dict[str, dict[str, Any]] = {}

CSS = """
:root{color-scheme:light dark}
*{box-sizing:border-box;-webkit-text-size-adjust:100%}
body{margin:0;padding:14px 12px 28px;background:#f7f8fa;color:#111827;
font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Noto Sans CJK SC",sans-serif}
h1{margin:0 0 4px;font-size:19px;font-weight:700}
.meta{margin:0 0 3px;color:#6b7280;font-size:12.5px}
.stat{display:flex;flex-wrap:wrap;gap:6px;margin:10px 0 14px}
.chip{padding:3px 9px;border-radius:999px;background:#fff;border:1px solid #e5e7eb;
font-size:12.5px;color:#374151}
.chip b{font-weight:700;color:#111827}
h2{margin:16px 0 7px;font-size:14px;font-weight:600;color:#374151}
.hint{margin:0 0 6px;color:#9ca3af;font-size:11.5px}
.scroll{overflow-x:auto;-webkit-overflow-scrolling:touch;background:#fff;
border:1px solid #e5e7eb;border-radius:12px}
table{border-collapse:separate;border-spacing:0;width:max-content;min-width:100%;
font-size:13.5px;white-space:nowrap}
th,td{padding:9px 12px;text-align:left;border-bottom:1px solid #f0f1f3}
th{position:sticky;top:0;background:#fafbfc;color:#6b7280;font-weight:600;
font-size:12.5px;border-bottom:1px solid #e5e7eb;z-index:1}
tbody tr:last-child td{border-bottom:none}
tbody tr:nth-child(even){background:#fcfcfd}
.n{font-weight:500;color:#111827}
.ip{color:#1d4ed8;font-variant-numeric:tabular-nums}
.ip.bad{color:#b91c1c;font-weight:500}
.ok{color:#059669;font-weight:600}
.mid{color:#d97706;font-weight:600}
.bad{color:#b91c1c;font-weight:600}
.dim{color:#9ca3af}
.note{margin:14px 0 0;color:#9ca3af;font-size:11.5px;line-height:1.6}
@media (prefers-color-scheme:dark){
body{background:#0f1115;color:#e5e7eb}
.scroll{background:#161a20;border-color:#252b33}
th{background:#1b2027;color:#9ca3af;border-bottom-color:#252b33}
th,td{border-bottom-color:#1f242b}
tbody tr:nth-child(even){background:#141920}
.chip{background:#161a20;border-color:#252b33;color:#cbd5e1}
.chip b,.n{color:#e5e7eb}
h2{color:#cbd5e1}
.ip{color:#60a5fa}
}
"""


def _e(v: Any) -> str:
    return html.escape("" if v is None else str(v))


def _flag(cc: str) -> str:
    return _EMOJI_FLAG.get(str(cc or "").upper(), "")


def _asn(geo: dict[str, Any] | None) -> str:
    a = asn_short(geo)
    return "-" if a == "?" else a


def _cell(cls: str, text: str) -> str:
    return '<td class="%s">%s</td>' % (cls, _e(text))


def build_probe_page(sub_name: str, data: dict[str, Any],
                     cached_at: float | None = None) -> str:
    rows = data.get("rows") or []
    stat = data.get("stat") or _calc_stat(rows)
    ok_n = sum(1 for r in rows if r.get("xIp"))
    meta = ["%d 个节点" % len(rows), "成功 %d" % ok_n]
    if data.get("truncated"):
        meta.append("原 %s 个 · 仅查前 %d" % (data.get("total"), len(rows)))
    if cached_at:
        meta.append("缓存 " + time.strftime("%H:%M", time.localtime(cached_at)))
    dns = data.get("dns") or {}
    if dns.get("doh"):
        meta.append("入口解析 " + str(dns["doh"][0]))

    chips = [("直连", stat.get("direct", 0)), ("CDN", stat.get("cdn", 0)),
             ("中转", stat.get("relay", 0)), ("失败", stat.get("fail", 0))]
    chip_html = "".join('<span class="chip">%s <b>%s</b></span>' % (k, v) for k, v in chips)
    if stat.get("residential"):
        chip_html += '<span class="chip">家宽 <b>%s</b></span>' % stat["residential"]
    if stat.get("mismatch"):
        chip_html += '<span class="chip">落地不符 <b>%s</b></span>' % stat["mismatch"]

    entry_rows = []
    exit_rows = []
    for r in rows:
        nm = str((r.get("node") or {}).get("name") or r.get("name") or "")
        cc_e = str(((r.get("eGeo") or {}).get("countryCode") or "")).upper()
        cc_x = str(((r.get("xGeo") or {}).get("countryCode") or r.get("xCC") or "")).upper()
        pref = "! " if r.get("mismatch") else ""
        name_cell = _cell("n", pref + _flag(cc_e) + " " + clean_name(nm))
        entry_rows.append(
            "<tr>" + name_cell
            + _cell("ip" if r.get("eIp") else "ip bad", r.get("eIp") or "解析失败")
            + _cell("" if r.get("eGeo") else "dim", region_zh(r.get("eGeo")))
            + _cell("" if r.get("eGeo") else "dim", str((r.get("eGeo") or {}).get("org")
                                                        or (r.get("eGeo") or {}).get("isp") or "-"))
            + _cell("", _asn(r.get("eGeo")))
            + "</tr>")
        v = verdict_plain(r)
        vcls = "ok" if v.startswith("直连") else ("mid" if v.startswith(("中转", "CDN")) else "bad")
        exit_rows.append(
            "<tr>" + name_cell
            + _cell("ip" if r.get("xIp") else "ip bad", r.get("xIp") or "探测失败")
            + _cell("" if r.get("xGeo") else "dim", region_zh(r.get("xGeo")))
            + _cell("" if r.get("xGeo") else "dim", str((r.get("xGeo") or {}).get("org")
                                                        or (r.get("xGeo") or {}).get("isp") or "-"))
            + _cell("", _asn(r.get("xGeo")))
            + _cell(vcls, v)
            + "</tr>")

    return """<!doctype html><html lang="zh-CN"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>入口 / 出口探测 · %s</title>
<meta name="description" content="直连 %s · 中转 %s · 失败 %s">
<meta property="og:title" content="入口 / 出口探测 · %s">
<meta property="og:description" content="%s 个节点 · 直连 %s · 中转 %s · 失败 %s">
<meta property="og:type" content="website">
<style>%s</style>
</head><body>
<h1>入口 / 出口探测</h1>
<p class="meta">%s</p>
<p class="meta">%s</p>
<div class="stat">%s</div>

<h2>入口（客户端连到的地址）</h2>
<p class="hint">← 左右滑动表格看全部列</p>
<div class="scroll"><table>
<thead><tr><th>节点</th><th>入口 IP</th><th>地区</th><th>运营商 / 企业</th><th>ASN</th></tr></thead>
<tbody>%s</tbody></table></div>

<h2>出口（流量最终出去的 IP）</h2>
<p class="hint">← 左右滑动表格看全部列</p>
<div class="scroll"><table>
<thead><tr><th>节点</th><th>出口 IP</th><th>地区</th><th>运营商 / 企业</th><th>ASN</th><th>判定</th></tr></thead>
<tbody>%s</tbody></table></div>

<p class="note">入口 = 客户端连到的地址；出口 = 流量最终出去的 IP，两者相同即直连。<br>
! = 出口地区与节点名不符（伪落地）。表格可左右滑动，长按可复制。</p>
</body></html>""" % (
        _e(sub_name), stat.get("direct", 0), stat.get("relay", 0), stat.get("fail", 0),
        _e(sub_name), len(rows), stat.get("direct", 0), stat.get("relay", 0), stat.get("fail", 0),
        CSS, _e(sub_name), _e(" · ".join(meta)), chip_html,
        "".join(entry_rows), "".join(exit_rows),
    )


def remember_page(code: str, sub_name: str, data: dict[str, Any],
                  cached_at: float | None = None) -> bool:
    try:
        _PAGES[code] = {"at": time.time(),
                        "html": build_probe_page(sub_name, data, cached_at)}
        if len(_PAGES) > MAX_PAGES:
            oldest = sorted(_PAGES, key=lambda k: _PAGES[k]["at"])[:len(_PAGES) - MAX_PAGES]
            for k in oldest:
                _PAGES.pop(k, None)
        return True
    except Exception:
        return False


def get_page(code: str) -> str | None:
    hit = _PAGES.get(code)
    if not hit or time.time() - hit["at"] > PAGE_TTL:
        return None
    return hit["html"]
