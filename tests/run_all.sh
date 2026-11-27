#!/bin/sh
# Python bot（subs-bot）测试总入口
# 用法: sh tests/run_all.sh
# 2026-10-18 新建：此前 22 个测试没有任何 runner，坏掉也没人发现
# （8/22 不可用：模块导入失败、/tmp fixture 丢失、断言过期）。
# 2026-11-27 P1#9：清单从「手写白名单」改为「自动发现」—— 白名单漏掉了
# 4 个文件（test_cache_invalidation / test_cn_delete / test_health_db_flow /
# test_probe_*），它们坏了两天没人知道。现在所有 test_*.py / verify_*.py
# 都自动纳入；需要特殊环境（生产库副本）的由 SUITE_NEEDS_DB 显式声明。
cd "$(dirname "$0")" || exit 1
PY=/opt/subs-bot/.venv/bin/python
[ -x "$PY" ] || PY=python3
fail=0
ran=0
# Defense in depth: even a legacy test that forgets DB isolation cannot write
# production settings or use the real Telegram token.
TEST_ROOT=$(mktemp -d /tmp/subs-suite-XXXXXX) || exit 1
trap 'rm -rf "$TEST_ROOT"' EXIT HUP INT TERM
# 加载生产 .env（ROUTE_PROXY / AD_RULE_PROXY 等），让回归贴近真实运行；
# 但强制覆盖 BOT_TOKEN，确保绝不使用真实 token 发消息。
if [ -f /opt/subs-bot/.env ]; then
  set -a; . /opt/subs-bot/.env 2>/dev/null; set +a
fi
export BOT_TOKEN=TEST:NO-SEND ALLOWED_USER_IDS=8599860611
export SUBSTORE_URL=http://127.0.0.1:18990
export BOT_ROOT=/opt/subs-bot

# 需要生产库副本才能跑的测试（它断言「迁移不丢原有订阅」，
# 空库永远 0 条，必假失败）。给它一份副本，绝不碰生产库本体。
SUITE_NEEDS_DB="test_health_db_flow.py"

# 自动发现：所有 test_*.py / verify_*.py，排除备份与私有工具
LIST=$(ls -1 test_*.py verify_*.py 2>/dev/null | grep -v '\.bak' | grep -v '^__')
[ -n "$LIST" ] || { echo "❌ 没找到任何测试文件"; exit 1; }

for t in $LIST; do
  ran=$((ran + 1))
  mkdir -p "$TEST_ROOT/$t"
  db="$TEST_ROOT/$t/test.db"
  case " $SUITE_NEEDS_DB " in
    *" $t "*)
      # 生产库副本（含真实订阅，只读用途；测试只动 UID 990000001）
      PROD_DB=/opt/subs-bot/data/subs.db
      if [ -f "$PROD_DB" ]; then
        cp "$PROD_DB" "$db" 2>/dev/null || { echo "── $t ── ❌ 无法复制生产库"; fail=1; continue; }
      else
        echo "── $t ── ⚠️ 生产库不存在，跳过"
        continue
      fi
      ;;
  esac
  out=$(DB_PATH="$db" DATA_DIR="$TEST_ROOT/$t" timeout 180 "$PY" "$t" 2>&1)
  rc=$?
  echo "── $t ──"
  echo "$out" | tail -2
  if [ "$rc" != "0" ]; then
    echo "   ❌ 退出码 $rc"
    echo "$out" | tail -20 | sed 's/^/   | /'
    fail=1
  fi
  echo
done
echo "共运行 $ran 个测试"
if [ "$fail" = "0" ]; then echo "✅ 全部通过"; else echo "❌ 存在失败项"; exit 1; fi
