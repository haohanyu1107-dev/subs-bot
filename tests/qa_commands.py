#!/usr/bin/env python3
"""Offline command integration: python tests/qa_commands.py > commands.json
0=all passed, 1=failed/uncovered, 2=setup/teardown error. Standalone process only.
Uses PTB's real dispatcher and SQLite; never starts polling, jobs, or an HTTP server.
"""
import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
from collections import Counter
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
NAME, NODE = 'QA-Sub', 'QA-Node'
LINK = 'trojan://fixture@node.example.invalid:443#QA-Node'
SOURCE = 'https://source.example.invalid/sub'
ME = {'id': 999111, 'is_bot': True, 'first_name': 'QA Bot', 'username': 'qa_fixture_bot'}
# Arguments and required FINAL Telegram response fragments; unknown registrations
# are also dispatched but stay uncovered until they have an independent oracle.
CASES = {
    'start': ('', ('你好，QA', '订阅管理机器人')), 'help': ('', ('/rule', '/token')),
    'ad': ('full', ('去广告已开启', '全量')), 'route': ('off', ('分流规则已关闭',)),
    'nf': ('1 add QA-Ignore', ('节点过滤已更新', 'exclude:QA-Ignore')),
    'anytls': ('hide', ('已隐藏 anytls',)), 'formats': ('', ('可用格式', 'Clash')),
    'list': ('', ('订阅列表',)), 'expire': ('', ('订阅到期', NAME)),
    'export': ('', ('聚合订阅', '共 1 个节点')), 'short': ('', ('短链用法',)),
    'path': ('qa-prefix QA-Mapped', ('qa-prefix', 'QA-Mapped')),
    'renumber': ('', ('已重置编号', '1 条订阅')), 's': ('QA-Sub', ('搜索结果', NAME)),
    'g': ('fixture', ('GitHub 搜索结果', 'qa/fixture', 'fixture.yaml')),
    'o': ('QA-Sub', ('搜索导出完成', '1 个订阅，1 个节点')),
    'd': ('QA-Sub', ('已删除 1 个匹配订阅',)), 'i': ('名称', ('内联排序已切换为：名称',)),
    'ai': ('', ('API 批量测试', '地址|Key')), 'rule': ('1', (NAME, '已配置规则')),
    'ping': ('1', ('延迟测试', NODE)), 'exit': ('1', ('入口 / 出口探测', NAME)),
    'auto': ('1 on 45', ('自动刷新：已开启', '45 分钟')), 'lock': ('', ('订阅访问守卫', 'IP 绑定')),
    'nodes': ('QA-Node', ('命中 1 个', NODE)), 'token': ('1', ('访问令牌已更新',)),
    'temp': ('', ('1 个有效节点', NODE)), 'pshare': ('1 2', ('私密分享已生成', '可领取 2 次', 'start=claim_')),
    'delnode': ('1', ('已移除', NODE)), 'deadnodes': ('1', ('失效节点清单', '1/1 失效', NODE)),
    'collect': ('', ('单节点合集', '共 1 个节点')), 'auth': ('approve 991111', ('已授权', '991111')),
    'sort': ('名称', ('排序已切换为「名称」',)), 'share': ('1', (NAME, '智能适配')),
    'refresh': ('1', ('已刷新', NAME, '1 个节点')), 'rename': ('1 QA-Renamed', ('已重命名为「QA-Renamed」',)),
    'del': ('1', ('确认删除', NAME)), 'undo': ('', ('已恢复', NAME)),
    'menu': ('', ('/rule', '/token')), 'panel': ('', ('Web 面板', 'https://qa.example.invalid/q/')),
    'merge': ('', ('整合完成', '新增 1 个节点')),
    # 2026-12-01 新增：/cancel 之前没有 handler，斜杠形式永远收不到。无待办时给提示语，
    # 有待办时的清理路径由 qa_flows.cancel_slash 覆盖（两条路径分开断言）。
    'cancel': ('', ('没有待取消的操作',)),
}
for alias, canonical in {'agg':'export', 'soon':'expire', 'speed':'ping', 'probe':'exit',
                         'badnodes':'deadnodes', 'find':'s'}.items():
    CASES[alias] = CASES[canonical]


