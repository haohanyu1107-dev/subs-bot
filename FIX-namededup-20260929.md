# FIX-namededup-20260929 · Python bot 渲染层名称唯一化缺口

> @haohan_chatBot（/opt/subs-bot）· 修复日期 2026-09-29

## 症状
- 单节点合集 / 聚合 / 单订阅中，「同名不同节点」（机场常见：两家都有「🇯🇵 日本 Oracle 01」）
  渲染为 sing-box 时产出**重复 outbound tag** → sing-box 内核 **FATAL 拒绝整份配置**：
  ```
  FATAL[0000] decode config: duplicate outbound/endpoint tag: 🇯🇵 日本 Oracle 01
  ```
- Surge/QX/Egern 同名节点产出歧义条目；Clash 侧因 `to_clash` 内部有一次兜底而**幸免**。

## 根因
`bot.py render_nodes()` 中，各格式渲染器对「名称唯一」的处理不一致：
| 渲染器 | 名称唯一化 |
|---|---|
| `to_clash` | ✅ 内部兜底 `dedup_names` |
| `to_base64_sub` | ➖ 不需要（保留原始 share 串） |
| `to_singbox` | ❌ 无 |
| `to_surge` | ❌ 无 |
| `to_qx` | ❌ 无 |
| `to_egern` | ❌ 无 |

而数据来源层（`add_nodes_to_collect` / `dedup_nodes`）**按连接身份去重、故意不含名称**——
「同名不同 server」是完全合法的两个节点，去重层不会动它们，名称冲突只能靠渲染层解决。
Node 版 9-28 修过同类问题（`uniqueSingboxTags`，见 SB KB C-12），Python 版漏修。

## 复现
```bash
cd /opt/subs-bot
.venv/bin/python -c "
import sys; sys.path.insert(0,'/opt/subs-bot'); import bot, json
nodes=[{'name':'同名节点','type':'vless','server':f's{i}.ex.com','port':443,'uuid':f'0000000{i}-0000-0000-0000-000000000000','network':'tcp'} for i in range(3)]
open('/tmp/t.json','w').write(bot.render_nodes(nodes,'singbox'))
"
/tmp/sing-box-1.12.9-linux-amd64/sing-box check -c /tmp/t.json   # → FATAL duplicate tag（修复前）
```

## 修复
`bot.py render_nodes()`：`sanitize_nodes` 之后、各渲染器分发之前，统一前置：
```python
nodes = dedup_names(nodes)
```
- 位置：`render_nodes` 内 `nodes = sanitize_nodes(nodes)` 与 `if kind in ("singbox", "sing-box"):` 之间
- 语义：重复名加 ` (2)`、` (3)`… 后缀（保留全部节点，不丢弃）——与 `mapped_nodes_for_user` 的输出口径一致
- 覆盖 `/sub/`、`/agg/`、`/collect/` 全部下载路径（它们共用 `render_nodes` 唯一入口）

## 验证
| 项 | 结果 |
|---|---|
| `tests/verify_collect_dedup.py`（新增 14 用例：入库/读取/渲染/内核级） | 修复前 8/14 → 修复后 **14/14** |
| sing-box check（同名×3） | 修复前 FATAL → 修复后 **通过** |
| 部署前后生产输出快照（3 订阅 × 3 格式，逐字节 cmp） | **9/9 一致**（零影响） |
| 生产模块模拟同名场景 + 1.12.9 内核 check | 通过，tags `(2)/(3)` 唯一 |
| 生产库节点重名扫描（9 订阅） | 0 组重名（缺口此前未被真实触发，属防线缺口） |

## 部署记录
- 备份：`/opt/subs-bot/bot.py.bak-before-dedupnames-20260929`（md5 `a3e429c7…`）
- 新文件 sha256：`5d034ae4b48860ce87fef60c9992788364ebb391ca0abf4736d0219157c2a5b7`
- 流程：`_incoming` → sha256 校验 → py_compile → mv → `systemctl restart subs-bot` → active
- 回滚：`cp bot.py.bak-before-dedupnames-20260929 bot.py && systemctl restart subs-bot`

## 三层去重链（本次一并核实，供文档化）
1. **入库层** `add_nodes_to_collect`：`node_identity` 连接身份去重（换名/参数乱序/花名均判重）
2. **DB 层** `add_temp`：同 URL 二次写入返回 False
3. **渲染层** `render_nodes` → `dedup_names`：名称唯一化（本次修复的缺口）

## 教训
- 「名称唯一化」是跨 bot、跨格式的共性问题：**任何渲染器都必须过 `dedup_names`**，新增格式时同步检查。
- 去重层与命名层职责不同：身份去重**不会**处理同名不同节点，别指望它兜名称。
