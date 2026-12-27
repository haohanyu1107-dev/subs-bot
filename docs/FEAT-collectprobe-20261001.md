# FEAT-collectprobe-20261001 · 合集测速 + 死节点清理

> @haohan_chatBot（/opt/subs-bot）· 2026-10-01
> 用户需求：「Python bot 只有 /ping 测延迟，没有清理功能——加上」

## 功能说明

### 新增入口
1. **合集面板**：`/collect` 或底部键盘「🧩 单节点合集」→ 面板新增「📶 测速/清理」按钮
2. **订阅详情页**：合集的「📶 延迟测试」现在可用（修复前对合集返回空）
3. **/ping <编号>**：对合集订阅也可测

### 使用流程
```
用户粘贴节点 → 合集 → 点「📶 测速/清理」
  → 显示延迟报告（🟢存活 / 🔴失败）
  → 若有死节点 → 报告下方出现「🧹 清理死节点」按钮
  → 点击 → 死节点从合集删除，链接不变
```

### 技术实现
| 组件 | 说明 |
|---|---|
| `is_collect_sub(sub)` | 识别合集虚拟订阅（url == `collect://singlenodes`） |
| `nodes_for_probe(user_id, sub)` | 测速取节点统一入口：合集走 `collect_nodes`（temp_nodes），普通订阅走 `nodes_with_rules` |
| `_LAST_PROBE` 内存缓存 | `code → {dead, ts, total}`，15 分钟 TTL，供清理按钮复用 |
| `clean_collect_dead(user_id)` | 按 `server:port` 匹配删除死节点（新增 `db.delete_temp_by_id`） |
| `collect:probe` / `collect:clean` | 新回调（避免与既有 `sub:ping` 冲突） |

## 顺带修复的合集盲区（三层）

合集是虚拟订阅（`url=collect://singlenodes`，节点存 `temp_nodes` 表，`nodes_json` 恒空），
但多处代码不知道，导致一系列问题：

| # | 位置 | 修复前行为 | 修复 |
|---|---|---|---|
| 1 | `show_detail` | 点列表进详情 → `refresh_sub('collect://…')` 必失败 → 挂「⚠️ 刷新错误」 | 合集跳过刷新，节点走 `collect_nodes` |
| 2 | `sub:open` | 同上 | 同上 |
| 3 | `sub:refresh` | 点「刷新订阅」→ 必失败挂错误 | 提示「合集无需刷新」 |
| 4 | `sub:vn` | 浏览节点 → "未解析到节点" | 合集走 `collect_nodes` |
| 5 | `sub:ping` / `/ping` | 测速 → "没有可测试节点" | 合集走 `nodes_for_probe` |
| 6 | `sub:pick`（取链） | `nodes_of` 空 → 触发失败刷新 | 合集跳过刷新 |
| 7 | `sub:nodes`（导出） | 空列表 | 合集走 `nodes_for_probe` |
| 8 | `http_sub` 下载端点 | 合集 token 下载 → 空配置 | 合集走 `collect_nodes` |
| 9 | `render_sub_content` | 同上 | 同上 |
| 10 | 自动刷新循环 | 给合集做无意义元数据刷新（每次挂错误） | 跳过合集 |

## 验证

| 项 | 结果 |
|---|---|
| `tests/test_collect_probe.py`（19 用例：识别/取节点/缓存/清理/DB/盲区） | **19/19** |
| `tests/test_layer3.py`（6 用例：render/http_sub/回归） | **6/6** |
| 既有回归（collect_dedup 14 + refresh_guard 5 + auto_refresh 7） | **26/26** |
| 生产 E2E（真实网络：3 节点 → 测速 → 清理 2 死 → 剩 1） | **通过** |
| 红对照（旧版跑新测试） | `AttributeError: no attribute 'is_collect_sub'`（功能不存在，符合预期） |

## 部署记录
- 备份：`bot.py.bak-before-collectprobe-20261001`（patched2 状态另备 `bot.py.bak-before-collectprobe3-20261001`）· `db.py.bak-before-collectprobe-20261001`
- 新文件 sha256：bot.py `4330682472…` · db.py `d882bef587…`
- 流程：`_incoming` → sha256 → py_compile → mv → `systemctl restart subs-bot` → active
- 回滚：`cp bot.py.bak-before-collectprobe3-20261001 bot.py && cp db.py.bak-before-collectprobe-20261001 db.py && systemctl restart subs-bot`

## 设计说明
- **只清理合集死节点**：普通订阅的死节点由源站决定，本地删除会在下次刷新后复原（无意义），故不提供
- **清理靠测速结果**：不做独立的「全量探测」自动任务（保守设计，避免无意义流量消耗；与自动更新「不测不剔」的哲学一致）
- **链接不变**：合集短链指向 `/collect/<uid>/<kind>`，节点变化自动反映
