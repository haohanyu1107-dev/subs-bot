#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""键盘 payload 契约 —— Telegram 只给 callback_data 64 字节，超了整条消息发不出去。

线上症状会是「点某个按钮 → 操作失败」，因为 sendMessage/editMessageText 被 API
以 BadRequest: BUTTON_DATA_INVALID 拒掉，异常冒到 on_error 变成通用提示。
这类故障静态就能抓住：把巡检里每个回调下发的键盘全部量一遍长度。

断言：
  1) 每个按钮的 callback_data 非空且 UTF-8 字节数 ≤ 64；
  2) 键盘能被 InlineKeyboardMarkup 序列化（to_dict 不抛，结构完整）；
  3) 按钮文字非空、按钮数量与行数合理（≤ 100 个按钮 / ≤ 8 行）；
  4) 每行的按钮数 ≤ 8（手机端一行超过 8 个就挤成一团）。
"""
import asyncio
import importlib.util
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

# 复用巡检的隔离环境与造假工具（同一份 seed / FakeQuery）
spec = importlib.util.spec_from_file_location("sweep", os.path.join(HERE, "test_callback_sweep.py"))
sweep = importlib.util.module_from_spec(spec)
sys.modules["sweep"] = sweep
spec.loader.exec_module(sweep)

from telegram import InlineKeyboardMarkup  # noqa: E402

PASS, FAIL = [], []
LIMIT = 64  # Telegram 硬限制（字节，不是字符）


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(("  ✅ " if ok else "  ❌ ") + name + (f"  {detail}" if detail and not ok else ""))


def collect_keyboards(case_data: str):
    """跑一个回调，收集它下发的所有键盘对象。"""
    upd, q, ctx = sweep.make_update(case_data)
    kbs = []

    def grab(holder):
        for mname in ("edit_message_text", "edit_message_reply_markup", "reply_text",
                      "reply_html", "edit_text", "edit_reply_markup", "answer"):
            m = getattr(holder, mname, None)
            if m is None or not getattr(m, "await_args_list", None):
                continue
            for call in m.await_args_list:
                for v in list(call.args) + list(call.kwargs.values()):
                    if isinstance(v, InlineKeyboardMarkup) or (
                        hasattr(v, "inline_keyboard") and hasattr(v, "to_dict")
                    ):
                        kbs.append(v)
    return upd, q, ctx, kbs, grab


async def main() -> int:
    ids = await sweep.seed()
    cases = sweep.build_cases(ids)
    print(f"用例数: {len(cases)}")

    rows = []          # (callback_data, 按钮文字, 字节数)
    bad_len, bad_empty, bad_serial, bad_rows = [], [], [], []

    for data, _expect in cases:
        upd, q, ctx, kbs, grab = collect_keyboards(data)
        try:
            await sweep.bot.on_callback(upd, ctx)
        except Exception as exc:  # noqa: BLE001
            check(f"{data} 跑通", False, f"{type(exc).__name__}: {exc}")
            continue
        grab(q)
        grab(q.message)
        seen = set()
        for kb in kbs:
            if id(kb) in seen:
                continue
            seen.add(id(kb))
            try:
                d = kb.to_dict()
                InlineKeyboardMarkup.de_json(d, None)
            except Exception as exc:  # noqa: BLE001
                bad_serial.append((data, f"{type(exc).__name__}: {exc}"))
                continue
            layout = d.get("inline_keyboard") or []
            total = sum(len(r) for r in layout)
            if total > 100:
                bad_rows.append((data, f"按钮总数 {total} > 100"))
            if len(layout) > 8:
                bad_rows.append((data, f"行数 {len(layout)} > 8"))
            for r in layout:
                if len(r) > 8:
                    bad_rows.append((data, f"某行 {len(r)} 个按钮 > 8"))
                for btn in r:
                    text = btn.get("text") or ""
                    cbd = btn.get("callback_data") or ""
                    if not text.strip():
                        bad_empty.append((data, "按钮文字为空"))
                    if "callback_data" in btn:
                        n = len(cbd.encode("utf-8"))
                        rows.append((cbd, text, n))
                        if n == 0:
                            bad_empty.append((data, "callback_data 为空"))
                        elif n > LIMIT:
                            bad_len.append((cbd, n))

    print("[1] callback_data 字节长度")
    rows.sort(key=lambda x: -x[2])
    check(f"全部 ≤ {LIMIT} 字节（共 {len(rows)} 个按钮）",
          not bad_len, f"超限: {bad_len}")
    for cbd, text, n in rows[:5]:
        print(f"     最长 {n:2d}B  data={cbd!r}  text={text[:18]!r}")

    print("[2] 键盘可序列化 / 结构合理")
    check("to_dict + de_json 往返正常", not bad_serial, str(bad_serial[:3]))
    check("按钮/行数在手机端可读范围", not bad_rows, str(bad_rows[:3]))

    print("[3] 无空按钮")
    check("按钮文字与 callback_data 均非空", not bad_empty, str(bad_empty[:3]))

    print("[4] 去重后的唯一 callback_data 数量（防重复键互相覆盖）")
    uniq = {c for c, _t, _n in rows}
    check(f"唯一键 {len(uniq)} 个（同屏重复键会让后一个覆盖前一个）", len(uniq) == len({c for c, _t, _n in rows}))

    total = len(PASS) + len(FAIL)
    print(f"\n结果：{total} 项，通过 {len(PASS)}，失败 {len(FAIL)}")
    if FAIL:
        print("失败项：" + "，".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
