"""中国侧复测/死链清理 —— 入口关闭契约测试。

2026-11-27 变更：`cndelete` 死链整条清掉（152+55+61 行），
cn_dead_keys / clean_cn_dead / cn_export / cn_poll_results /
_cn_load / _cn_save / _cn_nodes_for / cn_show 全部删除。
中国侧复测已于 2026-10-30 按需求关闭，这些代码从未被外部调用。

本测试守住三件事：
  1) 历史消息里残留的 cnretest: 按钮仍然可点，返回「已关闭」而不是静默失联
  2) 死链相关函数不再复活（防止有人从旧分支 merge 回来）
  3) 主循环不再偷偷起 cn 轮询 task

用法:
  python3 tests/test_cn_delete.py
"""
import os
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix="cn-closed-")
os.environ["DB_PATH"] = os.path.join(TMP, "test.db")
os.environ["DATA_DIR"] = TMP
os.environ.setdefault("BOT_TOKEN", "TEST:NO-SEND")
os.environ.setdefault("ALLOWED_USER_IDS", "8599860611")

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

_mod = os.environ.get("BOT_MODULE_PATH")
if _mod:
    import importlib.util
    spec = importlib.util.spec_from_file_location("bot", _mod)
    bot = importlib.util.module_from_spec(spec)
    sys.modules["bot"] = bot
    spec.loader.exec_module(bot)
else:
    import bot

PASS = FAIL = 0


def ok(cond, name, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS", name)
    else:
        FAIL += 1
        print("  FAIL", name, "::", str(extra)[:300])


DEAD_NAMES = [
    "cn_dead_keys", "clean_cn_dead", "cn_export", "cn_poll_results",
    "cn_show", "cn_buttons", "_cn_load", "_cn_save", "_cn_job_load",
    "_cn_job_save", "_cn_nodes_for", "_cn_job_key", "_cn_store_key",
]


def main():
    src_path = getattr(bot, "__file__", None)
    print("module under test:", src_path)
    src = open(src_path, encoding="utf-8").read()

    print("\n[1] 入口关闭：cnretest 回调仍响应")
    ok('data.startswith("cnretest:")' in src, "cnretest 回调分支仍在")
    # 2026-11-27：cnretest 分支已切到 subs_admin.py，跨模块拼源码再断言
    import os as _os
    _root = _os.path.dirname(_os.path.abspath(src_path))
    _extra = ""
    for _m in ("subs_admin.py", "subs_route.py", "subs_guard.py"):
        _p = _os.path.join(_root, _m)
        if _os.path.exists(_p):
            _extra += open(_p, encoding="utf-8").read()
    src_all = src + _extra
    ok('data.startswith("cnretest:")' in src_all, "cnretest 回调分支仍在")
    ok("中国侧复测入口已关闭" in src_all, "返回「已关闭」文案，不是静默失联")
    ok("2026-10-30" in src, "关闭决定的注释仍保留（防误开）")

    print("\n[2] 死链不复活")
    for name in DEAD_NAMES:
        ok(not hasattr(bot, name), f"{name} 已移除")

    print("\n[3] 回调不再指向已删处理分支")
    for kw in ("cndelete:", "cndeletask:", "cnresult:", "cnexport:"):
        ok(kw not in src, f"源码无 {kw} 残留")

    print("\n[4] 主循环不再起 cn 轮询")
    ok("cn_task" not in src, "amain 无 cn_task")
    ok("cn_poll_results" not in src, "无 cn_poll_results 调用")

    print("\n[5] 剩余 CN 相关代码仍可导入（无孤立依赖）")
    # 2026-11-29：国内实测重新接线。旧断言「cnretest_ext 不该被导入」已过期，
    # 现在要求它必须由 run_latency_test 按需导入（手机优先，离线回退 VPS 内核）。
    ok("import cnretest_ext as _CN" in src, "run_latency_test 接入 cnretest_ext")
    ok(callable(getattr(bot, "build_app", None)), "build_app 可调用")

    print(f"\n结果: {PASS} passed, {FAIL} failed")
    return FAIL == 0


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
