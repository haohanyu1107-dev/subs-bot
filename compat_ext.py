"""Node 端独有功能的 Python 补齐层。

挂载点：bot.build_app() 内 `CE.attach(app)`。
所有 import 的符号均已在 py_bot.py / db.py 中逐行验证存在，引用主文件用
`from __future__` 之外不引入循环依赖——本模块内部对 bot 模块做惰性 import。
"""
from __future__ import annotations

import functools
import html
import sys as _sys
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
)

async def __answer_cb(query, *args, **kwargs):
    """统一应答 CallbackQuery：QUERY_ID_INVALID / 超时都算正常现象。

    点了按钮十几秒后才轮到应答（面板渲染、探测、解析订阅），Telegram 早已作废这个
    query id —— 这不是故障，但异常会冒到 on_error，用户看到红色「操作失败」+ 错误码。
    这里吞掉：聊天里的编辑/发送结果不受任何影响。
    """
    try:
        return await query.answer(*args, **kwargs)
    except Exception:  # noqa: BLE001
        return None


# P2 修复：bot.py 以 `python bot.py` 运行时本模块名是 `__main__`，普通
# `import bot as B` 会把 bot.py 当成 `bot` 模块**再执行一遍**（第二份 Store、
# 第二份 APPROVED_IDS 内存镜像，审批后新用户仍被旧镜像挡住）。这里优先绑定
# 真正在跑的那个模块。
_m = _sys.modules.get("__main__")
if _m is not None and hasattr(_m, "store") and hasattr(_m, "render_list"):
    B = _m
else:  # 单元测试/被别的模块 import 时走正常 import
    import bot as B

# ────────── 通用取数 ──────────

SORT_MODES = ("默认", "流量", "到期", "名称")


async def _subs(user_id: int):
    return await B.store.list_subs(user_id, with_nodes=False)


def _label(sub: dict[str, Any]) -> str:
    return str(sub.get("name") or sub.get("id") or "")


def _remain_gb(sub: dict[str, Any]) -> float:
    total = B.eff_total(sub)
    used = B.eff_used(sub) or 0.0
    if not total:
        return -1.0
    return float(total) - float(used)


async def _sort_mode_by_uid(user_id: int) -> str:
    """读用户的排序偏好（与 render_list 同一来源），非法值回落"默认"。"""
    try:
        v = await B.store.get_feature_setting(int(user_id), "sort_mode", "默认")
    except Exception:
        v = "默认"
    return v if v in SORT_MODES else "默认"


async def _pick_sub(user_id: int, raw: str):
    """编号或关键词 → 订阅行。编号按当前排序后的顺序解释，与 /list 显示一致。"""
    subs = await _subs(user_id)
    raw = (raw or "").strip()
    if not raw:
        return None
    if raw.isdigit():
        ordered = _apply_sort(subs, await _sort_mode_by_uid(user_id))
        idx = int(raw)
        if 1 <= idx <= len(ordered):
            return ordered[idx - 1]
    low = raw.lower()
    for sub in subs:
        if low in f"{sub.get('name') or ''} {sub.get('url') or ''}".lower():
            return sub
    return None


# ────────── 排序状态 ──────────

def _apply_sort(subs: list[dict[str, Any]], mode: str) -> list[dict[str, Any]]:
    out = list(subs)
    if mode == "流量":
        out.sort(key=B.sort_key_remain, reverse=True)
    elif mode == "到期":
        out.sort(key=lambda s: s.get("expire_at") or 99999999999)
    elif mode == "名称":
        out.sort(key=lambda s: str(s.get("name") or ""))
    return out


# ────────── /sort 排序切换（Node 无） ──────────

def _ud(context):
    try:
        return context.user_data
    except Exception:
        return None


