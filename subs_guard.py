"""安全守卫 / 回收站回调 —— guard:* 与 recycle:restore:*。

2026-11-27 从 bot.py `_on_callback_impl` 切出（模块化第六刀）。
守卫逻辑本体在 guard_ext（guardx），这里只做分发与面板重绘。

依赖注入：`set_deps(store=, allowed=)`。
"""
from __future__ import annotations

from contextlib import suppress
from typing import Any

from telegram.constants import ParseMode
from telegram.ext import ContextTypes

import guard_ext as guardx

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


# bot 顶层依赖（启动自检用）。
REQUIRES_BOT = (
    "store",
)

_DEPS: dict = {}


def set_deps(**kw: Any) -> None:
    _DEPS.update(kw)


def _store():
    if "store" not in _DEPS:
        import _botmod
        _b = _botmod.bot_module()
        _DEPS["store"] = _b.store
    return _DEPS["store"]


async def handle(data: str, q, context: ContextTypes.DEFAULT_TYPE,
                 user_id: int, allowed) -> bool:
    if not (data.startswith("guard:") or data.startswith("recycle:restore:")):
        return False
    if not allowed(user_id):
        await __answer_cb(q, "没有使用权限", show_alert=True)
        return True
    store = _store()
    if data.startswith("guard:"):
        _parts = data.split(":")
        act = _parts[1] if len(_parts) > 1 else "panel"
        if act == "toggle":
            which = _parts[2] if len(_parts) > 2 else ""
            ua_on, ip_on, _b = await guardx.modes(user_id)
            if which == "ua":
                await guardx.set_mode(user_id, guardx.UA_KEY, not ua_on)
            elif which == "ip":
                await guardx.set_mode(user_id, guardx.IP_KEY, not ip_on)
            await __answer_cb(q, "已切换")
        elif act == "resetip":
            await guardx.reset_ip(user_id)
            await __answer_cb(q, "已解绑，下次访问重新绑定")
        if act == "log":
            text, kb = await guardx.log_panel(user_id)
        else:
            text, kb = await guardx.panel(user_id)
        with suppress(Exception):
            await q.edit_message_text(text, parse_mode=ParseMode.HTML,
                                      reply_markup=kb, disable_web_page_preview=True)
        return
    if data.startswith("recycle:restore:"):
        deleted_id = int(data.split(":")[-1])
        restored = await store.restore_deleted(user_id, deleted_id)
        if restored:
            await q.edit_message_text(f"✅ 已恢复：{restored['name']}")
        else:
            await q.edit_message_text("恢复失败，记录可能已过期。")
        return
    return False