def request_type():
    from telegram.request import BaseRequest

    class OfflineRequest(BaseRequest):
        read_timeout = 2.0

        def __init__(self):
            self.events = []
            self.mid = 100

        async def initialize(self):
            pass

        async def shutdown(self):
            pass

        async def do_request(self, url, method, request_data=None, **kwargs):
            api = urlsplit(url).path.rsplit('/', 1)[-1].lower()
            data = request_data.parameters if request_data is not None else {}
            if api == 'getme':
                result = dict(ME)
            elif api in ('sendmessage', 'editmessagetext', 'sendrichmessage'):
                self.mid += 1
                chat = int(data['chat_id'])
                text = data.get('text') or (data.get('rich_message') or {}).get('html', '')
                self.events.append({'api': api, 'chat_id': chat, 'text': text,
                                    'reply_markup': data.get('reply_markup')})
                result = {'message_id': data.get('message_id', self.mid), 'from': ME,
                          'date': 1700000000, 'chat': {'id': chat, 'type': 'private'}, 'text': text}
            elif api == 'deletemessage':
                result = True
            else:
                self.events.append({'unexpected_api': api})
                raise RuntimeError(f'unmocked Telegram method: {api}')
            return 200, json.dumps({'ok': True, 'result': result}).encode()

    return OfflineRequest


class GithubSession:
    def __init__(self, calls):
        self.calls = calls

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get(self, url):
        parsed = urlsplit(url)
        self.calls.append(parsed.path)
        if parsed.netloc != 'api.github.com' or parsed.path not in ('/search/repositories', '/search/code'):
            raise RuntimeError('unexpected HTTP fixture request')
        item = ({'full_name': 'qa/fixture'} if parsed.path.endswith('repositories') else
                {'repository': {'full_name': 'qa/fixture'}, 'path': 'fixture.yaml'})
        response = AsyncMock(status=200)
        response.json.return_value = {'items': [item]}
        response.__aenter__.return_value = response
        return response


async def seed(b, uid, name):
    sub = await b.store.add_sub(uid, NAME, SOURCE)
    node = b.parse_share_link(LINK)
    if not node or node['name'] != NODE:
        raise ValueError('invalid node fixture')
    await b.store.update_sub(uid, sub['id'], nodes_json=json.dumps([node]),
                             expire_at=int(time.time()) + 86400 * 3)
    if name in ('collect', 'temp', 'delnode'):
        await b.store.add_temp(uid, LINK, NODE)
    if name == 'undo':
        await b.store.delete_sub(uid, sub['id'])
    if name == 'auth':
        await b.store.auth_request(991111, 'QA recipient', 'qa_recipient')
    return sub, node


async def state_checks(b, app, uid, name, sub):
    """(Observed, expected); don't put generated access tokens in DB evidence."""
    store, sid = b.store, sub['id']
    features = {'ad': ('adblock', 'full'), 'route': ('routing', 'off'), 'anytls': ('anytls', 'hide'),
                'sort': ('sort_mode', '名称'), 'i': ('sort_mode', '名称')}
    if name in features:
        key, value = features[name]
        return {key: [await store.get_feature_setting(uid, key, ''), value]}
    if name == 'ai':
        return {'await': [app.user_data[uid].get('await'), 'api_test']}
    if name == 'auto':
        record = await store.get_subscription_refresh(uid, sid) or {}
        return {'enabled': [record.get('enabled'), 1], 'interval_minutes': [record.get('interval_minutes'), 45]}
    if name in ('d', 'del', 'undo'):
        rows = await store.list_subs(uid)
        return {'active_subs': [[r['name'] for r in rows], [] if name == 'd' else [NAME]],
                'recycle_count': [len(await store.list_deleted(uid, days=30)), int(name == 'd')]}
    if name in ('merge', 'delnode'):
        return {'temp_count': [len(await store.list_temp(uid)), int(name == 'merge')]}
    if name == 'path':
        rows = await store.list_path_maps(uid)
        return {'maps': [[[r['node_name'], r['remark']] for r in rows], [['qa-prefix', 'QA-Mapped']]]}
    if name == 'nf':
        rules = await store.list_subscription_rules(uid, sid)
        return {'rules': [[[r['action'], r['value']] for r in rules], [['exclude', 'QA-Ignore']]]}
    if name == 'auth':
        return {'status': [(await store.auth_get(991111) or {}).get('status'), 'approved']}
    if name in ('rename', 'token', 'refresh'):
        row = await store.get_sub(uid, sid) or {}
        if name == 'rename':
            return {'name': [row.get('name'), 'QA-Renamed'], 'name_locked': [row.get('name_locked'), 1]}
        if name == 'token':
            return {'token_changed': [bool(row.get('token') and row['token'] != sub['token']), True]}
        return {'traffic_total': [row.get('traffic_total'), 73]}
    return {}


