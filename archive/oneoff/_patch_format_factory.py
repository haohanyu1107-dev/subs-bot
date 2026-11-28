#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""格式列表 → 格式工厂：点格式直接出「合集」的该格式链接。

现状（用户 13:39 反馈）：`/formats` 与「📑 格式列表」只回一段静态说明书，
看完什么也做不了 —— 「实际没有什么用处」。

改法：
1. `format_factory_panel(user_id)` —— 面板带合集节点数、域名，按钮直接进平台 → 客户端；
2. `fmt:c:<client>` 回调 —— 复用取链逻辑（短链 + 复制 + 二维码 + 一键导入），返回键回工厂；
3. `fmt:all` —— 一次生成全部格式的短链，打包成 txt 发文件；
4. `collect:fmt` 的取链代码抽成 `_send_collect_link()`，两个入口共用一份，去掉重复实现。
"""
from __future__ import annotations

import io
import sys

NEW_FUNCS = '''async def _collect_token(user_id: int) -> str:
    """合集短链用的 per-user 访问令牌（SEC-02）。"""
    return await store.get_or_create_agg_token(user_id)


async def _send_collect_link(
    q,
    user_id: int,
    client: str,
    *,
    back_label: str,
    back_callback: str,
) -> bool:
    """给「合集」生成指定格式的短链并回到会话里。返回 False 表示合集为空/该格式无节点。"""
    nodes = await collect_nodes(user_id)
    if not nodes:
        await __answer_cb(q, "合集为空", show_alert=True)
        return False
    kind = normalize_format(client)
    size = len(render_nodes(nodes, kind)) if client != "smart" else 1
    title = format_label(client)
    if not size:
        await __answer_cb(q, f"{title} 无可用节点", show_alert=True)
        return False
    token = await _collect_token(user_id)
    target = collect_smart_url(token) if client == "smart" else collect_url(token, kind)
    code = await store.create_short(user_id, target)
    short = f"{PUBLIC_BASE_URL}/s/{code}"
    text = short_result_text(
        label=title,
        scope=COLLECT_NAME,
        subtitle=f"共 {len(nodes)} 个节点，新增节点后链接不变。",
        short=short,
        client=client,
        deeplink_name=COLLECT_NAME,
    )
    with suppress(Exception):
        await q.message.reply_html(
            text,
            reply_markup=short_result_markup(
                short=short, short_code=code,
                back_label=back_label, back_callback=back_callback,
            ),
            disable_web_page_preview=True,
        )
    return True


async def format_factory_panel(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    """格式工厂面板：看着像说明书，点一下真出链接。"""
    nodes = await collect_nodes(user_id)
    total = len(await store.list_temp(user_id))
    base_host = PUBLIC_BASE_URL.replace("https://", "").replace("http://", "").rstrip("/")
    if not nodes:
        return (
            "🎯 <b>格式工厂</b>\\n\\n"
            "合集还是空的 —— 先往合集里放节点，格式链接才有内容。\\n"
            "<i>把节点链接直接发给 bot，会自动归进合集。</i>",
            InlineKeyboardMarkup([
                [InlineKeyboardButton("🧩 去合集添加节点", callback_data="collect:home")],
                [InlineKeyboardButton("📦 订阅列表", callback_data="list:page:0"),
                 InlineKeyboardButton("🏠 主菜单", callback_data="list:home")],
            ]),
        )
    text = (
        "🎯 <b>格式工厂</b>\\n"
        f"合集 <b>{total}</b> 条 · 有效 <b>{len(nodes)}</b> 个节点 · <i>{html.escape(base_host)}</i>\\n\\n"
        "<i>点一个客户端格式，「合集」的该格式链接立刻给你；"
        "合集以后加节点，链接不变。</i>\\n\\n"
        "<b>取到链接之后</b>\\n"
        "<blockquote>"
        "· <b>📋 复制订阅链接</b> → 粘进客户端导入\\n"
        "· <b>📱 二维码</b> → 手机扫码，不用输长串\\n"
        "· <b>📋 全部格式</b> → 一次拿全格式 txt，换客户端时不用回来"
        "</blockquote>"
    )
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton("✨ 智能适配（推荐）", callback_data="fmt:c:smart")],
    ]
    for platform, (group_name, _items) in AB.FORMAT_PLATFORMS.items():
        cb = f"fmt:c:platform:{platform}"
        if rows and len(rows[-1]) == 1:
            rows[-1].append(InlineKeyboardButton(group_name, callback_data=cb))
        else:
            rows.append([InlineKeyboardButton(group_name, callback_data=cb)])
    rows.append([InlineKeyboardButton("📋 全部格式（txt）", callback_data="fmt:all")])
    rows.append([
        InlineKeyboardButton("🧩 节点合集", callback_data="collect:home"),
        InlineKeyboardButton("🏠 主菜单", callback_data="list:home"),
    ])
    return text, InlineKeyboardMarkup(rows)


async def build_format_bundle(user_id: int) -> tuple[str, str]:
    """全部格式的短链打包成 txt（filename, content）。合集为空时返回空 content。"""
    nodes = await collect_nodes(user_id)
    if not nodes:
        return "", ""
    token = await _collect_token(user_id)
    stamp = time.strftime("%Y%m%d-%H%M")
    see: set[str] = set()
    lines = [
        "# 单节点合集 · 全部格式链接",
        f"# 生成于 {time.strftime('%Y-%m-%d %H:%M')} · 合集 {len(nodes)} 个有效节点",
        "# 合集加节点不用换链，链接固定；贴进客户端即可导入",
        "",
        "格式\\t键\\t链接",
    ]
    for platform_items in (AB.FORMAT_PLATFORMS[k][1] for k in AB.FORMAT_PLATFORMS):
        for key, label, _desc in platform_items:
            kind = normalize_format(format_key(key))
            if kind in see:
                continue
            see.add(kind)
            target = collect_smart_url(token) if kind == "smart" else collect_url(token, kind)
            code = await store.create_short(user_id, target)
            lines.append(f"{label}\\t{kind}\\t{PUBLIC_BASE_URL}/s/{code}")
    return f"合集-全部格式-{stamp}.txt", "\\n".join(lines) + "\\n"


'''

PAIRS = [
    # 0) fmt:all 要发文件，需要 io
    ("import html\n", "import html\nimport io\n"),
    # 1) 用面板+打包函数替换静态 cmd_formats
    (
        'async def cmd_formats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:\n'
        '    """格式清单：/formats"""\n'
        '    if await deny(update):\n'
        '        return\n'
        '    await update.effective_message.reply_html(\n'
        '        AB.formats_text(), reply_markup=MAIN_KB, disable_web_page_preview=True\n'
        '    )\n',
        NEW_FUNCS
        + 'async def cmd_formats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:\n'
        '    """格式工厂：/formats —— 点格式直接出链接，不再是静态说明书。"""\n'
        '    if await deny(update):\n'
        '        return\n'
        '    text, kb = await format_factory_panel(update.effective_user.id)\n'
        '    await update.effective_message.reply_html(\n'
        '        text, reply_markup=kb, disable_web_page_preview=True\n'
        '    )\n',
    ),
    # 2) 回调分支：fmt:home / fmt:all / fmt:c:platform:x / fmt:c:<client>
    (
        '    if data.startswith("collect:"):\n        action = data.split(":", 2)[1]\n',
        '    if data.startswith("fmt:"):\n'
        '        parts = data.split(":")\n'
        '        if data == "fmt:home" or data == "fmt:all":\n'
        '            await __answer_cb(q, "打包中…" if data == "fmt:all" else "格式工厂")\n'
        '            text, kb = await format_factory_panel(user_id)\n'
        '            with suppress(Exception):\n'
        '                await q.edit_message_text(text, parse_mode=ParseMode.HTML,\n'
        '                                          reply_markup=kb, disable_web_page_preview=True)\n'
        '            if data == "fmt:all":\n'
        '                fname, body = await build_format_bundle(user_id)\n'
        '                if not body:\n'
        '                    await __answer_cb(q, "合集为空，先加节点", show_alert=True)\n'
        '                    return\n'
        '                with suppress(Exception):\n'
        '                    await context.bot.send_document(\n'
        '                        chat_id=user_id,\n'
        '                        document=io.BytesIO(body.encode("utf-8")),\n'
        '                        filename=fname,\n'
        '                        caption="📋 合集全部格式链接（贴进客户端即可导入）",\n'
        '                    )\n'
        '            return\n'
        '        if "platform" in parts:\n'
        '            platform = parts[parts.index("platform") + 1] if len(parts) > parts.index("platform") + 1 else ""\n'
        '            text, kb = format_platform_picker(\n'
        '                title="格式工厂 · 选择客户端", action="fmt", target_id="c",\n'
        '                platform=platform, back_action="fmt:home",\n'
        '            )\n'
        '            with suppress(Exception):\n'
        '                await q.edit_message_text(text, parse_mode=ParseMode.HTML,\n'
        '                                          reply_markup=kb, disable_web_page_preview=True)\n'
        '            return\n'
        '        client = parts[-1] if len(parts) > 1 else ""\n'
        '        await _send_collect_link(q, user_id, client,\n'
        '                                 back_label="⬅️ 返回格式工厂", back_callback="fmt:home")\n'
        '        return\n'
        '    if data.startswith("collect:"):\n        action = data.split(":", 2)[1]\n',
    ),
    # 3) collect:fmt 收敛到共用实现
    (
        '            kind = normalize_format(client)\n'
        '            nodes = await collect_nodes(user_id)\n'
        '            if not nodes:\n'
        '                await __answer_cb(q, "合集为空", show_alert=True)\n'
        '                return\n'
        '            size = len(render_nodes(nodes, kind)) if client != "smart" else 1\n'
        '            title = format_label(client)\n'
        '            if not size:\n'
        '                await __answer_cb(q, f"{title} 无可用节点", show_alert=True)\n'
        '                return\n',
        '            await _send_collect_link(q, user_id, client,\n'
        '                                     back_label="⬅️ 返回合集", back_callback="collect:home")\n'
        '            return\n'
        '            # ── 以下为历史实现，已由 _send_collect_link() 取代 ──\n'
        '            kind = normalize_format(client)\n'
        '            nodes = await collect_nodes(user_id)\n'
        '            if not nodes:\n'
        '                await __answer_cb(q, "合集为空", show_alert=True)\n'
        '                return\n'
        '            size = len(render_nodes(nodes, kind)) if client != "smart" else 1\n'
        '            title = format_label(client)\n'
        '            if not size:\n'
        '                await __answer_cb(q, f"{title} 无可用节点", show_alert=True)\n'
        '                return\n',
    ),
    # 4) 点工厂按钮时也取消等待中的输入
    (
        '    if data == "list:home" or data.startswith(("list:page:", "sub:open:", "sub:back:", "sub:exit", "collect:home")):',
        '    if data == "list:home" or data.startswith(("list:page:", "sub:open:", "sub:back:", "sub:exit", "collect:home", "fmt:home")):',
    ),
]


def main() -> int:
    for old, new in PAIRS:
        text = io.open("bot.py", encoding="utf-8").read()
        n = text.count(old)
        if n != 1:
            print(f"✗ 命中 {n} 次：{old.splitlines()[0][:70]!r}")
            return 1
        io.open("bot.py", "w", encoding="utf-8", newline="\n").write(text.replace(old, new, 1))
        print("✓ bot.py")
    print("完成")
    return 0


if __name__ == "__main__":
    sys.exit(main())
