#!/usr/bin/env python3
"""Offline PTB conversations; run separately: python -B tests/qa_flows.py > flows.json.
Requires the adjacent qa_commands.py fake Telegram transport. No polling/jobs/server.
Exit 0=pass, 1=failed expectation, 2=setup problem. Emits evidence even on failure.
"""
import asyncio
import json
import os
import shutil
import sys
import tempfile
from collections import Counter
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.dont_write_bytecode = True
from qa_commands import ME, LINK, SOURCE, request_type

ROOT = Path(__file__).resolve().parents[1]
CASES = ('add_named_duplicate', 'add_invalid', 'rename', 'rename_too_long', 'traffic', 'traffic_invalid',
         'expiry', 'expiry_invalid', 'edit_url', 'edit_url_invalid', 'rules', 'path_retry', 'cancel_text',
         'cancel_slash', 'cancel_menu', 'cancel_callback', 'expired_session', 'yaml_upload_overwrite',
         'upload_rejected', 'inline_sort', 'token_select', 'api_invalid', 'jump_page')

async def exercise(tmp, report):
    import bot as b
    from telegram import Update
    from telegram.ext import Application, ApplicationBuilder, ExtBot
    class Transport(request_type()):
        async def do_request(self, url, method, request_data=None, **kw):
            if url.lower().endswith('/answercallbackquery'):
                return 200, b'{"ok":true,"result":true}'
            return await super().do_request(url, method, request_data, **kw)
    if Path(b.store.path).resolve() != tmp/'qa.db':
        raise RuntimeError('unexpected DB path')
    request = Transport()
    builder = ApplicationBuilder().request(request).get_updates_request(Transport()).job_queue(None)
    with patch.object(Application, 'builder', return_value=builder):
        app = b.build_app()
    errors = []
    async def on_error(update, context):
        errors.append(f'{type(context.error).__name__}: {context.error}')
    for handler in list(app.error_handlers):
        app.remove_error_handler(handler)
    app.add_error_handler(on_error)
    seq = 0
    try:
        await b.store.init()
        async with app:
            for index, label in enumerate(CASES):
                uid = 871000 + index
                row = report['flows'][index]
                errors.clear()
                io_start = len(report['blocked_io'])
                def check(key, observed, expected):
                    row['checks'].append(dict(check=key, observed=observed, expected=expected, ok=observed == expected))
                def state():
                    return app.user_data.get(uid, {}).get('await')
                async def send(value, *, kind='text', want=None, after=None):
                    nonlocal seq
                    seq += 1
                    user = {'id': uid, 'is_bot': False, 'first_name': 'QA'}
                    message = {'from': user, 'chat': {'id': uid, 'type': 'private'}, 'message_id': seq, 'date': 1700000000}
                    payload = {'update_id': seq, 'message': message}
                    if kind == 'callback':
                        message.update({'from': ME, 'text': 'QA fixture panel'})
                        payload = {'update_id': seq, 'callback_query': {'id': str(seq), 'chat_instance': 'qa', 'from': user, 'data': value, 'message': message}}
                    elif kind == 'document':
                        message['document'] = {'file_id': 'qa-file', 'file_unique_id': 'qa-unique', 'file_name': value, 'file_size': 110}
                    else:
                        message['text'] = value
                        if value.startswith('/'):
                            message['entities'] = [{'type': 'bot_command', 'offset': 0, 'length': len(value.split()[0])}]
                    request.events.clear()
                    row['steps'].append({'kind': kind, 'input': value})
                    await asyncio.wait_for(app.process_update(Update.de_json(payload, app.bot)), 12)
                    events = [e for e in request.events if e.get('chat_id') == uid]
                    last = events[-1]['text'] if events else ''
                    row['steps'][-1].update(replies=len(events), await_after=state())
                    if want:
                        check(f'{seq}: reply contains {want}', want in last, True)
                    check(f'{seq}: pending session', state(), after)
                    if any('unexpected_api' in e for e in request.events):
                        errors.append('unexpected Telegram API')
                async def click(action, want_state):
                    await send(f'sub:{action}:{sid}:0', kind='callback', after=want_state)
                async def get():
                    return await b.store.get_sub(uid, sid)
                async def names():
                    return [r['name'] for r in await b.store.list_subs(uid)]
                node = b.parse_share_link(LINK)
                other = SOURCE + '-other'
                def fetch(url):
                    if url == SOURCE+'-bad':
                        return [], {}, 'QA no nodes'
                    if url not in (SOURCE, other):
                        raise ValueError('unknown fixture URL')
                    return [node], {'traffic_total': 42}, None
                try:
                    row['status'] = 'executed'
                    if label.startswith('add_') or 'upload' in label:
                        sid = None
                    else:
                        sub = await b.store.add_sub(uid, 'Seed', SOURCE)
                        sid = sub['id']
                        await b.store.update_sub(uid, sid, nodes_json=json.dumps([node]), manual_total=12.0, manual_used=1.0, manual_expire=42)
                    with patch.object(b, 'fetch_subscription', AsyncMock(side_effect=fetch)) as fetched:
                        if label == 'add_named_duplicate':
                            await send('/start', want='订阅管理机器人')
                            await send('Alpha|' + SOURCE, want='已添加订阅')
                            first, = await b.store.list_subs(uid)
                            await send('Beta|' + SOURCE, want='已存在')
                            final, = await b.store.list_subs(uid)
                            check('id retained', final['id'], first['id'])
                            check('name, lock, node names', [final['name'], final['name_locked'], [n['name'] for n in b.nodes_of(final)]], ['Beta', 1, [node['name']]])
                        elif label == 'add_invalid':
                            await send('Bad|' + SOURCE + '-bad', want='未添加')
                            check('subscription rows', await names(), [])
                        elif label.startswith('rename'):
                            await click('rename', 'sub_rename')
                            good = label == 'rename'
                            await send('Renamed' if good else 'R'*65, want='名称已更新' if good else '重命名已取消')
                            saved = await get()
                            check('name and name lock', [saved['name'], saved['name_locked']], ['Renamed', 1] if good else ['Seed', 0])
                        elif label.startswith('traffic'):
                            await click('setflow', 'sub_setflow')
                            good = label == 'traffic'
                            await send('500GB 已用 80GB' if good else 'bad', want='流量已设定' if good else '格式不对')
                            saved = await get()
                            check('manual total and used', [saved['manual_total'], saved['manual_used']], [500, 80] if good else [12, 1])
                        elif label.startswith('expiry'):
                            await click('setexp', 'sub_setexp')
                            good = label == 'expiry'
                            await send('2030-02-28' if good else '2030-02-31', want='到期时间已设定' if good else '格式不对')
                            check('manual expiry', (await get())['manual_expire'], int(datetime(2030,2,28,23,59,59).timestamp()) if good else 42)
                        elif label.startswith('edit_url'):
                            good = label == 'edit_url'
                            await click('editurl', 'sub_editurl')
                            await send(other if good else SOURCE+'-bad', want='链接已更换' if good else '原链接和全部设定保持不变')
                            saved = await get()
                            check('source, token retained, manual total, manual expiry', [saved['url'], saved['token']==sub['token'], saved['manual_total'], saved['manual_expire']], [other if good else SOURCE, True, 12, 42])
                        elif label == 'rules':
                            await send('/rule', after='rule_sub')
                            await send('1', want='正在编辑', after='rule_edit')
                            await send('bad', want='规则格式不正确', after='rule_edit')
                            check('invalid rule skipped', len(await b.store.list_subscription_rules(uid,sid)), 0)
                            await send('exclude QA-Node', want='规则已添加', after='rule_edit')
                            rules = await b.store.list_subscription_rules(uid, sid)
                            check('rule values', [[r['action'],r['value']] for r in rules], [['exclude','QA-Node']])
                            check('rule filters node', len(await b.nodes_with_rules(uid, await get())), 0)
                            await send('完成', want='已配置规则')
                        elif label == 'path_retry':
                            await send('path:add', kind='callback', after='path_add')
                            await send('bad', after='path_add')
                            check('invalid path skipped', len(await b.store.list_path_maps(uid)), 0)
                            await send('foo=bar', want='已添加路径对应')
                            check('mapping saved', [[r['node_name'],r['remark']] for r in await b.store.list_path_maps(uid)], [['foo','bar']])
                        elif label.startswith('cancel') or label == 'expired_session':
                            await click('rename', 'sub_rename')
                            if label == 'cancel_menu':
                                await send('订阅列表', want='订阅列表')
                            elif label == 'cancel_callback':
                                await send('list:home', kind='callback', want='订阅管理机器人')
                            elif label == 'expired_session':
                                app.user_data[uid]['await_at'] = 1
                            else:
                                await send('/cancel' if label == 'cancel_slash' else '取消', want='已取消')
                            await send('stale-input', want='未识别内容')
                            check('name unchanged after stale input', (await get())['name'], 'Seed')
                        elif label == 'inline_sort':
                            await send('/i', after='inline_sort')
                            await send('名称', want='已切换为')
                            check('session sort', app.user_data[uid].get('sort_mode'), '名称')
                            check('persistent sort used by list', await b.store.get_feature_setting(uid,'sort_mode','默认'), '名称')
                        elif label == 'api_invalid':
                            await send('/ai', after='api_test')
                            await send('malformed', want='格式错误')
                        elif label == 'jump_page':
                            await send('list:jump', kind='callback', after='list_jump')
                            await send('2', want='页码超出范围')
                        elif label == 'token_select':
                            await send('/token', after='token_sub')
                            await send('1', want='确认重置')
                            check('select alone retains token', (await get())['token'] == sub['token'], True)
                            await send(f'sub:token:{sid}', kind='callback', want='令牌')
                            check('confirm rotates token', (await get())['token'] != sub['token'], True)
                        elif 'upload' in label:
                            data = 'proxies:\n  - {name: NAME, type: trojan, server: node.example.invalid, port: 443, password: dummy}\n'
                            download = AsyncMock(side_effect=[bytearray(data.replace('NAME', n).encode()) for n in ('One', 'Two')])
                            with patch.object(ExtBot, 'get_file', AsyncMock(return_value=SimpleNamespace(download_as_bytearray=download))):
                                if label == 'upload_rejected':
                                    await send('test.exe', kind='document', want='不支持的文件类型')
                                    check('download calls and rows', [download.await_count, await names()], [0, []])
                                else:
                                    await send('test.yaml', kind='document', want='已处理文件')
                                    first, = await b.store.list_subs(uid)
                                    check('first import', [first['name'], [n['name'] for n in b.nodes_of(first)]], ['test', ['One']])
                                    await send('test.yaml', kind='document', want='已覆盖更新')
                                    saved, = await b.store.list_subs(uid)
                                    check('same local id, replaced nodes', [saved['id']==first['id'], saved['url'].startswith('uploaded://'), [n['name'] for n in b.nodes_of(saved)]], [True, True, ['Two']])
                        else:
                            raise ValueError('missing scenario')
                        expected = {'add_named_duplicate':[SOURCE,SOURCE], 'add_invalid':[SOURCE+'-bad'], 'edit_url':[other], 'edit_url_invalid':[SOURCE+'-bad']}.get(label, [])
                        check('source fixture calls', [c.args[0] for c in fetched.await_args_list], expected)
                except Exception as exc:
                    errors.append(f'{type(exc).__name__}: {exc}')
                row['errors'] = list(errors)
                check('blocked IO attempts', len(report['blocked_io'])-io_start, 0)
                row['status'] = 'failed' if errors or any(not c['ok'] for c in row['checks']) else 'passed'
    finally:
        await b.store.close()

