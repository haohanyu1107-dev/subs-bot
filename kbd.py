"""Telegram 键盘排版规范：让每个键盘的按钮「按列对齐」。

Telegram 的两条排版硬约束决定了「对齐」能怎么实现：

1. **ReplyKeyboard**（底部常驻键盘）按钮宽度按行内最长文字自适应，同一行的
   两个按钮被拉成一样宽。所以要让两列右边缘齐，同一行左右两格的标签必须等宽
   —— 之前「📦 订阅列表」配「🟠 临期列表」是齐的，但「♻️ 撤销删除」配
   「🧩 单节点合集」（5 字）、「🔑 重置令牌」配「🛡 去广告」（3 字）就不齐。

2. **InlineKeyboard**（消息内按钮）按钮在行内等分宽度，行与行之间不共享列。
   所以只要同一个键盘里每行按钮数一致，视觉上就是一条竖线；混进 3 个按钮的
   行或者只剩 1 个按钮的行，就会破掉。

本模块只做三件事：算显示宽度、校验既有键盘、给需要按列切行的地方提供网格工具。
不改变任何 Telegram 行为，纯排版层。
"""

from __future__ import annotations

import unicodedata
from typing import Any, Sequence

# 零宽：变体选择符（VS15/VS16）与零宽连接符，emoji 组合里到处都是
_ZERO_WIDTH = "\ufe0e\ufe0f\u200d"

# 会被 Telegram 用彩色 emoji 字体渲染成 2 格的区段：杂项符号（♻ ⚠ ✅）、
# 补充符号（⬅ ⬆ ⭐）、以及 BMP 之外的 emoji 主体。east_asian_width 对这一段
# 多数返回中性，直接用会算窄一格。
_EMOJI_RANGES = (
    (0x2600, 0x27BF),
    (0x2B00, 0x2BFF),
    (0x1F000, 0x1FAFF),
)


def disp_width(text: str) -> int:
    """按终端 / Telegram 的近似规则算显示宽度：CJK 与 emoji 记 2，其余 1，组合符 0。"""
    width = 0
    for ch in str(text or ""):
        if ch in _ZERO_WIDTH or unicodedata.combining(ch):
            continue
        code = ord(ch)
        # east_asian_width 把 ♻ / ⚠ / ✅ 这类「杂项符号」判成中性（1 格），
        # 但 Telegram 用彩色 emoji 字体渲染它们，实际占 2 格。不单独认这些区段，
        # 「♻️ 撤销删除」就会被算成比「📦 订阅列表」窄一格。
        if any(lo <= code <= hi for lo, hi in _EMOJI_RANGES):
            width += 2
            continue
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def rows_of(keyboard: Any) -> list[list[Any]]:
    """从 ReplyKeyboardMarkup / InlineKeyboardMarkup / 二维 list 里取出按键矩阵。"""
    if keyboard is None:
        return []
    raw = getattr(keyboard, "keyboard", keyboard)
    if getattr(keyboard, "inline_keyboard", None) is not None:
        raw = keyboard.inline_keyboard
    out: list[list[Any]] = []
    for row in raw or []:
        out.append(list(row or []))
    return out


def _label(button: Any) -> str:
    for attr in ("text",):
        value = getattr(button, attr, None)
        if value is not None:
            return str(value)
    return str(button)


def validate_reply_rows(keyboard: Any) -> list[str]:
    """常驻键盘校验：每行按钮数一致 + 同一行左右两格等宽（含跨行等宽）。"""
    rows = rows_of(keyboard)
    problems: list[str] = []
    if not rows:
        return ["键盘为空"]
    counts = {len(row) for row in rows}
    if len(counts) > 1:
        problems.append(f"每行按钮数不一致：{sorted(counts)}")
    widths = {disp_width(_label(btn)) for row in rows for btn in row}
    if len(widths) > 1:
        detail = "、".join(
            f"{_label(btn)!r}={disp_width(_label(btn))}"
            for row in rows for btn in row
        )
        problems.append(f"按钮标签宽度不一致（右边缘会歪）：{detail}")
    return problems


def validate_grid(keyboard: Any, *, cols: int = 2) -> list[str]:
    """消息内键盘校验：允许「列表区全宽(1/行) + 动作区 cols 列 + 末行全宽」。"""
    rows = rows_of(keyboard)
    problems: list[str] = []
    if not rows:
        return ["键盘为空"]
    total = len(rows)
    in_action_zone = False
    for index, row in enumerate(rows, start=1):
        count = len(row)
        if count == 0:
            problems.append(f"第{index}行是空行")
            continue
        if count == cols:
            in_action_zone = True
            continue
        if count == 1 and (not in_action_zone or index == total):
            continue
        problems.append(
            f"第{index}行有 {count} 个按钮，破掉了 {cols} 列网格"
            f"（列表区应为 1/行，动作区应为 {cols}/行）"
        )
    return problems


def grid(buttons: Sequence[Any], *, cols: int = 2) -> list[list[Any]]:
    """把一串按钮按 cols 切行；不足一行的末行保持原样（1~cols-1 个）。"""
    out: list[list[Any]] = []
    step = max(1, int(cols))
    for start in range(0, len(buttons), step):
        out.append(list(buttons[start:start + step]))
    return out


def pad_row(items: Sequence[Any], filler: Any, *, cols: int = 2) -> list[Any]:
    """补齐一行到 cols 个按钮，用 filler 占位（callback_data 用 noop 时视觉是死的）。"""
    row = list(items)
    while len(row) < cols:
        row.append(filler)
    return row
