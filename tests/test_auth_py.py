"""授权认证（申请 → 审批 → 白名单）单元测试。

不依赖真实 Telegram / 网络：用假 User / 假 Bot 打桩，直接驱动 auth_ext 与 Store。
运行：python3 test_auth_py.py
"""

from __future__ import annotations

import asyncio
import os
import sys
sys.path.insert(0, '/opt/subs-bot')
import tempfile
from pathlib import Path

# 测试用临时库，避免碰生产数据
_TMP = Path(tempfile.mkdtemp(prefix="auth-test-"))
# This fixture has a different administrator from the suite-wide safe default.
os.environ["BOT_TOKEN"] = "TEST:TOKEN"
os.environ["ALLOWED_USER_IDS"] = "123456789"
os.environ["DB_PATH"] = str(_TMP / "subs.db")
os.environ["DATA_DIR"] = str(_TMP)

sys.path.insert(0, str(Path(__file__).resolve().parent))

import auth_ext as AE          # noqa: E402
from db import Store           # noqa: E402

ADMIN = 123456789
NEWBIE = 777888999
NEWBIE2 = 111222333

pass_n = 0
fail_n = 0


def ck(cond: bool, label: str) -> None:
    global pass_n, fail_n
    if cond:
        pass_n += 1
        print("  ✅", label)
    else:
        fail_n += 1
        print("  ❌", label)


class FakeUser:
    def __init__(self, first_name="小明", last_name="", username="xiaoming"):
        self.first_name = first_name
        self.last_name = last_name
        self.username = username


class FakeBot:
    def __init__(self):
        self.sent: list[dict] = []

    async def send_message(self, **kw):
        self.sent.append(kw)
        return None

    def to(self, cid):
        return [m for m in self.sent if m.get("chat_id") == cid]

    def last_to(self, cid):
        got = self.to(cid)
        return got[-1] if got else None


class FakeContext:
    def __init__(self):
        self.bot = FakeBot()


class FakeQuery:
    def __init__(self, user_id, data, chat_id=NEWBIE, message_id=1, from_user=None):
        self.data = data
        self.from_user = from_user or FakeUser()
        self.message = type("M", (), {"chat_id": chat_id, "message_id": message_id})()
        self.edits: list[dict] = []
        self.answers: list[tuple[str, bool]] = []
        self._uid = user_id

    async def answer(self, text="", show_alert=False):
        self.answers.append((text, show_alert))

    async def edit_message_text(self, text, **kw):
        self.edits.append({"text": text, **kw})