async def _sort_mode(context) -> str:
    uid = getattr(context, "_user_id", None) or getattr(context, "_chat_id", None)
    ud = _ud(context)
    if ud is not None and ud.get("sort_mode"):
        mode = ud["sort_mode"]
        return mode if mode in SORT_MODES else "默认"
    try:
        v = await B.store.get_feature_setting(int(uid), "sort_mode", "默认")
    except Exception:
        v = "默认"
    mode = v if v in SORT_MODES else "默认"
    if ud is not None:
        ud["sort_mode"] = mode
    return mode


async def _set_sort_mode(context, mode: str) -> None:
    ud = _ud(context)
    if ud is not None:
        ud["sort_mode"] = mode
    uid = getattr(context, "_user_id", None) or getattr(context, "_chat_id", None)
    try:
        await B.store.set_feature_setting(int(uid), "sort_mode", mode)
    except Exception:
        pass


async def cmd_sort(update: Update, context) -> None:
    if await B.deny(update):
        return
    uid = update.effective_chat.id
    context._user_id = uid
    args = " ".join(context.args or []).strip()
    if args:
        if args not in SORT_MODES:
            await update.effective_message.reply_text(
                f"❌ 不支持的排序：{args}\n可选：{' / '.join(SORT_MODES)}",
                reply_markup=B.MAIN_KB,
            )
            return
        await _set_sort_mode(context, args)
        await update.effective_message.reply_text(
            f"✅ 排序已切换为「{args}」", reply_markup=B.MAIN_KB
        )
        return
    mode = await _sort_mode(context)
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(f"{'✅ ' if m == mode else ''}{m}", callback_data=f"cpsort:{m}")]
        for m in SORT_MODES
    ])
    await update.effective_message.reply_text(
        f"🔀 当前排序：{mode}\n点按钮切换，或发送 /sort 默认|流量|到期|名称。",
        reply_markup=kb,
    )


async def cb_sort(update: Update, context) -> None:
    q = update.callback_query
    # group=-1 的 handler 先于 bot.py 的 deny 执行，这里必须自己拦一次。
    if await B.deny(update):
        return
    await __answer_cb(q)
    mode = q.data.split(":", 1)[1]
    # 2026-11-27：原来用 effective_chat.id，群里点按钮会把排序写进群主配置。
    context._user_id = update.effective_user.id
    await _set_sort_mode(context, mode)
    await q.edit_message_text(f"✅ 排序已切换为：{mode}")
    user_id = update.effective_user.id
    text, kb = await B.render_list(user_id, 0, mode)
    await q.message.reply_html(text, reply_markup=kb)


# ────────── /share 单订阅取链接（Node 有，Python 无） ──────────

async def cmd_share(update: Update, context) -> None:
    if await B.deny(update):
        return
    user_id = update.effective_user.id
    arg = " ".join(context.args or []).strip()
    if not arg:
        await update.effective_message.reply_text(
            "用法：/share 编号或关键词\n例：/share 3",
            reply_markup=B.MAIN_KB,
        )
        return
    sub = await _pick_sub(user_id, arg)
    if not sub:
        await update.effective_message.reply_text("没有匹配的订阅。发 /list 查看编号。", reply_markup=B.MAIN_KB)
        return
    token = str(sub.get("token") or "")
    rows = [
        [InlineKeyboardButton("Clash Meta", callback_data=f"cpshare:clash:{sub['id']}")],
        [InlineKeyboardButton("Sing-box", callback_data=f"cpshare:singbox:{sub['id']}")],
        [InlineKeyboardButton("Base64", callback_data=f"cpshare:base64:{sub['id']}")],
        [InlineKeyboardButton("智能适配", callback_data=f"cpshare:smart:{sub['id']}")],
    ]
    esc = html.escape(_label(sub))
    await update.effective_message.reply_html(
        f"🔗 <b>{esc}</b>\n智能适配：\n<code>{html.escape(B.sub_smart_url(token))}</code>",
        reply_markup=InlineKeyboardMarkup(rows),
        disable_web_page_preview=True,
    )


