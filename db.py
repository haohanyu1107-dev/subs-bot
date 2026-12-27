from __future__ import annotations

import asyncio
import sqlite3
from contextlib import suppress
from functools import partial
import json
import secrets
import time
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

import aiosqlite

from config import DB_PATH


SCHEMA = """
CREATE TABLE IF NOT EXISTS subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    url TEXT NOT NULL,
    token TEXT NOT NULL UNIQUE,
    expire_at INTEGER,
    traffic_used REAL,
    traffic_total REAL,
    nodes_json TEXT NOT NULL DEFAULT '[]',
    last_error TEXT,
    name_locked INTEGER NOT NULL DEFAULT 0,
    hints_json TEXT,
    manual_total REAL,
    manual_used REAL,
    manual_expire INTEGER,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS path_maps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    node_name TEXT NOT NULL,
    remark TEXT NOT NULL DEFAULT '',
    UNIQUE(user_id, node_name)
);
CREATE TABLE IF NOT EXISTS temp_nodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    url TEXT NOT NULL,
    name TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS short_links (
    code TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    target_url TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS deleted_subs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    url TEXT NOT NULL,
    token TEXT NOT NULL,
    expire_at INTEGER,
    traffic_used REAL,
    traffic_total REAL,
    nodes_json TEXT NOT NULL DEFAULT '[]',
    last_error TEXT,
    created_at INTEGER NOT NULL,
    deleted_at INTEGER NOT NULL,
    name_locked INTEGER NOT NULL DEFAULT 0,
    hints_json TEXT,
    manual_total REAL,
    manual_used REAL,
    manual_expire INTEGER
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS shares (
    code TEXT PRIMARY KEY,
    sender_id INTEGER NOT NULL,
    sender_name TEXT NOT NULL,
    content TEXT NOT NULL,
    max_views INTEGER NOT NULL DEFAULT 1,
    claimed_count INTEGER NOT NULL DEFAULT 0,
    target_user_id INTEGER,
    inline_message_id TEXT,
    expire_at INTEGER NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS share_claims (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    share_code TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    claimed_at INTEGER NOT NULL,
    UNIQUE(share_code, user_id)
);
CREATE TABLE IF NOT EXISTS subscription_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    sub_id INTEGER NOT NULL,
    position INTEGER NOT NULL DEFAULT 0,
    action TEXT NOT NULL,
    value TEXT NOT NULL DEFAULT '',
    replacement TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_subscription_rules_scope
ON subscription_rules(user_id, sub_id, position, id);
CREATE TABLE IF NOT EXISTS subscription_refresh (
    sub_id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 0,
    interval_minutes INTEGER NOT NULL DEFAULT 60,
    notify_changes INTEGER NOT NULL DEFAULT 1,
    last_checked_at INTEGER,
    last_snapshot TEXT,
    last_error TEXT
);
CREATE INDEX IF NOT EXISTS idx_subscription_refresh_due
ON subscription_refresh(enabled, last_checked_at);
CREATE TABLE IF NOT EXISTS feature_settings (
    user_id INTEGER NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY(user_id, key)
);
CREATE TABLE IF NOT EXISTS auth_users (
    user_id INTEGER PRIMARY KEY,
    status TEXT NOT NULL,
    name TEXT,
    username TEXT,
    requested_at INTEGER,
    decided_at INTEGER,
    decided_by INTEGER
);
"""


# columns needed for list rendering; excludes the potentially huge nodes_json
_SUB_COLS_NO_NODES = (
    "id,user_id,name,url,token,expire_at,traffic_used,traffic_total,last_error,"
    "name_locked,hints_json,manual_total,manual_used,manual_expire,created_at,updated_at,"
    "fail_streak,last_ok_at,err_kind"
)


