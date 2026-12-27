# @haohan_chatBot（Python / /opt/subs-bot）代码核验与修复

- 核验对象：`/opt/subs-bot`（systemd `subs-bot.service`，`/opt/subs-bot/.venv/bin/python bot.py`，HTTP 8787，@haohan_chatBot）
- 时间：2026-11-26
- 方法：生产机直连读码 + `pyflakes`/`py_compile` 静态检查 + 生产库只读查询 + `tests/run_all.sh` 全量回归 + 改后线上复测
- 前置事实：部署版 `bot.py` 7,515 行、`convert.py` 2,917、`probe_ext.py` 785、`routing_ext.py` 1,087、`db.py` 959，模块合计约 17.4k 行；Python 3.13.15；生产库 `data/subs.db` 5.1 MB（52 条订阅 / 130 条短链 / 46 条回收站 / 4 个授权用户）

## 一、结论

**能跑、功能完整，工程卫生比 Node 端好，但存在三类真问题：一处凭据泄漏、一处每小时必犯的预热失败、一批历史死代码与过期测试。**

评分（10 分制）：

| 维度 | 分 | 说明 |
|---|---|---|
| 可运行 / 功能完整 | 8.5 | 两个 systemd 单元均 active、`NRestarts=0`，订阅/渲染/短链/授权/分流/去广告功能齐 |
| 模块划分 | 8.0 | 按职责切分干净（bot/convert/db/probe_*/routing_ext/adblock_ext…），`bot ∩ convert`、`bot ∩ db` 无同名函数，裸 SQL 只在 `db.py` 与一次性脚本里 |
| 静态洁净度 | 7.5 → 9.0（本次清理后） | 原 41 条 pyflakes（含 2 处重复定义、1 处同名遮蔽），清理后剩 5 条未用局部变量 |
| 逻辑清晰度 | 5.5 | `_on_callback_impl` 1,366 行、`handle_text` 533 行；44 条命令注册在三处；`context.user_data['await']` + 40 条手抄文案做状态机 |
| 安全卫生 | 6.5 → 8.0（本次修复后） | journal 里明文 bot token（已修）；聚合预热每周期 403（已修）；限速/UA/IP 守卫实现完整但默认关，线上靠 nginx |
| 运维工程化 | 6.0 → 8.0（本次整理后） | 229 个 `.bak` / 287 MB、9 个一次性脚本混在生产目录（已归档）；git 有仓库但 push URL 被改成 `DISABLE-PUSH-20261004` |

与 Node 端的对比：Python 端「拆得开」，Node 端「全在一个文件」；但 Python 端「一个函数扛一整层」，Node 端至少有明确的分段注释。两边的共同病根是**同一份业务语义在多处各写一遍**（Node 是 4 套占位节点规则，Python 是命令与文案三处注册）。

## 二、本次修复（已上线）

| # | 问题 | 证据 | 改法 | 验证 |
|---|---|---|---|---|
| P-1 | **journal 明文泄漏 bot token** | `journalctl -u subs-bot` 里每分钟一条 `POST https://api.telegram.org/bot8988669776:AAE6…/getUpdates "HTTP/1.1 200 OK"` —— httpx 在 INFO 级别打印完整 URL，任何能读 journal 的账号都能拿到 token 并接管 bot | `logging.basicConfig` 之后加 `logging.getLogger("httpx"/"httpcore").setLevel(WARNING)`，只保留业务日志 | 重启后 `journalctl --since 20:27:15 \| grep -c "api.telegram.org/bot"` = **0** |
| P-2 | **聚合缓存每小时预热失败 403** | `聚合缓存预热失败: user=… kind=uri status=403` + 紧跟一条 `GET /agg/<token>/uri 403 "Python/3.13 aiohttp/3.14.5"`：`_refresh_agg_cache()` 请求自己的 `/agg/`，UA 是 aiohttp，被自己的 UA 白名单拦掉 → 缓存永远热不起来，用户每次点聚合都走冷构建 | `guard_ext.gate()` 最前面加 loopback 放行：`X-Aggregate-Warm: 1` 且 `request.remote in ("127.0.0.1","::1")` 直接 `return None` | 服务重启后 5 分钟窗口内 `预热失败` 计数 **0**，`tests/run_all.sh` 23/23 通过 |
| P-3 | `probe_ext.py` 里 `build_probe_config` 定义两遍 | `pyflakes: probe_ext.py:563 redefinition of unused 'build_probe_config' from line 281` —— 281 行那版（两参数，吃 `proxies_yaml`）整段 25 行是死代码，且**两参调用会 TypeError**，只是当前调用点恰好传单参才没炸 | 用 `ast` 定位第一版 `lineno..end_lineno` 整段删除 | `py_compile` 通过；探测相关测试全绿 |
| P-4 | `convert.py` 函数内 `import socket` 遮蔽模块级导入 | `pyflakes: convert.py:1102 redefinition of unused 'socket' from line 8` | 删除函数内 `import socket`（模块级已有） | `py_compile` 通过 |
| P-5 | 3 个死函数 | `total_display`(755)、`_collect_placeholder`(3133)、`cn_submit`(3253) 全仓仅定义处 1 次引用（`grep -rn` 排除 `.bak` 后） | 用 `ast` 按 `end_lineno` 整段删除 | 编译通过、23/23 测试通过 |
| P-6 | 22 行无占位符的 `f"..."` | pyflakes 报 4 条（2652/3798/3858/3884），实际多行拼接里还有 18 条 | 去掉多余 `f` 前缀（对无 `{}` 的字面量是 no-op） | 编译通过、测试通过 |
| P-7 | ~20 条未用导入 | `datetime.timezone`、`convert.format_bytes_gb`、`yaml as _yaml`、`shutil`/`yaml`/`textwrap`(probe_ext)、`re`(adblock_ext)、`aiohttp`(cnretest_ext)、`time`/`json`(compat_ext)、`urlparse`(subs_features) | 逐条删除（保留 `telegram` 侧被 `__all__`/字符串引用的） | pyflakes 从 41 条降到 5 条（剩余为未用局部变量） |
| P-8 | 生产目录 229 个 `.bak` + `versions/` + `tests.bak-*`（287 MB） | `ls *.bak* \| wc -l` = 229；`.bak/`、`versions/` 各存整份旧 bot | 打成一个 `archive/legacy-20261126.tgz`（8.6 MB）后删除原件；`.gitignore` 增 `archive/`、`*.log`、`__pycache__/`、`.venv/`、`data/` | 目录体积 287 MB → 261 MB（其余为 `data/` 里的生产库与历史库备份） |
| P-9 | 9 个一次性脚本混在生产目录 | `patch_delfailed_align/patch_exitprobe/patch_probe_image/patch_probe_page/patch_probe_page2/patch_probe_rich`（原地改 `bot.py`，无人 import）、`subcheck_tmp.py`（直连生产 `subs.db`）、`bot.py.sec02-*`/`db.py.sec02-*` | 移入 `archive/oneoff/` | 目录只剩运行所需模块 |
| P-10 | 两个测试失效，导致「23 个测试永远有一项红」 | ① `test_routing2.py` 断言「注入分流后内容必须变化」，但 2026-11-14 起 `render_nodes` 默认就注入规则 → 断言永不成立；② `test_panel_cleanup.py` 同一文件第 7 行把「延迟测试」列为**应保留**按钮，第 70 行又断言它**必须移除**，自相矛盾 | ① 改成校验真正的不变量：注入幂等、`off` 不动、`routed != body` 或已注入；② 按生产事实（键盘确有 `📶 延迟测试`）改为「键盘保留，内联面板不重复」 | `test_routing2.py` 10 断言通过；`test_panel_cleanup.py` 35 通过 / 0 失败；全量 **23/23 通过** |
| P-11 | 部署版与 git HEAD 脱节（21 个文件、+9129/−5355 行未提交） | `git diff --stat` | 以当前生产代码为基线提交：`01bc98b chore: drop dead funcs/duplicate defs/unused imports; silence httpx token-in-URL logs; fix stale routing & panel tests`、`a49ae1d fix: loopback aggregate warm bypasses UA guard` | `git log --oneline` 有基线；改动可回滚 |