async def exercise(report, tmp):
    import telegram
    from telegram import Update
    from telegram.ext import Application, ApplicationBuilder, CommandHandler
    import bot as b

    if Path(b.store.path).resolve() != (tmp / 'qa.db'):
        raise RuntimeError('refusing non-fixture Store path')
    report['ptb_version'] = telegram.__version__
    request = request_type()()
    builder = ApplicationBuilder().request(request).get_updates_request(request_type()()).job_queue(None)
    with patch.object(Application, 'builder', return_value=builder):
        app = b.build_app()
    registered = {}
    dispatch = []
    for group, handlers in app.handlers.items():
        for h in handlers:
            if not isinstance(h, CommandHandler):
                continue
            original = h.callback
            handler_name = f'{original.__module__}.{original.__name__}'
            for cmd in h.commands:
                registered.setdefault(cmd, []).append({'group': group, 'handler': handler_name})

            async def traced(update, context, callback=original, label=handler_name):
                dispatch.append({'handler': label, 'args': list(context.args or [])})
                return await callback(update, context)
            h.callback = traced

    menu = dict(b.BOT_COMMANDS)
    names = sorted(set(menu) | set(registered))
    report.update(published=sorted(menu), registered=sorted(registered),
                  additional_registered=sorted(set(registered) - set(menu)))
    caught = []

    async def on_error(update, context):
        caught.append(f'{type(context.error).__name__}: {context.error}')

    # Capture PTB-swallowed errors without notifying a real admin.
    for cb in list(app.error_handlers):
        app.remove_error_handler(cb)
    app.add_error_handler(on_error)
    try:
        await b.store.init()
        async with app:
            for i, name in enumerate(names):
                raw, expected = CASES.get(name, ('', ()))
                uid = 900001 + i
                args = raw.split()
                entry = {'command': name, 'published': name in menu, 'registered': registered.get(name, []),
                         'args': args, 'expected_text': list(expected), 'status': 'uncovered', 'responses': [],
                         'dispatch': [], 'errors': [], 'state': {}, 'service_calls': []}
                report['commands'].append(entry)
                if name not in registered:
                    entry['errors'].append('no registered handler')
                    continue
                request.events.clear(); caught.clear(); dispatch.clear()
                blocked_start = len(report['blocked_io'])
                try:
                    sub, node = await seed(b, uid, name)
                    def latency(nodes):
                        entry['service_calls'].append('latency')
                        return [b.ProbeResult(n['name'], n['type'], n['server'], n['port'],
                                              name not in ('deadnodes', 'badnodes'), 13.0, 'timeout') for n in nodes]

                    def exit_probe(label, nodes, progress):
                        entry['service_calls'].append('exit_probe')
                        return {'rows': [{'node': n, 'eIp': '192.0.2.10', 'xIp': '192.0.2.11'} for n in nodes],
                                'stat': {'direct': len(nodes)}}

                    def fetch(url):
                        if url != SOURCE:
                            raise AssertionError('unexpected subscription source')
                        entry['service_calls'].append('fetch_subscription')
                        return [node], {'traffic_total': 73}, None

                    update = Update.de_json({'update_id': i + 1, 'message': {
                        'message_id': i + 1, 'date': 1700000000, 'chat': {'id': uid, 'type': 'private'},
                        'from': {'id': uid, 'first_name': 'QA', 'is_bot': False},
                        'text': '/' + name + (' ' + raw if raw else ''),
                        'entities': [{'type': 'bot_command', 'offset': 0, 'length': len(name)+1}]}}, app.bot)
                    with ExitStack() as st:
                        st.enter_context(patch.object(b, 'fetch_subscription', AsyncMock(side_effect=fetch)))
                        st.enter_context(patch.object(b, 'run_latency_test', AsyncMock(side_effect=latency)))
                        st.enter_context(patch.object(b.SPR, 'available', return_value=False))
                        st.enter_context(patch.object(b.EP, 'run_exit_probe', AsyncMock(side_effect=exit_probe)))
                        st.enter_context(patch.object(b.aiohttp, 'ClientSession',
                            side_effect=lambda *a, **kw: GithubSession(entry['service_calls'])))
                        await asyncio.wait_for(app.process_update(update), timeout=15)
                    entry['state'] = await state_checks(b, app, uid, name, sub)
                    final_texts = [e['text'] for e in request.events if e.get('chat_id') == uid]
                    final = final_texts[-1] if final_texts else ''
                    errors = entry['errors']
                    if not dispatch or any(d['args'] != args for d in dispatch):
                        errors.append('no command dispatch or incorrect parsed arguments')
                    if not final:
                        errors.append('missing nonempty user-facing response')
                    if any('操作失败' in t for t in final_texts):
                        errors.append('generic failure reply')
                    if any('unexpected_api' in e for e in request.events):
                        errors.append('unexpected Telegram method')
                    for fragment in expected:
                        if fragment not in final:
                            errors.append(f'missing final response fragment: {fragment}')
                    for key, (actual, want) in entry['state'].items():
                        if actual != want:
                            errors.append(f'state mismatch: {key}')
                    calls = {'ping':['latency'], 'speed':['latency'], 'deadnodes':['latency'], 'badnodes':['latency'],
                             'probe':['exit_probe'], 'exit':['exit_probe'], 'refresh':['fetch_subscription'],
                             'g':['/search/repositories', '/search/code']}.get(name, [])
                    if entry['service_calls'] != calls:
                        errors.append('unexpected external service calls; expected ' + repr(calls))
                    entry['status'] = 'passed' if name in CASES else 'uncovered'
                    if name not in CASES:
                        entry['reason'] = 'new command dispatched without behavior oracle'
                except Exception as exc:
                    entry['errors'].append(f'{type(exc).__name__}: {exc}')
                finally:
                    entry['responses'] = list(request.events)
                    entry['dispatch'] = list(dispatch)
                    entry['errors'].extend(caught)
                    if len(report['blocked_io']) != blocked_start:
                        entry['errors'].append('attempted unmocked I/O')
                    if entry['errors']:
                        entry['status'] = 'failed'
    finally:
        await b.store.close()


