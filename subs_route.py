"""开关面板回调 —— 去广告 / anytls / 分流规则。

2026-11-27 从 bot.py `_on_callback_impl` 切出（模块化第五刀）。
三组结构同构：读 data → 落 feature_settings → 失效缓存 → 重绘面板。

依赖注入：`set_deps(store=, allowed=, invalidate=)`。
"""
from __future__ import annotations

from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

import adblock_ext as AB
import routing_ext as RT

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
    "invalidate_sub_cache",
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


def _invalidate(kind: str) -> None:
    fn = _DEPS.get("invalidate")
    if fn is None:
        import _botmod
        _b = _botmod.bot_module()
        fn = _b.invalidate_sub_cache
    fn(kind)


def anytls_panel_text(mode: str) -> str:
    """anytls 兼容面板（HTML）。"""
    hide = mode == "hide"
    return (
        "🧬 <b>anytls 节点兼容</b>\n"
        f"当前：<b>{'已隐藏 anytls' if hide else '保留 anytls（默认）'}</b>\n\n"
        "<b>为什么需要这个开关</b>\n"
        "<blockquote>anytls 是较新的协议，只有 <b>sing-box 1.12+</b> 或"
        "较新版本的 mihomo 支持。旧内核遇到它会直接报\n"
        "<code>unknown outbound type: anytls</code>\n"
        "并<b>拒绝加载整份配置</b> —— 一个节点拖垮整条订阅。</blockquote>\n\n"
        "<b>怎么选</b>\n"
        "· 客户端能正常导入 → <b>保持默认</b>（保留 anytls）\n"
        "· 导入报错 / 提示 unknown outbound type → 点下面的按钮<b>隐藏 anytls</b>\n\n"
        "<i>改完到客户端里「更新」一下订阅即可生效。你的其它节点不受影响。</i>"
    )


async def handle(data: str, q, context: ContextTypes.DEFAULT_TYPE,
                 user_id: int, allowed) -> bool:
    if not (data.startswith("ad:toggle:") or data.startswith("anytls:toggle:")
            or data.startswith("route:toggle:")):
        return False
    if not allowed(user_id):
        await __answer_cb(q, "没有使用权限", show_alert=True)
        return True
    store = _store()
    # 三个分支各自 return，外层无需再判定

    if data.startswith("ad:toggle:"):
        parts = data.split(":")
        mode = parts[2] if len(parts) > 2 else "lite"
        mode = mode if mode in ("lite", "full") else "off"
        await store.set_feature_setting(user_id, "adblock", mode)
        _invalidate("adblock")
        if mode == "off":
            label, nxt = "🛡 一键开启去广告（精简版）", "lite"
        else:
            label, nxt = "🚫 关闭去广告", "off"
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton(label, callback_data=f"ad:toggle:{nxt}"),
        ]])
        try:
            await q.edit_message_text(
                AB.ad_panel_text(mode), parse_mode=ParseMode.HTML,
                reply_markup=kb, disable_web_page_preview=True,
            )
        except Exception:  # noqa: BLE001
            await q.message.reply_html(
                AB.ad_panel_text(mode), reply_markup=kb, disable_web_page_preview=True
            )
        await __answer_cb(q, "已" + ("开启" if mode != "off" else "关闭") + "去广告")
        return
    if data.startswith("anytls:toggle:"):
        parts = data.split(":")
        mode = parts[2] if len(parts) > 2 else "keep"
        mode = "hide" if mode == "hide" else "keep"
        await store.set_feature_setting(user_id, "anytls", mode)
        _invalidate("anytls")
        nxt = "keep" if mode == "hide" else "hide"
        label = "🔬 保留 anytls（恢复默认）" if mode == "hide" else "🧬 隐藏 anytls（兼容旧内核）"
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton(label, callback_data=f"anytls:toggle:{nxt}"),
        ]])
        try:
            await q.edit_message_text(
                anytls_panel_text(mode), parse_mode=ParseMode.HTML,
                reply_markup=kb, disable_web_page_preview=True,
            )
        except Exception:  # noqa: BLE001
            await q.message.reply_html(
                anytls_panel_text(mode), reply_markup=kb, disable_web_page_preview=True
            )
        await __answer_cb(q, "已" + ("隐藏 anytls" if mode == "hide" else "保留 anytls"))
        return
    if data.startswith("route:toggle:"):
        parts = data.split(":")
        mode = parts[2] if len(parts) > 2 else "on"
        mode = "on" if mode == "on" else "off"
        await store.set_feature_setting(user_id, "routing", mode)
        _invalidate("routing")
        nxt = "off" if mode == "on" else "on"
        label = "🔴 关闭分流规则" if mode == "on" else "🟢 一键开启分流规则"
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton(label, callback_data=f"route:toggle:{nxt}"),
        ]])
        try:
            await q.edit_message_text(
                RT.route_panel_text(mode), parse_mode=ParseMode.HTML,
                reply_markup=kb, disable_web_page_preview=True,
            )
        except Exception:  # noqa: BLE001
            await q.message.reply_html(
                RT.route_panel_text(mode), reply_markup=kb, disable_web_page_preview=True
            )
        await __answer_cb(q, "已" + ("开启" if mode == "on" else "关闭") + "分流规则")
        return
    return False
