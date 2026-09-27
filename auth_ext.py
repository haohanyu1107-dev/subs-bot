"""授权认证扩展：申请 → 管理员审批 → 白名单。

设计目标（与 Node 版 @haohan_subbot 保持一致）：
  * 管理员由环境变量 ALLOWED_USER_IDS 指定，天然可用、且是唯一能审批的人；
  * 其他用户默认无权使用，但可自助提交申请，管理员在 TG 里一键批准/拒绝；
  * 审批结果落库（auth_users 表），无需改环境变量重启服务；
  * 未授权者点「申请使用」这一动作本身必须放行，所以审批回调要排在白名单拦截之前。

本模块是纯后处理，不侵入 bot.py 原有的业务逻辑。
"""

from __future__ import annotations

import html
import time
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

# ── 中文/空值兜底 ──────────────────────────────────────────────
FALLBACK_NAME = "用户"


def display_name(user: Any) -> tuple[str, str]:
    """从 telegram User 里取 (昵称, username)。"""
    if user is None:
        return FALLBACK_NAME, ""
    name = " ".join(x for x in [getattr(user, "first_name", ""), getattr(user, "last_name", "")] if x).strip()
    return (name or FALLBACK_NAME), (getattr(user, "username", "") or "")


def fmt_at(ts: int | None) -> str:
    if not ts:
        return ""
    try:
        return time.strftime("%m-%d %H:%M", time.localtime(int(ts)))
    except Exception:
        return ""


def who_line(rec: dict[str, Any]) -> str:
    name = html.escape(str(rec.get("name") or FALLBACK_NAME))
    un = rec.get("username")
    un_txt = f" (@{html.escape(str(un))})" if un else ""
    return f"{name}{un_txt} <code>{int(rec['user_id'])}</code>"


# ── 未授权者看到的引导页 ────────────────────────────────────────
def gate_text(user_id: int, rec: dict[str, Any] | None) -> str:
    pending = bool(rec and rec.get("status") == "pending")
    lines = [
        "⏳ <b>申请已提交，等待管理员处理</b>" if pending else "🔐 <b>此机器人需要授权才能使用</b>",
        "",
        "<blockquote>这是一个私人的订阅管理机器人。如果你需要使用，"
        "点下方按钮提交申请，管理员批准后即可正常使用。</blockquote>",
        "",
        f"🆔 你的 ID：<code>{int(user_id)}</code>",
    ]
    if pending:
        lines.append(f"🕐 申请时间：{fmt_at(rec.get('requested_at'))}")
    return "\n".join(lines)


def gate_markup(rec: dict[str, Any] | None) -> InlineKeyboardMarkup:
    pending = bool(rec and rec.get("status") == "pending")
    btn = (
        InlineKeyboardButton("🔄 刷新申请状态", callback_data="auth:st")
        if pending
        else InlineKeyboardButton("🔔 申请使用", callback_data="auth:req")
    )
    return InlineKeyboardMarkup([[btn]])


# ── 管理员面板 ──────────────────────────────────────────────────
def panel_text(pending: list[dict[str, Any]], approved: list[dict[str, Any]]) -> str:
    lines = [
        "🔐 <b>授权管理</b>",
        f"<blockquote>待审批 <b>{len(pending)}</b> 人 · 已授权 <b>{len(approved)}</b> 人</blockquote>",
        "",
    ]
    if pending:
        lines.append("<b>⏳ 待审批</b>")
        for rec in pending[:10]:
            lines.append(f"· {who_line(rec)} <i>{fmt_at(rec.get('requested_at'))}</i>")
    else:
        lines.append("<i>暂无待审批申请</i>")
    lines.append("")
    if approved:
        lines.append("<b>✅ 已授权</b>")
        for rec in approved[:10]:
            lines.append(f"· {who_line(rec)} <i>{fmt_at(rec.get('decided_at'))}</i>")
        lines.append("")
    lines.append("<i>别人点「申请使用」后你会收到带按钮的通知，也可以在这里直接处理。</i>")
    return "\n".join(lines)


def panel_markup(
    pending: list[dict[str, Any]], approved: list[dict[str, Any]]
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for rec in pending[:6]:
        uid = int(rec["user_id"])
        tag = html.escape(str(rec.get("name") or uid)[:12])
        rows.append([
            InlineKeyboardButton(f"✅ {tag}", callback_data=f"auth:ok:{uid}"),
            InlineKeyboardButton(f"❌ {tag}", callback_data=f"auth:no:{uid}"),
        ])
    for rec in approved[:6]:
        uid = int(rec["user_id"])
        tag = html.escape(str(rec.get("name") or uid)[:14])
        rows.append([InlineKeyboardButton(f"🚫 收回 {tag}", callback_data=f"auth:rev:{uid}")])
    rows.append([InlineKeyboardButton("🔄 刷新", callback_data="auth:re")])
    return InlineKeyboardMarkup(rows)


def request_notice(rec: dict[str, Any]) -> tuple[str, InlineKeyboardMarkup]:
    """新申请时推送给管理员的正文 + 一键批准/拒绝按钮。"""
    uid = int(rec["user_id"])
    text = "\n".join([
        "🔔 <b>新的使用申请</b>",
        "",
        f"👤 {who_line(rec)}",
        f"🕐 {fmt_at(rec.get('requested_at'))}",
        "",
        "<i>点下方按钮批准或拒绝。</i>",
    ])
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ 批准", callback_data=f"auth:ok:{uid}"),
        InlineKeyboardButton("❌ 拒绝", callback_data=f"auth:no:{uid}"),
    ]])
    return text, kb


def approved_notice() -> str:
    return "\n".join([
        "✅ <b>已获授权</b>",
        "",
        "管理员已批准你的使用申请，现在可以正常使用了。",
        "把订阅链接发给我即可开始；点 ❓ 帮助菜单 查看全部功能。",
    ])


def rejected_notice() -> str:
    return "\n".join([
        "🚫 <b>申请未通过</b>",
        "",
        "管理员暂未批准你的使用申请。如有疑问请联系管理员。",
    ])


def revoked_notice() -> str:
    return "\n".join([
        "🚫 <b>授权已被收回</b>",
        "",
        "管理员已收回你的使用权限，如需继续使用请重新申请。",
    ])
