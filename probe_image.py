
"""入口/出口探测 → PNG 表格（复用 table_image.py，版式对齐 NS Bot）。

不单独跑探测：输入是 probe_ext.run_exit_probe() 返回的 data。
"""
from __future__ import annotations

import html
import os
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from probe_ext import _calc_stat, asn_short, clean_name, region_zh, verdict_plain

# ────────── 图片表格渲染（复用 table_image.py，版式对齐 NS Bot）──────────

TABLE_PY = "/opt/subs-bot/table_image.py"
IMG_DIR = "/opt/subs-bot/data/probe-img"
# 2026-11-27：探测图只发给用户一次，留 7 天回看即可；再按数量封顶防刷盘。
IMG_TTL_DAYS = int(os.getenv("PROBE_IMG_TTL_DAYS", "7"))
IMG_KEEP_MAX = int(os.getenv("PROBE_IMG_KEEP_MAX", "200"))
IMG_ROWS = 12
IMG_MAX_PAGES = 5
IMG_WIDTHS = [164, 140, 120, 160, 162, 96]


def _ip_cell(ip: str, empty: str) -> dict[str, Any]:
    return {"p": [[ip or empty, "#1d4ed8" if ip else "#b91c1c"]]}


def _region_cell(geo: dict[str, Any] | None, verdict: str | None = None) -> dict[str, Any]:
    p: list[list[str]] = [[region_zh(geo), "#111827"]]
    if verdict:
        color = {"直连": "#059669", "CDN": "#2563eb", "中转": "#d97706"}.get(verdict.split("·")[0], "#b91c1c")
        p.append([verdict, color])
    return {"p": p}


def _asn_cell(geo: dict[str, Any] | None) -> str:
    a = asn_short(geo)
    return "-" if a == "?" else a


def _isp(geo: dict[str, Any] | None) -> str:
    return re.sub(r"\s+", " ", str((geo or {}).get("isp") or (geo or {}).get("org") or "")).strip() or "-"


def _org(geo: dict[str, Any] | None) -> str:
    return re.sub(r"\s+", " ", str((geo or {}).get("org") or (geo or {}).get("isp") or "")).strip() or "-"


def _plain_name(name: str) -> str:
    """节点名去国旗/噪声（PIL 字体无 emoji 字形，会画成方块）。"""
    s = clean_name(name)
    s = re.sub(r"[\U0001F1E6-\U0001F1FF]", "", s)
    return s.strip() or "(未命名)"


def probe_image_payload(
    sub_name: str,
    data: dict[str, Any],
    rows: list[dict[str, Any]],
    stat: dict[str, int],
    page: int,
    pages: int,
    cached_at: float | None = None,
) -> dict[str, Any]:
    meta = [f"{len(data.get('rows') or [])} 个节点",
            f"成功 {sum(1 for r in (data.get('rows') or []) if r.get('xIp'))}"]
    if data.get("truncated"):
        meta.append(f"原 {data.get('total')} 个 · 仅查前 {len(data.get('rows') or [])}")
    if cached_at:
        meta.append(f"缓存 {time.strftime('%H:%M', time.localtime(cached_at))}")
    doh = (data.get("dns") or {}).get("doh") or []
    if doh:
        meta.append(f"入口解析 {doh[0]}")
    if (data.get("dns") or {}).get("system"):
        meta.append(f"系统 DNS {data['dns']['system']} 个")

    summary = " · ".join([x for x in [
        f"直连 {stat.get('direct', 0)} · CDN {stat.get('cdn', 0)} · 中转 {stat.get('relay', 0)} · 失败 {stat.get('fail', 0)}",
        f"家宽落地 {stat['residential']}" if stat.get("residential") else "",
        f"落地不符 {stat['mismatch']}" if stat.get("mismatch") else "",
    ] if x])

    entry_rows, exit_rows = [], []
    for r in rows:
        nm = ("!" if r.get("mismatch") else "") + _plain_name(str((r.get("node") or {}).get("name") or r.get("name") or ""))
        entry_rows.append([nm, _ip_cell(r.get("eIp") or "", "解析失败"), _region_cell(r.get("eGeo")),
                           _isp(r.get("eGeo")), _org(r.get("eGeo")), _asn_cell(r.get("eGeo"))])
        exit_rows.append([nm, _ip_cell(r.get("xIp") or "", "探测失败"),
                          _region_cell(r.get("xGeo"), verdict_plain(r)),
                          _isp(r.get("xGeo")), _org(r.get("xGeo")), _asn_cell(r.get("xGeo"))])

    return {
        "title": f"入口 / 出口探测 · {sub_name}",
        "meta": " · ".join(meta),
        "summary": summary,
        "sections": [
            {"label": "入口（客户端连到的地址）",
             "headers": ["节点", "入口 IP", "入口地区", "入口运营商", "企业", "入口 ASN"],
             "widths": IMG_WIDTHS, "maxLines": [3, 2, 3, 3, 3, 2], "rows": entry_rows},
            {"label": "出口（流量最终出去的 IP · 地区下方为判定）",
             "headers": ["节点", "出口 IP", "出口地区", "出口运营商", "企业", "出口 ASN"],
             "widths": IMG_WIDTHS, "maxLines": [3, 2, 4, 3, 3, 2], "rows": exit_rows},
        ],
        "footer": "入口 = 客户端连到的地址；出口 = 流量最终出去的 IP，两者相同即直连；! = 出口地区与节点名不符。",
        "page": f"{page} / {pages}" if pages > 1 else "",
    }