class Store:
    def __init__(self, path: str | None = None) -> None:
        self.path = str(path or DB_PATH)
        self._ready = False
        self._init_lock = asyncio.Lock()
        # 池里常驻的连接在进程退出时必须显式停掉，否则 aiosqlite 的非 daemon
        # 工作线程会让解释器挂住（2026-11-27：测试跑完不退出，白等 180s 超时）。
        self._pool: list[aiosqlite.Connection] = []
        self._conns: set[aiosqlite.Connection] = set()

    async def init(self) -> None:
        """一次性建表 + 迁移 + 设持久化 pragma。

        2026-10-25 性能修复：以前这些 DDL 写在 connection() 里，导致**每次**
        DB 调用都要跑一遍 executescript(SCHEMA) + 12 条注定失败的 ALTER 尝试
        再 commit（实测 list_subs 5.49ms/次、get_feature_setting 3.94ms/次）。
        现在只在本进程第一次连库时跑一次，后续连接只开/关。

        WAL：读写不互斥，后台自动刷新与用户请求并发时少掉 "database is locked"。
        journal_mode 是写进库文件的持久属性，设一次即生效；synchronous=NORMAL
        在 WAL 下是安全且推荐的值。
        """
        if self._ready:
            return
        async with self._init_lock:
            if self._ready:
                return
            db = await aiosqlite.connect(self.path)
            try:
                with suppress(Exception):
                    await db.execute("PRAGMA journal_mode=WAL")
                with suppress(Exception):
                    # 2026-10-28：WAL 只是读写不互斥，两个写事务撞上时原来直接抛
                    # "database is locked"（默认 busy_timeout=0，不等）。后台自动刷新
                    # 与用户操作并发就会偶发失败，给 5 秒等待窗口即可自愈。
                    await db.execute("PRAGMA busy_timeout=5000")
                with suppress(Exception):
                    await db.execute("PRAGMA synchronous=NORMAL")
                await db.executescript(SCHEMA)
                # 安全迁移：为现有数据库补全 inline_message_id 列
                for stmt in (
                    "ALTER TABLE shares ADD COLUMN inline_message_id TEXT",
                    # 安全迁移：订阅表新增 name_locked / hints_json（老库自动补列）
                    "ALTER TABLE subscriptions ADD COLUMN name_locked INTEGER NOT NULL DEFAULT 0",
                    # autopurge: 连续自动刷新失败计数（删除后清零）
                    "ALTER TABLE subscription_refresh ADD COLUMN fail_streak INTEGER NOT NULL DEFAULT 0",
                    "ALTER TABLE subscriptions ADD COLUMN hints_json TEXT",
                    "ALTER TABLE subscriptions ADD COLUMN manual_total REAL",
                    "ALTER TABLE subscriptions ADD COLUMN manual_used REAL",
                    "ALTER TABLE subscriptions ADD COLUMN manual_expire INTEGER",
                    # Recycle-bin snapshots must preserve locked names/manual limits.
                    "ALTER TABLE deleted_subs ADD COLUMN name_locked INTEGER NOT NULL DEFAULT 0",
                    "ALTER TABLE deleted_subs ADD COLUMN hints_json TEXT",
                    "ALTER TABLE deleted_subs ADD COLUMN manual_total REAL",
                    "ALTER TABLE deleted_subs ADD COLUMN manual_used REAL",
                    "ALTER TABLE deleted_subs ADD COLUMN manual_expire INTEGER",
                    # SEC-02: 聚合/合集链接 per-user 访问令牌（/agg/{token} /collect/{token}）
                    "ALTER TABLE auth_users ADD COLUMN agg_token TEXT",
                    # SB-28: 失效判定依据存在订阅本身（以前存在定时提醒表里，24 条只有 1 条有行）
                    "ALTER TABLE subscriptions ADD COLUMN fail_streak INTEGER NOT NULL DEFAULT 0",
                    "ALTER TABLE subscriptions ADD COLUMN last_ok_at INTEGER",
                    "ALTER TABLE subscriptions ADD COLUMN err_kind TEXT",
                ):
                    try:
                        await db.execute(stmt)
                    except Exception:
                        pass
                await db.commit()
            finally:
                await db.close()
            self._ready = True

    # 2026-11-27：连接池。47 个调用点都用 `async with store.connection()` 的
    # 独占语义；池只负责复用连接对象，不改变隔离性（同一时刻一条连接只借给一个协程）。
    POOL_SIZE = 4

    async def _new_connection(self) -> aiosqlite.Connection:
        """建连接，并把 aiosqlite 的工作线程设为 daemon。

        池化后连接常驻，非 daemon 线程会让解释器退出时卡在 `threading._shutdown()`
        的 join 上（2026-11-27 实测：测试跑完不退出、systemctl restart 也要等）。
        `aiosqlite.connect()` 在返回前就 start 了线程，之后再改 daemon 会报
        "cannot set daemon status of active thread"，所以这里复刻它的构造方式
        （Connection(partial(sqlite3.connect, path), 64) + await），先设 daemon 再 start。
        """
        db = aiosqlite.Connection(partial(sqlite3.connect, self.path), 64)
        db._thread.daemon = True  # noqa: SLF001 — 必须在 await 之前
        await db
        self._conns.add(db)
        db.row_factory = aiosqlite.Row
        # 每个连接都要设，init() 只跑一次，后面的连接不会继承。
        try:
            await db.execute("PRAGMA busy_timeout=5000")
        except Exception:  # noqa: BLE001
            pass
        return db

    async def _acquire(self) -> aiosqlite.Connection:
        pool = self.__dict__.get("_pool") or []
        if pool:
            db = pool.pop()
            # 池里的连接可能已被 SQLite 关闭（磁盘满、WAL 损坏），丢掉重开。
            try:
                await db.execute("SELECT 1")
                return db
            except Exception:  # noqa: BLE001
                self._conns.discard(db)
                with suppress(Exception):
                    await db.close()
        return await self._new_connection()

    async def _release(self, db: aiosqlite.Connection) -> None:
        try:
            if db.in_transaction:
                # 异常路径没走到 commit/rollback，连接不能带着写事务回池
                await db.rollback()
            if db.in_transaction:
                raise RuntimeError("connection still in transaction after rollback")
        except Exception:  # noqa: BLE001
            with suppress(Exception):
                await db.close()
            return
        pool = self.__dict__.setdefault("_pool", [])
        if len(pool) < self.POOL_SIZE:
            pool.append(db)
        else:
            self._conns.discard(db)
            with suppress(Exception):
                await db.close()

    async def close(self) -> None:
        """关掉所有连接（进程退出时调用，可重复调用）。

        2026-11-27：原来只 pop 池里的空闲连接，`_conns` 里借出没还的、
        以及 pop 之后池对象消失都会留下问题（下次 _acquire 直接 AttributeError）。
        现在按 _conns 全量关、池对象重置为空列表、信号量一起丢掉。
        """
        conns = list(self._conns)
        self._conns.clear()
        self.__dict__["_pool"] = []
        self.__dict__.pop("_pool_sem", None)
        for db in conns:
            with suppress(Exception):
                await db.close()

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[aiosqlite.Connection]:
        if not self._ready:
            await self.init()
        # 2026-11-27：池子原来是「无限开、只裁剪空闲」，并发一高就退化成 N 条连接。
        # 用信号量把同时借出的数量真正卡在 POOL_SIZE。
        sem = self.__dict__.get("_pool_sem")
        if sem is None:
            sem = asyncio.Semaphore(self.POOL_SIZE)
            self.__dict__["_pool_sem"] = sem
        async with sem:
            db = await self._acquire()
            try:
                yield db
            finally:
                await self._release(db)

    async def list_subs(self, user_id: int, with_nodes: bool = True) -> list[dict[str, Any]]:
        """List subscriptions.

        ``with_nodes=False`` skips the ``nodes_json`` column.  A single
        subscription can carry tens of megabytes of node data, so callers that
        only need names / counters must opt out to stay fast.
        """
        cols = "*" if with_nodes else _SUB_COLS_NO_NODES
        # 单节点合集置顶，其余按加入顺序
        async with self.connection() as db:
            cur = await db.execute(
                f"SELECT {cols} FROM subscriptions WHERE user_id=? "
                "ORDER BY (url LIKE 'collect://%') DESC, id ASC",
                (user_id,),
            )
            rows = await cur.fetchall()
            out = []
            for r in rows:
                item = dict(r)
                # keep the shape stable for callers that read nodes_json
                item.setdefault("nodes_json", "[]" if not with_nodes else item.get("nodes_json"))
                out.append(item)
            return out

    async def count_subs(self, user_id: int) -> int:
        async with self.connection() as db:
            cur = await db.execute(
                "SELECT COUNT(*) FROM subscriptions WHERE user_id=?", (user_id,)
            )
            row = await cur.fetchone()
            return int(row[0]) if row else 0

    async def list_sub_user_ids(self) -> list[int]:
        """Return distinct subscription owners for background aggregate warmup."""
        async with self.connection() as db:
            cur = await db.execute("SELECT DISTINCT user_id FROM subscriptions ORDER BY user_id")
            return [int(r[0]) for r in await cur.fetchall()]

    async def get_sub(self, user_id: int, sub_id: int) -> dict[str, Any] | None:
        async with self.connection() as db:
            cur = await db.execute(
                "SELECT * FROM subscriptions WHERE user_id=? AND id=?", (user_id, sub_id)
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def get_sub_by_token(self, token: str) -> dict[str, Any] | None:
        async with self.connection() as db:
            cur = await db.execute("SELECT * FROM subscriptions WHERE token=?", (token,))
            row = await cur.fetchone()
            return dict(row) if row else None

    async def add_sub(self, user_id: int, name: str, url: str) -> dict[str, Any]:
        now = int(time.time())
        token = secrets.token_urlsafe(12)
        async with self.connection() as db:
            cur = await db.execute(
                """INSERT INTO subscriptions
                (user_id,name,url,token,expire_at,traffic_used,traffic_total,nodes_json,created_at,updated_at)
                VALUES (?,?,?,?,NULL,NULL,NULL,'[]',?,?)""",
                (user_id, name, url, token, now, now),
            )
            await db.commit()
            sub_id = int(cur.lastrowid)
        sub = await self.get_sub(user_id, sub_id)
        assert sub is not None
        return sub

    async def update_sub(self, user_id: int, sub_id: int, **fields: Any) -> dict[str, Any] | None:
        if not fields:
            return await self.get_sub(user_id, sub_id)
        allowed = {
            "name", "url", "token", "expire_at", "traffic_used",
            "traffic_total", "nodes_json", "last_error", "created_at",
            "name_locked", "hints_json",
            "manual_total", "manual_used", "manual_expire",
            "fail_streak", "last_ok_at", "err_kind",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"unsupported subscription fields: {sorted(unknown)}")
        fields["updated_at"] = int(time.time())
        cols = ", ".join(f"{k}=?" for k in fields)
        vals = list(fields.values()) + [user_id, sub_id]
        async with self.connection() as db:
            await db.execute(
                f"UPDATE subscriptions SET {cols} WHERE user_id=? AND id=?", vals
            )
            await db.commit()
        return await self.get_sub(user_id, sub_id)

    async def delete_sub(
        self, user_id: int, sub_id: int, purge_links: bool = True, *, expected_nodes_json: str | None = None
    ) -> dict[str, Any] | None:
        """Move a subscription to the recycle bin.

        Also deletes any short link that pointed at this subscription's token:
        leaving them behind produced永久 404 死链（实测发现 2 条历史死链）。
        Returns a summary dict, or None when the subscription does not exist.
        """
        sub = await self.get_sub(user_id, sub_id)
        if not sub:
            return None
        now = int(time.time())
        async with self.connection() as db:
            await db.execute(
                """INSERT INTO deleted_subs
                (user_id,name,url,token,expire_at,traffic_used,traffic_total,nodes_json,last_error,created_at,deleted_at,
                 name_locked,hints_json,manual_total,manual_used,manual_expire)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    user_id,
                    sub["name"],
                    sub["url"],
                    sub["token"],
                    sub["expire_at"],
                    sub["traffic_used"],
                    sub["traffic_total"],
                    sub["nodes_json"],
                    sub["last_error"],
                    sub["created_at"],
                    now,
                    sub.get("name_locked", 0),
                    sub.get("hints_json"),
                    sub.get("manual_total"),
                    sub.get("manual_used"),
                    sub.get("manual_expire"),
                ),
            )
            # 失败计数/上次成功时间随订阅删掉；恢复后重新累计（删前状态已在 last_error 里）
            sql = "DELETE FROM subscriptions WHERE user_id=? AND id=?"
            params = (user_id, sub_id)
            if expected_nodes_json is not None:
                sql += " AND nodes_json=?"
                params += (expected_nodes_json,)
            cur = await db.execute(sql, params)
            if not cur.rowcount:
                await db.rollback()
                return None
            purged = 0
            if purge_links and sub.get("token"):
                # 用 LIKE 匹配指向该订阅 token 的短链。
                # 注意：SQLite 的 '%/sub/' || ? 拼接在 LIKE 中行为不符预期
                # （实测返回 0），必须用参数绑定整段模式串。
                pcur = await db.execute(
                    "DELETE FROM short_links WHERE user_id=? AND target_url LIKE ?",
                    (user_id, f"%/sub/{sub['token']}%"),
                )
                purged = pcur.rowcount or 0
            # autopurge：连刷新策略行一起清，防 streak/interval 孤儿残留；
            # 恢复（restore_deleted）时会重新建行，streak 自然从 0 开始。
            await db.execute(
                "DELETE FROM subscription_refresh WHERE sub_id=?", (sub_id,)
            )
            await db.commit()
        return {"name": sub["name"], "purged_links": purged}

    async def list_deleted(self, user_id: int, days: int = 30) -> list[dict[str, Any]]:
        cutoff = int(time.time()) - days * 86400
        async with self.connection() as db:
            cur = await db.execute(
                "SELECT * FROM deleted_subs WHERE user_id=? AND deleted_at>=? ORDER BY deleted_at DESC",
                (user_id, cutoff),
            )
            return [dict(r) for r in await cur.fetchall()]

    async def delete_sub_hard(self, user_id: int, sub_id: int) -> bool:
        """物理删除一条订阅（不进回收站）。

        只用于「同一 URL 的重复指针」这类零价值副本：单节点合集的 collect:// 行是
        虚拟指针（节点在 temp_nodes），历史恢复/并发导入会造出多份，进回收站只会
        把回收站也弄脏。
        """
        async with self.connection() as db:
            cur = await db.execute(
                "DELETE FROM subscriptions WHERE user_id=? AND id=?", (user_id, sub_id)
            )
            gone = cur.rowcount > 0
            if gone:
                # 刷新策略行跟着走，防 streak/interval 孤儿残留
                await db.execute("DELETE FROM subscription_refresh WHERE sub_id=?", (sub_id,))
            # 必须显式 commit：连接池的 _release 见到 in_transaction 就 rollback（db.py 里的兜底），
            # 少了这一行就是「函数返回 True 但行还在」——本轮真踩到了。
            await db.commit()
            return gone

    async def restore_deleted(self, user_id: int, deleted_id: int) -> dict[str, Any] | None:
        async with self.connection() as db:
            # Serialize claims of a recycle-bin item (double-click/concurrent restore).
            await db.execute("BEGIN IMMEDIATE")
            cur = await db.execute(
                "SELECT * FROM deleted_subs WHERE user_id=? AND id=?", (user_id, deleted_id)
            )
            row = await cur.fetchone()
            if not row:
                return None
            item = dict(row)
            now = int(time.time())
            token = item["token"] or secrets.token_urlsafe(12)
            inserted = await db.execute(
                """INSERT INTO subscriptions
                (user_id,name,url,token,expire_at,traffic_used,traffic_total,nodes_json,last_error,created_at,updated_at,
                 name_locked,hints_json,manual_total,manual_used,manual_expire)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    user_id,
                    item["name"],
                    item["url"],
                    token,
                    item["expire_at"],
                    item["traffic_used"],
                    item["traffic_total"],
                    item["nodes_json"],
                    item["last_error"],
                    item["created_at"],
                    now,
                    item.get("name_locked", 0),
                    item.get("hints_json"),
                    item.get("manual_total"),
                    item.get("manual_used"),
                    item.get("manual_expire"),
                ),
            )
            restored_id = inserted.lastrowid
            await db.execute("DELETE FROM deleted_subs WHERE id=?", (deleted_id,))
            await db.commit()
        # Collections sort before ordinary subscriptions; list_subs()[-1] may
        # refer to a completely unrelated subscription after restoring one.
        return await self.get_sub(user_id, restored_id)

    async def renumber(self, user_id: int) -> int:
        # Display numbers are derived from ORDER BY id; never rewrite rows here.
        # Re-inserting would invalidate callback IDs and unnecessarily risk data loss.
        return len(await self.list_subs(user_id))

    async def add_imported_sub(
        self,
        user_id: int,
        name: str,
        nodes: list[dict[str, Any]],
        expire_at: int | None = None,
        traffic_used: float | None = None,
        traffic_total: float | None = None,
    ) -> dict[str, Any]:
        now = int(time.time())
        token = secrets.token_urlsafe(12)
        local_url = f"uploaded://{secrets.token_urlsafe(8)}"
        async with self.connection() as db:
            cur = await db.execute(
                """INSERT INTO subscriptions
                (user_id,name,url,token,expire_at,traffic_used,traffic_total,nodes_json,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    user_id, name[:64] or "导入配置", local_url, token,
                    expire_at, traffic_used, traffic_total,
                    json.dumps(nodes, ensure_ascii=False), now, now,
                ),
            )
            await db.commit()
            sub_id = int(cur.lastrowid)
        sub = await self.get_sub(user_id, sub_id)
        assert sub is not None
        return sub

    async def list_path_maps(self, user_id: int) -> list[dict[str, Any]]:
        async with self.connection() as db:
            cur = await db.execute(
                "SELECT * FROM path_maps WHERE user_id=? ORDER BY id ASC", (user_id,)
            )
            return [dict(r) for r in await cur.fetchall()]

    async def upsert_path_map(self, user_id: int, node_name: str, remark: str) -> None:
        async with self.connection() as db:
            if remark == "":
                await db.execute(
                    "DELETE FROM path_maps WHERE user_id=? AND node_name=?", (user_id, node_name)
                )
            else:
                await db.execute(
                    """INSERT INTO path_maps(user_id,node_name,remark) VALUES(?,?,?)
                    ON CONFLICT(user_id,node_name) DO UPDATE SET remark=excluded.remark""",
                    (user_id, node_name, remark),
                )
            await db.commit()

    async def clear_path_maps(self, user_id: int) -> int:
        async with self.connection() as db:
            cur = await db.execute("DELETE FROM path_maps WHERE user_id=?", (user_id,))
            await db.commit()
            return cur.rowcount

    async def delete_path_map(self, user_id: int, map_id: int) -> bool:
        async with self.connection() as db:
            cur = await db.execute(
                "DELETE FROM path_maps WHERE user_id=? AND id=?", (user_id, map_id)
            )
            await db.commit()
            return cur.rowcount > 0

    async def list_temp(self, user_id: int) -> list[dict[str, Any]]:
        async with self.connection() as db:
            cur = await db.execute(
                "SELECT * FROM temp_nodes WHERE user_id=? ORDER BY id ASC", (user_id,)
            )
            return [dict(r) for r in await cur.fetchall()]

    async def add_temp(self, user_id: int, url: str, name: str) -> bool:
        """Add a temp node. Returns False when the same URL is already stored."""
        url = (url or "").strip()
        if not url:
            return False
        async with self.connection() as db:
            cur = await db.execute(
                "SELECT 1 FROM temp_nodes WHERE user_id=? AND url=?", (user_id, url)
            )
            if await cur.fetchone():
                return False
            await db.execute(
                "INSERT INTO temp_nodes(user_id,url,name,created_at) VALUES(?,?,?,?)",
                (user_id, url, name, int(time.time())),
            )
            await db.commit()
            return True

    async def delete_short(self, code: str) -> bool:
        async with self.connection() as db:
            cur = await db.execute("DELETE FROM short_links WHERE code=?", (code,))
            await db.commit()
            return cur.rowcount > 0

    async def update_short_target(self, code: str, target_url: str) -> bool:
        async with self.connection() as db:
            cur = await db.execute(
                "UPDATE short_links SET target_url=? WHERE code=?", (target_url, code)
            )
            await db.commit()
            return cur.rowcount > 0

    async def delete_temp_by_id(self, user_id: int, temp_id: int) -> bool:
        """Delete one temp node by row id (collection dead-node cleanup)."""
        async with self.connection() as db:
            cur = await db.execute(
                "DELETE FROM temp_nodes WHERE user_id=? AND id=?", (user_id, temp_id)
            )
            await db.commit()
            return bool(cur.rowcount)

    async def clear_temp(self, user_id: int) -> int:
        async with self.connection() as db:
            cur = await db.execute("DELETE FROM temp_nodes WHERE user_id=?", (user_id,))
            await db.commit()
            return cur.rowcount

    async def create_short(self, user_id: int, target_url: str) -> str:
        """同一用户 + 同一目标地址复用已有短码。

        2026-12-25：以前每点一次「格式 / 短链」都 INSERT 一条新记录，同一个订阅
        反复取链会得到一堆互不相同的短码（用户会以为「取链接不对 / 每次都不一样」）。
        """
        async with self.connection() as db:
            cur = await db.execute(
                "SELECT code FROM short_links WHERE user_id=? AND target_url=? "
                "ORDER BY created_at DESC LIMIT 1",
                (user_id, target_url),
            )
            row = await cur.fetchone()
            if row:
                return str(dict(row)["code"])
            code = secrets.token_urlsafe(6)
            await db.execute(
                "INSERT INTO short_links(code,user_id,target_url,created_at) VALUES(?,?,?,?)",
                (code, user_id, target_url, int(time.time())),
            )
            await db.commit()
        return code

    async def list_subscription_rules(
        self, user_id: int, sub_id: int
    ) -> list[dict[str, Any]]:
        async with self.connection() as db:
            cur = await db.execute(
                "SELECT * FROM subscription_rules "
                "WHERE user_id=? AND sub_id=? ORDER BY position ASC, id ASC",
                (user_id, sub_id),
            )
            return [dict(row) for row in await cur.fetchall()]

    async def add_subscription_rule(
        self,
        user_id: int,
        sub_id: int,
        action: str,
        value: str = "",
        replacement: str = "",
    ) -> dict[str, Any]:
        now = int(time.time())
        async with self.connection() as db:
            cur = await db.execute(
                "SELECT COALESCE(MAX(position), -1) + 1 FROM subscription_rules "
                "WHERE user_id=? AND sub_id=?",
                (user_id, sub_id),
            )
            row = await cur.fetchone()
            position = int(row[0]) if row else 0
            cur = await db.execute(
                """INSERT INTO subscription_rules
                (user_id,sub_id,position,action,value,replacement,enabled,created_at)
                VALUES(?,?,?,?,?,?,1,?)""",
                (user_id, sub_id, position, action, value, replacement, now),
            )
            await db.commit()
            rule_id = int(cur.lastrowid)
        return {
            "id": rule_id,
            "user_id": user_id,
            "sub_id": sub_id,
            "position": position,
            "action": action,
            "value": value,
            "replacement": replacement,
            "enabled": 1,
        }

    async def delete_subscription_rule(
        self, user_id: int, sub_id: int, rule_id: int
    ) -> bool:
        async with self.connection() as db:
            cur = await db.execute(
                "DELETE FROM subscription_rules "
                "WHERE user_id=? AND sub_id=? AND id=?",
                (user_id, sub_id, rule_id),
            )
            await db.commit()
            return cur.rowcount > 0

    async def clear_subscription_rules(self, user_id: int, sub_id: int) -> int:
        async with self.connection() as db:
            cur = await db.execute(
                "DELETE FROM subscription_rules WHERE user_id=? AND sub_id=?",
                (user_id, sub_id),
            )
            await db.commit()
            return cur.rowcount or 0

    async def set_subscription_refresh(
        self,
        user_id: int,
        sub_id: int,
        enabled: bool,
        interval_minutes: int = 60,
        notify_changes: bool = True,
    ) -> None:
        interval_minutes = max(15, min(int(interval_minutes), 7 * 24 * 60))
        async with self.connection() as db:
            await db.execute(
                """INSERT INTO subscription_refresh
                (sub_id,user_id,enabled,interval_minutes,notify_changes)
                VALUES(?,?,?,?,?)
                ON CONFLICT(sub_id) DO UPDATE SET
                    enabled=excluded.enabled,
                    interval_minutes=excluded.interval_minutes,
                    notify_changes=excluded.notify_changes""",
                (
                    sub_id,
                    user_id,
                    1 if enabled else 0,
                    interval_minutes,
                    1 if notify_changes else 0,
                ),
            )
            await db.commit()

    async def get_subscription_refresh(
        self, user_id: int, sub_id: int
    ) -> dict[str, Any] | None:
        async with self.connection() as db:
            cur = await db.execute(
                "SELECT * FROM subscription_refresh WHERE user_id=? AND sub_id=?",
                (user_id, sub_id),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def list_due_subscriptions(
        self, now: int | None = None, limit: int = 30
    ) -> list[dict[str, Any]]:
        now = int(now or time.time())
        async with self.connection() as db:
            cur = await db.execute(
                """SELECT r.*, s.name AS name, s.url AS url, s.token AS token
                FROM subscription_refresh r
                JOIN subscriptions s ON s.id=r.sub_id
                WHERE r.enabled=1
                  AND (r.last_checked_at IS NULL
                       OR r.last_checked_at + r.interval_minutes * 60 <= ?)
                ORDER BY COALESCE(r.last_checked_at, 0) ASC
                LIMIT ?""",
                (now, max(1, min(limit, 200))),
            )
            return [dict(row) for row in await cur.fetchall()]

    async def bump_refresh_fail_streak(self, sub_id: int) -> int:
        """自增并返回连续失败计数（仅自动链路调用）。"""
        async with self.connection() as db:
            await db.execute(
                "UPDATE subscription_refresh SET fail_streak=fail_streak+1 WHERE sub_id=?",
                (sub_id,),
            )
            await db.commit()
            async with db.execute(
                "SELECT fail_streak FROM subscription_refresh WHERE sub_id=?",
                (sub_id,),
            ) as cur:
                row = await cur.fetchone()
                return int(row[0]) if row else 1

    async def clear_refresh_fail_streak(self, sub_id: int) -> None:
        async with self.connection() as db:
            await db.execute(
                "UPDATE subscription_refresh SET fail_streak=0 WHERE sub_id=?",
                (sub_id,),
            )
            await db.commit()

    async def mark_subscription_checked(
        self,
        sub_id: int,
        checked_at: int,
        snapshot: str | None,
        error: str | None,
    ) -> None:
        async with self.connection() as db:
            await db.execute(
                """UPDATE subscription_refresh
                SET last_checked_at=?, last_snapshot=?, last_error=?
                WHERE sub_id=?""",
                (checked_at, snapshot, error, sub_id),
            )
            await db.commit()

    async def set_feature_setting(self, user_id: int, key: str, value: str) -> None:
        async with self.connection() as db:
            await db.execute(
                """INSERT INTO feature_settings(user_id,key,value)
                VALUES(?,?,?)
                ON CONFLICT(user_id,key) DO UPDATE SET value=excluded.value""",
                (user_id, key, value),
            )
            await db.commit()

    async def get_feature_setting(
        self, user_id: int, key: str, default: str = ""
    ) -> str:
        async with self.connection() as db:
            cur = await db.execute(
                "SELECT value FROM feature_settings WHERE user_id=? AND key=?",
                (user_id, key),
            )
            row = await cur.fetchone()
            return str(row[0]) if row else default

    # ── 授权认证（申请 → 管理员审批 → 白名单）───────────────────────────────
    async def auth_get(self, user_id: int) -> dict[str, Any] | None:
        async with self.connection() as db:
            cur = await db.execute("SELECT * FROM auth_users WHERE user_id=?", (int(user_id),))
            row = await cur.fetchone()
            return dict(row) if row else None

    async def get_or_create_agg_token(self, user_id: int) -> str:
        """SEC-02：取/发该用户的聚合·合集访问令牌（长期不变，/agg/ /collect/ 链接用）。

        仅授权链路的调用方应进入此函数；若 user 不在 auth_users（异常调用），
        落库为 blocked——token 可发但 allowed() 恒 False，不会因此越权。
        """
        uid = int(user_id)
        async with self.connection() as db:
            cur = await db.execute("SELECT agg_token FROM auth_users WHERE user_id=?", (uid,))
            row = await cur.fetchone()
            if row and row[0]:
                return str(row[0])
            token = secrets.token_urlsafe(12)
            upd = await db.execute(
                "UPDATE auth_users SET agg_token=? WHERE user_id=?", (token, uid)
            )
            if upd.rowcount == 0:
                await db.execute(
                    "INSERT INTO auth_users(user_id,status,agg_token) VALUES(?,'blocked',?)",
                    (uid, token),
                )
            await db.commit()
            return token

    async def user_id_by_agg_token(self, token: str) -> int | None:
        """SEC-02：token -> user_id；查无返回 None（handler 统一 404，不泄露存在性）。"""
        if not token or len(str(token)) > 128:
            return None
        async with self.connection() as db:
            cur = await db.execute(
                "SELECT user_id FROM auth_users WHERE agg_token=?", (str(token),)
            )
            row = await cur.fetchone()
            return int(row[0]) if row else None

    async def auth_is_approved(self, user_id: int) -> bool:
        row = await self.auth_get(user_id)
        return bool(row and row.get("status") == "approved")

    async def auth_request(self, user_id: int, name: str, username: str) -> bool:
        """登记一条申请；已在队列中则不重复插入（返回 False）。"""
        async with self.connection() as db:
            cur = await db.execute(
                "SELECT status FROM auth_users WHERE user_id=?", (int(user_id),)
            )
            row = await cur.fetchone()
            if row and row["status"] == "pending":
                return False
            await db.execute(
                """INSERT INTO auth_users(user_id,status,name,username,requested_at)
                VALUES(?,?,?,?,?)
                ON CONFLICT(user_id) DO UPDATE SET
                    status='pending', name=excluded.name, username=excluded.username,
                    requested_at=excluded.requested_at, decided_at=NULL, decided_by=NULL""",
                (int(user_id), "pending", name, username, int(time.time())),
            )
            await db.commit()
            return True

    async def auth_decide(self, user_id: int, approved: bool, by: int) -> dict[str, Any] | None:
        """批准或拒绝一条申请，返回被处理的记录（不存在则 None）。"""
        async with self.connection() as db:
            cur = await db.execute("SELECT * FROM auth_users WHERE user_id=?", (int(user_id),))
            row = await cur.fetchone()
            if not row:
                return None
            rec = dict(row)
            await db.execute(
                "UPDATE auth_users SET status=?, decided_at=?, decided_by=? WHERE user_id=?",
                ("approved" if approved else "rejected", int(time.time()), int(by), int(user_id)),
            )
            await db.commit()
            return rec

    async def auth_revoke(self, user_id: int) -> bool:
        async with self.connection() as db:
            cur = await db.execute(
                "SELECT status FROM auth_users WHERE user_id=?", (int(user_id),)
            )
            row = await cur.fetchone()
            if not row or row["status"] != "approved":
                return False
            await db.execute(
                "UPDATE auth_users SET status='revoked', decided_at=? WHERE user_id=?",
                (int(time.time()), int(user_id)),
            )
            await db.commit()
            return True

    async def auth_list(self, status: str) -> list[dict[str, Any]]:
        async with self.connection() as db:
            cur = await db.execute(
                "SELECT * FROM auth_users WHERE status=? ORDER BY COALESCE(requested_at, decided_at) DESC",
                (status,),
            )
            return [dict(r) for r in await cur.fetchall()]

    async def auth_approved_ids(self) -> set[int]:
        async with self.connection() as db:
            cur = await db.execute("SELECT user_id FROM auth_users WHERE status='approved'")
            return {int(r[0]) for r in await cur.fetchall()}

    async def get_short(self, code: str) -> dict[str, Any] | None:
        async with self.connection() as db:
            cur = await db.execute("SELECT * FROM short_links WHERE code=?", (code,))
            row = await cur.fetchone()
            return dict(row) if row else None

    async def create_share(
        self,
        sender_id: int,
        sender_name: str,
        content: str,
        max_views: int = 1,
        target_user_id: int | None = None,
        duration_minutes: int = 10,
    ) -> str:
        code = secrets.token_urlsafe(8)
        now = int(time.time())
        expire_at = now + max(1, duration_minutes) * 60
        async with self.connection() as db:
            await db.execute(
                """INSERT INTO shares
                (code, sender_id, sender_name, content, max_views, claimed_count, target_user_id, expire_at, created_at)
                VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?)""",
                (code, sender_id, sender_name, content, max_views, target_user_id, expire_at, now),
            )
            await db.commit()
        return code

    async def get_share(self, code: str) -> dict[str, Any] | None:
        async with self.connection() as db:
            cur = await db.execute("SELECT * FROM shares WHERE code=?", (code,))
            row = await cur.fetchone()
            return dict(row) if row else None

    async def bind_inline_message_id(self, code: str, inline_message_id: str) -> bool:
        async with self.connection() as db:
            cur = await db.execute(
                "UPDATE shares SET inline_message_id=? WHERE code=?", (inline_message_id, code)
            )
            await db.commit()
            return cur.rowcount > 0

    async def claim_share(self, code: str, user_id: int) -> tuple[bool, str, dict[str, Any] | None]:
        """Claim a share item.

        Returns (success, message, share_dict).
        """
        now = int(time.time())
        async with self.connection() as db:
            cur = await db.execute("SELECT * FROM shares WHERE code=?", (code,))
            row = await cur.fetchone()
            if not row:
                return False, "分享不存在或已被删除", None
            share = dict(row)

            if share["expire_at"] < now:
                return False, "⚠️ 该分享已过期！", share

            if share["target_user_id"] and share["target_user_id"] != user_id:
                return False, f"🚫 仅指定用户 (ID: {share['target_user_id']}) 可查看！", share

            # 检查是否该用户已经领取过
            cur = await db.execute(
                "SELECT 1 FROM share_claims WHERE share_code=? AND user_id=?", (code, user_id)
            )
            if await cur.fetchone():
                # 已领过的人可重复查看内容，但不扣减份数
                return True, "已再次查看", share

            # 2026-11-27：原来的「先查份数、再 INSERT、再 +1」不是原子的 ——
            # 连点两下能领两份，UNIQUE(share_code,user_id) 冲突还会把
            # IntegrityError 冒到全局 handler（用户看到「操作失败」）。
            # 改成条件 UPDATE 抢占名额，抢占成功才插 claim。
            await db.execute("BEGIN IMMEDIATE")
            try:
                cur = await db.execute(
                    "UPDATE shares SET claimed_count = claimed_count + 1 "
                    "WHERE code=? AND claimed_count < max_views",
                    (code,),
                )
                if cur.rowcount != 1:
                    await db.rollback()
                    cur = await db.execute("SELECT * FROM shares WHERE code=?", (code,))
                    row2 = await cur.fetchone()
                    return False, "⚠️ 份数已领完！", dict(row2) if row2 else share
                try:
                    await db.execute(
                        "INSERT INTO share_claims(share_code, user_id, claimed_at) VALUES(?, ?, ?)",
                        (code, user_id, now),
                    )
                except sqlite3.IntegrityError:
                    # 并发下已被同一个用户抢先领过：回滚名额，按「再次查看」处理
                    await db.rollback()
                    cur = await db.execute("SELECT * FROM shares WHERE code=?", (code,))
                    row2 = await cur.fetchone()
                    return True, "已再次查看", dict(row2) if row2 else share
                await db.commit()
            except Exception:  # noqa: BLE001
                with suppress(Exception):
                    await db.rollback()
                raise

            # 重新拉取最新数据
            cur = await db.execute("SELECT * FROM shares WHERE code=?", (code,))
            row2 = await cur.fetchone()
            return True, "领取成功", dict(row2) if row2 else share


def nodes_of(sub: dict[str, Any]) -> list[dict[str, Any]]:
    try:
        data = json.loads(sub.get("nodes_json") or "[]")
        return data if isinstance(data, list) else []
    except Exception:
        return []