async def cb_share(update: Update, context) -> None:
    q = update.callback_query
    if await B.deny(update):
        return
    await __answer_cb(q)
    _, kind, sub_id = q.data.split(":", 2)
    user_id = update.effective_user.id
    sub = await B.store.get_sub(user_id, int(sub_id))
    if not sub:
        await q.edit_message_text("订阅已不存在。")
        return
    token = str(sub.get("token") or "")
    url = B.sub_smart_url(token) if kind == "smart" else B.sub_token_url(token, kind)
    await q.message.reply_html(
        f"🔗 <b>{html.escape(_label(sub))}</b> · {B.format_label(kind)}\n<code>{html.escape(url)}</code>",
        disable_web_page_preview=True,
    )


# ────────── /refresh 单条刷新（Node 有 r/refresh，Python 只有回调） ──────────

async def cmd_refresh(update: Update, context) -> None:
    if await B.deny(update):
        return
    user_id = update.effective_user.id
    arg = " ".join(context.args or []).strip()
    if not arg:
        subs = await _subs(user_id)
        if not subs:
            await update.effective_message.reply_text("还没有订阅。", reply_markup=B.MAIN_KB)
            return
        await update.effective_message.reply_text(
            "用法：/refresh 编号，或 /refresh all 刷新全部。",
            reply_markup=B.MAIN_KB,
        )
        return
    if arg.lower() == "all":
        await update.effective_message.reply_text("⏳ 正在刷新全部订阅…", reply_markup=B.MAIN_KB)
        subs = await _subs(user_id)
        ok = fail = 0
        for sub in subs:
            if str(sub.get("url") or "").startswith(("uploaded://", "collect://")):
                continue
            res = await B.refresh_sub(user_id, sub)
            if res.get("last_error"):
                fail += 1
            else:
                ok += 1
        await update.effective_message.reply_text(
            f"✅ 刷新完成：成功 {ok}，失败 {fail}。", reply_markup=B.MAIN_KB
        )
        return
    sub = await _pick_sub(user_id, arg)
    if not sub:
        await update.effective_message.reply_text("没有匹配的订阅。", reply_markup=B.MAIN_KB)
        return
    await update.effective_message.reply_text("⏳ 正在刷新…", reply_markup=B.MAIN_KB)
    res = await B.refresh_sub(user_id, sub)
    if res.get("last_error"):
        await update.effective_message.reply_text(
            f"❌ 刷新失败：{res['last_error']}", reply_markup=B.MAIN_KB
        )
        return
    nodes = B.nodes_of(res)
    n = len(nodes) if isinstance(nodes, list) else 0
    await update.effective_message.reply_text(
        f"✅ 已刷新「{_label(res)}」，{n} 个节点。", reply_markup=B.MAIN_KB
    )


# ────────── /rename 顶层改名（Node 有，Python 只有回调） ──────────

async def cmd_rename(update: Update, context) -> None:
    if await B.deny(update):
        return
    args = context.args or []
    if len(args) < 2:
        await update.effective_message.reply_text(
            "用法：/rename 编号 新名称", reply_markup=B.MAIN_KB
        )
        return
    user_id = update.effective_user.id
    sub = await _pick_sub(user_id, args[0])
    if not sub:
        await update.effective_message.reply_text("没有匹配的订阅。", reply_markup=B.MAIN_KB)
        return
    new_name = " ".join(args[1:]).strip()[:64]
    if not new_name:
        await update.effective_message.reply_text("新名称不能为空。", reply_markup=B.MAIN_KB)
        return
    await B.store.update_sub(user_id, int(sub["id"]), name=new_name, name_locked=1)
    await update.effective_message.reply_text(
        f"✅ 已重命名为「{new_name}」。", reply_markup=B.MAIN_KB
    )


# ────────── /del 顶层删除（Node 有，Python 只有回调） ──────────

