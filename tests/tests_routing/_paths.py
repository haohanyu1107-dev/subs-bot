# 共用：自适应定位 Node/Python 源码目录
import os

_HERE = os.path.dirname(os.path.abspath(__file__))


def _find(*cands):
    for c in cands:
        if c and os.path.isdir(c):
            # 确认目录里有实际内容
            if os.listdir(c):
                return os.path.abspath(c)
    return None


def node_dir():
    """Node bot 所在目录（含 bot.mjs）"""
    _up1 = os.path.abspath(os.path.join(_HERE, '..'))
    _up2 = os.path.abspath(os.path.join(_HERE, '..', '..'))
    for c in [
        os.path.join(_HERE, '..', 'node'),
        os.path.join(_HERE, '..', 'src'),
        _HERE,
        # 跨仓库：vps-subs-bot/tests_routing → ../substore-bot/src
        os.path.join(_up2, 'substore-bot', 'src'),
        os.path.join(_up2, 'substore-bot', 'node'),
    ]:
        c = os.path.abspath(c)
        if os.path.isfile(os.path.join(c, 'bot.mjs')):
            return c
    return None


def py_dir():
    """Python 模块所在目录（含 routing_ext.py）"""
    _up1 = os.path.abspath(os.path.join(_HERE, '..'))
    _up2 = os.path.abspath(os.path.join(_HERE, '..', '..'))
    for c in [
        os.path.join(_HERE, '..', 'py'),
        _up1,
        _HERE,
        os.path.join(_up2, 'vps-subs-bot'),
        os.path.join(_up2, 'vps-subs-bot', 'py'),
    ]:
        c = os.path.abspath(c)
        if os.path.isfile(os.path.join(c, 'routing_ext.py')):
            return c
    return None
