"""probe_rich：Rich Message 原生表格（Python bot）。不依赖网络，bot 用假对象。"""
import asyncio
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# probe_ext 依赖 convert（bot 环境才有），这里只需要它的两个名字
if "convert" not in sys.modules:
    stub = types.ModuleType("convert")
    stub.dedup_names = lambda n: n
    stub.sanitize_nodes = lambda n: n
    # 2026-11-27 P1#9：probe_ext 依赖它剔除 SS2022 密钥不合法的节点
    stub.ss2022_key_error = lambda node: ""
    sys.modules["convert"] = stub

import probe_rich as PR  # noqa: E402

PASS = FAIL = 0


def ck(cond, label, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS", label)
    else:
        FAIL += 1
        print("  FAIL", label, extra)


rows = [
    {"node": {"name": "🇭🇰 Hong Kong"}, "eIp": "177.2.20.29",
     "eGeo": {"countryCode": "US", "org": "Prime Security Corp.", "as": "AS400618 Prime"},
     "xIp": "177.2.20.29", "xGeo": {"countryCode": "US", "org": "Prime Security Corp.", "as": "AS400618"},
     "kind": "direct", "mismatch": True, "residential": False},
    {"node": {"name": "🇯🇵 Tokyo T2 <b>&"}, "eIp": "23.249.19.249",
     "eGeo": {"countryCode": "HK", "org": "Prime", "as": "AS40061"},
     "xIp": "23.249.25.190", "xGeo": {"countryCode": "JP", "org": "Neburst", "as": ""},
     "kind": "relay", "mismatch": False, "residential": False},
    {"node": {"name": "🇺🇸 Los Angeles"}, "eIp": "", "eGeo": None,
     "xIp": "", "xGeo": None, "kind": "fail", "mismatch": False, "residential": False},
]
data = {"rows": rows, "total": 3, "truncated": False, "dns": {"doh": ["DoH 1.1.1.1"]}}

print("\n[1] HTML 结构")
h = PR.build_rich_html("Heureka", data)
ck(h.count("<table bordered striped>") == 2, "入口 / 出口两张原生表")
ck("<h3>入口" in h and "<h3>出口" in h, "两张表各有标题")
ck(h.count("<tr>") == 2 + 3 * 2, "每表 1 行表头 + 3 行数据", str(h.count("<tr>")))
ck("🇭🇰 Hong Kong" in h, "节点名保留国旗 emoji")
ck("Tokyo T2 &lt;b&gt;&amp;" in h and "<b>&" not in h, "节点名 HTML 转义")
ck("<td>! 🇭🇰 Hong Kong</td>" in h, "落地不符加 ! 前缀")
ck("解析失败" in h and "探测失败" in h, "失败行有明确文字")
ck("<td>-</td>" in h, "缺失值显示 -")
ck("唯一入口 2 个" in h, "统计唯一入口数")
ck("DoH 1.1.1.1" in h, "显示入口解析方式")

print("\n[2] 超量截断")
big = {"rows": rows * 30, "total": 90, "truncated": False, "dns": {}}
hb = PR.build_rich_html("大订阅", big)
ck(hb.count("<tr>") == 2 + PR.RICH_MAX_ROWS * 2, "每表最多 60 行", str(hb.count("<tr>")))
ck("表内只列前 60" in hb, "提示截断")
ck(len(hb) < 32768, "不超 32768 字符", str(len(hb)))


class FakeBot:
    def __init__(self, fail_edit=False, fail_send=False):
        self.calls = []
        self.fail_edit = fail_edit
        self.fail_send = fail_send

    async def do_api_request(self, method, api_kwargs=None):
        self.calls.append((method, api_kwargs))
        if method == "editMessageText" and self.fail_edit:
            raise RuntimeError("edit failed")
        if method == "sendRichMessage" and self.fail_send:
            raise RuntimeError("send failed")
        return {"message_id": 999}

    async def delete_message(self, chat_id, message_id):
        self.calls.append(("deleteMessage", {"chat_id": chat_id, "message_id": message_id}))


kb = {"inline_keyboard": [[{"text": "x", "callback_data": "y"}]]}

print("\n[3] 发送路径")
b = FakeBot()
ok = asyncio.run(PR.send_rich(b, 1, 55, h, kb))
ck(ok and b.calls[0][0] == "editMessageText" and b.calls[0][1]["message_id"] == 55, "有进度消息 → 原地编辑")
ck(b.calls[0][1]["rich_message"]["skip_entity_detection"] is True, "关闭自动识别")
ck(len(b.calls) == 1, "编辑成功不再新发")

b = FakeBot(fail_edit=True)
ok = asyncio.run(PR.send_rich(b, 1, 56, h, kb))
names = [c[0] for c in b.calls]
ck(ok and names == ["editMessageText", "sendRichMessage", "deleteMessage"], "编辑失败 → 新发并删进度消息", str(names))

b = FakeBot()
ok = asyncio.run(PR.send_rich(b, 1, None, h, kb))
ck(ok and [c[0] for c in b.calls] == ["sendRichMessage"], "无进度消息 → 直接新发")

b = FakeBot(fail_edit=True, fail_send=True)
ok = asyncio.run(PR.send_rich(b, 1, 57, h, kb))
ck(ok is False, "都失败返回 False（交给网页版兜底）")

print(f"\n=== probe_rich: {PASS} passed, {FAIL} failed ===")
sys.exit(1 if FAIL else 0)
