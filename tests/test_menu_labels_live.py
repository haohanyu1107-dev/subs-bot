#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""底部键盘的 14 个按钮，逐个真点一次：每个都必须进到自己的面板，不能落「未识别内容」。

2026-11-28 线上事故：MAIN_KB 改了名（单节点合集→节点合集、去广告→广告过滤），
handle_text 的分派链还在比旧字面量，三个按钮点击后回「未识别内容。可发送订阅链接…」；
「单节点合集」唯一的入口就是那个按钮，于是它的内容也一起“消失”了。
当时的 test_keyboard_layout 只断言 menu_texts_missing()==[]，而那个集合本身就是从
MAIN_KB 摊平出来的 —— 自证循环，抓不到分派缺失。这个文件补的是真正的端到端断言。
"""
import asyncio
import os
import re
import sys
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

os.environ.setdefault("BOT_TOKEN", "TEST:NO-SEND")
os.environ.setdefault("ALLOWED_USER_IDS", "8599860611")

import bot as B  # noqa: E402
import kbd  # noqa: E402

PASS, FAIL = [], []
UID = sorted(B.ADMIN_IDS)[0] if getattr(B, "ADMIN_IDS", None) else 8599860611
FALLBACK = "未识别内容"
_SEEN: list[str] = []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(("  ✅ " if ok else "  ❌ ") + name + (f"  {detail}" if detail and not ok else ""))


async def tap(text: str, timeout: float = 45.0) -> str:
    sent: list[str] = []

    async def reply(t, **kw):
        sent.append(re.sub(r"<[^>]+>", "", str(t)))
        return SimpleNamespace(message_id=1)

    msg = SimpleNamespace(text=text, reply_text=reply, reply_html=reply, chat_id=UID,
                          message_id=1, chat=SimpleNamespace(id=UID))
    upd = SimpleNamespace(effective_message=msg, effective_user=SimpleNamespace(id=UID),
                          effective_chat=SimpleNamespace(id=UID), callback_query=None)
    ctx = SimpleNamespace(user_data={}, args=[], bot=SimpleNamespace(send_message=reply))
    try:
        await asyncio.wait_for(B.handle_text(upd, ctx), timeout=timeout)
    except asyncio.TimeoutError:
        return "<超时>"
    except Exception as e:  # noqa: BLE001
        return f"<异常 {type(e).__name__}: {e}>"
    return sent[0] if sent else "<无回复>"


def widths():
    print("\n[1] 标签宽度契约（1F300 区宽字符 + 空格 + 4 汉字 = 11 格，且不带变体选择符）")
    labels = [str(b.text) for row in B.MAIN_KB.keyboard for b in row]
    _SEEN.extend(labels)
    for text in labels:
        w = kbd.disp_width(text)
        check(f"{text:<12} {w} 格", w == 11, str(w))
        check(f"{text:<12} 无 U+FE0F（VS16 会让客户端宽度不一致）", "\ufe0f" not in text, text)
        m = re.fullmatch(r"(\S+) ([\u4e00-\u9fff]{4})", text)
        check(f"{text:<12} 结构 = emoji + 空格 + 4 汉字", bool(m), text)
    check("每行 2 个按钮", all(len(r) == 2 for r in B.MAIN_KB.keyboard),
          str([len(r) for r in B.MAIN_KB.keyboard]))


async def taps():
    print("\n[2] 逐个真点：14 个按钮都要进自己的面板")
    for row in B.MAIN_KB.keyboard:
        for btn in row:
            text = str(btn.text)
            got = (await tap(text)).replace("\n", " ⏎ ")
            check(f"点「{text}」有正常响应", FALLBACK not in got and not got.startswith("<异常")
                  and got != "<无回复>", got[:80])


async def legacy():
    print("\n[3] 历史叫法继续可用（聊天记录里的旧按钮/用户手打）")
    cases = {
        "🧩 单节点合集": "单节点合集",
        "单节点合集": "单节点合集",
        "🛡 去广告": "去广告",
        "去广告": "去广告",
        "📑 格式列表": "可用格式",
        # 隔离库下没有订阅，cmd_ping 会先回「暂无订阅可测试」——两种都算分派正确
        "🚀 网速测试": ("延迟测试", "暂无订阅"),
        "网速测试": ("延迟测试", "暂无订阅"),
    }
    for text, expect in cases.items():
        wants = (expect,) if isinstance(expect, str) else expect
        got = (await tap(text)).replace("\n", " ⏎ ")
        hit = any(w in got for w in wants)
        check(f"「{text}」→ 含「{wants[0]}」", hit and FALLBACK not in got, got[:80])


def canon():
    print("\n[4] 别名表与分派链对齐（canon 目标字面量必须真的出现在分派代码里）")
    src = open(getattr(B, "__file__"), "r", encoding="utf-8").read()
    missing = sorted({v for v in B._MENU_CANON.values() if f'"{v}"' not in src})
    check("所有 canon 目标都能在 bot.py 里找到分派字面量", not missing, str(missing))
    stale = sorted(set(_SEEN) - B.MENU_TEXTS)
    check("MAIN_KB 的每个标签都在 MENU_TEXTS 里", not stale, str(stale))
    check("menu_texts_missing() 为空", B.menu_texts_missing() == [], str(B.menu_texts_missing()))


async def main() -> int:
    widths()
    await taps()
    await legacy()
    canon()
    print(f"\n=== 菜单可达性：{len(PASS)} 通过 / {len(FAIL)} 失败 ===")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
