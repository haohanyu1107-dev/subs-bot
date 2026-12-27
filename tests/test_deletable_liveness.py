#!/usr/bin/env python3
"""Offline regression tests for the upd:delfailed decision and its database call."""
import ast
import asyncio
import html
import json
import os
import sys
import time
import unittest
from collections import namedtuple
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault('BOT_TOKEN', 'TEST:NO-SEND')
os.environ.setdefault('BOT_TEST', '1')

if (ROOT / 'subs_features.py').is_file():
    import bot as B
    import subs_admin as A
    from subs_features import ProbeResult
else:
    # The repair snapshot only contains the affected source files. Execute the
    # actual functions without importing the missing service stack or starting it.
    def isolated(filename, name, **deps):
        path = ROOT / filename
        tree = ast.parse(path.read_text(encoding='utf-8'))
        tree.body = [s for s in tree.body if isinstance(s, ast.ImportFrom) and s.module == '__future__'
                     or isinstance(s, ast.AsyncFunctionDef) and s.name == name]
        exec(compile(tree, str(path), 'exec'), deps)
        return deps[name]

    ProbeResult = namedtuple('ProbeResult', 'node_name node_type server port ok latency_ms error')
    B = SimpleNamespace(SPR=SimpleNamespace(latency_probe=None))
    B.sub_nodes_alive = isolated('bot.py', 'sub_nodes_alive', SPR=B.SPR, asyncio=asyncio, json=json)
    A = SimpleNamespace(_store=None, _fmt=None)
    A.handle = isolated('subs_admin.py', 'handle', _store=lambda: A._store(), _fmt=lambda: A._fmt(),
                        html=html, time=time, suppress=suppress, log=Mock(), InlineKeyboardButton=Mock(),
                        InlineKeyboardMarkup=Mock(), ParseMode=SimpleNamespace(HTML='HTML'))


def sub(n):
    return {'nodes_json': json.dumps([{'name': str(i), 'server': 'example.invalid',
                                       'port': 443, 'type': 'ss'} for i in range(n)])}


def respond(nodes, good=(), error='连接超时'):
    return [ProbeResult(n['name'], n['type'], n['server'], n['port'], n['name'] in good,
                        12.0 if n['name'] in good else None, '' if n['name'] in good else error)
            for n in nodes]


class DeletableLiveness(unittest.IsolatedAsyncioTestCase):
    async def test_snapshot(self):
        with patch.object(B.SPR, 'latency_probe', new_callable=AsyncMock) as probe:
            self.assertEqual(await B.sub_nodes_alive(sub(0)), ('dead', 0))
            for raw in (None, '', '{', '{}', 'null', '[1]'):
                self.assertEqual(await B.sub_nodes_alive({'nodes_json': raw}), ('unknown', 0))
            self.assertEqual(await B.sub_nodes_alive({}), ('unknown', 0))
            probe.assert_not_awaited()

    async def test_even_sample_and_followup(self):
        for good, expected_calls in [('19', 1), ('1', 2)]:
            probe = AsyncMock(side_effect=lambda nodes, **kw: respond(nodes, [good]))
            with patch.object(B.SPR, 'latency_probe', probe):
                self.assertEqual(await B.sub_nodes_alive(sub(20), limit=3), ('alive', 1))
            calls = [c.args[0] for c in probe.await_args_list]
            self.assertEqual([n['name'] for n in calls[0]], ['0', '9', '19'])
            self.assertEqual(len(calls), expected_calls)
            names = [n['name'] for batch in calls for n in batch]
            self.assertEqual(len(names), len(set(names)))

    async def test_inconclusive_even_if_all_measured(self):
        for size, budget in ((1282, 17), (4, 17)):
            probe = AsyncMock(side_effect=lambda nodes, **kw: respond(nodes))
            with patch.object(B.SPR, 'latency_probe', probe):
                self.assertEqual(await B.sub_nodes_alive(sub(size), limit=3, budget=budget), ('unknown', 0))
            self.assertEqual(sum(len(c.args[0]) for c in probe.await_args_list), min(size, budget))

    async def test_probe_failures(self):
        for error in ('配置问题: mihomo 内核未能启动', '格式不支持', '节点无法转成 Clash 格式',
                      '未测到', 'HTTP 503', 'curl 启动失败: missing', '首字节耗时解析失败'):
            probe = AsyncMock(side_effect=lambda nodes, **kw: respond(nodes, error=error))
            with patch.object(B.SPR, 'latency_probe', probe):
                self.assertEqual(await B.sub_nodes_alive(sub(5), limit=2), ('unknown', 0))
                probe.assert_awaited_once()
        for probe in (AsyncMock(side_effect=RuntimeError('offline')), AsyncMock(return_value=[]),
                      AsyncMock(return_value=[{}])):
            with patch.object(B.SPR, 'latency_probe', probe):
                self.assertEqual(await B.sub_nodes_alive(sub(1)), ('unknown', 0))

    async def test_deadline(self):
        async def stalled(*a, **kw):
            await asyncio.Event().wait()
        with patch.object(B.SPR, 'latency_probe', stalled):
            self.assertEqual(await asyncio.wait_for(B.sub_nodes_alive(sub(1), seconds=0.01), 1), ('unknown', 0))

    async def test_callback_checks_before_delete(self):
        rows = [dict(sub(n), id=i, name=f'S{i}') for i, n in enumerate([0, 1, 2, 0, 0], 1)]
        rows[4]['nodes_json'] = 'broken'
        store = SimpleNamespace(list_subs=AsyncMock(return_value=rows), delete_sub=AsyncMock(return_value=True))
        fmt = Mock(subscription_deletable=lambda s: s['id'] != 4, sub_nodes_alive=B.sub_nodes_alive)
        fmt.failed_detail_lines.return_value = ''
        query = SimpleNamespace(edit_message_text=AsyncMock())
        probe = AsyncMock(side_effect=lambda nodes, **kw: respond(nodes, ['1']))
        with patch.object(A, '_store', return_value=store), patch.object(A, '_fmt', return_value=fmt), \
             patch.object(B.SPR, 'latency_probe', probe):
            await A.handle('upd:delfailed', query, None, 42, lambda uid: True)
        store.list_subs.assert_awaited_once_with(42, with_nodes=True)
        self.assertEqual(store.delete_sub.await_args_list, [call(42, 1, expected_nodes_json='[]')])
        fmt.failed_detail_lines.assert_called_once_with(rows, [rows[0]], 10, order=rows)
        text = query.edit_message_text.await_args.args[0]
        for fragment in ('已删除 1 条', '保留 1 条存量节点', '保留 2 条未确认', '剩余 4 个'):
            self.assertIn(fragment, text)
        store.delete_sub.return_value = False
        with patch.object(A, '_store', return_value=store), patch.object(A, '_fmt', return_value=fmt), \
             patch.object(B.SPR, 'latency_probe', probe):
            await A.handle('upd:delfailed', query, None, 42, lambda uid: True)
        self.assertIn('已删除 0 条', query.edit_message_text.await_args.args[0])
        self.assertIn('保留 3 条未确认', query.edit_message_text.await_args.args[0])
        self.assertEqual(store.delete_sub.await_args_list, [call(42, 1, expected_nodes_json='[]')] * 2)


if __name__ == '__main__':
    unittest.main()