### 回滚

```bash
cd /opt/subs-bot
# 代码回滚（本次改动全部在 bot.py / probe_ext.py / convert.py / adblock_ext.py /
# cnretest_ext.py / compat_ext.py / subs_features.py / guard_ext.py / tests/）
git checkout 04c215e -- .          # 回到本次修复前的提交
systemctl restart subs-bot
# 历史备份仍在 archive/legacy-20261126.tgz（含全部 .bak 与 versions/）
```

数据库未做任何结构变更，回滚无数据风险。

## 三、核验发现但本次未改（按优先级）

| 级别 | 问题 | 证据 / 影响 | 建议 |
|---|---|---|---|
| P1 | `_on_callback_impl` **1,366 行**（bot.py:4476-5841），内部 58 个 `data.startswith` + 172 个 `if/elif`、44 个前缀族，只有 5 处 `allowed/deny` 检查 | 任何回调改动都要在这 1,366 行里找锚点；新增回调极易漏鉴权 | 按 44 个前缀拆成 `callbacks/<prefix>.py`，用 `{prefix: handler}` 注册表分发，鉴权放到分发器入口统一做 |
| P1 | `handle_text` 533 行 + `context.user_data['await']` 状态机 + 约 40 条手抄 `menu_texts` | 菜单文案改一个字，状态机就静默失效（Node 端已用单一 `COMMANDS` 表消除同类问题） | 抽出 `MENU_TEXTS = {文本: handler}`，与 `MAIN_KB` 同源生成；状态机改成显式枚举 |
| P1 | 命令面三处注册：`MAIN_KB` 文案、`setMyCommands`（启动日志「44 条」）、`compat_ext` 的 11 条补齐命令 | 新增/改名命令要改三处，漏一处就是「菜单里有、点了没反应」 | 照 Node 端做法建 `COMMANDS` 表（cmd/描述/别名/MENU 文本），`setMyCommands` 与 `MENU_TEXTS` 都由它生成 |
| P2 | `db.py` 47 处 `async with self.connection()`，每个方法新建 aiosqlite 连接（每连接一线程） | 高并发回调下线程/连接抖动，WAL 下写锁竞争 | 改成单连接 + `asyncio.Lock`，或至少连接池 |
| P2 | 无单飞控制：`refresh_sub()`（1135-1185）与 `auto_refresh_loop`（7300-7379，limit=30、60s 一轮）可并发拉同一订阅 | 同一订阅被两次并发刷新时后写覆盖、流量统计翻倍 | 按 `sub_id` 加 `asyncio.Lock` 字典 |
| P2 | 历史库备份仍在 `data/`（`subs.db.bak-dedup-0912-1922` 87 MB 等） | 磁盘占用，且与生产库同目录，误用风险 | 迁到 `archive/db/`，只留最近 2 份 |
| P3 | `git push` 被改成 `DISABLE-PUSH-20261004` | 有仓库但推不出去，等于只有本地历史 | 换回正常 remote 或加独立备份远端 |
| P3 | 限速/UA/IP 守卫代码完整但默认关，线上靠 nginx 60r/m、10r/m | 与 Node 端同款设计，属有意选择 | 若换机器/换 nginx 配置需同步记到 KB |

### 观察到但判定为外部行为（不改）

- journal 里每分钟左右两条 `GET /sub/<15位code>/clash 404 "clash.meta"`：30 分钟内 12 条。核查 `subscriptions` 表 52 条 URL，无一条指向 bot 自己的 `/sub/`（`selfref: 0`），`short_links` 130 条、`deleted_subs` 46 条 —— 这是**客户端仍在轮询已删除的短链**，bot 返回 404 是正确行为，不是缺陷。
- 服务内存：Python 进程 RSS 114 MB（systemd `MemoryCurrent`），机器总内存 1.97 GB，同时跑 Node 端 150-230 MB，属正常区间。

## 四、复现命令

```bash
# 静态检查（venv 内已装 pyflakes）
cd /opt/subs-bot && .venv/bin/python -m pyflakes bot.py *.py | grep -v "imported but unused"
# 回归
cd /opt/subs-bot && sh tests/run_all.sh          # 期望：共运行 23 个测试 / ✅ 全部通过
# token 不再进日志
journalctl -u subs-bot --since "-10min" | grep -c "api.telegram.org/bot"     # 期望 0
# 预热不再 403
journalctl -u subs-bot --since "-30min" | grep -c "聚合缓存预热失败"          # 期望 0
```

## 五、与 Node 端（@haohan_subbot）的处置对照

| 项目 | Node（bot.mjs） | Python（bot.py） |
|---|---|---|
| 版本控制 | 原无 git → 已 `git init` + 3 次提交，`.git` 844 KB | 原有 git 但 HEAD 落后工作区 21 文件 → 已提交基线 |
| 备份治理 | 292 个 snapshot/422 MB、4,979 行 `versions-bot.mjs` → 归档 `archive/oneoff/` | 229 个 `.bak`/287 MB → `archive/legacy-20261126.tgz`（8.6 MB） |
| 回归入口 | `run_all.sh` 31 个名字 20 个不存在、无 pipefail 恒成功 → 新增 `tests/run_all.mjs`，**32/32** | runner 本身合格，2 个过期用例 → **23/23** |
| 重复定义 | 4 套占位节点正则 → 统一 `classifyNode()` | `build_probe_config` 双定义 → 删死版本 |
| 命令面 | 三处注册 → 单一 `COMMANDS` 表 + 启动一致性校验 | 三处注册，**未做**（P1） |
| 热路径 | DB 15.9 MB / flush 839 ms → 正文外置 + fdatasync，1.6 MB / 90-160 ms | 未见同类写放大（SQLite 5.1 MB，按行更新） |
| 凭据卫生 | 无 token 入日志问题 | **token 明文进 journal → 已修** |
| 崩溃兜底 | 无 → 已加 `unhandledRejection`/`uncaughtException` + flush | PTB 自带轮询重试，无需同款 |