def _prune_img_dir(d: Path) -> None:
    """删除过期与超量的探测图。任何异常都不影响出图。"""
    try:
        files = [p for p in d.glob("probe-*.png") if p.is_file()]
    except Exception:  # noqa: BLE001
        return
    cutoff = time.time() - IMG_TTL_DAYS * 86400
    keep = []
    for p in files:
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink(missing_ok=True)
            else:
                keep.append(p)
        except Exception:  # noqa: BLE001
            continue
    if len(keep) > IMG_KEEP_MAX:
        keep.sort(key=lambda p: p.stat().st_mtime)
        for p in keep[: len(keep) - IMG_KEEP_MAX]:
            try:
                p.unlink(missing_ok=True)
            except Exception:  # noqa: BLE001
                continue


def render_probe_images(sub_name: str, data: dict[str, Any],
                        cached_at: float | None = None) -> tuple[list[str], list[str]]:
    """渲染 1..N 张 PNG。返回 (文件列表, 头部文案行)。失败返回 ([], [])。"""
    if not Path(TABLE_PY).exists():
        return [], []
    rows = data.get("rows") or []
    if not rows:
        return [], []
    stat = data.get("stat") or _calc_stat(rows)
    pages = min(IMG_MAX_PAGES, max(1, -(-len(rows) // IMG_ROWS)))
    d = Path(IMG_DIR)
    try:
        d.mkdir(parents=True, exist_ok=True)
        _prune_img_dir(d)
    except Exception:
        return [], []
    files: list[str] = []
    try:
        for p in range(pages):
            slice_rows = rows[p * IMG_ROWS:(p + 1) * IMG_ROWS]
            payload = probe_image_payload(sub_name, data, slice_rows, stat, p + 1, pages, cached_at)
            # 2026-10-28：原来用 int(time.time())，同一次渲染的多页在同一秒内，
            # 文件名完全相同，后一页会覆盖前一页，结果只剩最后一张图。
            out = d / f"probe-{int(time.time() * 1000)}-{p + 1}.png"
            r = subprocess.run([sys.executable, TABLE_PY, str(out)],
                               input=json.dumps(payload, ensure_ascii=False),
                               text=True, capture_output=True, timeout=20)
            if r.returncode != 0 or not out.exists():
                raise RuntimeError((r.stderr or "渲染器没有生成文件")[-200:])
            files.append(str(out))
    except Exception:
        for f in files:
            try:
                Path(f).unlink(missing_ok=True)
            except Exception:
                pass
        return [], []
    hidden = max(0, len(rows) - pages * IMG_ROWS)
    head = [
        f"🔍 <b>入口 / 出口探测</b> · {html.escape(str(sub_name))}",
        f"<i>{pages > 1 and f'第 1/{pages} 页 · ' or ''}"
        + (f"另有 {hidden} 个未出图，见「导出报告」" if hidden else "表格见上图，点开可放大")
        + "</i>",
        f"🔗 直连 <b>{stat.get('direct', 0)}</b> · ☁️ CDN <b>{stat.get('cdn', 0)}</b>"
        f" · 🔀 中转 <b>{stat.get('relay', 0)}</b> · ❌ 失败 <b>{stat.get('fail', 0)}</b>"
        + (f" · 🏠 家宽 <b>{stat['residential']}</b>" if stat.get("residential") else "")
        + (f" · ⚠️ 落地不符 <b>{stat['mismatch']}</b>" if stat.get("mismatch") else ""),
    ]
    return files, head
