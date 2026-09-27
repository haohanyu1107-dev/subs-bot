import asyncio, sys, os
sys.path.insert(0, "/opt/subs-bot")
os.chdir("/opt/subs-bot")
import bot as B
import routing_ext as RT

class FakeBot:
    async def send_message(self, **kw): return None
    async def edit_message_text(self, **kw): return None

class FakeMsg:
    def __init__(self): self.out = []
    async def reply_html(self, t, **kw):
        self.out.append(("html", t, kw))
        print("  [reply] 文本前 80 字:", str(t)[:80].replace(chr(10), " | "))
        kb = kw.get("reply_markup")
        if kb:
            try:
                for row in kb.inline_keyboard:
                    print("     按钮:", " | ".join(b.text for b in row))
            except Exception:
                pass

class FakeUser:
    id = 123456789

class FakeUpdate:
    def __init__(self):
        self.effective_user = FakeUser()
        self.effective_message = FakeMsg()

class FakeCtx:
    def __init__(self, args=None):
        self.args = args or []
        self.user_data = {}
        self.bot = FakeBot()

async def main():
    uid = 123456789
    print("=== 1. /route（无参数）—— 应显示面板 + 一键开启按钮 ===")
    up = FakeUpdate()
    await B.cmd_route(up, FakeCtx([]))
    print()
    print("=== 2. 模拟点击「一键开启」 ===")
    # 直接测状态切换逻辑
    await B.store.set_feature_setting(uid, "routing", "on")
    cur = await B.route_mode_of(uid)
    print("  切换后状态:", cur)
    panel = RT.route_panel_text(cur)
    print("  面板显示:", "已开启" if "已开启" in panel else "??")
    print()
    print("=== 3. 开启后聚合配置是否带分流 ===")
    import aiohttp
    async with aiohttp.ClientSession() as s:
        async with s.get("http://127.0.0.1:8787/agg/123456789/clash", timeout=aiohttp.ClientTimeout(total=90)) as r:
            body = await r.text()
    import yaml
    d = yaml.safe_load(body)
    groups = [g["name"] for g in d.get("proxy-groups", [])]
    print("  策略组数:", len(groups))
    print("  含 AI 服务:", "🤖 AI 服务" in groups)
    print("  含 Telegram:", "📲 Telegram" in groups)
    print("  rule-providers:", len(d.get("rule-providers", {})))
    print("  rules 数:", len(d.get("rules", [])))
    # 恢复
    await B.store.set_feature_setting(uid, "routing", "off")
    print()
    print("  (已恢复 off)")

asyncio.run(main())