---

## 六、2026-11-27 续修（P1/P2 收敛）

期间仓库被继续重构过（`c1ff824`…`1dbf1bc`：`subs_format/short/share/auto/route/guard/admin/list` 七个模块，bot.py 7515 → 5806 行，`_on_callback_impl` 1366 → 920 行）。本轮在这个新结构上继续修，不改别人正在拆的文件。

### 6.1 修复一：`refresh_sub` 单飞（对应上表 P2 第 2 条）

- **问题**：后台 `auto_refresh_loop` 与用户点「🔄 刷新」/详情页自动重读可同时刷新同一条订阅 → 两次源站抓取、两次写库，机场限速更容易触发，`fail_streak` 也会被重复累加。
- **改法**（`bot.py`）：
  - 原函数改名 `_refresh_sub_impl`；
  - 新增 `_REFRESH_INFLIGHT: dict[(user_id, sub_id, rename), asyncio.Task]`；
  - `refresh_sub()` 命中在途 Task 就 `await asyncio.shield(task)` 复用结果，否则建 Task 并登记；
  - `add_done_callback(_settle)` 里**先摘除再取异常**，避免所有调用方被取消时出现 `Task exception was never retrieved`；
  - 带 `fetch_result` 的调用（`add_verified_subscription` 已提前抓过）**不参与单飞**，防止拿到别人的抓取结果。
- **测试**：`tests/test_refresh_singleflight.py`，8 断言 —— 并发 5 次只抓 1 次源站、5 个调用方同一条订阅/同一份结果、结束后再调用会重新抓、`fetch_result` 直通不请求、源站异常时两个调用方都收到异常。

### 6.2 修复二：菜单文案与键盘同源 + 启动漂移守卫（对应上表 P1 第 2 条）

- **问题**：`handle_text` 里 51 条 `menu_texts` 是手抄的，`MAIN_KB` 14 个按钮靠人工同步；改个按钮文案就静默失效 —— 点按钮落进「等待输入」状态机，被当成订阅链接。
- **改法**：
  - `keyboard_menu_texts()` 摊平 `MAIN_KB`，同时收「去 emoji 前缀」变体（`📦 订阅列表` → `订阅列表`）；
  - `MENU_TEXT_EXTRA` 保留非按钮别名（导出、合集、订阅锁、lock…）；
  - `MENU_TEXTS = keyboard_menu_texts() | MENU_TEXT_EXTRA`，`handle_text` 直接用；
  - 新增 `menu_texts_missing()`，启动注册命令时校验并在漂移时 `logging.error("菜单按钮漂移（handle_text 未收录）: ...")`。
- **测试**：`tests/test_menu_texts.py`，6 断言（按钮全覆盖、变体收录、无漏项、别名保留、订阅链接不误判）。

### 6.3 验证与部署

| 项目 | 结果 |
|---|---|
| 回归 | `sh tests/run_all.sh` → **共运行 34 个测试，全部通过**（新增 2 个） |
| 提交 | `83e3357 fix: single-flight refresh_sub ...`、`210a515 fix: derive handle_text menu texts from MAIN_KB + startup drift guard` |
| 部署 | `systemctl restart subs-bot` → active，MainPID 511383，`bot.py` md5 `c58f111ab193e9e2dae59cfad80edf64`（5,860 行） |
| 启动日志 | 无 `菜单按钮漂移` / `Traceback`；应用 `Application started` 正常 |
| 回滚 | `git reset --hard 1dbf1bc && systemctl restart subs-bot`（两处改动互不依赖，也可只回滚单个提交） |

### 6.4 仍未做（需要与正在拆模块的人协调或在窗口期做）

1. **命令面三处注册合并**（P1）：`MAIN_KB` 文案、`setMyCommands`（44 条）、`compat_ext`（11 条补齐命令）→ 单一 `COMMANDS` 表。现在 `_on_callback_impl` 还在被持续拆分，动命令表会撞车。
2. **`db.py` 47 处每方法新连接**（P2）：改成单连接会与 `db.py:398` 的 `BEGIN IMMEDIATE` 显式事务互斥 —— 需要先给「整段事务」加锁再换连接模型，不能只换 `connection()`。
3. `data/` 里 87 MB 历史库备份（迁 `archive/db/`，只留最近 2 份）。
4. `git push` 仍是 `DISABLE-PUSH-20261004`，只有本地历史。

---

## 7. 2026-11-27 第二轮：/list 报错、命令漂移、连接池、备份归档

### 7.1 `/list` 与「📦 订阅列表」返回「⚠️ 操作失败」

- **现象**：用户截图，22:11 起 `/list`、点「📦 订阅列表」都回「操作失败，请稍后重试」，`/start` 正常。
- **根因**：`bot.py` 被拆成 `subs_list.py` / `subs_admin.py` 等模块时，搬迁函数但没搬 import。`subs_list.py` 只留了一句「惰性回 bot 取」的注释，实际裸调 `eff_used` / `eff_total` / `hum_gb` / `MANUAL_UNLIMITED` / `format_expire` / `remain_text` / `urlparse` / `time` 等 19 个符号：
  - `NameError: name 'eff_used' is not defined` @ `subs_list.py:406 detail_text`
  - `NameError: name 'eff_total' is not defined` @ `subs_list.py:506 list_keyboard`
  - 触发链 `handle_text → cmd_list → render_list → list_keyboard`，以及 `on_callback → _on_callback_impl → detail_text`。
  - 另有一处 `subs_admin.py` 的 `upd:run` 分支调用 `run_update_all(update, context)`，但 `handle()` 形参里没有 `update` → `NameError`。
- **改法**：
  - `subs_list.py` 补 `import time`、`from urllib.parse import urlparse`、`from subs_format import (...)` 15 个符号、`from convert import format_expire, is_unlimited_total, remain_text`；
  - 真正只存在于 `bot.py` 的 `nodes_of` / `error_evidence_line` 走模块自带的 `_parent(...)`，不复制实现；
  - `subs_admin.py` 的 `upd:run` 用 `SimpleNamespace(effective_user/effective_message/callback_query/effective_chat)` 垫片。
- **测试**：新增 `tests/test_list_render_smoke.py`（11 断言，直接调 `render_list / list_keyboard / detail_text / eff_total / eff_used / hum_gb`）。顺带确认三条产品事实：列表只渲染表头、订阅行在 inline keyboard 里；库里流量单位是 **GB**；`manual_total=-1` 是「不限量」哨兵。
- **部署**：`35/35` 通过 → 重启 → PID 514156（19:47:10）→ 无 `NameError`。

### 7.2 `data/` 备份归档

`data/` 里 15 份历史库（含 87 MB 的 `subs.db.bak-dedup-0912-1922`）。按 mtime 保留最近 2 份在 `data/`，其余 12 份移入 `archive/db/`：

| 项目 | 前 | 后 |
|---|---|---|
| `data/` | 153 MB | **31 MB**（`subs.db` + `probe-img/` + 2 份最新备份） |
| `archive/db/` | — | 122 MB / 12 份 |

