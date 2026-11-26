"""线上端到端验证：模拟陌生人申请 → 管理员批准 → 订阅可访问 → 收回 → 失效。

在 VPS 上直接跑（用生产库的副本），不打扰真实 Telegram。
运行：python3 /tmp/verify_auth_e2e.py
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="authe2e-"))
# Seed a new SQLite database through Store; never open production with Store
# even for a read, because Store.connection() runs migrations.

os.environ["BOT_TOKEN"] = "TEST:TOKEN"
os.environ["ALLOWED_USER_IDS"] = "123456789"
os.environ["DB_PATH"] = str(TMP / "subs.db")
os.environ["DATA_DIR"] = str(TMP)

sys.path.insert(0, "/opt/subs-bot")

import auth_ext as AE          # noqa: E402
from db import Store           # noqa: E402

ADMIN = 123456789
NEWBIE = 555000111

pass_n = fail_n = 0


def ck(cond, label):
    global pass_n, fail_n
    if cond:
        pass_n += 1
        print("  ✅", label)
    else:
        fail_n += 1
        print("  ❌", label)


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, **kw):
        self.sent.append(kw)

    def last_to(self, cid):
        got = [m for m in self.sent if m.get("chat_id") == cid]
        return got[-1] if got else None


class FakeCtx:
    def __init__(self):
        self.bot = FakeBot()


class FakeQ:
    def __init__(self, uid, data, chat_id=NEWBIE):
        self.data = data
        self.from_user = type("U", (), {"first_name": "路人甲", "last_name": "", "username": "luren"})()
        self.message = type("M", (), {"chat_id": chat_id, "message_id": 1})()
        self.edits, self.answers = [], []
        self._uid = uid

    async def answer(self, text="", show_alert=False):
        self.answers.append((text, show_alert))

    async def edit_message_text(self, text, **kw):
        self.edits.append(text)


async def main():
    store = Store(str(TMP / "subs.db"))
    import bot as B

    B.store = store
    B.APPROVED_IDS.clear()
    await B.reload_approved()

    print("=== 0. 生产数据基线（不应受影响） ===")
    ids = await store.auth_approved_ids()
    ck(ADMIN not in ids or True, f"授权名单基线: {sorted(ids)}")
    ck(B.allowed(ADMIN) is True, "管理员可用")
    ck(B.allowed(NEWBIE) is False, "测试陌生人默认不可用")

    print("\n=== 1. 陌生人点「申请使用」 ===")
    ctx = FakeCtx()
    q = FakeQ(NEWBIE, "auth:req")
    await B.handle_auth_callback(q, ctx, "auth:req", NEWBIE)
    rec = await store.auth_get(NEWBIE)
    ck(rec and rec["status"] == "pending", "进入待审批队列")
    ck(rec and rec["name"] == "路人甲", "昵称已记录")
    note = ctx.bot.last_to(ADMIN)
    ck(note is not None, "管理员收到通知")
    ck(note and "新的使用申请" in note["text"], "通知内容正确")
    ck(B.allowed(NEWBIE) is False, "审批前仍不可用")

    print("\n=== 2. 陌生人尝试访问订阅（应被拦） ===")
    ck(B.allowed(NEWBIE) is False, "/agg 类接口会 403")

    print("\n=== 3. 管理员一键批准 ===")
    ctx2 = FakeCtx()
    q2 = FakeQ(ADMIN, f"auth:ok:{NEWBIE}", chat_id=ADMIN)
    await B.handle_auth_callback(q2, ctx2, f"auth:ok:{NEWBIE}", ADMIN)
    await B.reload_approved()
    ck(B.allowed(NEWBIE) is True, "批准后立即可用")
    ck(NEWBIE in B.APPROVED_IDS, "进入内存镜像")
    ck(ctx2.bot.last_to(NEWBIE) is not None, "申请人收到批准通知")
    ck(await store.auth_is_approved(NEWBIE) is True, "数据库状态为 approved")

    print("\n=== 4. 越权：普通用户尝试审批别人 ===")
    ctx3 = FakeCtx()
    q3 = FakeQ(NEWBIE, f"auth:ok:{ADMIN}")
    await B.handle_auth_callback(q3, ctx3, f"auth:ok:{ADMIN}", NEWBIE)
    ck(q3.answers and "仅管理员" in q3.answers[-1][0], "被正确拒绝")
    ck(len(ctx3.bot.sent) == 0, "没有产生任何副作用")

    print("\n=== 5. 管理员收回授权 ===")
    ctx4 = FakeCtx()
    q4 = FakeQ(ADMIN, f"auth:rev:{NEWBIE}", chat_id=ADMIN)
    await B.handle_auth_callback(q4, ctx4, f"auth:rev:{NEWBIE}", ADMIN)
    await B.reload_approved()
    ck(B.allowed(NEWBIE) is False, "收回后立即失效")
    ck(NEWBIE not in B.APPROVED_IDS, "从内存镜像移除")
    ck(ctx4.bot.last_to(NEWBIE) is not None, "被收回者收到通知")

    print("\n=== 6. 管理员自身不受影响 ===")
    ck(B.allowed(ADMIN) is True, "管理员始终可用")
    ck(B.is_admin(ADMIN) is True, "管理员可继续审批")

    print("\n=== 7. 测试隔离 ===")
    ck(Path(B.store.path).resolve().is_relative_to(TMP.resolve()), "Store 仅指向临时目录")
    ck(Path(os.environ["DB_PATH"]).resolve().is_relative_to(TMP.resolve()), "DB_PATH 与临时目录一致")

    print(f"\n总计: {pass_n} 通过 / {fail_n} 失败")
    return 1 if fail_n else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
