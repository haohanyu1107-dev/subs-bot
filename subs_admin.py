"""管理面板回调 —— 规则渲染 / 复测入口 / 更新全部 / 聚合订阅。

2026-11-27 从 bot.py `_on_callback_impl` 切出（模块化第七刀）。

覆盖前缀：
  rule:*        规则列表渲染（clash / singbox / 通用规则链接）
  cnretest:*    中国侧复测入口（已按 10-30 决议关闭，只回提示）
  upd:*         全量更新 / 取消
  deadnodes:*   失效节点清理
  agg:*         聚合订阅面板与链接

依赖注入：`set_deps(store=, allowed=)`，面板渲染函数从 bot 顶层导入
（它们是纯渲染/查询，不反向依赖回调，安全）。
"""
from __future__ import annotations

from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.ext import ContextTypes
from contextlib import suppress
from types import SimpleNamespace
import html
import logging
import time

from config import PUBLIC_BASE_URL
from subs_format import format_key, normalize_format
from subs_list import aggregate_picker, aggregate_platform_picker
from subs_short import short_result_markup, short_result_text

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


# bot 顶层依赖（启动自检：缺符号直接启动失败，而不是等用户点到）。
REQUIRES_BOT = (
    "agg_url",
    "agg_smart_url",
    "deadnodes_run",
    "failed_detail_lines",
    "mapped_nodes_for_user",
    "nodes_with_rules",
    "render_nodes",
    "render_rules",
    "run_update_all",
    "sub_nodes_alive",
    "subscription_deletable",
    "store",
)

_DEPS: dict = {}


def set_deps(**kw: Any) -> None:
    _DEPS.update(kw)


log = logging.getLogger("subs-bot")


def _bot_attr(name: str):
    import _botmod
    _b = _botmod.bot_module()
    return getattr(_b, name)


def _store():
    if "store" not in _DEPS:
        import _botmod
        _b = _botmod.bot_module()
        _DEPS["store"] = _b.store
    return _DEPS["store"]


def _fmt() -> Any:
    """bot 顶层的渲染/查询函数（惰性取，避免循环导入）。"""
    import _botmod
    _b = _botmod.bot_module()
    return _b