### 7.3 命令表自检：抓出三条「点了没反应」的死命令

- **问题**：☰ 菜单（`BOT_COMMANDS`，44 条）、`register_commands` 的 handler、`compat_ext` 的 11 条补齐命令，三处各写一份，从来没人对账。
- **改法**：新增 `check_command_table(app)`（遍历 `app.handlers` 收 `handler.commands` 与菜单对账，`nf/exit/badnodes` 为内部命令豁免），在 `amain()` 里紧跟 `register_commands(app)` 调用；缺失 `log.error("命令菜单漂移：… 点了没反应")`，多余 `log.info`。
- **首跑结果**：`['agg', 'find', 'probe']` 三条在菜单里但**没有 handler**，用户点了永远没反应。补 `CommandHandler("agg", cmd_export)`、`("find", cmd_search)`、`("probe", cmd_exit)`（描述里本来就写着「同 /export」「同 /s」「同 /exit」）。
- **测试**：`tests/test_command_table.py`（5 断言：无重复 / 名字合法 / 描述 ≤256 / 无死命令 / help 提到都在表里）。

### 7.4 `db.py` 连接池：47 处「每方法新建连接」→ 有界池（含一次真实卡死）

- **做法**：`POOL_SIZE=4`，`connection()` 语义不变（独占借用，同一时刻一条连接只借给一个协程），`_acquire/_release/close`；归还时若 `db.in_transaction` 先 `rollback`，回滚不掉就关掉；池满新建、用完关闭。这样既减少了 47 个调用点的 connect/close 开销，又不会把 `db.py:398` 的 `BEGIN IMMEDIATE` 显式事务串到一起。
- **踩到的坑（值得记）**：池化后连接常驻 → aiosqlite 的工作线程是非 daemon → CPython 退出时 `threading._shutdown()` 先 join 线程、**之后**才跑 `atexit`。表现是测试打印完总结后不退出，被 180 s 超时杀掉（`test_collect_probe.py`：`real 3m20s / user 0.6s`），整套 `run_all.sh` 从 55 秒变成 13 分钟挂死。
  - 试过 ①`atexit` 里塞停止哨兵 —— 无效（join 在 atexit 之前）；
  - 试过 ②`start()` 之后设 `_thread.daemon=True` —— 抛 `cannot set daemon status of active thread`；
  - 最终 ③绕开 `aiosqlite.connect()`，按上游等价写法 `Connection(partial(sqlite3.connect, path), 64)` 自己建、**先设 daemon 再 await**。退出耗时从 `20.0s(timeout)` → **0.19s**。
- **实测**：`test_collect_probe.py` 200 s 超时 → **1.1 s**；整套 `run_all.sh` **37/37，55 s**；生产进程线程数 **3**、RSS **99 MB**（改前 6–8 线程 / 114 MB）。

### 7.5 验证与部署

| 项目 | 结果 |
|---|---|
| 回归 | `sh tests/run_all.sh` → **共运行 37 个测试，全部通过（55 s）** |
| 新增测试 | `test_list_render_smoke.py`(11) / `test_command_table.py`(5) / `test_db_pool.py`(6) |
| 提交 | `fc890de fix(list): restore symbols lost in module split`、`c23e5c1 perf(db): bounded connection pool (daemon worker threads) + command-table drift check` |
| 部署 | `systemctl restart subs-bot` → active，MainPID 521802 |
| 生产渲染 | 用生产库副本跑 `render_list(8599860611, 0)` → 10 行键盘 / 52 条订阅，无 NameError |
| 进程指标 | 线程 3、RSS 99 MB、`/health` `{"ok": true}` |
| 备份 | `git bundle create archive/repo-20261127.bundle --all`（490 KB，含全部提交） |

### 7.6 仍未做

1. **`_on_callback_impl` 920 行 / `handle_text` 仍偏大**：继续拆成 router 表（正在被别人改，需协调窗口）。
2. **`git push`**：仍指向 `DISABLE-PUSH-20261004`（不硬开远端，先用 `git bundle` 落 archive；要开需先确认远端仓库可见性与 token）。
3. **`probe-img` 目录**：`/opt/subs-bot/data/probe-img` 16 MB 无 TTL 清理（建议按 7 天滚动删除）。
4. Python 端 `httpx.ReadError` 偶发：PTB 自带轮询重试能自愈，未加自定义重试。

---

## 八、第二轮深度核验与加固（2026-11-27 晚）

用户要求「不要遗留问题，直接处理掉」。这轮没有再问「要不要改」，而是把两个只读审查子智能体的结论（bot.py 侧 12 项 + 模块侧 13 项）逐条落地。全部改动都有回归测试，且**先跑绿再上线**。

### 8.1 安全与鉴权

| # | 问题 | 改法 | 验证 |
|---|---|---|---|
| S-1 | `ALLOWED_USER_IDS` 为空时 `allowed()`/`is_admin()` 恒 True —— 漏配一次环境变量，全互联网可用 | 拆出 `ADMIN_IDS`；`allowed()` 改 fail-closed（`uid in ADMIN_IDS or uid in APPROVED_IDS`）；`amain()` 在两个名单都空时直接 `RuntimeError` 拒绝启动 | `test_hardening_py.py` 7 项；`test_auth_py.py` 54 项 |
| S-2 | `compat_ext` 三个 `group=-1` 回调（sort/share/del）跑在 `deny()` 之前，绕过鉴权；`cb_sort` 还把 `effective_chat.id` 当 user_id 落库（群聊污染配置） | 三者首行 `if await B.deny(update): return`；`cb_sort` 改 `effective_user.id` | `test_short_e2e.py` 16 项 |
| S-3 | `share:{code}` 分支排在 deny 之前，未授权账号拿到分享码就能领完整订阅 URL | `subs_share.handle` 的 `share:c:` 首部补 `allowed(user_id)` 校验 | 同上 |
| S-4 | `/p/{code}` 用 `py{订阅id}`，可枚举全量探测页 | 改 `"p" + secrets.token_urlsafe(9)`（72 bit），响应带 `cache-control: no-store` | 代码审查 + 线上 404 行为 |
| S-5 | `sub:exittext:` 缺归属校验（同族 `sub:exit:` 有） | sid>0 查 `store.get_sub(user_id, sid)`；sid==0 只认自己的 `collect://` | `test_hardening_py.py` |

### 8.2 一致性与状态机

| # | 问题 | 改法 |
|---|---|---|
| L-1 | `await` 状态无 TTL，导航回调也不清 → 用户点开订阅再返回，随手发的文本被当成流量值 | 新增 `AWAIT_TTL=300`、`set_await/clear_await/take_await`；11 处写入全改；导航回调（list:home/list:page/sub:open/sub:back/sub:exit/collect:home）统一清理 |
| L-2 | 排序两套来源：`/i` 只写 `user_data`，列表读 DB → `/i` 永远无效 | `/i` 同时写 `store.set_feature_setting(uid,"sort_mode",…)`，读侧保持 DB 单一来源 |
| L-3 | `claim_share` 读-改-写无事务：连点两次能超领，`UNIQUE` 冲突把 `IntegrityError` 冒到全局 | `BEGIN IMMEDIATE` + `UPDATE … WHERE claimed_count < max_views` 条件扣减 + 捕 `IntegrityError` 回滚 |
| L-4 | 周更 `send_message` 裸调用：一个用户 Forbidden 就中断整批，且不写 `completed_at`（下周继续撞同一个人） | `gather(..., return_exceptions=True)`；发送包 try/except；`finally` 无条件推进时间戳 |