def main():
    report = {'schema_version': 1, 'suite': 'slash_commands', 'commands': [], 'blocked_io': [],
              'scope': 'one seeded private admin case per command; no live Telegram, external probes, jobs or callbacks'}
    try:
        with tempfile.TemporaryDirectory(prefix='qa-commands-') as folder:
            tmp = Path(folder).resolve()
            # Copy only code; config.py never sees a deployment .env or database.
            for src in ROOT.glob('*.py'):
                shutil.copyfile(src, tmp / src.name)
            sys.path.insert(0, str(tmp))
            preserved = {k: os.environ[k] for k in ('PATH','SystemRoot','WINDIR','TEMP','TMP','LANG') if k in os.environ}
            admins = ','.join(str(i) for i in range(900001,901001))
            env = dict(preserved, BOT_TOKEN='999111:qa-test-token', BOT_USERNAME=ME['username'],
                       DB_PATH=str(tmp/'qa.db'), DATA_DIR=str(tmp), ALLOWED_USER_IDS=admins,
                       ADMIN_IDS=admins, PUBLIC_BASE_URL='https://qa.example.invalid', GITHUB_TOKEN='',
                       AUTO_FLOW_REFRESH='0', SUBSTORE_ENGINE_FMT='0')
            def guard(event, args):
                if event in ('socket.connect','socket.getaddrinfo','socket.sendto','socket.bind',
                             'os.system','subprocess.Popen','os.posix_spawn'):
                    report['blocked_io'].append(event)
                    raise RuntimeError('unmocked I/O: ' + event)
            async def guarded():
                # asyncio may create a local wakeup socketpair on Windows.
                sys.addaudithook(guard)
                await exercise(report, tmp)
            with patch.dict(os.environ, env, clear=True), redirect_stdout(sys.stderr):
                asyncio.run(guarded())
        if report['blocked_io']:
            report['isolation_error'] = 'attempted real I/O'
        rc = int(bool(report.get('isolation_error') or not report['commands'] or
                      any(r['status'] != 'passed' for r in report['commands'])))
    except Exception as exc:
        report['setup_or_teardown_error'] = f'{type(exc).__name__}: {exc}'
        rc = 2
    report['summary'] = dict(Counter(r['status'] for r in report['commands']))
    report['failed'] = [r['command'] for r in report['commands'] if r['status'] == 'failed']
    finished = {r['command'] for r in report['commands'] if r['status'] != 'uncovered'}
    inventory = (set(report.get('registered', [])) | set(report.get('published', []))
                 if 'registered' in report else set(CASES))
    report['uncovered'] = sorted(inventory - finished)
    report['exit_code'] = rc
    print(json.dumps(report, ensure_ascii=True))
    return rc


if __name__ == '__main__':
    raise SystemExit(main())