async def main() -> int:
    store = Store(str(_TMP / "subs.db"))
    import bot as B

    B.store = store          # 让 bot 模块用测试库
    B.APPROVED_IDS.clear()

    print("\n【1】授权表基础读写")
    ck(await store.auth_is_approved(NEWBIE) is False, "陌生人默认未授权")
    ck(await store.auth_get(NEWBIE) is None, "无记录时返回 None")
    fresh = await store.auth_request(NEWBIE, "小明", "xiaoming")
    ck(fresh is True, "首次申请成功入队")
    rec = await store.auth_get(NEWBIE)
    ck(rec and rec["status"] == "pending", "状态为 pending")
    ck(rec and rec["name"] == "小明", "记录了昵称")
    ck(rec and rec["username"] == "xiaoming", "记录了 username")
    ck(rec and rec["requested_at"], "记录了申请时间")
    again = await store.auth_request(NEWBIE, "小明", "xiaoming")
    ck(again is False, "重复申请不重复入队")
    ck(len(await store.auth_list("pending")) == 1, "待审批队列仍只有 1 条")

    print("\n【2】批准 → 进入白名单镜像")
    decided = await store.auth_decide(NEWBIE, True, ADMIN)
    ck(decided is not None, "审批返回被处理的记录")
    ck(await store.auth_is_approved(NEWBIE) is True, "状态变为 approved")
    rec = await store.auth_get(NEWBIE)
    ck(rec["decided_by"] == ADMIN, "记录了批准人")
    ck(bool(rec["decided_at"]), "记录了批准时间")
    await B.reload_approved()
    ck(NEWBIE in B.APPROVED_IDS, "reload 后进入内存镜像")
    ck(B.allowed(NEWBIE) is True, "allowed() 放行")
    ck(B.allowed(ADMIN) is True, "管理员仍放行")
    ck(B.allowed(999) is False, "其他人仍拒绝")

    print("\n【3】越权防护")
    ck(B.is_admin(ADMIN) is True, "is_admin(管理员) = True")
    ck(B.is_admin(NEWBIE) is False, "is_admin(普通用户) = False")
    ck(B.is_admin(None) is False, "is_admin(None) = False")

    print("\n【4】未授权者点「申请使用」→ 通知管理员")
    B.APPROVED_IDS.discard(NEWBIE2)
    ctx = FakeContext()
    q = FakeQuery(NEWBIE2, "auth:req", from_user=FakeUser("路人", "", "luren"))
    await B.handle_auth_callback(q, ctx, "auth:req", NEWBIE2)
    ck(await store.auth_is_approved(NEWBIE2) is False, "申请中仍未授权")
    pend = await store.auth_list("pending")
    ck(any(int(r["user_id"]) == NEWBIE2 for r in pend), "进入待审批队列")
    note = ctx.bot.last_to(ADMIN)
    ck(note is not None, "管理员收到通知")
    ck(note and "新的使用申请" in note["text"], "通知标题正确")
    ck(note and str(NEWBIE2) in note["text"], "通知含申请人 ID")
    kb = note.get("reply_markup") if note else None
    datas = [b.callback_data for row in (kb.inline_keyboard if kb else []) for b in row]
    ck(f"auth:ok:{NEWBIE2}" in datas, "通知带批准按钮")
    ck(f"auth:no:{NEWBIE2}" in datas, "通知带拒绝按钮")

    print("\n【5】未授权者点「刷新状态」不重复打扰管理员")
    ctx2 = FakeContext()
    q2 = FakeQuery(NEWBIE2, "auth:st", from_user=FakeUser("路人"))
    await B.handle_auth_callback(q2, ctx2, "auth:st", NEWBIE2)
    ck(len(ctx2.bot.to(ADMIN)) == 0, "刷新不产生管理员通知")
    ck(len(await store.auth_list("pending")) == 1, "队列未膨胀")

    print("\n【6】管理员一键批准")
    ctx3 = FakeContext()
    q3 = FakeQuery(ADMIN, f"auth:ok:{NEWBIE2}", chat_id=ADMIN, from_user=FakeUser("管理员"))
    await B.handle_auth_callback(q3, ctx3, f"auth:ok:{NEWBIE2}", ADMIN)
    ck(await store.auth_is_approved(NEWBIE2) is True, "批准后状态 approved")
    ck(NEWBIE2 in B.APPROVED_IDS, "内存镜像同步更新")
    ck(B.allowed(NEWBIE2) is True, "立刻可用")
    user_note = ctx3.bot.last_to(NEWBIE2)
    ck(user_note and "已获授权" in user_note["text"], "申请人收到批准通知")
    ck(q3.edits and "授权管理" in q3.edits[-1]["text"], "管理员面板已刷新")

    print("\n【7】普通用户不能审批（越权防护）")
    ctx4 = FakeContext()
    q4 = FakeQuery(NEWBIE, f"auth:ok:{NEWBIE2}", from_user=FakeUser("小明"))
    await B.handle_auth_callback(q4, ctx4, f"auth:ok:{NEWBIE2}", NEWBIE)
    ck(q4.answers and "仅管理员" in q4.answers[-1][0], "非管理员点批准被拒")
    ck(len(ctx4.bot.sent) == 0, "越权操作没有产生任何通知")

    print("\n【8】拒绝流程")
    await store.auth_request(NEWBIE2, "路人", "luren")
    ctx5 = FakeContext()
    q5 = FakeQuery(ADMIN, f"auth:no:{NEWBIE2}", chat_id=ADMIN, from_user=FakeUser("管理员"))
    await B.handle_auth_callback(q5, ctx5, f"auth:no:{NEWBIE2}", ADMIN)
    ck(await store.auth_is_approved(NEWBIE2) is False, "拒绝后仍不可用")
    ck(NEWBIE2 not in B.APPROVED_IDS, "不在内存镜像")
    ck(ctx5.bot.last_to(NEWBIE2) and "未通过" in ctx5.bot.last_to(NEWBIE2)["text"], "收到拒绝通知")

    print("\n【9】收回授权")
    ctx6 = FakeContext()
    q6 = FakeQuery(ADMIN, f"auth:rev:{NEWBIE}", chat_id=ADMIN, from_user=FakeUser("管理员"))
    await B.handle_auth_callback(q6, ctx6, f"auth:rev:{NEWBIE}", ADMIN)
    ck(await store.auth_is_approved(NEWBIE) is False, "收回后状态失效")
    ck(NEWBIE not in B.APPROVED_IDS, "内存镜像移除")
    ck(B.allowed(NEWBIE) is False, "allowed() 立即拒绝")
    ck(ctx6.bot.last_to(NEWBIE) and "收回" in ctx6.bot.last_to(NEWBIE)["text"], "被收回者收到通知")

    print("\n【10】命令式审批 /auth approve|revoke|deny")
    await store.auth_request(NEWBIE2, "路人", "luren")
    await store.auth_decide(NEWBIE2, True, ADMIN)
    await B.reload_approved()
    ck(B.allowed(NEWBIE2) is True, "approve 生效")
    await store.auth_revoke(NEWBIE2)
    await B.reload_approved()
    ck(B.allowed(NEWBIE2) is False, "revoke 生效")
    ck(await store.auth_revoke(NEWBIE2) is False, "重复收回返回 False")

    print("\n【11】面板与文案")
    pending = await store.auth_list("pending")
    approved = await store.auth_list("approved")
    text = AE.panel_text(pending, approved)
    ck("授权管理" in text, "面板标题")
    ck("待审批" in text and "已授权" in text, "显示两个计数")
    kb = AE.panel_markup(pending, approved)
    datas = [b.callback_data for row in kb.inline_keyboard for b in row]
    ck("auth:re" in datas, "面板带刷新按钮")
    gate = AE.gate_text(NEWBIE2, None)
    ck("需要授权" in gate, "门槛文案说明需要授权")
    ck(str(NEWBIE2) in gate, "门槛文案带用户 ID")
    kb2 = AE.gate_markup(None)
    ck(kb2.inline_keyboard[0][0].callback_data == "auth:req", "未申请时显示「申请使用」")
    kb3 = AE.gate_markup({"status": "pending", "requested_at": 1700000000})
    ck(kb3.inline_keyboard[0][0].callback_data == "auth:st", "已申请时显示「刷新状态」")

    print("\n【12】持久化：重启后名单仍在")
    store2 = Store(str(_TMP / "subs.db"))
    await store2.auth_request(NEWBIE, "小明", "xiaoming")
    await store2.auth_decide(NEWBIE, True, ADMIN)
    ids = await store2.auth_approved_ids()
    ck(NEWBIE in ids, "新连接读到的名单含已批准用户")
    ck(await store2.auth_is_approved(NEWBIE2) is False, "被收回者不在名单里")

    print(f"\n总计: {pass_n} 通过 / {fail_n} 失败")
    return 1 if fail_n else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
