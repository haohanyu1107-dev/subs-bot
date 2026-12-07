"""Exercise the shipped parser and notifier without starting Telegram or opening a DB."""
import ast
import html
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]


def load_functions(file, names):
    """Keep the real function bodies and their stdlib imports in this partial checkout."""
    path = ROOT / file
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    imports = {"__future__", "datetime", "html", "re", "time", "typing"}
    tree.body = [n for n in tree.body if (
        isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names
        or isinstance(n, ast.ImportFrom) and n.module in imports
        or isinstance(n, ast.Import) and all(a.name in imports for a in n.names)
    )]
    ns = {}
    exec(compile(tree, str(path), "exec"), ns)
    return ns


class ExpiryTests(unittest.TestCase):
    def setUp(self):
        self.parse = load_functions("subs_list.py", {"parse_expire_input"})["parse_expire_input"]

    def test_local_end_of_day(self):
        for text in ("2028-02-29", "2028/2/29", "2028.2.29", "2028年2月29日"):
            with self.subTest(text=text):
                self.assertEqual(datetime.fromtimestamp(self.parse(text)), datetime(2028, 2, 29, 23, 59, 59))

    def test_year_is_not_days(self):
        self.assertEqual(datetime.fromtimestamp(self.parse("2027")), datetime(2027, 12, 31, 23, 59, 59))

    def test_days_and_unlimited(self):
        with patch("time.time", return_value=1_700_000_000):
            for text in ("30天", "30d", "30 days", "30"):
                with self.subTest(text=text):
                    self.assertEqual(self.parse(text), 1_700_000_000 + 30 * 86400)
        self.assertEqual(self.parse("永久"), -1)

    def test_invalid_input(self):
        for text in ("", "2027-02-29", "2027-13-01", "0天", "not a date"):
            with self.subTest(text=text):
                self.assertIsNone(self.parse(text))


class NotificationTests(unittest.IsolatedAsyncioTestCase):
    async def test_changed_node_names_are_literal_text(self):
        added, removed, renamed = '新增 <A> & "X"', '删除 </b> &amp;', "原 <B> → 新 &C"
        sub = {"user_id": 1, "name": "订阅 <&>"}
        error = '错误 <tag> & "原因"'
        ns = load_functions("bot.py", {"auto_refresh_summary", "_snapshot"})
        # 2026-12-07：占位节点剔除是 convert.py 侧的纯函数，独立抽取进来
        ns.update(load_functions("convert.py", {"strip_placeholder_nodes"}))
        ns.update(refresh_sub=AsyncMock(return_value={**sub, "last_error": error}),
                  nodes_for_probe=AsyncMock(return_value=[]),
                  diff_snapshots=Mock(return_value=([added], [removed], [renamed])))
        message, changed = await ns["auto_refresh_summary"](sub, {})
        self.assertTrue(changed)
        for field in (added, removed, renamed, error):
            with self.subTest(field=field):
                self.assertIn(html.escape(field), message)
        self.assertIn(f"<b>{html.escape(sub['name'])}</b>", message)


if __name__ == "__main__":
    unittest.main()
