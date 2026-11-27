#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""静态门禁：未定义名 + 全模块可导入。

由来（2026-11-27 线上故障）：把函数从 bot.py 搬到 subs_list.py 时漏搬了
`from subs_format import ...`，pyflakes 被 star-import 噪音淹没，谁都没发现，
线上表现就是用户点「📦 订阅列表」→「⚠️ 操作失败」。NameError 是唯一一类
「单测全绿、线上必炸」的错误，必须由 CI 门禁兜住。

两道闸：
  1) audit_names（自研 AST 作用域分析，零依赖）扫全仓 → 可疑未定义名必须为 0；
  2) 每个顶层模块独立 import 一遍 → 拼装期错误（ImportError/AttributeError/
     循环导入）在测试阶段暴露，而不是等重启后第一条用户消息。
"""
import os
import subprocess
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix="static-names-")
os.environ["DB_PATH"] = os.path.join(TMP, "test.db")
os.environ["DATA_DIR"] = TMP
os.environ.setdefault("BOT_TOKEN", "TEST:NO-SEND")
os.environ.setdefault("ALLOWED_USER_IDS", "8599860611")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import audit_names  # noqa: E402

FAIL = 0
OK = 0

# 这些不是「库模块」，import 它们等于跑一遍脚本/测试
NOT_MODULES = {"audit_names"}
SKIP_PREFIX = ("_", "test_", "verify_", "e2e_")


def check(name, cond, detail=""):
    global FAIL, OK
    if cond:
        OK += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name}")
        if detail:
            print(f"     {detail}")


def self_test() -> tuple[bool, str]:
    """审计器自身必须先能抓到错误，否则「0 处」毫无意义。"""
    with tempfile.TemporaryDirectory() as d:
        bad = os.path.join(d, "bad_mod.py")
        with open(bad, "w", encoding="utf-8") as fh:
            fh.write("def go():\n    return eff_used + 1\n")
        hits = audit_names.check_module(__import__("pathlib").Path(bad))
        if not [h for h in hits if h[1] == "eff_used"]:
            return False, f"没抓到 eff_used，实际: {hits}"
        good = os.path.join(d, "good_mod.py")
        with open(good, "w", encoding="utf-8") as fh:
            fh.write("import os\nVALUE = 1\n\ndef go():\n    return os.sep + str(VALUE)\n")
        hits2 = audit_names.check_module(__import__("pathlib").Path(good))
        if hits2:
            return False, f"误报: {hits2}"
    return True, ""


def main() -> int:
    ok, why = self_test()
    check("审计器自检（真能抓 NameError、不误报）", ok, why)

    findings = []
    files = []
    for name in sorted(os.listdir(ROOT)):
        if not name.endswith(".py") or name in NOT_MODULES or name.startswith("_"):
            continue
        findings += audit_names.check_module(__import__("pathlib").Path(os.path.join(ROOT, name)))
        files.append(name)
    detail = "\n     ".join(f"{f}:{ln}: {n}" for ln, n, f in findings[:40])
    check(f"全仓未定义名 = 0（扫描 {len(files)} 个模块）", not findings, detail)

    # 全模块可导入
    broken = []
    for name in files:
        if name.startswith(SKIP_PREFIX):
            continue
        mod = name[:-3]
        rc = subprocess.run(
            [sys.executable, "-c", f"import {mod}"],
            cwd=ROOT, capture_output=True, text=True, env=os.environ.copy(),
        )
        if rc.returncode != 0:
            tail = (rc.stderr or "").strip().splitlines()[-3:]
            broken.append(f"{mod}: {' / '.join(tail)}")
    check("所有顶层模块可独立 import", not broken, "\n     ".join(broken[:10]))

    # 拆分模块的版本契约（漏搬符号时第二道保险）
    import subs_format
    import subs_short
    check("subs_format 契约标记在位", getattr(subs_format, "__all_check__", "") == "subs_format/v1",
          str(getattr(subs_format, "__all_check__", None)))
    check("subs_short 契约标记在位", getattr(subs_short, "__all_check__", "") == "subs_short/v1",
          str(getattr(subs_short, "__all_check__", None)))
    # 拆分模块必须真被 bot 用上，否则「模块化」只是搬家（回归星号导入）
    bot_src = open(os.path.join(ROOT, "bot.py"), encoding="utf-8").read()
    check("bot.py 无星号导入", "import *" not in bot_src,
          [ln.strip() for ln in bot_src.splitlines() if "import *" in ln][:3])
    # 2026-11-27：eff_used 已随 list 渲染收敛进 subs_list（bot.py 不再直接用），
    # 换成 bot.py 真正从拆分模块导入的名字，避免断言过期。
    for sym in ("detail_text", "list_keyboard", "sub_summary_line", "expire_line",
                "format_expire", "remain_text", "format_label"):
        check(f"bot.py 显式导入 {sym}", sym in bot_src)

    print(f"\n=== 静态门禁: {OK} 通过 / {FAIL} 失败 ===")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