### 8.3 性能与事件循环

| # | 问题 | 改法 | 实测 |
|---|---|---|---|
| P-1 | `http_sub`/`http_agg`/`http_collect` 在协程里直接跑 `render_nodes + apply_route + apply_ad`（1295 节点约 220 ms，刷一次格式矩阵占循环约 2 s） | 抽 `_render_and_inject`/`_inject_only`，三处改 `asyncio.to_thread` | 规则顺序不变（分流先、去广告后），输出字节一致 |
| P-2 | 连接池「池空即新建」，并发 N 就开 N 条（名义 4 实为无界） | `connection()` 外层 `asyncio.Semaphore(POOL_SIZE)`；`_acquire` 取连接先 `SELECT 1` 验活 | 并发 10 路实测峰值 4、只建 4 条 |
| P-3 | `render_probe_images` 同步跑 5 页 PNG（最坏 100 s） | 调用点改 `asyncio.to_thread` | — |
| P-4 | `probe_ext` 的 `pkill` 是同步 `subprocess.run`（最长 3 s） | 改 `asyncio.to_thread(subprocess.run, …)` | — |
| P-5 | `cnretest_ext` 用 `create_subprocess_shell` 拼队列返回的 `job_id`（外部数据进 shell） | 改 `create_subprocess_exec(*argv)` | `test_cn_*` 全绿 |
| P-6 | 预热任务 `create_task` 不保引用（可能被 GC）、每次预热新建 `ClientSession` | `_BACKGROUND_TASKS` 持引用 + `shared_http()` 复用连接池 | — |
| P-7 | 内网闸门在 async 里做同步 DoH + `getaddrinfo`（`run_update_all` 串行时 bot 数秒到数分钟无响应） | 拆 `_public_resolve_sync` + `async guard_url_async`（to_thread + wait_for），两处调用点 await | 拒绝 loopback/私网/元数据地址 6 项 |
| P-8 | `probe-img` 只增不减（16 MB） | `_prune_img_dir`：7 天 TTL + 最多 200 张 | — |

### 8.4 生命周期

| # | 问题 | 改法 |
|---|---|---|
| L-5 | `app.updater.stop()` 缩进在 `if warm_task is not None:` 里，正常路径根本不停轮询；`store.close()` 从没调用过；无信号处理，SIGTERM 直接打断 finally | 信号 → `stop_event`；`await stop_event.wait()` 替代 `while True: sleep(3600)`；`updater.stop()` 移出 if；finally 补 `store.close()` |
| L-6 | 启动阶段 `start_polling` 裸奔：一次 `ConnectError` 就把进程打死（20:58:18 线上实况，systemd 拉起后重撞） | 纳入 `_startup_retry`（网络类退避重试，401/409 等 API 错误立刻抛） |
| L-7 | 重试判据不能用 `isinstance(exc, NetworkError)`：**这个 PTB 版本的继承链是反的** —— 实测 `BadRequest < NetworkError < TelegramError`，于是参数错、409 冲突全被当成网络抖动，白等 30 秒才报一个本该立刻报的错 | 改沿 MRO 比类名的 API 错误名单（`BadRequest/Forbidden/InvalidToken/RetryAfter/Conflict/ChatMigrated/PassportDecryptionError/EndPointNotFound`），与继承关系无关；`asyncio.CancelledError` 永不吞 |

### 8.5 验证与部署

| 项目 | 结果 |
|---|---|
| 静态检查 | `pyflakes` 生产模块 0 条（唯一保留 `aggregate_platform_picker`，是给 `subs_admin` 动态取的刻意再导出）；`tests/` 与 `tests/tests_routing/` 11 处未用 import 也已清掉 |
| 回归 | **45 个测试文件全部通过**（新增 `test_hardening_py.py` 27 断言、`test_startup_retry.py` 12 项、`test_menu_dispatch.py` 38 项、`test_keyboard_payloads.py` 5 项） |
| 实机冒烟 | 生产库副本：`render_list` → 10 行键盘 / 52 条订阅；`detail_text`、`list_keyboard` 均正常 |
| 线上 | `systemctl restart` 日志出现「收到停机信号，开始优雅退出…」；重启后 `Application started`、`授权名单已加载：1 人（管理员 1 人）`、`/health {"ok": true}`、`NRestarts=0`、重启后 ERROR/Traceback 计数 **0** |
| 端到端 | 真 token 探针 `tests/probe_telegram_e2e.py`：`getMe → @haohan_chatBot` → `sendMessage`（message_id=2505）→ `deleteMessage` 成功，会话不留痕。这条证明 20:58 那次 `httpx.ConnectError` 是本机到 `api.telegram.org` 的瞬时抖动，不是配置错误 |
| 数据 | 无 schema 变更，回滚只需 `git checkout <上一个提交> -- .` + restart |

### 8.6 测试门禁矩阵（这次故障换来的四道防线）

| 门禁 | 文件 | 断言数 | 拦什么 |
|---|---|---|---|
| 名字解析 | `tests/test_static_names.py` + `audit_names.py` | 13 | 「模块拆分漏 import」这类 NameError。零依赖 AST 作用域分析，比 pyflakes 干净（不被 star-import 噪音淹没）；自测用 `eff_used` 验证真能抓到、不误报 |
| 回调巡检 | `tests/test_callback_sweep.py` | 43 | 键盘上真实会发出的 `callback_data` 逐个点：不抛异常 / 有用户可见动作 / 文案不含「操作失败」；另做「静态按钮必须被覆盖」的漂移检查 |
| 键盘分发 | `tests/test_menu_dispatch.py` | 38 | 用户截图走的那条路（底部键盘 → `handle_text`）。40 个文案全点，出网的 2 个显式 SKIP 并注明归属 |
| 键盘 payload | `tests/test_keyboard_payloads.py` | 5 | `callback_data` ≤ 64 字节（超了 Telegram 整条拒绝 → 用户看到「操作失败」）。实测 141 个按钮最长 32B |
| 模块依赖 | `tests/test_module_deps.py` | 21 | 六个拆分模块的 `REQUIRES_BOT` 契约：源码里新借用 `_b.NAME` 却不声明就红，启动时 `_verify_module_deps` 再兜一次 |
| 错误可观测 | `tests/test_error_code.py` | 15 | `on_error` 生成稳定错误码 `E-XXXXXX`（crc32，重启不变），用户提示带码、管理员首条推送（同码 600s 去重、进程内上限 30 条） |

### 8.7 仍未做（明确留下，不再假装完美）