async def cmd_del(update: Update, context) -> None:
    if await B.deny(update):
        return
    arg = " ".join(context.args or []).strip()
    if not arg:
        await update.effective_message.reply_text(
            "用法：/del 编号或关键词（可用 /d 按关键词批量删）", reply_markup=B.MAIN_KB
        )
        return
    user_id = update.effective_user.id
    sub = await _pick_sub(user_id, arg)
    if not sub:
        await update.effective_message.reply_text("没有匹配的订阅。", reply_markup=B.MAIN_KB)
        return
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("🗑 确认删除", callback_data=f"cpdel:yes:{sub['id']}"),
        InlineKeyboardButton("↩️ 取消", callback_data="cpdel:no:0"),
    ]])
    await update.effective_message.reply_html(
        f"确认删除「<b>{html.escape(_label(sub))}</b>」？\n删除后 30 天内可用 ♻️ 撤销删除 恢复。",
        reply_markup=kb,
    )


async def cb_del(update: Update, context) -> None:
    q = update.callback_query
    if await B.deny(update):
        return
    await __answer_cb(q)
    _, act, sub_id = q.data.split(":", 2)
    if act == "no":
        await q.edit_message_text("已取消。")
        return
    user_id = update.effective_user.id
    res = await B.store.delete_sub(user_id, int(sub_id))
    if not res:
        await q.edit_message_text("订阅已不存在。")
        return
    msg = "✅ 已删除，可在回收站恢复。"
    purged = res.get("purged_links") or 0
    if purged:
        msg += f"\n🧹 清理 {purged} 条失效短链。"
    await q.edit_message_text(msg)


# ────────── /undo 撤销删除（Node 有，Python 用 ♻️ 按钮） ──────────

async def cmd_undo(update: Update, context) -> None:
    if await B.deny(update):
        return
    user_id = update.effective_user.id
    rows = await B.store.list_deleted(user_id, days=30)
    if not rows:
        await update.effective_message.reply_text(
            "♻️ 回收站为空。", reply_markup=B.MAIN_KB
        )
        return
    latest = rows[0]
    res = await B.store.restore_deleted(user_id, int(latest["id"]))
    if not res:
        await update.effective_message.reply_text("恢复失败。", reply_markup=B.MAIN_KB)
        return
    await update.effective_message.reply_text(
        f"♻️ 已恢复「{latest.get('name') or ''}」。", reply_markup=B.MAIN_KB
    )


# ────────── /menu /soon /speed 别名（Node 有，Python 无） ──────────

async def cmd_menu(update: Update, context) -> None:
    if await B.deny(update):
        return
    await update.effective_message.reply_html(
        B.HELP_TEXT,
        reply_markup=B.MAIN_KB,
        disable_web_page_preview=True,
    )


async def cmd_soon(update: Update, context) -> None:
    await B.cmd_expire(update, context)


async def cmd_speed(update: Update, context) -> None:
    await B.cmd_ping(update, context)


# ────────── /panel Node 的 Mini App；Python 无 web app，返回 Web 面板链接 ──────────

async def cmd_panel(update: Update, context) -> None:
    if await B.deny(update):
        return
    base = str(getattr(B, "PUBLIC_BASE_URL", "") or "").rstrip("/")
    if not base:
        await update.effective_message.reply_text("未配置 PUBLIC_BASE_URL。", reply_markup=B.MAIN_KB)
        return
    await update.effective_message.reply_html(
        f"🖥 Web 面板\n<code>{html.escape(base)}/q/</code>\n\n"
        "<i>该 bot 未启用 Mini App，扫码页与短链页在浏览器中打开。</i>",
        reply_markup=B.MAIN_KB,
        disable_web_page_preview=True,
    )


# ────────── /merge 批量整合小订阅（Node consolidateSmall） ──────────