def main():
    report = {'suite':'qa_flows','blocked_io':[], 'flows':[{'case':s, 'status':'not_run', 'steps':[], 'checks':[]} for s in CASES]}
    try:
        with tempfile.TemporaryDirectory(prefix='qa-flows-') as folder:
            tmp = Path(folder).resolve()
            for src in ROOT.glob('*.py'):
                shutil.copyfile(src, tmp/src.name)
            sys.path.insert(0,str(tmp))
            base = {k:os.environ[k] for k in ('PATH','SystemRoot','WINDIR','TEMP','TMP','LANG') if k in os.environ}
            ids = ','.join(str(871000+i) for i in range(len(CASES)))
            env = dict(base,BOT_TOKEN='999111:qa-test-token', BOT_USERNAME=ME['username'], ALLOWED_USER_IDS=ids, ADMIN_IDS=ids, DB_PATH=str(tmp/'qa.db'), DATA_DIR=str(tmp), AUTO_FLOW_REFRESH='0', SUBSTORE_ENGINE_FMT='0', PUBLIC_BASE_URL='https://qa.example.invalid')
            def guard(event, args):
                if event in ('socket.gethostbyname','socket.gethostbyaddr','socket.getaddrinfo','socket.getnameinfo','socket.connect','socket.sendto','socket.sendmsg','socket.bind','os.system','subprocess.Popen','os.posix_spawn'):
                    report['blocked_io'].append(event)
                    raise RuntimeError('unmocked I/O: '+event)
            async def guarded():
                sys.addaudithook(guard)
                await exercise(tmp,report)
            cwd = Path.cwd()
            try:
                os.chdir(tmp)
                with patch.dict(os.environ, env, clear=True), redirect_stdout(sys.stderr):
                    asyncio.run(guarded())
            finally:
                os.chdir(cwd)
        rc = int(bool(report['blocked_io'] or any(r['status']!='passed' for r in report['flows'])))
    except Exception as exc:
        report['setup_error'] = f'{type(exc).__name__}: {exc}'
        rc = 2
    report['summary'] = dict(Counter(r['status'] for r in report['flows']))
    report['exit_code'] = rc
    print(json.dumps(report, ensure_ascii=True))
    return rc
if __name__ == '__main__':
    raise SystemExit(main())