1. **`_on_callback_impl` 920 行**：拆 router 表属于大改，需要单独窗口 + 全量回归；当前有 45 个测试兜底，可以安全改，但不应塞进这轮。
2. **`git push` 仍是 `DISABLE-PUSH-20261004`**：远端仓库可见性/凭据没确认，先用 `archive/repo-*.bundle` 落地全量历史。
3. **测试对 `/tmp` 的依赖**：`run_all.sh` 用 mount namespace 把仓库内 `.test-tmp` 绑到 `/tmp` 规避 tmpfs 的 copy+append EACCES；长期看应让测试自己用 `mkdtemp` 而不是写死 `/tmp`。

---

## 九、2026-11-28：国内真实延迟测试 + 按钮排版对齐

需求（原话）：「先读一下现在线上的代码，按钮排列对齐，延迟测试改为国内真是网速测试，更新订阅也是这逻辑」，
随后被明确纠正为「是国内真实网络测试，是测试延迟，不是测速」。
完整记录见同目录 `PROBE-国内真实延迟测试与键盘对齐-20261128.md`，这里只留结论与坐标。

### 9.1 改了什么

| 面 | 之前 | 现在 |
|---|---|---|
| 探测读数 | `curl -w %{time_total}` 打 **gstatic 204**（境外目标）—— DNS+TCP+TLS+往返全算进去，既不是带宽，也不代表国内体感 | `speed_real.latency_probe`：经 mihomo socks 访问**国内** `generate_204`（vivo / 小米 / 华为，阿里云镜像兜底），取 `%{time_starttransfer}` = 真实延迟 ms |
| 采样 | 单次取值，抖一下就判死 | 每节点 3 次**同一目标**取最小值（换目标不可比）；首字节为 0 判解析失败，不拿 0 ms 冒充好节点 |
| 失败语义 | 一次失败就把后续报告永久降级成 TCP，且不说明 | `probe_mode()` 只看内核可用性；curl 退出码分档（28 超时 / 6 DNS / 7 拒绝 / 35 TLS / 52 空响应）直接写进报告 |
| 报告 | 按 `latency_ms` 升序，标题「延迟测试」，无分档 | 标题「📶 真实延迟测试（国内目标）」，按延迟升序，`≤120`🟢 / `≤250`🟡 / `≤500`🟠 / 其余🔴，末尾「最低 ｜ 中位 ｜ N 个节点测得延迟」 |
| ProbeResult | `latency_ms` + 测速三字段 | 删掉 `down_bps / bytes_down / speed_url`，只留 `latency_ms`——避免以后有人把延迟当速度 |
| 更新订阅 | 只报「N 条正常」 | ①更新所有：刷完对 `valid` 抽 ≤12 节点，结论里加「📶 延迟抽样」段；②单条刷新：应答「🔄 正在刷新并测延迟…」，成功后把「📶 最低延迟：节点 470 ms」插进详情正文。两条都吞异常 |
| 底部键盘 | 7×2，`🧩 单节点合集`(5 字)、`🛡 去广告`(3 字) 与其余 4 字不齐 | 7×2，全部「emoji + 4 个汉字」= `disp_width` 11 格 |
| 订阅详情 | 6×2 乱序 | 6×2 按「刷新/延迟 → 节点/入口出口 → 改名/短链 → 流量/到期 → 换链接/令牌 → 删除/返回」，`callback_data` 逐条未变 |
| 列表翻页 / 合集 / 更新结果 | 3 格 / 1-2-2-1-1 / 2-1-2 | 2 格 / 2-2-2-1 / 2-2-1 |
| 新增模块 | — | `kbd.py`（`disp_width`/`validate_reply_rows`/`validate_grid`/`grid`），只做排版层 |

旧叫法（`延迟测试`/`去广告`/`单节点合集`/`格式列表`）全部留在 `MENU_TEXT_EXTRA`；
`menu_texts_missing()` 在启动时校验「键盘上的字 ↔ 分派表」一一对应。

### 9.2 部署前的事故（重要，已处置）

`/opt/subs-bot` 的磁盘被一份**更旧的并行快照**覆盖过（10 个 M + 未跟踪 `subs_cmds.py`；
工作树缺 `sys/zlib/traceback`、缺 `_verify_module_deps`、仍用 `ALLOWED_USER_IDS`）。
判定：服务进程启动早于覆盖，运行未受影响；`git archive HEAD` 对比确认 HEAD(`d0104fc`) 是功能超集
（6172 行、36 条命令）→ 备份被覆盖树到 `/root/subs-bot-backups/parallel-uncommitted-20261128-072020.tgz`、
`git checkout -- .`、45 个测试全绿，然后把本轮改动重新落到 HEAD 版 `bot.py`（定点替换，逐处断言命中数）。

部署习惯改成：上传前先 `git status`、只 scp 本次改动的文件、服务器并行改动先 tar 再 checkout、
「哪份代码是真相」看 `git archive HEAD` + 进程启动时间而不是 mtime。

### 9.3 验证

- `sh tests/run_all.sh` → **47 个测试全部通过**（新增 `tests/test_latency_real.py` 56 项、`test_keyboard_layout.py` 31 项）；`pyflakes` 零输出；
- 实机延迟（线上《Baby分享》3 节点，服务器在美国）：`483 ms` / `544 ms` / 失败 `curl: (52) 服务端空响应`；
- 更新后抽样原文：`📶 延迟抽样（国内目标 · 3 个节点）` → `· Baby分享 — 470 ms`、`· 哈佬自建 — 721 ms`；
- 键盘实机：`sendMessage(reply_markup=MAIN_KB)` → `deleteMessage ok=True`；
- 部署：`f28db7d`，`systemctl restart` 后 `active`、`/health {"ok":true}`、journal 无 ERROR；
- 备份：`/root/subs-bot-backups/subs-bot-20261128-080401.bundle`（638K）。

### 9.4 仍未做 / 边界

1. **读数含服务器位置**：路径是「本机 → 节点 → 国内目标」，本机在境外，绝对值天然高于国内用户（台湾节点实测 483 ms）；横向比较节点仍然有效。
2. **个别节点拒 204**：vivo/小米的 204 可能被节点回空（`curl: (52)`），报告照实显示，不编数字。
3. **不做带宽**：这一轮明确只测延迟；要看速率请另做下载测试，别把延迟当速度。
4. 上文 8.7 的三项（`_on_callback_impl` 拆分、`git push` 关闭、测试对 `/tmp` 的依赖）状态不变。

### 9.5 对齐复查（第二轮，`0e3196f`）

> 本节是当时的现场记录，**代码已被 9.6 的 `f28db7d` 取代**：`mode == "speed"`、`_format_speed_report`、`down_bps` 在当前代码中均已删除，`probe_mode()` 只会返回 `real` 或 `tcp`。保留原文是为了看清「先写错、再纠正」的过程。

9.1 的对齐只覆盖了主键盘与列表页，我把所有会出现在消息里的键盘都过了一遍 `kbd.validate_grid` / `kbd.validate_reply_rows`（生产库只读副本，脚本 `/tmp/_kb_audit.py`）：

