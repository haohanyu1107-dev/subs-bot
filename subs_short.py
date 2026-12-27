"""短链渲染 —— 结果文案 / 按钮 / 网页格式选择页（2026-11-27 从 bot.py 切出）。

三件事：
  - short_result_text / short_result_markup：取链成功后的消息正文与按钮
  - _short_format_rows / _known_format_key：可选格式清单与格式名归一
  - _short_pick_html：浏览器打开短链时看到的网页选择页（270 行 HTML）

依赖很窄：subs_format（格式化纯函数层）+ config.PUBLIC_BASE_URL +
telegram 三个类型 + 标准库 html/quote。bot.py 用显式 import 引入这些符号
（2026-11-27 起不再用 star-import），漏搬符号由 tests/test_static_names.py 拦下。

注意：_short_pick_html 曾经因为「选中格式」被 `_known_format_key` 归一化，
机器人内部一律用 format_key 而不是用户输入的原始格式名——改这里别改坏。
"""
import html
from typing import Any
from urllib.parse import quote

from telegram import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup

import adblock_ext as AB
from config import PUBLIC_BASE_URL
from subs_format import (
    _expire_hint_of,
    eff_expire,
    eff_expire_unlimited,
    eff_total,
    eff_unlimited,
    flow_hint_text,
    format_deeplink,
    format_key,
    hum_gb,
    remain_traffic_gb,
)
from convert import remain_text

__all_check__ = "subs_short/v1"
__all__ = [
    "short_result_text", "short_result_markup",
    "_short_format_rows", "_known_format_key", "_short_pick_html",
]
from subs_format import FORMAT_ALIASES

def short_result_markup(
    *,
    short: str,
    back_label: str,
    back_callback: str,
    short_code: str = "",
) -> InlineKeyboardMarkup:
    """取链结果按钮：复制订阅链接 + 打开短链 + 二维码 + 返回。一键导入深链放在消息正文。"""
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton("📋 复制订阅链接", copy_text=CopyTextButton(text=short))],
    ]
    if short_code:
        nav: list[InlineKeyboardButton] = [
            InlineKeyboardButton("🔗 打开短链", url=short),
        ]
        # 扫码页 /q/{code} 由本 bot 的 aiohttp 提供，无需外链中转
        if PUBLIC_BASE_URL.startswith(("http://", "https://")):
            nav.append(InlineKeyboardButton(
                "📱 二维码",
                url=f"{PUBLIC_BASE_URL.rstrip('/')}/q/{quote(short_code, safe='')}",
            ))
        rows.append(nav)
    if back_label and back_callback:
        rows.append([InlineKeyboardButton(back_label, callback_data=back_callback)])
    return InlineKeyboardMarkup(rows)

def short_result_text(
    *,
    label: str,
    scope: str,
    subtitle: str,
    short: str,
    client: str = "",
    deeplink_name: str = "订阅",
) -> str:
    """取链结果正文：标题 + 说明 + 短链 + 一键导入深链（有则加）。"""
    lines = [
        f"🔗 <b>{html.escape(label)}</b> · {html.escape(scope)}",
        f"<i>{html.escape(subtitle)}</i>",
    ]
    if client == "smart":
        # 2026-12-25: 点「智能适配」后不知道这链接对 Clash Verge 是否可用，补一行口径。
        lines.append(
            "<i>智能适配按客户端 UA 自动出格式：Clash Verge / Mihomo / FlClash → Clash，"
            "Sing-box / Hiddify / Karing → Sing-box，小火箭 / v2rayN / NekoBox → Base64。</i>"
        )
    lines.append("")
    lines.append(f"<code>{html.escape(short)}</code>")
    # 2026-12-25: 指定了客户端的取链结果，深链必须带格式后缀（/s/<code>/<client>），
    # 否则客户端拉起来走「智能适配」，UA 不被识别时会拿到别的格式（如 Surge 拿到 Clash YAML）。
    dl = ""
    if client and client != "smart":
        dl = format_deeplink(client, f"{short.rstrip('/')}/{quote(client, safe='')}", deeplink_name)
    if dl:
        lines.append("")
        lines.append(f'📲 <a href="{html.escape(dl, quote=True)}">一键导入 {html.escape(label)}</a>')
    return "\n".join(lines)

def _short_format_rows() -> list[tuple[str, str, str, str]]:
    """短链格式选择页使用的 (kind, label, description, group) 列表。
    与客户端深链保持同一套 FORMAT_GROUPS，但排除“智能适配”：
    短链页面本身由浏览器打开，无法替用户决定客户端 UA。
    """
    rows: list[tuple[str, str, str, str]] = []
    seen: set[str] = set()
    for group_name, items in AB.FORMAT_GROUPS:
        for key, label, desc in items:
            key_norm = format_key(key)
            if key_norm in seen:
                continue
            seen.add(key_norm)
            rows.append((key_norm, label, desc, group_name))
    return rows

