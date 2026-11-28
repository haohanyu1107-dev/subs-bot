"""自动刷新（/auto）—— 面板 + 按钮回调（2026-11-27 从 bot.py 切出）。

为什么单独切：auto 组自成闭环。函数侧只用 store + html + telegram 类型，
回调侧只用 allowed/user_id/data/q/context。用 set_deps() 注入 store/allowed，
避免 `scheduler -> bot -> scheduler` 的循环导入（bot.py 才是被 import 的一方）。

对外入口：
  handle(data, q, context, user_id, allowed) -> bool   回调分发，命中返回 True
  cmd_auto_from_callback(q, context, user_id)          把消息编辑成面板
  auto_panel_view(user_id) -> (text, kb)               面板内容，/auto 命令侧也用
"""
from contextlib import suppress

import html
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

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


def set_deps(**kw) -> None:
    """bot.py 启动时注入 store / allowed，避免循环导入。"""
    _DEPS.update(kw)


def _store():
    # 兜底：测试 / 独立脚本可能没走 build_app()，此时现取 bot.store。
    # 只在缺失时 import，正常启动路径零开销，也不会形成循环导入。
    if "store" not in _DEPS:
        import _botmod
        _b = _botmod.bot_module()

        _DEPS["store"] = _b.store
    return _DEPS["store"]


async def handle(data: str, q, context, user_id: int, allowed) -> bool:
    """auto:* 回调分发。命中返回 True（调用方直接 return）。"""
    store = _store()
    if data == "auto:openpanel":
        if not allowed(user_id):
            await __answer_cb(q, "没有使用权限", show_alert=True)
            return
        await __answer_cb(q)
        with suppress(Exception):
            await cmd_auto_from_callback(q, context, user_id)
        return
    if data.startswith("auto:toggle:"):
        if not allowed(user_id):
            await __answer_cb(q, "没有使用权限", show_alert=True)
            return
        sub_id = int(data.rsplit(":", 1)[-1])
        sub = await store.get_sub(user_id, sub_id)
        if not sub:
            await __answer_cb(q, "订阅不存在", show_alert=True)
            return
        current = await store.get_subscription_refresh(user_id, sub_id)
        enabled = bool(current and current.get("enabled"))
        interval = int(current.get("interval_minutes") or 60) if current else 60
        await store.set_subscription_refresh(user_id, sub_id, not enabled, interval, True)
        await __answer_cb(q, "已开启自动刷新" if not enabled else "已关闭自动刷新")
        with suppress(Exception):
            await cmd_auto_from_callback(q, context, user_id)
        return
    if data.startswith("auto:panel:"):
        if not allowed(user_id):
            await __answer_cb(q, "没有使用权限", show_alert=True)
            return
        interval = int(data.rsplit(":", 1)[-1])
        if interval < 15 or interval > 10080:
            await __answer_cb(q, "间隔超出范围", show_alert=True)
            return
        subs = await store.list_subs(user_id, with_nodes=False)
        for sub in subs:
            current = await store.get_subscription_refresh(user_id, int(sub["id"]))
            if current and current.get("enabled"):
                await store.set_subscription_refresh(user_id, int(sub["id"]), True, interval, True)
        await __answer_cb(q, f"已把已开启的订阅间隔改为 {interval} 分钟")
        with suppress(Exception):
            await cmd_auto_from_callback(q, context, user_id)
        return
    return False



async def auto_panel_view(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    """自动刷新设置面板；命令与按钮回调共用。"""
    store = _store()
    subs = await store.list_subs(user_id, with_nodes=False)
    lines = ["🔄 <b>自动刷新</b>", "默认关闭，避免产生额外流量。", ""]
    rows: list[list[InlineKeyboardButton]] = []
    if not subs:
        lines.append("暂无订阅。")
    for index, sub in enumerate(subs[:30], start=1):
        refresh = await store.get_subscription_refresh(user_id, int(sub["id"]))
        state = "已开启" if refresh and refresh.get("enabled") else "已关闭"
        interval = int(refresh.get("interval_minutes") or 60) if refresh else 60
        lines.append(f"{index}. {html.escape(str(sub['name']))} · {state} · {interval} 分钟")
        rows.append([
            InlineKeyboardButton(
                f"{'🟢' if state == '已开启' else '⚪'} {index}. {str(sub['name'])[:18]} · {interval}m",
                callback_data=f"auto:toggle:{int(sub['id'])}",
            )
        ])
    lines.extend(
        [
            "",
            "用法：<code>/auto 1 on 60</code>",
            "也支持：<code>/auto 1 on 1440</code>（24 小时）· <code>24h</code> · <code>1d</code>",
            "关闭：<code>/auto 1 off</code>",
        ]
    )
    rows.append([
        InlineKeyboardButton("1h", callback_data="auto:panel:60"),
        InlineKeyboardButton("6h", callback_data="auto:panel:360"),
        InlineKeyboardButton("12h", callback_data="auto:panel:720"),
        InlineKeyboardButton("1d", callback_data="auto:panel:1440"),
    ])
    rows.append([InlineKeyboardButton("🏠 主菜单", callback_data="list:home")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)

async def cmd_auto_from_callback(q, context: ContextTypes.DEFAULT_TYPE, user_id: int) -> None:
    _ = context
    text, kb = await auto_panel_view(user_id)
    await q.edit_message_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
        disable_web_page_preview=True,
    )
