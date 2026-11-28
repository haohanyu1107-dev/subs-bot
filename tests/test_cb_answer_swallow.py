
# 应答容错测试（放入 /opt/subs-bot/tests/test_cb_answer_swallow.py）
import asyncio, sys
sys.path.insert(0, "/opt/subs-bot")
import bot as B
from telegram.error import BadRequest

class FakeQ:
    def __init__(self, exc=None):
        self.exc = exc
        self.calls = 0
    async def answer(self, *a, **k):
        self.calls += 1
        if self.exc:
            raise self.exc
        return True

async def main():
    ok = FakeQ()
    r = await B.__answer_cb(ok, "hi")
    assert r is True and ok.calls == 1
    bad = FakeQ(BadRequest("Query is too old and response timeout expired or query id is invalid"))
    r = await B.__answer_cb(bad, "hi", show_alert=True)
    assert r is None and bad.calls == 1
    print("cb_answer OK")

if __name__ == "__main__":
    asyncio.run(main())
