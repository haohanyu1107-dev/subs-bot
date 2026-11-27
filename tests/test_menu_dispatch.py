#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ReplyKeyboard 文案 → handle_text 全量分发巡检（用户截图那条路的另一半）。

截图里用户点的是底部键盘「⬇️ 订阅列表」，走的是 handle_text 而不是 callback。
这条路径此前没有任何测试：`/list` 渲染里 eff_used 的 NameError 就是在这里被
on_error 吞成「⚠️ 操作失败」的。

断言（对 MENU_TEXTS 里每个文案）：
  1) 不抛异常；
  2) 至少一次用户可见动作（reply_text / reply_html / reply_document / answer）；
  3) 文案不含「操作失败」；
  4) 未被 SKIP 覆盖的文案必须真的跑过 —— 新增菜单不补用例即红。
"""
import asyncio
import os
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

TMP = tempfile.mkdtemp(prefix="menu-dispatch-")
os.environ["DB_PATH"] = os.path.join(TMP, "test.db")
os.environ["DATA_DIR"] = TMP
os.environ.setdefault("BOT_TOKEN", "TEST:NO-SEND")
os.environ.setdefault("ALLOWED_USER_IDS", "8599860611")
os.environ.setdefault("SUBSTORE_URL", "http://127.0.0.1:18990")

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import bot  # noqa: E402

UID = 8599860611
PASS, FAIL = [], []

# 需要真实出网/真实订阅源的分支：由各自专项测试覆盖
SKIP = {
    "🔄 更新所有": "遍历全部订阅拉源站，test_refresh_singleflight / test_auto_refresh 覆盖",
    "更新所有": "同上",
    "📶 延迟测试": "要探测节点连通性，test_probe_* 覆盖",
    "延迟测试": "同上",
}


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✅ " if cond else "  ❌ ") + name + (f"  {detail}" if detail and not cond else ""))


def fake_update(text):
    msg = SimpleNamespace(
        text=text,
        chat_id=UID,
        message_id=1,
        chat=SimpleNamespace(id=UID, type="private"),
        reply_text=AsyncMock(return_value=None),
        reply_html=AsyncMock(return_value=None),
        reply_document=AsyncMock(return_value=None),
        reply_photo=AsyncMock(return_value=None),
        reply_markup=None,
        delete=AsyncMock(return_value=None),
        edit_text=AsyncMock(return_value=None),
    )
    return SimpleNamespace(
        message=msg,
        effective_message=msg,
        effective_user=SimpleNamespace(id=UID, first_name="T", username="t", language_code="zh"),
        effective_chat=SimpleNamespace(id=UID, type="private"),
        callback_query=None,
        inline_query=None,
    )


def fake_context():
    bot_mock = MagicMock()
    for name in ("send_message", "send_document", "send_photo", "edit_message_text",
                 "delete_message", "get_me", "send_chat_action", "set_my_commands"):
        setattr(bot_mock, name, AsyncMock(return_value=SimpleNamespace(username="test_bot", id=1, message_id=9)))
    return SimpleNamespace(user_data={}, chat_data={}, bot=bot_mock, args=None)


def effects(upd):
    acts, texts = 0, []
    for m in (upd.effective_message.reply_text, upd.effective_message.reply_html,
              upd.effective_message.reply_document, upd.effective_message.reply_photo):
        acts += m.await_count
        for c in m.await_args_list:
            texts += [str(a) for a in c.args] + [str(v) for v in c.kwargs.values()]
    return acts, " ".join(texts)


async def main() -> int:
    await bot.store.init()
    # 造一条真实形状的订阅，让「订阅列表 / 临期列表 / 导出」有东西可渲染
    sub = await bot.store.add_sub(UID, "机场A", "https://example.com/sub?token=abc")
    await bot.store.update_sub(UID, int(sub["id"]), traffic_used=12.0, traffic_total=100.0,
                               expire_at=4102416000)

    texts = sorted(bot.MENU_TEXTS)
    print(f"MENU_TEXTS 共 {len(texts)} 项，SKIP {len(SKIP)} 项")
    ran, skipped = 0, []
    ran_set = set()
    for text in texts:
        if text in SKIP:
            skipped.append(text)
            print(f"  ⏭ {text}  —— {SKIP[text]}")
            continue
        ran += 1
        ran_set.add(text)
        upd = fake_update(text)
        ctx = fake_context()
        err = ""
        try:
            await bot.handle_text(upd, ctx)
        except Exception as exc:  # noqa: BLE001
            err = f"{type(exc).__name__}: {exc}"
        acts, body = effects(upd)
        if err:
            check(f"「{text}」不抛异常", False, err)
        elif acts == 0:
            check(f"「{text}」有用户可见动作", False, "点了没反应")
        elif "操作失败" in body:
            check(f"「{text}」不落通用失败提示", False, body[:150])
        else:
            check(f"「{text}」", True)

    print("[覆盖] 每个 MAIN_KB 按钮都点过")
    labels = [b.text for row in bot.MAIN_KB.keyboard for b in row]
    unknown = [t for t in labels if t not in texts]          # 按钮文案不在 MENU_TEXTS
    uncovered = [t for t in labels if t not in SKIP and t not in ran_set]  # 既没跑也没声明 SKIP
    check(f"{len(labels)} 个按钮文案都在 MENU_TEXTS 里", not unknown, str(unknown))
    check(f"{len(labels)} 个按钮都跑过或被显式 SKIP", not uncovered, str(uncovered))

    total = len(PASS) + len(FAIL)
    print(f"\n结果：跑 {ran} 个文案 + 覆盖检查，共 {total} 项，通过 {len(PASS)}，失败 {len(FAIL)}")
    if FAIL:
        print("失败项：" + "，".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
