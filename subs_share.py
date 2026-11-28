"""分享（share:）—— 分享码领取 + 拆分格式视图（2026-11-27 从 bot.py 切出）。

三块内容：
  - format_split_share_content(sub, fmt)：拆分订阅的「按格式分享」正文
  - handle(...)   : share: 前缀回调（领取分享码）分发，命中返回 True
  - format_content: 上面那个函数在模块内的别名，供外部按需引用

依赖注入 set_deps(store=, get_bot_username=)，避免与 bot.py 循环导入；
_store() 缺省时惰性取 bot.store。
"""
from contextlib import suppress

import html
import logging
import time
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode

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


log = logging.getLogger("subs-bot")

# bot 顶层依赖（启动自检用）。
REQUIRES_BOT = (
    "get_bot_username",
    "store",
)

_DEPS: dict = {}


def set_deps(**kw) -> None:
    _DEPS.update(kw)


def _store():
    if "store" not in _DEPS:
        import _botmod
        _b = _botmod.bot_module()

        _DEPS["store"] = _b.store
    return _DEPS["store"]


def _bot_username(bot: Any = None) -> str:
    if "get_bot_username" not in _DEPS:
        import _botmod
        _b = _botmod.bot_module()

        _DEPS["get_bot_username"] = _b.get_bot_username
    return _DEPS["get_bot_username"](bot)


async def handle(data: str, q, context, user_id: int, allowed) -> bool:
    """share:* 回调分发。命中返回 True。"""
    store = _store()
    if data.startswith("share:c:"):
        # 2026-11-27：share:* 排在 bot.py 的 deny 之前（申请人也能点），
        # 于是这里必须自己校验 —— 否则拿到分享码的陌生人可以领走完整订阅 URL。
        if not allowed(user_id):
            await __answer_cb(q, "此 Bot 需要授权使用，请先发送 /start 申请。", show_alert=True)
            return True
        code = data.split(":")[-1]
        ok, msg, share = await store.claim_share(code, user_id)
        if not ok:
            await __answer_cb(q, msg, show_alert=True)
            if share and (share["claimed_count"] >= share["max_views"] or share["expire_at"] < int(time.time())):
                with suppress(Exception):
                    await q.edit_message_text(
                        f"🔒 <b>私密分享已失效</b>\n\n原因: {msg}\n来自: {html.escape(share.get('sender_name') or '用户')}",
                        parse_mode=ParseMode.HTML,
                    )
            return
        # 成功：尝试通过私聊把内容发给他 (各字段独立隔离灰框，轻触即可单独复制)
        sent_pm = False
        split_body = format_split_share_content(share["content"])
        pm_text = (
            "🎁 <b>您领取的私密分享内容如下：</b>\n"
            f"👤 来自: {html.escape(share.get('sender_name') or '用户')}\n\n"
            f"{split_body}\n\n"
            "<i>💡 轻触上方灰底内容即可直接复制。</i>"
        )
        try:
            await context.bot.send_message(
                chat_id=user_id,
                text=pm_text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            sent_pm = True
        except Exception as e:
            log.warning("私信投递失败：%s", e)
        bot_user = _bot_username(context.bot)
        if sent_pm:
            alert_msg = (
                "🎁 领取成功！\n\n"
                f"内容已私信送达 @{bot_user}，轻触私信灰底框即可一键复制！\n\n"
                f"预览：\n{share['content']}"
            )
        else:
            alert_msg = (
                "🎁 领取成功！\n\n"
                f"{share['content']}\n\n"
                f"💡 建议先去 @{bot_user} 发送 /start 启用私聊，以后领取自动送达私聊可直接复制！"
            )
        # 截断防超过 Telegram 弹窗字数限制
        await __answer_cb(q, alert_msg[:190], show_alert=True)
        # 原地更新卡片进度
        claimed = share["claimed_count"]
        max_v = share["max_views"]
        sender = share.get("sender_name") or "用户"
        target_uid = share.get("target_user_id")
        if claimed >= max_v:
            new_text = (
                "🔒 <b>私密分享 (已领完)</b>\n\n"
                f"👤 来自: {html.escape(sender)}\n"
                f"📦 份数: <code>{claimed}/{max_v}</code> (已满)\n"
                "<i>此分享已全部被领取。</i>"
            )
            with suppress(Exception):
                await q.edit_message_text(
                    new_text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("🔒 已领完", callback_data="noop")]
                    ]),
                )
        else:
            new_text = (
                "🔒 <b>私密分享</b>\n\n"
                f"👤 来自: {html.escape(sender)}\n"
                f"📦 份数: <code>{claimed}/{max_v}</code>\n"
            )
            if target_uid:
                new_text += f"🎯 指定接收人: <code>{target_uid}</code>\n"
            new_text += "\n<i>点击下方按钮即可进入 Bot 领取。</i>"
            with suppress(Exception):
                await q.edit_message_text(
                    new_text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton(f"🎁 领取 ({claimed}/{max_v})", callback_data=f"share:c:{code}")]
                    ]),
                )
        return
    return False



def format_split_share_content(raw_content: str) -> str:
    """把私密分享内容格式化为彼此隔离的独立代码框，轻触即可单独复制，防止连带全选。"""
    lines = [line.strip() for line in raw_content.splitlines() if line.strip()]
    body_parts: list[str] = []
    # 1. 检测是否为格式化的订阅包（含名称、原链、Clash配置等）
    is_sub_pack = any("原始链接" in l or "Clash 配置" in l for l in lines)
    if is_sub_pack:
        for l in lines:
            if "：" in l:
                label, _, val = l.partition("：")
            elif ":" in l:
                label, _, val = l.partition(":")
            else:
                label, val = "内容", l
            label = label.strip()
            val = val.strip()
            if not val:
                continue
            # 每一项单独使用代码框包裹，并且中间空一行做物理隔离
            body_parts.append(f"<b>{html.escape(label)}：</b>\n<code>{html.escape(val)}</code>")
        return "\n\n".join(body_parts)
    # 2. 检测是否为多行节点或多条链接
    if len(lines) > 1:
        for i, l in enumerate(lines, 1):
            body_parts.append(f"<b>片段 #{i}：</b>\n<code>{html.escape(l)}</code>")
        return "\n\n".join(body_parts)
    # 3. 单条内容：单一隔离框
    single_val = raw_content.strip()
    return f"<b>内容如下：</b>\n<code>{html.escape(single_val)}</code>"
