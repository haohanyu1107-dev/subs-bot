"""取「真正在跑的那个 bot 模块」。

以 `python bot.py` 启动时模块名是 __main__，`import bot` 会把整份 bot.py 再执行
一遍（第二套 Store / 缓存 / 单飞表）——见 2026-11-27 审计 P0-1。
"""
import sys


def bot_module():
    m = sys.modules.get("__main__")
    if m is not None and getattr(m, "store", None) is not None and hasattr(m, "render_list"):
        return m
    import bot  # noqa: PLC0415 — 单元测试/被 import 时走正常路径
    return bot