async def handle(data: str, q, context: ContextTypes.DEFAULT_TYPE,
                 user_id: int, allowed) -> bool:
    if not (data.startswith("rule:") or data.startswith("cnretest:")
            or data.startswith("upd:") or data.startswith("deadnodes:")
            or data.startswith("agg:")):
        return False
    if not allowed(user_id):
        await __answer_cb(q, "没有使用权限", show_alert=True)
        return True
    store = _store()
    _b = _fmt()
    agg_url = _b.agg_url
    agg_smart_url = _b.agg_smart_url
    deadnodes_run = _b.deadnodes_run
    render_rules = _b.render_rules
    nodes_with_rules = _b.nodes_with_rules
    failed_detail_lines = _b.failed_detail_lines
    subscription_deletable = _b.subscription_deletable
    mapped_nodes_for_user = _b.mapped_nodes_for_user
    render_nodes = _b.render_nodes
    run_update_all = _b.run_update_all
    if not (data.startswith("rule:") or data.startswith("cnretest:")
            or data.startswith("upd:") or data.startswith("cnretest:cancel")
            or data.startswith("deadnodes:") or data.startswith("agg:")):
        return False
    if not allowed(user_id):
        await __answer_cb(q, "没有使用权限", show_alert=True)
        return True
    if data.startswith("rule:open:"):
        sub_id = int(data.split(":")[-1])
        text_out, keyboard = await render_rules(user_id, sub_id)
        with suppress(Exception):
            await q.edit_message_text(
                text_out,
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard,
                disable_web_page_preview=True,
            )
        return
    if data.startswith("rule:preview:"):
        sub_id = int(data.split(":")[-1])
        sub = await store.get_sub(user_id, sub_id)
        if not sub:
            await __answer_cb(q, "订阅不存在", show_alert=True)
            return
        nodes = await nodes_with_rules(user_id, sub)
        names = [str(node.get("name") or "未命名") for node in nodes[:30]]
        preview = "\n".join(f"• {html.escape(name)}" for name in names) or "规则过滤后没有剩余节点。"
        with suppress(Exception):
            await q.edit_message_text(
                f"🧪 <b>规则预览</b> · {len(nodes)} 个节点\n\n{preview}",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("⬅️ 返回规则", callback_data=f"rule:open:{sub_id}")]]
                ),
            )
        return
    if data.startswith("rule:clear:"):
        sub_id = int(data.split(":")[-1])
        await store.clear_subscription_rules(user_id, sub_id)
        text_out, keyboard = await render_rules(user_id, sub_id)
        with suppress(Exception):
            await q.edit_message_text(
                text_out,
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard,
                disable_web_page_preview=True,
            )
        return
    if data.startswith("rule:del:"):
        _, _, sub_raw, rule_raw = data.split(":", 3)
        sub_id = int(sub_raw)
        await store.delete_subscription_rule(user_id, sub_id, int(rule_raw))
        text_out, keyboard = await render_rules(user_id, sub_id)
        with suppress(Exception):
            await q.edit_message_text(
                text_out,
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard,
                disable_web_page_preview=True,
            )
        return
    if data.startswith("cnretest:"):
        # 2026-10-30 按需求关闭：历史消息里残留的「中国侧复测」按钮也不再触发复测
        sub_id = int(data.split(":")[-1])
        await __answer_cb(q, "该入口已关闭")
        _cn_off = "🚫 <b>中国侧复测入口已关闭</b>" + chr(10) + "<i>直接看「📶 延迟测试」的国内实测结果即可。</i>"
        with suppress(Exception):
            await q.edit_message_text(
                _cn_off,
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("⬅️ 返回", callback_data=(
                        "collect:home" if sub_id == 0 else f"sub:open:{sub_id}:0"))]]),
                disable_web_page_preview=True,
            )
        return
    if data == "upd:cancel":
        cancel_kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("📦 订阅列表", callback_data="list:page:0"),
                InlineKeyboardButton("🏠 主菜单", callback_data="list:home"),
            ]
        ])
        with suppress(Exception):
            await q.edit_message_text("已取消更新。", reply_markup=cancel_kb)
        return
    if data == "upd:run":
        await q.edit_message_text("🔄 开始更新所有订阅…")
        # handle() 里没有 update 对象（形参是 data/q/context/user_id/allowed），
        # 用 callback query 组一个最小垫片；run_update_all 只用
        # effective_user / effective_message 两个属性。
        shim = SimpleNamespace(
            effective_user=q.from_user,
            effective_message=q.message,
            callback_query=q,
            effective_chat=getattr(q.message, "chat", None),
        )
        await run_update_all(shim, context)
        return
    if data == "upd:deadnodes":
        subs = await store.list_subs(user_id, with_nodes=True)
        with suppress(Exception):
            await __answer_cb(q)
        await deadnodes_run(user_id, q.message, subs)
        return
    if data == "upd:keepfailed":
        keep_kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("📦 订阅列表", callback_data="list:page:0"),
                InlineKeyboardButton("🏠 主菜单", callback_data="list:home"),
            ]
        ])
        with suppress(Exception):
            await q.edit_message_text("已保留疑似失效订阅。", reply_markup=keep_kb)
        return
    if data == "upd:delfailed":
        subs = await store.list_subs(user_id, with_nodes=True)
        doomed = [x for x in subs if subscription_deletable(x)]
        removed = []
        kept_alive: list[str] = []
        unknown = 0
        deadline = time.monotonic() + 60.0
        for sub in doomed:
            left = deadline - time.monotonic()
            if left <= 0:
                unknown += 1
                continue
            try:
                state, alive_n = await _b.sub_nodes_alive(sub, seconds=min(20.0, left))
            except Exception:
                log.exception("删除前复核异常，保留订阅 id=%s", sub.get("id"))
                state = "unknown"
            if state == "alive":
                kept_alive.append(f"{html.escape(str(sub.get('name') or '未命名')[:24])}（{alive_n} 个可连）")
            elif state == "dead":
                if await store.delete_sub(user_id, int(sub["id"]), expected_nodes_json=sub["nodes_json"]):
                    removed.append(sub)
                else:
                    unknown += 1
            else:
                unknown += 1
        detail = failed_detail_lines(subs, removed, 10, order=subs)
        done_kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("📦 订阅列表", callback_data="list:page:0"),
                InlineKeyboardButton("🏠 主菜单", callback_data="list:home"),
            ]
        ])
        text = f"✅ 已删除 {len(removed)} 条失效/耗尽/过期订阅。"
        if kept_alive:
            text += f"\n🟢 保留 {len(kept_alive)} 条存量节点仍可连接的订阅"
            text += "\n<i>" + "、".join(kept_alive[:8]) + ("…" if len(kept_alive) > 8 else "") + "</i>"
        if unknown:
            text += f"\n🟡 保留 {unknown} 条未确认失效的订阅（探测不确定或未完成）。"
        text += "\n<i>30 天内可在「♻️ 回收站」恢复</i>"
        if detail:
            text += f"\n\n{detail}"
        text += f"\n\n<i>剩余 {len(subs) - len(removed)} 个订阅</i>"
        with suppress(Exception):
            await q.edit_message_text(text, reply_markup=done_kb, parse_mode=ParseMode.HTML)
        return
    if data == "agg:home":
        text, kb = aggregate_picker()
        with suppress(Exception):
            await q.edit_message_text(
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
                disable_web_page_preview=True,
            )
        return
    if data.startswith("agg:platform:"):
        platform = data.rsplit(":", 1)[-1]
        text, kb = aggregate_platform_picker(platform)
        with suppress(Exception):
            await q.edit_message_text(
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
                disable_web_page_preview=True,
            )
        return
    if data.startswith("agg:fmt:"):
        client = format_key(data.split(":", 2)[-1])
        nodes = await mapped_nodes_for_user(user_id)
        if not nodes:
            await __answer_cb(q, "暂无可导出的节点", show_alert=True)
            return
        kind = normalize_format(client)
        label = _bot_attr("format_label")(client)
        _agg_token = await store.get_or_create_agg_token(user_id)
        target = agg_smart_url(_agg_token) if client == "smart" else agg_url(_agg_token, kind)
        if client != "smart":
            try:
                size = len(render_nodes(nodes, kind))
            except Exception as exc:  # noqa: BLE001
                log.warning("aggregate format precheck failed (%s): %s", kind, exc)
                size = 0
            if not size:
                await __answer_cb(q, f"{label} 无可用节点", show_alert=True)
                return
        code = await store.create_short(user_id, target)
        short = f"{PUBLIC_BASE_URL}/s/{code}"
        text = short_result_text(
            label=label,
            scope="聚合订阅",
            subtitle=f"共 {len(nodes)} 个节点，链接长期有效；格式已按所选客户端生成。",
            short=short,
            client=client,
            deeplink_name="聚合订阅",
        )
        await q.message.reply_html(
            text,
            reply_markup=short_result_markup(
                short=short,
                short_code=code,
                back_label="⬅️ 返回平台",
                back_callback="agg:home",
            ),
            disable_web_page_preview=True,
        )
        return
    return False
