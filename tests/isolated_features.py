"""Hermetic replacements for the old production-DB diagnostic scripts."""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
TMP = tempfile.TemporaryDirectory(prefix='features-test-')
os.environ['DB_PATH'] = str(Path(TMP.name) / 'subs.db')
os.environ['DATA_DIR'] = TMP.name
os.environ['BOT_TOKEN'] = 'TEST:NO-SEND'
os.environ['ALLOWED_USER_IDS'] = '8599860611'
import bot as B
import routing_ext as RT
UID = 8599860611
NODE = {'name':'unit-ss','type':'ss','server':'example.invalid','port':443,
        'cipher':'aes-128-gcm','password':'test-only'}

async def main(case):
    if case in ('default', 'ad_default'):
        assert await B.route_mode_of(UID) == 'on'
        assert await B.ad_mode_of(UID) == 'lite'
        await B.store.set_feature_setting(UID, 'routing', 'off')
        await B.store.set_feature_setting(UID, 'adblock', 'off')
        assert await B.route_mode_of(UID) == 'off'
        assert await B.ad_mode_of(UID) == 'off'
        assert await B.route_mode_of(UID+1) == 'on'
        assert await B.ad_mode_of(UID+1) == 'lite'
        print(f'{case}: 6 assertions passed (isolated SQLite, no HTTP skip)')
    elif case == 'routing':
        # 2026-11-14 起部分格式（clash）渲染时已自带分流规则，原断言「注入后必须不同」
        # 对已注入的格式永不成立。改成校验真正的不变量：
        #   幂等、off 不动、以及「要么改动了内容，要么本来就已经注入」。
        for kind in ('clash', 'singbox', 'surge', 'qx'):
            body = B.render_nodes([NODE], kind)
            routed = RT.inject_route_rules(body, kind, 'on')
            assert RT.inject_route_rules(routed, kind, 'on') == routed, f'{kind}: 注入不幂等'
            assert RT.inject_route_rules(body, kind, 'off') == body, f'{kind}: off 改动了内容'
            assert routed != body or RT._already_injected(body, kind), f'{kind}: 注入无效'
        assert RT.inject_route_rules('', 'clash', 'on') == ''
        assert RT.inject_route_rules('x', 'v2ray', 'on') == 'x'
        print('routing: 10 assertions passed (幂等 + off 不动 + 已知类型兜底)')
    elif case == 'route_btn':
        msg = SimpleNamespace(reply_html=AsyncMock())
        update = SimpleNamespace(effective_user=SimpleNamespace(id=UID),
                                 effective_message=msg, callback_query=None)
        await B.cmd_route(update, SimpleNamespace(args=[]))
        assert msg.reply_html.await_count == 1
        markup = msg.reply_html.call_args.kwargs['reply_markup']
        assert markup.inline_keyboard[0][0].callback_data == 'route:toggle:off'
        await B.cmd_route(update, SimpleNamespace(args=['off']))
        assert await B.route_mode_of(UID) == 'off'
        query = SimpleNamespace(data='route:toggle:on', answer=AsyncMock(),
                                edit_message_text=AsyncMock())
        update.callback_query = query
        await B.on_callback(update, SimpleNamespace(user_data={}))
        assert await B.route_mode_of(UID) == 'on'
        assert query.edit_message_text.await_count == 1
        body = B.render_nodes([NODE], 'clash')
        routed = B.apply_route(body, 'clash', await B.route_mode_of(UID))
        import yaml
        d = yaml.safe_load(routed)
        assert d.get('rule-providers')
        assert any(g['name'] == '🤖 AI 服务' for g in d['proxy-groups'])
        print('route_btn: 7 assertions passed (actual command + callback + render)')
    else:
        raise ValueError(case)

def run(case):
    try:
        asyncio.run(main(case))
    finally:
        TMP.cleanup()