| 键盘 | 修前行宽 | 修后 | 结论 |
| --- | --- | --- | --- |
| `MAIN_KB`（7 行） | 2/2/2/2/2/2/2 | 不变 | `validate_reply_rows` 0 问题（CJK+emoji 按 2 格算宽） |
| 列表首页/末页 | 1×8 / 1×4 + 2 + 2 | 不变 | 列表区 1/行、动作区固定 2 列，过网格 |
| 详情页 | 2/2/2/2/2/2 | 不变 | 过网格 |
| **失效节点（中间页）** | **3/2/2** | **2/2/2** | 翻页行原来塞「◀️ / n/N / ▶️」三格，夹在 2 列动作区里错位；改成与列表页一致的固定两格，页码在正文末尾 `第 n/m 页` 已有 |
| 失效节点（末页） | 2/2/2 | 不变 | — |
| 路径映射面板 | 1/1 | 不变 | 列表区全宽，合法 |

同时修掉一处**文案说谎**：`subs_features.format_probe_report` 的 `mode == "real"` 分支（HTTP 204 端到端耗时）标题原写「真实网速测试」，会让用户把延迟数字当网速；改为「真实外网延迟测试」。真正的网速报告是 `mode == "speed"`（`_format_speed_report`，读 `down_bps`），`probe_mode()` 在内核可用时只会返回 `speed`，`real` 分支已无调用方。

顺带把两处测试断言对齐到新契约（不是放宽断言）：`test_panel_cleanup.py` 的四个旧标签（延迟测试/单节点合集/去广告/格式列表）；`test_hardening_py.py` 里「已领过的人重复查看」原先写死 `user_id=900`，而并发 6 人抢 1 份时赢家不一定是 900 —— 改成先查 `share_claims` 拿到真正赢家再重领。

验证（`/opt/subs-bot`，HEAD `0e3196f`，PID 585323）：

- `sh tests/run_all.sh` → 47/47；`pyflakes` 0；
- `curl /health` → `{"ok": true}`；journal 重启后无 traceback / ERROR；
- 实机测速取样 3 个线上节点：`台湾 Chunghwa Telecom` 726.6 ms / **4.13 MB/s** 成功，两个香港节点 `curl: (35) TLS connect error`（节点自身问题，报告照实标红）；
- 短链链路：`/s/cNFXZ9Ao` → 302 → `/agg/2XJcGL5qOHVnAhKP` → 200 / 648,674 B / 97 ms；
- 过期探测页：`/p/pfake123` → 404 + 中文提示页（不再 500）。

### 9.6 语义纠正（第三轮，`f28db7d`）

9.1 首版把「延迟测试」实现成了**带宽测速**（下 8 MiB 量 MB/s）。用户纠正后整体回退为延迟语义：

| 面 | 写错的那版（`01250ce`/`e6762c5`） | 纠正后（`f28db7d`） |
|---|---|---|
| 动作 | 经 socks Range 下载 8 MiB，取 `%{speed_download}` | 访问国内 `generate_204`，取 `%{time_starttransfer}` |
| 判据 | 206 + 实收 ≥256 KiB + 速率>0 | 204/200/206 + 首字节>0 |
| 展示 | `MB/s` + 「首字节 ms」+ 最快/中位 | 只报 `ms` + 最低/中位，分档 🟢🟡🟠🔴 |
| 字段 | `ProbeResult.down_bps/bytes_down/speed_url` | 已删除，只留 `latency_ms` |
| 文案 | 「🚀 网速测试」「正在刷新并测速…」 | 「📶 延迟测试」「正在刷新并测延迟…」 |
| 测试 | `test_speed_real.py` 40 项 | `test_latency_real.py` 56 项（含 min-of-3、同目标采样、换目标兜底） |

代价记一笔：这版把 `speed_real.py` 的下载分支整体删掉而不是留开关——留着「万一以后要测速」的分支，
下一个人就会把它接回同一个按钮上，再犯一次同样的错。要测带宽请另写模块、另给按钮。

## 9.2 复核实机：整批被一个节点判死（`df0d33d`）

用户反馈「要的是国内真实网络下的延迟，不是测速」后，我按这个口径复核线上实现（HEAD 已到 `f28db7d`，
并行写者完成），实机抽一条 22 节点的生产订阅（`吹雪云`，user 8599860611）前 4 个节点跑 `latency_probe`：

```
剩余流量：987.15 GB   ok=False  err=内核不可用
🇯🇵日本•移联02        ok=False  err=内核不可用
🇸🇬新加坡•移联01      ok=False  err=内核不可用
🇸🇬新加坡•移联02      ok=False  err=内核不可用
```

四个节点全灭，但把范围缩到中间两个真实节点就是 `317.8 ms` / `505.1 ms` ⇒ 不是节点坏了，
是**一个节点的配置让整批起不来**：公告/流量条节点的 `server` 是真域名，`to_clash` 能生成字典，
mihomo 校验整份 `config.yml` 时拒绝，`_probe_batch` 抛异常，`latency_probe` 给整批都写「内核不可用」。

改法（只动 `speed_real.py` 的 `latency_probe`）：整批失败且批内 >1 个节点时，退回逐个重试；
单节点仍失败才标「配置不被内核接受」。新增 `tests/test_probe_batch_isolation.py`（5 断言，
断言「整批先试一次、失败后才逐个重试」）。改后同一批 4 个节点全部测到：
`325.5 / 344.1 / 525.4 / 505.4 ms`，报告按 ms 升序、标题「真实延迟测试（国内目标）」。

验证口径：`tests/run_all.sh` 48/48；`systemctl restart subs-bot` → active；`/health {"ok":true}`；
`format_probe_report(..., mode="real")` 实机输出「成功 3 / 失败 0 / 最低 331 ms ｜ 中位 510 ms」。


## 9.6 失效判定修正：存量节点可连的订阅不删除（2026-11-28）

用户口径：**只要原节点可用，就不能当失效删掉**。原先「删除疑似失效」只看源站抓取结果
（403/410/token 失效），不看库里的节点是否还能连，导致三条订阅被误删：

| 订阅 | 源站 | 存量节点实测 | 结论 |
|---|---|---|---|
| 良心云 | HTTP 403（Cloudflare 人机校验） | 探 20 个，**20 个可连**，最低 288 ms | 不该删 |
| TOP100-Selected-Nodes | HTTP 410（网关文件已删） | 探 20 个，**16 个可连**，最低 359 ms | 不该删 |
| 自扫机场节点 | HTTP 410 | 探 20 个，**12 个可连**，最低 351 ms | 不该删 |

改法（`bot.py` + `subs_admin.py`）：

- 新增 `async sub_nodes_alive(sub, limit=12, timeout=2.5)`：抽样存量节点做国内源真实延迟探测，
  返回 `(有活口?, 活口数)`；空节点/坏 JSON/探测异常一律 `False`（宁可保留，不误删）。
- `upd:delfailed` 删除前逐条复核：有活口 → 跳过并计数，结果文案单列
  「🟢 保留 N 条『链接已失效但存量节点仍可连接』」。
