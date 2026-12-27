"""离线检查 ☰ 注册菜单的全序；只读 Python 字面量，不导入 bot。"""
import ast
from pathlib import Path
import unittest


class CommandMenuOrderTest(unittest.TestCase):
    def test_order(self):
        path = Path(__file__).resolve().parents[1] / 'bot.py'
        tree = ast.parse(path.read_bytes(), filename=str(path))
        table, = [node.value for node in tree.body if isinstance(node, ast.AnnAssign)
                  and isinstance(node.target, ast.Name) and node.target.id == 'BOT_COMMANDS']
        names = [name for name, _ in ast.literal_eval(table)]

        # 参考表的 /r 在目标端对应已有的 /refresh。
        prefix = 'start list soon agg refresh nodes ad lock auth undo route formats speed token rule help'
        # 目标端的其余命令保持调整前的相对顺序。
        tail = ('expire export short s g o d i ai ping auto collect anytls temp path renumber '
                'share sort rename del merge menu panel find probe pshare delnode deadnodes')
        self.assertEqual(names, prefix.split() + tail.split())


if __name__ == '__main__':
    unittest.main()
