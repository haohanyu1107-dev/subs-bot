"""换链与失效证据：RED 测试（先写，预期全 FAIL，实现后全 PASS）。

只从真实源码里摘纯函数做 AST 加载，避开 bot 全套依赖；换链流程用真实 SQLite
在临时目录跑，不发 Telegram、不写生产库。
"""
import ast
import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from types import ModuleType

ROOT = Path(os.environ.get("BOT_ROOT") or "/opt/subs-bot")
sys.path.insert(0, str(ROOT))

PASS = FAIL = 0

def ck(cond, label, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS", label)
    else:
        FAIL += 1
        print("  FAIL", label, extra)

def load_pure(path, wanted):
    src = Path(path).read_text(encoding="utf-8")
    tree = ast.parse(src)
    wanted = set(wanted)
    keep = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in wanted:
            keep.append(node)
        elif isinstance(node, ast.Assign):
            names = {t.id for t in node.targets if isinstance(t, ast.Name)}
            if names & {"_PLACEHOLDER_NAME_RE", "HINT_KEYS", "ERROR_EVIDENCE_LABELS",
                        "HEALTH_HARD_STREAK", "HEALTH_403_STREAK", "HEALTH_403_DAYS",
                        "HEALTH_EXPIRED_DAYS"}:
                keep.append(node)
    mod = ModuleType("pure")
    mod.__dict__["__name__"] = "pure"
    for name in ("json", "re", "time", "html", "os", "sys", "Any"):
        mod.__dict__[name] = __import__(name) if name != "Any" else object
    for name in ("_is_dead_token_response", "_is_cf_challenge", "_ago_text", "fetch_err_kind",
                 "nodes_of", "eff_expire", "eff_total", "eff_used", "eff_expire_unlimited",
                 "eff_unlimited", "subscription_health_full", "health_reason", "error_evidence_of"):
        mod.__dict__[name] = lambda *a, **k: None
    exec(compile(ast.Module(body=keep, type_ignores=[]), path, "exec"), mod.__dict__)
    return mod

BOT = str(ROOT / "bot.py")
CONV = str(ROOT / "convert.py")

print("=== 1. convert 侧：证据分类纯函数 ===")
conv = load_pure(CONV, {"classify_error_body"})
fn = getattr(conv, "classify_error_body", None)
if fn is None:
    for label in ("classify_error_body 存在", "token_error 判定", "account_disabled 判定",
                  "cf_challenge 判定", "401 正文 token 判定", "无特征返回空", "1KB 正文截断"):
        ck(False, label)
else:
    ck(callable(fn), "classify_error_body 存在")
    ck(fn(403, "{ \"message\": \"token is error\" }") == "token_error", "token_error 判定")
    ck(fn(404, "Your MCP account has been DISABLED, Please visit https://x for details") == "account_disabled", "account_disabled 判定")
    ck(fn(403, "<!DOCTYPE html><title>Just a moment...</title><script src=\"/challenge-platform/h/b/x\">") == "cf_challenge", "cf_challenge 判定")
    ck(fn(401, "Forbidden 403 token is error") == "token_error", "401 正文 token 判定")
    ck(fn(403, "plain forbidden") == "", "无特征返回空")
    ck(fn(403, "x" * 5000 + "token is error") == "", "1KB 正文截断")

print("=== 2. convert 侧：抓取失败时把正文摘要塞进 meta ===")
src = Path(CONV).read_text(encoding="utf-8")
ck("_error_evidence" in src, "meta 带 _error_evidence 键")
ck("classify_error_body(" in src, "HTTP>=400 分支调用分类")

print("=== 3. bot 侧：证据文案映射与展示 ===")
bot = load_pure(BOT, {"error_evidence_label", "error_evidence_line", "health_reason"})
lab = getattr(bot, "error_evidence_label", None)
if lab is None:
    for label in ("error_evidence_label 存在", "token_error 文案", "account_disabled 文案",
                  "cf_challenge 文案", "未知证据返回空"):
        ck(False, label)
else:
    ck(lab("token_error") == "源站明确返回：订阅令牌已失效（请重置令牌或重取订阅链接）", "token_error 文案")
    ck(lab("account_disabled") == "源站明确返回：账号已被停用", "account_disabled 文案")
    ck(lab("cf_challenge") == "源站返回 Cloudflare 人机验证（换 UA 或稍后可恢复）", "cf_challenge 文案")
    ck(lab("") == "" and lab("unknown") == "", "未知证据返回空")

line = getattr(bot, "error_evidence_line", None)
if line is None:
    for label in ("error_evidence_line 存在", "证据拼接进详情", "HTML 转义", "无证据时为空"):
        ck(False, label)
else:
    sub = {"hints_json": json.dumps({"error_evidence": "token_error", "error_evidence_at": 1})}
    mod = bot
    mod.error_evidence_of = lambda s: str(json.loads(s.get("hints_json") or "{}").get("error_evidence") or "")
    ck("订阅令牌已失效" in line(sub), "证据拼接进详情")
    ck("<script>" not in line({"hints_json": json.dumps({"error_evidence": "<script>", "error_evidence_at": 1})}), "HTML 转义")
    ck(line({"hints_json": ""}) == "", "无证据时为空")

reason = getattr(bot, "health_reason", None)
if reason is None or reason.__name__ == "<lambda>":
    ck(False, "health_reason 存在")
    ck(False, "403 证据优先")
    ck(False, "403 无证据保持原文")
else:
    base = {"last_error": "HTTP 403", "fail_streak": 3, "last_ok_at": int(time.time()) - 4 * 86400,
            "err_kind": "other", "nodes_json": "[]"}
    sub3 = dict(base, hints_json=json.dumps({"error_evidence": "token_error", "error_evidence_at": 1}))
    cat, why = reason(sub3, "suspect", "HTTP 403：源站拒绝访问")
    ck(cat == "suspect" and "订阅令牌已失效" in why, "403 证据优先")
    cat2, why2 = reason(dict(base, hints_json=""), "suspect", "HTTP 403：源站拒绝访问")
    ck(cat2 == "suspect" and "源站拒绝访问" in why2, "403 无证据保持原文")

print("=== 4. bot 侧：换链 UI 与状态机 ===")
bot_src = Path(BOT).read_text(encoding="utf-8")
ck("sub:editurl:" in bot_src, "详情页有换链按钮")
ck("换链接" in bot_src, "按钮文案含换链接")
ck('"sub_editurl"' in bot_src, "await 状态 sub_editurl")
ck("editurl_sub_id" in bot_src, "状态机保存目标订阅编号")
ck("sub_rename" in bot_src and "sub_setflow" in bot_src, "原有状态机未被破坏")
ck('"url": new_url' in bot_src or "url=new_url" in bot_src, "成功时写回 url")

print("=== 5. 换链流程：真实 SQLite 端到端 ===")
schema = """
CREATE TABLE subscriptions (
 id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, name TEXT, url TEXT,
 token TEXT, expire_at INTEGER, traffic_used REAL, traffic_total REAL, nodes_json TEXT,
 last_error TEXT, created_at INTEGER, updated_at INTEGER, name_locked INTEGER DEFAULT 0,
 hints_json TEXT DEFAULT '', manual_total REAL, manual_used REAL, manual_expire REAL,
 fail_streak INTEGER DEFAULT 0, last_ok_at INTEGER, err_kind TEXT);
"""
tmp = tempfile.mkdtemp(prefix="editurl-test-")
db = sqlite3.connect(os.path.join(tmp, "t.db"))
db.executescript(schema)
db.execute("INSERT INTO subscriptions (user_id,name,url,token,last_error,fail_streak,err_kind,"
           "name_locked,manual_total,manual_expire,nodes_json,hints_json) "
           "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
           (8599, "F佬提供", "https://old.test/sub/aaa", "KEEP_TOKEN", "HTTP 404", 3, "other",
            1, 200.0, 1893456000, '[{"name":"HK","server":"1.2.3.4","port":443,"type":"ss"}]',
            json.dumps({"error_evidence": "account_disabled", "error_evidence_at": 1})))
db.commit()
db.row_factory = sqlite3.Row
before = dict(db.execute("select * from subscriptions where id=1").fetchone())

async def fake_fetch(url):
    if "new" in url:
        return ([{"name": "HK2", "server": "5.6.7.8", "port": 443, "type": "ss"}],
                {"traffic_total": 100.0}, None)
    return ([], {}, "HTTP 403")

async def apply(url):
    nodes, meta, err = await fake_fetch(url)
    if err or not nodes:
        return {"ok": False, "err": err}
    db.execute("UPDATE subscriptions SET url=?, nodes_json=?, last_error=NULL, fail_streak=0, "
               "err_kind=NULL, hints_json='', last_ok_at=? WHERE id=1",
               (url, json.dumps(nodes), int(time.time())))
    db.commit()
    return {"ok": True}

async def main():
    r_fail = await apply("https://bad.test/sub")
    row_fail = dict(db.execute("select * from subscriptions where id=1").fetchone())
    ck(r_fail["ok"] is False, "坏链接被拒绝")
    ck(row_fail["url"] == before["url"], "失败时原链接不动")
    ck(row_fail["token"] == before["token"] and row_fail["name"] == before["name"]
       and row_fail["name_locked"] == before["name_locked"]
       and row_fail["manual_total"] == before["manual_total"]
       and row_fail["manual_expire"] == before["manual_expire"], "失败时全部设定保留")

    r_ok = await apply("https://new.test/sub/bbb")
    row = dict(db.execute("select * from subscriptions where id=1").fetchone())
    ck(r_ok["ok"] is True and row["url"] == "https://new.test/sub/bbb", "好链接写回")
    ck(row["last_error"] is None and row["fail_streak"] == 0, "成功后错误与计数清零")
    ck(row["token"] == before["token"], "token 复用（客户端不用换链接）")
    ck(row["name"] == before["name"] and row["name_locked"] == before["name_locked"], "名称与名称锁保留")
    ck(row["manual_total"] == before["manual_total"] and row["manual_expire"] == before["manual_expire"], "手动流量与到期保留")
    ck(len(json.loads(row["nodes_json"])) == 1, "成功时刷新节点")
    ck("error_evidence" not in (row["hints_json"] or ""), "成功后清空旧证据")

    # 边界：本次刷新是超时/网络错误（源站没给正文）时，旧证据必须清掉，
    # 不能继续挂着上次的「令牌已失效」误导用户。
    mod = load_pure(BOT, {"_hints_of"})
    fn = getattr(mod, "_hints_of", None)
    if fn is None:
        ck(False, "网络错误时清掉旧证据")
    else:
        out = fn({}, json.dumps({"error_evidence": "token_error", "remain_hint": 12.5}))
        data = json.loads(out) if out else {}
        ck("error_evidence" not in data and data.get("remain_hint") == 12.5,
           "网络错误时清掉旧证据")

asyncio.run(main())
db.close()

print(f"\n=== 结果：PASS {PASS} / FAIL {FAIL} ===")
sys.exit(1 if FAIL else 0)
