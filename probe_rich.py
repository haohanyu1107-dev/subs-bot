"""入口/出口探测 → Telegram Rich Message 原生表格（sendRichMessage）。

表格直接显示在对话框里：带边框、斑马纹，列宽超出时表格本身可左右滑动。
限制：整条 32768 字符 / 500 个块（每行算一个块）/ 每表最多 20 列。
"""
from __future__ import annotations

import html
import re
import time
from typing import Any

from probe_ext import _calc_stat, asn_short, clean_name, region_zh, verdict_plain

RICH_MAX_ROWS = 60
RICH_MAX_CHARS = 32000


def _e(v: Any) -> str:
    s = "" if v is None else str(v)
    return html.escape(s if s.strip() else "-", quote=False)


def _asn(geo: dict[str, Any] | None) -> str:
    a = asn_short(geo)
    return "-" if a == "?" else a


def _org(geo: dict[str, Any] | None) -> str:
    g = geo or {}
    return re.sub(r"\s+", " ", str(g.get("org") or g.get("isp") or "")).strip() or "-"


def _node_name(r: dict[str, Any]) -> str:
    # 保留节点原名里的国旗 emoji（参考样式就是带旗显示）
    nm = clean_name((r.get("node") or {}).get("name") or r.get("name") or "")
    if len(nm) > 40:
        nm = nm[:39] + "…"
    return ("! " if r.get("mismatch") else "") + (nm or "-")


def _table(head: list[str], rows: list[list[Any]]) -> str:
    h = "<tr>" + "".join(f"<th>{_e(x)}</th>" for x in head) + "</tr>"
    body = "".join("<tr>" + "".join(f"<td>{_e(c)}</td>" for c in row) + "</tr>" for row in rows)
    return f"<table bordered striped>{h}{body}</table>"


def build_rich_html(sub_name: str, data: dict[str, Any], cached_at: float | None = None) -> str:
    all_rows = data.get("rows") or []
    stat = data.get("stat") or _calc_stat(all_rows)
    rows = all_rows[:RICH_MAX_ROWS]
    ok_n = sum(1 for r in all_rows if r.get("xIp"))
    uniq_entry = len({r.get("eIp") for r in all_rows if r.get("eIp")})

    meta = [f"节点 {len(all_rows)} 个", f"唯一入口 {uniq_entry} 个", f"成功 {ok_n}"]
    if data.get("truncated"):
        meta.append(f"原 {data.get('total')} 个·仅查前 {len(all_rows)}")
    if len(all_rows) > len(rows):
        meta.append(f"表内只列前 {len(rows)}")
    if cached_at:
        meta.append("缓存 " + time.strftime("%H:%M", time.localtime(cached_at)))
    dns = data.get("dns") or {}
    dns_line = ""
    if dns.get("doh"):
        dns_line = f"入口解析：{dns['doh'][0]}"
    elif dns.get("system"):
        dns_line = "入口解析：系统 DNS"

    summary = [f"直连 {stat.get('direct', 0)}", f"CDN {stat.get('cdn', 0)}",
               f"中转 {stat.get('relay', 0)}", f"失败 {stat.get('fail', 0)}"]
    if stat.get("residential"):
        summary.append(f"家宽 {stat['residential']}")
    if stat.get("mismatch"):
        summary.append(f"落地不符 {stat['mismatch']}")

    entry_rows = [[_node_name(r), r.get("eIp") or "解析失败", region_zh(r.get("eGeo")),
                   _org(r.get("eGeo")), _asn(r.get("eGeo"))] for r in rows]
    exit_rows = [[_node_name(r), r.get("xIp") or "探测失败", region_zh(r.get("xGeo")),
                  verdict_plain(r), _org(r.get("xGeo")), _asn(r.get("xGeo"))] for r in rows]

    parts = [
        f"<p><b>🔍 入口 / 出口探测</b> · {_e(sub_name)}</p>",
        f"<p>📋 {_e(' · '.join(meta))}</p>",
        f"<p>🌐 {_e(dns_line)}</p>" if dns_line else "",
        f"<p>📊 {_e(' · '.join(summary))}</p>",
        "<h3>入口（客户端连到的地址）</h3>",
        _table(["节点", "入口 IP", "地区", "运营商 / 企业", "ASN"], entry_rows),
        "<h3>出口（流量最终出去的 IP）</h3>",
        _table(["节点", "出口 IP", "地区", "判定", "运营商 / 企业", "ASN"], exit_rows),
        "<p><i>表格可左右滑动 · ! = 出口地区与节点名不符</i></p>",
    ]
    out = "".join(parts)
    if len(out) > RICH_MAX_CHARS:
        raise ValueError(f"rich html too long: {len(out)}")
    return out


async def send_rich(bot, chat_id: int, message_id: int | None, rich_html: str,
                    reply_markup: dict[str, Any]) -> bool:
    """优先把进度消息原地编辑成表格；编辑失败就新发一条并删掉进度消息。"""
    payload = {"html": rich_html, "skip_entity_detection": True}
    if message_id:
        try:
            await bot.do_api_request("editMessageText", api_kwargs={
                "chat_id": chat_id, "message_id": message_id,
                "rich_message": payload, "reply_markup": reply_markup,
            })
            return True
        except Exception:
            pass
    try:
        await bot.do_api_request("sendRichMessage", api_kwargs={
            "chat_id": chat_id, "rich_message": payload, "reply_markup": reply_markup,
        })
    except Exception:
        return False
    if message_id:
        try:
            await bot.delete_message(chat_id, message_id)
        except Exception:
            pass
    return True
