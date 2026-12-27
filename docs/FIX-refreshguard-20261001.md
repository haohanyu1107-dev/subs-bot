# FIX-refreshguard-20261001 · Python bot 自动刷新双 bug 修复

> @haohan_chatBot（/opt/subs-bot）· 修复日期 2026-10-01
> 背景：核实「自动更新是否会测试不可用节点并剔除」时顺带发现的两个真 bug。

## 先回答核实结论（本次任务的正题）

**两个 bot 的自动更新都只刷元数据（流量/到期/标题），不测节点、不自动剔除。**

| | @haohan_subbot (Node) | @haohan_chatBot (Python) |
|---|---|---|
| 自动任务 | `autoFlowRefresh`（每小时） | `auto_refresh_loop`（每 60s 检查） |
| 干的事 | `fetchFlow`：流量/到期/标题 | `refresh_sub`：流量/到期/标题 |
| 测节点 | ❌ 不测 | ❌ 不测 |
| 自动剔除 | ❌ `AUTO_HEALTH_CHECK` 默认关闭（历史误删教训） | ❌ 自动路径无删除调用 |
| 手动测速 | `/speed` → 可导出存活 / 清理合集死节点 | `/ping`（仅测延迟，无清理功能） |

设计哲学：自动更新保守优先——失败保留旧值，宁留死节点不误删（历史事故教训）。

---

## BUG A：auto_refresh_summary 漏 await（功能从未成功运行）

### 症状
- `/auto` 开启后「变化提醒」（节点增删/改名通知）从不触发
- 生产库 `subscription_refresh.last_error` 记录：`'coroutine' object is not iterable`（2026-09-19 唯一一次运行即该错误，之后 11 天从未成功）

### 根因
`bot.py` L1271：`new_nodes = nodes_with_rules(user_id, refreshed)` 漏 `await` →
返回 coroutine 对象 → `_snapshot(new_nodes)` 里迭代 coroutine → `TypeError`。
`py_compile` 查不出这类错，只有运行时才炸。

### 修复
```python
new_nodes = await nodes_with_rules(user_id, refreshed)
```

---

## BUG B：抓取超时/异常时误清空订阅数据（危险）

### 症状
- 机场偶尔超时（很常见）→ 该订阅的**节点被写空**、流量/到期被清 None
- 触发条件：aiohttp 的 `TimeoutError` / `InvalidUrlClientError` 等异常的 `str(e)` 是**空字符串**

### 根因
`convert.py` `fetch_subscription` 异常分支返回 `str(e)`：
```python
except Exception as e:
    return [], {...}, str(e)   # ← TimeoutError 时 str(e) == ''
```
`bot.py` `refresh_sub` 用 `if err:` 判失败 → **空串判假** → 误走"成功"分支 →
`fields["nodes_json"] = json.dumps(nodes)`（nodes=[]）+ 流量/到期写 None。

### 实测复现
```
挂起服务器 1s 超时 → fetch_subscription err = ''
refresh_sub 后 → last_error = '' | nodes_json = [] | traffic_total = None
```

### 修复
```python
return [], {...}, str(e) or type(e).__name__
```
空串时回退成 `TimeoutError` 这类类型名 → `if err:` 正确判失败 → 走保留分支。

---

## 验证

| 项 | 红（修复前） | 绿（修复后） |
|---|---|---|
| `tests/test_refresh_guard.py`（5 用例：超时/空URL 的数据保留） | 0/5 | **5/5** |
| `tests/test_auto_refresh.py`（7 用例：auto 刷新/变化检测/调度） | 2/4 | **7/7** |
| `tests/verify_collect_dedup.py`（14 用例回归） | — | 14/14 |
| 部署前后生产快照（3 订阅 × 3 格式，逐字节 cmp） | — | **9/9 一致**（零影响） |
| VPS 重启后自动刷新循环 | — | 订阅全部刷新、0 错误日志 |

## 部署记录
- 备份：`bot.py.bak-before-refreshguard-20261001`（md5 `dc2f3624…`）· `convert.py.bak-before-refreshguard-20261001`（md5 `f27e8dc6…`）
- 新文件：bot.py sha256 `0f030be8…` · convert.py sha256 `d7be094a…`
- 流程：`_incoming` → sha256 校验 → py_compile → mv → `systemctl restart subs-bot` → active
- 回滚：`cp bot.py.bak-before-refreshguard-20261001 bot.py && cp convert.py.bak-before-refreshguard-20261001 convert.py && systemctl restart subs-bot`

## 教训
1. **py_compile 不够**：missing-await 是运行时错误，静态编译查不出。AST 扫描脚本
   （`scan_await2.py` 思路：收集 async 函数名 → 找没 await 的调用）应纳入常规检查。
2. **`str(e)` 可能为空**：aiohttp 的 TimeoutError / InvalidUrlClientError 的 str(e) == ''，
   用 `if err:` 判失败会漏。异常字符串必须保证非空（`str(e) or type(e).__name__`）。
3. **保守设计要保住**：refresh_sub 的"失败保留旧值"设计本身是对的，但被空错误串击穿了。