async def cmd_merge(update: Update, context) -> None:
    if await B.deny(update):
        return
    user_id = update.effective_user.id
    subs = await _subs(user_id)
    collect_url_prefix = "collect://"
    small = [
        s for s in subs
        if not str(s.get("url") or "").startswith(collect_url_prefix)
    ]
    small = small[:20]
    if not small:
        await update.effective_message.reply_text(
            "没有可整合的订阅。", reply_markup=B.MAIN_KB
        )
        return
    await update.effective_message.reply_text(
        f"⏳ 正在整合 {len(small)} 个订阅到合集…", reply_markup=B.MAIN_KB
    )
    total = 0
    for sub in small:
        full = await B.store.get_sub(user_id, int(sub["id"]))
        if not full:
            continue
        nodes = B.nodes_of(full)
        if not nodes:
            fresh = await B.refresh_sub(user_id, full)
            nodes = B.nodes_of(fresh or {})
        if not nodes:
            continue
        links = B.to_share_links(nodes)
        if not links:
            continue
        added, _dup = await B.add_nodes_to_collect(user_id, list(links))
        total += added
    await B.ensure_collect_sub(user_id)
    coll = await B.collect_nodes(user_id)
    token = await B.store.get_or_create_agg_token(user_id)
    await update.effective_message.reply_html(
        f"✅ 整合完成：新增 {total} 个节点，合集现有 <b>{len(coll)}</b> 个。\n\n"
        f"<b>Clash</b>\n<code>{html.escape(B.collect_url(token, 'clash'))}</code>",
        reply_markup=B.MAIN_KB,
        disable_web_page_preview=True,
    )


# ────────── 回调收尾：阻止 group 0 的全匹配 on_callback 重复处理 ──────────

def _stop_after(fn):
    """PTB 每组只跑第一个命中的 handler，但**所有组都会跑**。

    compat 的回调挂在 group=-1（才能先于 bot.py 的全匹配 CallbackQueryHandler），
    执行完若不打断，group 0 的 on_callback 会拿同一条 cpsort:/cpshare:/cpdel:
    再处理一次（回一句"未知操作"/再改一次消息）。用 ApplicationHandlerStop
    在 _application.py 的 `except ApplicationHandlerStop: break` 处终止后续组。
    """

    @functools.wraps(fn)
    async def _wrapped(update: Update, context) -> None:
        await fn(update, context)
        raise ApplicationHandlerStop

    return _wrapped


# ────────── 挂载 ──────────

def attach(app) -> None:
    """在 build_app() 末尾调用，注册全部补齐命令。

    P2 修复：bot.py 以 `python bot.py` 运行时本模块是 `__main__`，而这里顶层
    `import bot as B` 会把 bot.py 当成 `bot` 模块再执行一遍——两份 APPROVED_IDS
    内存镜像各自独立，审批后 compat 的命令仍在用旧镜像把新用户挡在外面。
    这里把 B 重绑到真正的运行模块（__main__），避免双份状态。
    """
    global B
    try:
        import __main__ as _m
        if hasattr(_m, "store") and hasattr(_m, "render_list"):
            B = _m
    except Exception:
        pass
    cmds = (
        ("sort", cmd_sort),
        ("share", cmd_share),
        ("refresh", cmd_refresh),
        ("rename", cmd_rename),
        ("del", cmd_del),
        ("undo", cmd_undo),
        ("menu", cmd_menu),
        ("soon", cmd_soon),
        ("speed", cmd_speed),
        ("panel", cmd_panel),
        ("merge", cmd_merge),
    )
    for name, fn in cmds:
        app.add_handler(CommandHandler(name, fn))
    # P1 修复：bot.py 先注册了无 pattern 的 CallbackQueryHandler(on_callback)，
    # 而 PTB 每组只执行第一个命中的 handler（_application.py process_update 里的
    # `break  # Only a max of 1 handler per group is handled`）。三个 cp* 回调
    # 必须放进 group=-1 才会先于那个全匹配 handler 执行。
    app.add_handler(CallbackQueryHandler(_stop_after(cb_sort), pattern=r"^cpsort:"), group=-1)
    app.add_handler(CallbackQueryHandler(_stop_after(cb_share), pattern=r"^cpshare:"), group=-1)
    app.add_handler(CallbackQueryHandler(_stop_after(cb_del), pattern=r"^cpdel:"), group=-1)
    B.log.info("compat_ext 已挂载 %d 条补齐命令", len(cmds))
