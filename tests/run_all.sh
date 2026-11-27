#!/bin/sh
# Python bot（subs-bot）测试总入口
# 用法: sh tests/run_all.sh
# 2026-10-18 新建：此前 22 个测试没有任何 runner，坏掉也没人发现
# （8/22 不可用：模块导入失败、/tmp fixture 丢失、断言过期）。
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
for t in test_adblock.py test_auth_py.py test_autopurge.py test_auto_refresh.py \
         test_collect_dedup_refresh.py test_collect_probe.py test_dedup_names.py \
         test_json_meta.py test_layer3.py test_panel_cleanup.py test_refresh_guard.py test_sub_cache.py \
         test_repair.py test_routing2.py test_routing_py.py test_short_direct.py \
         test_short_e2e.py test_restore_metadata.py test_conversion_paths.py verify_ad_default.py verify_auth_e2e.py \
         verify_collect_dedup.py verify_default.py verify_route_btn.py; do
  [ -f "$t" ] || { echo "── $t ── ❌ 文件不存在"; fail=1; continue; }
  ran=$((ran + 1))
  mkdir -p "$TEST_ROOT/$t"
  out=$(DB_PATH="$TEST_ROOT/$t/test.db" DATA_DIR="$TEST_ROOT/$t" timeout 180 "$PY" "$t" 2>&1)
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