def _known_format_key(raw: str) -> str:
    """校验 URL 里的格式名，未知格式返回空串而不是悄悄回退 Clash。"""
    key = format_key(raw)
    if key in FORMAT_ALIASES:
        return key
    compact = key.replace("-", "")
    return compact if compact in FORMAT_ALIASES else ""

def _short_pick_html(
    code: str,
    title: str,
    node_count: int,
    sub: dict[str, Any] | None = None,
    node_names: list[str] | None = None,
) -> str:
    """格式选择网页：选择客户端后一键唤起 App 或复制订阅链接。
    2026-11-10：与 @haohan_subbot 的 renderPickPage 对齐，补回「节点信息」——
    11-06 卡片式美化后这里只剩节点数徽标。三格概览 + 可展开的节点明细。
    Python 侧没有 /g/{code}/info 详情页路由，因此明细用页内 details 呈现，
    不新增路由、不碰授权与限流。
    """
    rows = _short_format_rows()
    groups: dict[str, list[tuple[str, str, str]]] = {}
    for kind, label, desc, group_name in rows:
        groups.setdefault(group_name, []).append((kind, label, desc))
    safe_code = quote(code, safe="")
    # 三格概览：节点数 / 流量 / 到期。口径与列表、详情页共用 eff_* 系列函数，
    # 缺数据时退化为「流量未提供」「长期有效」，不显示问号占位。
    if sub:
        if eff_unlimited(sub):
            traffic_txt = "♾ 不限量"
        else:
            remain = remain_traffic_gb(sub)
            total = eff_total(sub)
            if remain is not None and total:
                traffic_txt = f"剩 {hum_gb(remain)} / {hum_gb(total)}"
            else:
                hint = flow_hint_text(sub, brief=True)
                traffic_txt = hint or "流量未提供"
        if eff_expire_unlimited(sub):
            expire_txt = "♾ 长期有效"
        else:
            exp = eff_expire(sub)
            expire_txt = remain_text(exp) if exp else (_expire_hint_of(sub) or "长期有效")
    else:
        traffic_txt = "流量未提供"
        expire_txt = "长期有效"
    info_bar = (
        '<section class="infobar">'
        f'<div class="ic"><span class="ik">📦 节点</span><span class="iv">{node_count}</span></div>'
        f'<div class="ic"><span class="ik">💧 流量</span><span class="iv">{html.escape(traffic_txt)}</span></div>'
        f'<div class="ic"><span class="ik">⏰ 到期</span><span class="iv">{html.escape(expire_txt)}</span></div>'
        '</section>'
    )
    # 节点明细：页内可展开，最多 60 条，与 Telegram 详情页展示上限一致。
    names = [str(n or "未命名").strip() for n in (node_names or [])][:60]
    if names:
        detail_items = "".join(f"<li>{html.escape(n)}</li>" for n in names)
        more = f"<p class=\"more\">仅展示前 {len(names)} 个，共 {node_count} 个</p>" if node_count > len(names) else ""
        node_detail = (
            '<details class="nodedetail"><summary>📡 查看节点明细 →</summary>'
            f'<ul>{detail_items}</ul>{more}</details>'
        )
    else:
        node_detail = ""
    blocks: list[str] = []
    for group_name, items in groups.items():
        cards: list[str] = []
        for key, label, desc in items:
            download_path = f"/s/{safe_code}/{quote(key, safe='')}"
            public_download = f"{PUBLIC_BASE_URL}{download_path}"
            deep = format_deeplink(key, public_download, title)
            open_href = deep or download_path
            open_action = "打开" if deep else "下载"
            qr_path = f"/q/{safe_code}/{quote(key, safe='')}.png"
            initial = html.escape(label.strip()[:1].upper())
            cards.append(
                '<div class="card">'
                f'<div class="card-head"><span class="avatar">{initial}</span>'
                f'<div class="card-title"><span class="name">{html.escape(label)}</span>'
                f'<span class="desc">{html.escape(desc)}</span></div></div>'
                '<div class="card-actions">'
                f'<a class="btn btn-primary" href="{html.escape(open_href, quote=True)}">{open_action}</a>'
                f'<button class="btn" type="button" data-copy="{html.escape(public_download, quote=True)}">复制</button>'
                f'<button class="btn btn-ghost" type="button" data-qr="{html.escape(qr_path, quote=True)}">二维码</button>'
                '</div></div>'
            )
        blocks.append(
            '<section class="group">'
            f'<h2 class="group-title">{html.escape(group_name)}</h2>'
            f'<div class="grid">{"".join(cards)}</div>'
            '</section>'
        )
    return f"""<!doctype html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>{html.escape(title)} · 选择格式</title>
<style>
*{{box-sizing:border-box;-webkit-tap-highlight-color:transparent}}
:root{{
  --bg:#0a0b10; --card:#15171f; --card-2:#1b1e28; --line:rgba(255,255,255,.07);
  --text:#f2f4f8; --dim:#8b93a7; --accent:#5b8cff; --accent-2:#8b5cff;
  --radius:16px;
}}
@media (prefers-color-scheme:light){{
  :root{{--bg:#f4f6fb;--card:#fff;--card-2:#f7f9fd;--line:rgba(15,23,42,.08);
        --text:#0f172a;--dim:#64748b}}
}}
html,body{{margin:0;padding:0}}
body{{
  background:var(--bg); color:var(--text); min-height:100vh;
  font:15px/1.5 -apple-system,BlinkMacSystemFont,"SF Pro SC","PingFang SC",
       "Helvetica Neue","Noto Sans SC",Roboto,sans-serif;
  padding:0 0 max(32px,env(safe-area-inset-bottom));
  background-image:
    radial-gradient(1200px 520px at 12% -12%,rgba(91,140,255,.20),transparent 62%),
    radial-gradient(900px 420px at 96% -6%,rgba(139,92,255,.16),transparent 58%);
  background-repeat:no-repeat;
}}
.wrap{{max-width:760px;margin:0 auto;padding:0 16px}}
.hero{{padding:34px 0 22px}}
.hero-badge{{
  display:inline-flex;align-items:center;gap:6px;
  padding:5px 11px;border-radius:999px;font-size:12px;font-weight:600;
  color:#bcd0ff;background:rgba(91,140,255,.14);
  border:1px solid rgba(91,140,255,.26);
}}
.hero-badge::before{{content:"";width:6px;height:6px;border-radius:50%;background:#5b8cff;
  box-shadow:0 0 0 3px rgba(91,140,255,.18)}}
.hero h1{{
  margin:14px 0 6px;font-size:27px;line-height:1.22;font-weight:750;letter-spacing:-.4px;
  overflow-wrap:anywhere;
}}
.hero p{{margin:0;color:var(--dim);font-size:13.5px}}
.group{{margin-top:26px}}
.group-title{{
  margin:0 0 12px;font-size:13px;font-weight:650;color:var(--dim);
  letter-spacing:.3px;
}}
.grid{{display:grid;gap:10px}}
.card{{
  background:var(--card);border:1px solid var(--line);border-radius:var(--radius);
  padding:14px;display:flex;flex-direction:column;gap:12px;
  transition:border-color .18s ease,transform .18s ease;
}}
.card:active{{transform:scale(.985)}}
.card-head{{display:flex;align-items:center;gap:12px;min-width:0}}
.avatar{{
  flex:0 0 40px;width:40px;height:40px;border-radius:12px;
  display:grid;place-items:center;font-weight:700;font-size:17px;color:#fff;
  background:linear-gradient(135deg,var(--accent),var(--accent-2));
  box-shadow:0 6px 16px rgba(91,140,255,.28);
}}
.card-title{{display:flex;flex-direction:column;min-width:0;gap:2px}}
.name{{font-size:15.5px;font-weight:640;letter-spacing:-.1px;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
.desc{{font-size:12.5px;color:var(--dim);
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
.card-actions{{display:grid;grid-template-columns:1fr auto auto;gap:8px}}
.btn{{
  appearance:none;border:1px solid var(--line);border-radius:11px;
  background:var(--card-2);color:var(--text);
  font:inherit;font-size:13.5px;font-weight:600;padding:9px 14px;
  cursor:pointer;text-decoration:none;text-align:center;
  display:inline-flex;align-items:center;justify-content:center;
  transition:background .15s ease,border-color .15s ease,opacity .15s ease;
}}
.btn:active{{opacity:.72}}
.btn-primary{{
  background:linear-gradient(135deg,var(--accent),var(--accent-2));
  border-color:transparent;color:#fff;
  box-shadow:0 6px 16px rgba(91,140,255,.26);
}}
.btn-ghost{{background:transparent;color:var(--dim)}}
.btn.done{{background:rgba(52,199,89,.16);border-color:rgba(52,199,89,.34);color:#4ade80}}
.foot{{margin:30px 0 6px;text-align:center;font-size:12px;color:var(--dim);
  line-height:1.9}}
.infobar{{display:flex;gap:8px;margin:0 0 22px}}
.infobar .ic{{flex:1;min-width:0;padding:10px 9px;border-radius:13px;
  background:var(--card);border:1px solid var(--line)}}
.infobar .ik{{display:block;font-size:11.5px;color:var(--dim);white-space:nowrap}}
.infobar .iv{{display:block;margin-top:4px;font-size:13px;font-weight:650;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
.nodedetail{{margin:0 0 22px;padding:12px 14px;border-radius:13px;
  background:var(--card);border:1px solid var(--line)}}
.nodedetail summary{{cursor:pointer;font-size:13.5px;font-weight:650;color:var(--accent)}}
.nodedetail ul{{margin:12px 0 0;padding-left:20px;columns:2;column-gap:16px;
  font-size:12.5px;color:var(--text);line-height:1.9}}
.nodedetail li{{break-inside:avoid;overflow-wrap:anywhere}}
.nodedetail .more{{margin:10px 0 0;font-size:12px;color:var(--dim)}}
.foot a{{color:var(--accent);text-decoration:none;
  border-bottom:1px solid rgba(91,140,255,.32);padding-bottom:1px}}
.qrmodal{{
  position:fixed;inset:0;display:none;place-items:center;padding:24px;
  background:rgba(5,6,10,.72);-webkit-backdrop-filter:blur(10px);
  backdrop-filter:blur(10px);z-index:60;
}}
.qrmodal.show{{display:grid}}
.qrmbox{{
  background:var(--card);border:1px solid var(--line);border-radius:22px;
  padding:20px;width:100%;max-width:340px;text-align:center;
  box-shadow:0 24px 64px rgba(0,0,0,.5);
}}
.qrmtitle{{font-size:14.5px;font-weight:650;margin-bottom:14px}}
#qrimg{{width:100%;max-width:260px;border-radius:14px;background:#fff;padding:10px;
  display:block;margin:0 auto}}
.qrmhint{{margin:14px 0 16px;font-size:12.5px;color:var(--dim);line-height:1.6}}
.qrmrow{{display:grid;grid-template-columns:1fr 1fr;gap:9px}}
@media (min-width:640px){{
  .hero h1{{font-size:31px}}
  .grid{{grid-template-columns:1fr 1fr}}
}}
</style>
</head>
<body>
<div class="wrap">
  <header class="hero">
    <span class="hero-badge">共 {node_count} 个节点</span>
    <h1>{html.escape(title)}</h1>
    <p>选择客户端，打开 App 导入或复制订阅链接</p>
  </header>
  {info_bar}
  {node_detail}
  {"".join(blocks)}
  <div class="foot">
    订阅链接已含访问令牌，请勿分享给他人<br>
    <a href="/q/{safe_code}">查看二维码</a>
  </div>
</div>
<div class="qrmodal" id="qrmodal">
  <div class="qrmbox">
    <div class="qrmtitle">{html.escape(title)}</div>
    <img id="qrimg" alt="订阅二维码">
    <div class="qrmhint">用客户端扫一扫即可导入；手机上也可长按图片保存</div>
    <div class="qrmrow">
      <a class="btn btn-primary" id="qrdl" href="#" download="subscribe.png">保存图片</a>
      <button class="btn" type="button" id="qrclose">关闭</button>
    </div>
  </div>
</div>
<script>
(function () {{
  var modal = document.getElementById('qrmodal');
  var img = document.getElementById('qrimg');
  var dl = document.getElementById('qrdl');
  function close() {{ modal.classList.remove('show'); }}
  document.querySelectorAll('[data-qr]').forEach(function (b) {{
    b.addEventListener('click', function (ev) {{
      ev.preventDefault();
      var src = b.getAttribute('data-qr');
      img.src = src;
      dl.href = src;
      modal.classList.add('show');
    }});
  }});
  document.querySelectorAll('[data-copy]').forEach(function (b) {{
    b.addEventListener('click', function (ev) {{
      ev.preventDefault();
      var text = b.getAttribute('data-copy');
      var old = b.textContent;
      function ok() {{ b.textContent = '已复制'; b.classList.add('done');
        setTimeout(function () {{ b.textContent = old; b.classList.remove('done'); }}, 1400); }}
      if (navigator.clipboard && window.isSecureContext) {{
        navigator.clipboard.writeText(text).then(ok, function () {{ window.prompt('复制订阅链接', text); }});
      }} else {{
        window.prompt('复制订阅链接', text);
      }}
    }});
  }});
  modal.addEventListener('click', function (ev) {{
    if (ev.target === modal) close();
  }});
  document.getElementById('qrclose').addEventListener('click', close);
}})();
</script>
</body>
</html>"""