- 样本上限 12（自扫机场节点单条 1282 个节点，全探会让一次删除请求跑几分钟）。
- 回收站体检脚本 `_probe_recycled.py` 同步改为**只看节点**：有活口 → 保留/恢复；
  默认 dry-run，`--apply` 才写库。

验证：`tests/test_deletable_liveness.py` 7 组断言（活口/全死/空节点/坏 JSON/探测异常/limit 生效/
`subs_admin` 确实调用）；全量 `tests/run_all.sh` **51/51**；恢复后订阅数 47 → 50，`/health {"ok":true}`；
提交 `455bd7c feat(delete): 存量节点可连的订阅不算失效，删除前一跳真实延迟复核`。

仍可删的两条（节点全死，实测 12/12、6/6 全超时）：七星（token 已废）、PLS-03（主机不可达）。

### 9.7 追加：键盘改名导致三个按钮失效（`87d0402`）

- 症状：点「🧩 节点合集」「🛡️ 广告过滤」「📑 格式列表」回「未识别内容」；「单节点合集」看起来没内容。
- 根因：9.x 把 `MAIN_KB` 改名后，`handle_text` 分派链仍比旧字面量（`bot.py:3425/3431/3437`），三个按钮落 `bot.py:3562` 兜底；单节点合集的唯一入口就是该按钮，所以内容也点不出来（库内实际 18 节点）。
- 修法：`_MENU_CANON` 兼容层（新旧叫法 → 既有字面量）+ `handle_text` 入口归一，分派链不动；`♻️/🛡️/❓` 换 `📥/🚫/📖`（VS16 与杂项符号区在客户端宽度不稳）。
- 门禁：`tests/test_menu_labels_live.py` 67 项（14 按钮真点 + 7 个历史叫法 + canon 目标必须在源码里）。原 `test_keyboard_layout` 的 `menu_texts_missing()` 是从 `MAIN_KB` 摊平出来的自证循环，抓不到这类缺失——这一点已写进测试注释。
- 复测：52 个测试文件全绿；服务 active、`/health ok`、journal 0 ERROR；实机 `sendMessage(2596)+deleteMessage` 通过。

### 9.8 追加：单节点合集的重复指针（`eec02cd`）

- 症状：订阅列表里两行「单节点合集 [? GB] 未知」。
- 根因：`collect://singlenodes` 只是指针（节点在 `temp_nodes`），旧备份恢复与新建各造一条（id 129 的 741 节点 / id 116 的 18 节点），`list_subs` 又把 collect 置顶，于是并排出现。
- 修法：`db.delete_sub_hard` 物理删副本（首版漏 `commit`，被连接池 `_release` 的 rollback 吞掉——已补）；`collapse_collect_rows` 只留最小 id 并在 `ensure_collect_sub` 与启动时自愈；`render_list` 过滤 `collect://`，入口只留「🧩 节点合集」。
- 数据：删前 `subs.db` 快照 + 741 节点 JSON 备份到 `/root/subs-bot-backups/`，未回灌面板。
- 门禁：`tests/test_collect_singleton.py` 14 项；全套 53 个测试文件全绿。

### 9.9 追加：格式列表升级为格式工厂（`a866365`）

- 旧实现 `cmd_formats` 只回 `AB.formats_text()` 静态说明 —— 用户 m01646「格式列表实际没有什么用处，给我增加功能进去」。
- 现在：`format_factory_panel` 现算合集统计 + 8 个按钮（智能适配 / 四个平台 / 全部格式 txt / 合集 / 主菜单）；`fmt:c:platform:<p>` 进客户端二级菜单，`fmt:c:<client>` 直接发合集短链卡片（复制 + 二维码 + 一键导入），`fmt:all` 发 `合集-全部格式-*.txt`。
- 取链实现收敛为 `_send_collect_link()`，`collect:fmt` 与 `fmt:` 共用，删掉重复内联逻辑。
- 门禁：`tests/test_format_factory.py` 37 项、`test_callback_sweep.py` 45 项（新增 `fmt:c:smart`/`fmt:all`）、`test_menu_labels_live.py` 期望值改「格式工厂」；全套 54 个测试文件全绿、pyflakes 0。
- 实机：面板 `合集 18 条 · 有效 18 个节点`；短链 `/s/JNEx3nwt` → `200 · 10984 B · text/yaml`；`send_document msg_id=2629` → `delete_message True`。

### 9.10 运维备忘：SSH 走跳板

`192.236.222.232` 直连会超时，统一走 `lightsail-syd`：`ssh lightsail-syd true` 验跳板 → `ssh -J lightsail-syd root@192.236.222.232`；本机按 AGENTS.md 统一用 `vps-via-jump`（`Host vps` 走 ProxyCommand 亦可，但以 `vps-via-jump` 为准）。

### 9.11 追加：格式面板按钮改两列网格（`8ed2c4f`）

- 用户 14:05 截图：`✨ 智能适配`、`🧩 通用格式`、`📋 全部格式（txt）` 各占整行，面板行宽 `1/2/2/1/1/2`，看着错位。
- 参考 `@haohan_subbot`（`/opt/substore-bot`）`formatPlatformKeyboard()` 的排法，定成硬约束：`_two_col_with_back()` 奇数个时把「返回」补进末格，绝不出现半行。
- 生效范围：格式工厂面板固定 4×2；`format_picker`（订阅详情/聚合/合集共用）平台 2×2；`format_platform_picker` 客户端两列（安卓 9 行 → 5 行）。
- 实测：面板 `[2,2,2,2]`（发到会话 `msg_id=2646`），安卓页 `[2,2,2,2,1]`。
- 门禁：`tests/test_format_factory.py` 44 项（新增 `[8] 排版` 四项）；全套 54 个测试文件全绿、pyflakes 0。

### 9.12 追加：格式列表回归「目录 + 按对象取链」（`46e4747`）

- 用户 m01890「功能不对按照另一个bot进行完善」。对照 `/opt/substore-bot/bot.mjs` 的 `formatsText()` 与 `linkfmt`：全局入口只做目录，取链挂在具体对象上。旧实现把全局入口直接绑到「合集」，属于对象错位。
- 改法：`formats_catalog()` 取代 `format_factory_panel()`（目录正文零链接，键盘仅 `[📋 合集全格式（txt）][🏠 主菜单]`）；订阅详情页新增「🧩 格式」（`sub:fmt:<id>`，复用既有 `sub:pick:` 二级菜单）；`fmt:home` 落到目录，`fmt:c:*` 保留可用但不再从全局入口进入。
- 详情页键盘变 7 行（6 行两列 + 末行整宽「⬅️ 返回列表」），避免「返回」与「🗑 删除订阅」同排误触。
- 门禁：新增 `tests/test_format_catalog.py` 26 项（目录结构/键盘/接线/对象归属/排版），其中「订阅短链必须命中 `/sub/<token>/` 且不含 `/collect/`、`/agg/`」把对象归属变成断言。全套 54 个测试文件全绿、pyflakes 0。
