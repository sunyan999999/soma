"""
L2 场景块存储 — SQLite 持久化 + Markdown 白盒输出。

Scene（场景块）是对多条情节记忆的主题聚合。SceneStore 采用双层存储：
- SQLite 数据库：结构化元数据，高效检索和关联追溯
- Markdown 文件：人类可读的完整内容，用于调试和审查
"""

import json
import logging
import os
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

from soma.abc import BaseMemoryStore
from soma.db import close_store_connection, open_store_connection

_log = logging.getLogger("soma.memory.scene")

SCHEMA_VERSION = 1


class SceneStore(BaseMemoryStore):
    """L2 场景块存储 — 将多条相关情节记忆聚合为主题场景"""

    def __init__(self, persist_dir: Path, collection_name: str = "scenes"):
        persist_dir.mkdir(parents=True, exist_ok=True)
        self._db_path = persist_dir / f"{collection_name}.db"
        self._md_dir = persist_dir / collection_name
        self._md_dir.mkdir(parents=True, exist_ok=True)
        self._conn = open_store_connection(self._db_path)
        self._create_table()

    def _create_table(self):
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA cache_size=-8000")
        self._conn.execute("PRAGMA busy_timeout=15000")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS scenes (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL,
                summary TEXT NOT NULL,
                tags TEXT DEFAULT '[]',
                evidence_ids TEXT NOT NULL DEFAULT '[]',
                importance REAL DEFAULT 0.5,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                md_path TEXT NOT NULL DEFAULT '',
                schema_version INTEGER DEFAULT 1
            )
            """
        )
        for col_def, col_name in [
            ("INTEGER DEFAULT 1", "schema_version"),
        ]:
            try:
                self._conn.execute(
                    f"ALTER TABLE scenes ADD COLUMN {col_name} {col_def}"
                )
            except sqlite3.OperationalError:
                pass
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_scenes_user ON scenes(user_id)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_scenes_created ON scenes(created_at DESC)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_scenes_importance ON scenes(importance DESC)"
        )
        # ★ 2026-11-18: 跨进程捕获租约（见 try_begin_capture 的说明）
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS capture_cursor (
                user_id TEXT PRIMARY KEY,
                last_rowid INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS capture_lease (
                user_id TEXT PRIMARY KEY,
                owner TEXT NOT NULL DEFAULT '',
                in_flight_until REAL NOT NULL DEFAULT 0,
                cooldown_until REAL NOT NULL DEFAULT 0,
                last_profile_at INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        # 旧库补列（幂等）—— last_profile_at 是 2.0.24 加的
        try:
            self._conn.execute(
                "ALTER TABLE capture_lease ADD COLUMN "
                "last_profile_at INTEGER NOT NULL DEFAULT 0"
            )
        except sqlite3.OperationalError:
            pass
        self._conn.commit()

    def capture_cursor(self, user_id: str = "") -> int:
        """返回该用户已捕获到哪条 L1（rowid），0 = 还没开始（v2.0.45）。"""
        row = self._conn.execute(
            "SELECT last_rowid FROM capture_cursor WHERE user_id = ?",
            (user_id or "",),
        ).fetchone()
        return int(row["last_rowid"]) if row else 0

    def set_capture_cursor(self, user_id: str, rowid: int) -> None:
        """推进捕获游标（只增不减，避免并发回退）。"""
        self._conn.execute(
            "INSERT INTO capture_cursor (user_id, last_rowid) VALUES (?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET "
            "last_rowid = MAX(last_rowid, excluded.last_rowid)",
            (user_id or "", int(rowid)),
        )
        self._conn.commit()

    def try_advance_profile_marker(
        self, user_id: str, current_total: int, interval: int,
    ) -> bool:
        """是否该更新 L3 画像：**达到或超过**阈值就触发，并把阈值推进。

        ★ 2026-11-24（下游生产实测）：原来的触发条件是

            total = self._total_scenes_created.get(uid, 0)   # 进程内内存计数
            if total > 0 and total % profile_scene_interval == 0:

        两个缺陷叠加，导致 L3 **几乎永不触发**：

        1. **必须"正好"是 10 的整数倍**。实测场景增长序列是
           8 → 13 → 19 → 25（每次捕获 3~8 条），每次都跨过 10/20，
           永远不相等 → 一次都没触发过。批量不固定时这是必然踩中的。
        2. **计数是进程内的内存字典**，不持久、不跨 worker。CLI 新进程里读到
           的是空 dict，重启归零，多 worker 各记各的。

        修法：计数改用库里的真实场景数（`scene_store.count()`，天然持久且跨
        进程），阈值存在这张表里。判断改成「>= 阈值就触发并推进」，用一条
        带条件的 UPDATE 保证跨进程原子（多个 worker 同时到达也只有一次生效）。

        返回 True 表示本次调用赢得了这次画像更新。
        """
        if interval <= 0:
            interval = 1
        try:
            with self._conn:
                # 保证有行（首次可能还没有租约记录）
                self._conn.execute(
                    "INSERT OR IGNORE INTO capture_lease"
                    "(user_id, owner, in_flight_until, cooldown_until, last_profile_at) "
                    "VALUES(?, '', 0, 0, 0)", (user_id,),
                )
                cur = self._conn.execute(
                    "UPDATE capture_lease SET last_profile_at = ? "
                    "WHERE user_id = ? AND last_profile_at + ? <= ?",
                    (current_total, user_id, interval, current_total),
                )
            return cur.rowcount > 0
        except sqlite3.Error:
            _log.warning("推进 L3 画像标记失败", exc_info=True)
            return False

    def profile_marker(self, user_id: str) -> int:
        """当前画像标记（该用户上次更新画像时的场景数），用于诊断。"""
        try:
            row = self._conn.execute(
                "SELECT last_profile_at FROM capture_lease WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        except sqlite3.Error:
            return 0
        return int(row["last_profile_at"]) if row is not None else 0

    # ── 跨进程捕获租约（2026-11-18）─────────────────────────────
    #
    # 背景：生产用 uvicorn --workers 3，每个 worker 各持一份 SOMA 实例，
    # CapturePipeline 的节流状态（_last_capture_time 等）都是**进程内**的。
    # 结果：同一批记忆被三个 worker 各抽一次，产出语义重复、措辞不同的场景
    # （实测：「信任体系与文化赋能」vs「信任体系与企业文化落地」）。
    #
    # 用 SQLite 做租约是这里最自然的选择：它本来就跨进程共享，不需要额外
    # 依赖（fcntl 在 Windows 上没有、portalocker 要装包），scenes.db 已经
    # 是 WAL + busy_timeout=15s。
    #
    # 两个时间字段：
    #   in_flight_until —— 正在抽取中，防止并发（第二个 worker 直接跳过）
    #   cooldown_until  —— 抽取完成后的冷却期，等价于**跨进程的**
    #                      _last_capture_time；force=True 可跳过冷却，
    #                      但仍不能与正在进行的捕获并发。

    def try_begin_capture(
        self, user_id: str, *, force: bool = False,
        min_interval: float = 300.0, lease_seconds: float = 180.0,
    ) -> Optional[str]:
        """尝试获取跨进程捕获租约。

        返回 owner 标识（拿到时）；返回 None 表示**这次不该抽**（别人正在
        抽，或还在冷却期）。异常时 fail-open：返回一个伪 owner 让调用方
        照常执行 —— 拿不到锁最多是回到重复捕获，比整个功能停摆好。
        """
        owner = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
        now = time.time()
        try:
            # ⚠️ 必须是**单条**条件写入。第一版写成「SELECT 判断 → INSERT」，
            #    两个线程并发时都读到「没有行」，于是都插进去了（实测两个都
            #    拿到租约）。SQLite 的 `with conn` 是 deferred 事务，SELECT
            #    不开启写锁 —— 读-判断-写天然有竞态。
            #    放在一条 INSERT ... ON CONFLICT ... WHERE 里，由数据库在写锁
            #    保护下完成判断，才是原子的。
            with self._conn:
                cur = self._conn.execute(
                    "INSERT INTO capture_lease"
                    "(user_id, owner, in_flight_until, cooldown_until) "
                    "VALUES(?, ?, ?, 0) "
                    "ON CONFLICT(user_id) DO UPDATE SET "
                    "owner = excluded.owner, "
                    "in_flight_until = excluded.in_flight_until "
                    "WHERE capture_lease.in_flight_until <= ? "
                    "  AND (? = 1 OR capture_lease.cooldown_until <= ?)",
                    (user_id, owner, now + lease_seconds,
                     now, 1 if force else 0, now),
                )
            if cur.rowcount == 0:
                return None          # 别人正在抽 / 还在冷却期
            return owner
        except sqlite3.Error:
            _log.warning("获取捕获租约失败，本次不加锁（fail-open）", exc_info=True)
            return f"unlocked-{owner}"

    def end_capture(
        self, user_id: str, owner: str, *, cooldown: float = 300.0,
    ) -> None:
        """释放租约并进入冷却。owner 不匹配（或没拿到锁）时静默无操作。"""
        try:
            with self._conn:
                self._conn.execute(
                    "UPDATE capture_lease SET in_flight_until = 0, cooldown_until = ? "
                    "WHERE user_id = ? AND owner = ?",
                    (time.time() + cooldown, user_id, owner),
                )
        except sqlite3.Error:
            _log.debug("释放捕获租约失败（可忽略，靠过期自愈）", exc_info=True)

    def capture_lease_state(self, user_id: str) -> Dict[str, float]:
        """只读查看租约状态（诊断/监控用）。"""
        try:
            row = self._conn.execute(
                "SELECT in_flight_until, cooldown_until FROM capture_lease "
                "WHERE user_id = ?", (user_id,),
            ).fetchone()
        except sqlite3.Error:
            return {}
        if row is None:
            return {}
        now = time.time()
        return {
            "in_flight_for_s": max(0.0, float(row["in_flight_until"]) - now),
            "cooldown_for_s": max(0.0, float(row["cooldown_until"]) - now),
        }

    # ── 公共 API ──

    def add_scene(
        self,
        title: str,
        summary: str,
        tags: Optional[List[str]] = None,
        evidence_ids: Optional[List[str]] = None,
        importance: float = 0.5,
        user_id: str = "",
    ) -> str:
        """添加场景块，返回 scene_id。同用户+同标题自动去重。"""
        existing = self._conn.execute(
            "SELECT id FROM scenes WHERE user_id = ? AND title = ? LIMIT 1",
            (user_id, title),
        ).fetchone()
        if existing:
            return existing["id"]

        scene_id = uuid.uuid4().hex
        now = datetime.now(timezone.utc).timestamp()
        tags_json = json.dumps(tags or [], ensure_ascii=False)
        evidence_json = json.dumps(evidence_ids or [], ensure_ascii=False)
        md_path = str(self._md_dir / f"scene_{scene_id[:12]}.md")

        self._conn.execute(
            """INSERT INTO scenes (id, user_id, title, summary, tags, evidence_ids,
               importance, created_at, updated_at, md_path)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (scene_id, user_id, title, summary, tags_json, evidence_json,
             importance, now, now, md_path),
        )
        self._conn.commit()
        self._write_markdown(scene_id)
        _log.debug("Scene added: %s (user=%s)", title, user_id)
        return scene_id

    def get_scene(self, scene_id: str) -> Optional[Dict]:
        """按 ID 获取单个场景"""
        row = self._conn.execute(
            "SELECT * FROM scenes WHERE id = ?", (scene_id,)
        ).fetchone()
        if not row:
            return None
        return self._row_to_dict(row)

    def get_scenes(
        self,
        user_id: str = "",
        top_k: int = 10,
        min_importance: float = 0.0,
    ) -> List[Dict]:
        """获取场景列表，按重要性降序"""
        rows = self._conn.execute(
            "SELECT * FROM scenes WHERE user_id = ? AND importance >= ? "
            "ORDER BY importance DESC, created_at DESC LIMIT ?",
            (user_id, min_importance, top_k),
        ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def delete_scene(self, scene_id: str) -> bool:
        """删除场景及其 Markdown 文件"""
        row = self._conn.execute(
            "SELECT md_path FROM scenes WHERE id = ?", (scene_id,)
        ).fetchone()
        if not row:
            return False
        self._conn.execute("DELETE FROM scenes WHERE id = ?", (scene_id,))
        self._conn.commit()
        if row["md_path"]:
            try:
                Path(row["md_path"]).unlink(missing_ok=True)
            except OSError:
                pass
        return True

    def evidence_refs(self, user_id: str = "") -> List[str]:
        """返回所有场景引用的 L1 记忆 id（v2.0.43，分层压缩度量用）。

        只做统计，不加载完整场景对象 —— `get_scenes` 有 LIMIT，不能用来算覆盖率。
        """
        rows = self._conn.execute(
            "SELECT evidence_ids FROM scenes WHERE user_id = ?", (user_id,)
        ).fetchall()
        refs: List[str] = []
        for r in rows:
            try:
                refs.extend(json.loads(r["evidence_ids"] or "[]"))
            except (ValueError, TypeError):
                continue
        return refs

    def count(self, user_id: str = "") -> int:
        """返回场景总数"""
        if user_id:
            return self._conn.execute(
                "SELECT COUNT(*) FROM scenes WHERE user_id = ?", (user_id,)
            ).fetchone()[0]
        return self._conn.execute(
            "SELECT COUNT(*) FROM scenes"
        ).fetchone()[0]

    def generate_markdown(self, scene_id: str) -> str:
        """生成指定场景的 Markdown 文档"""
        scene = self.get_scene(scene_id)
        if not scene:
            return ""
        return self._format_scene_md(scene)

    def close(self):
        """关闭数据库连接"""
        close_store_connection(self._conn)

    # ── 基类兼容接口 ──

    def store(self, content: str, context: Optional[dict] = None,
              importance: float = 0.5) -> str:
        ctx = context or {}
        return self.add_scene(
            title=ctx.get("title", content[:60]),
            summary=content,
            tags=ctx.get("tags"),
            evidence_ids=ctx.get("evidence_ids"),
            importance=importance,
            user_id=ctx.get("user_id", ""),
        )

    def query(self, query_text: str, top_k: int = 10) -> List[Dict]:
        rows = self._conn.execute(
            "SELECT * FROM scenes WHERE title LIKE ? OR summary LIKE ? "
            "ORDER BY importance DESC LIMIT ?",
            (f"%{query_text}%", f"%{query_text}%", top_k),
        ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def delete(self, memory_id: str) -> bool:
        return self.delete_scene(memory_id)

    # ── 内部辅助 ──

    def _row_to_dict(self, row: sqlite3.Row) -> Dict:
        return {
            "id": row["id"],
            "user_id": row["user_id"],
            "title": row["title"],
            "summary": row["summary"],
            "tags": json.loads(row["tags"]),
            "evidence_ids": json.loads(row["evidence_ids"]),
            "importance": row["importance"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "md_path": row["md_path"],
        }

    def _format_scene_md(self, scene: Dict) -> str:
        tags = scene.get("tags", [])
        evidence = scene.get("evidence_ids", [])
        created = datetime.fromtimestamp(
            scene["created_at"], tz=timezone.utc
        ).strftime("%Y-%m-%d %H:%M:%S UTC")

        lines = [
            f"# Scene: {scene['title']}",
            f"- **ID**: `{scene['id']}`",
            f"- **User**: {scene['user_id'] or '(default)'}",
            f"- **Time**: {created}",
            f"- **Importance**: {scene['importance']:.2f}",
            "",
            "## Summary",
            scene["summary"],
            "",
        ]
        if tags:
            lines.append("## Tags")
            lines.extend(f"- {t}" for t in tags)
            lines.append("")
        if evidence:
            lines.append("## Evidence (Linked Episodic Memories)")
            lines.extend(f"- `[{eid[:12]}...]` — see episodic store" for eid in evidence[:20])
            lines.append("")
        return "\n".join(lines)

    def _write_markdown(self, scene_id: str):
        md = self.generate_markdown(scene_id)
        if not md:
            return
        scene = self.get_scene(scene_id)
        if scene and scene.get("md_path"):
            try:
                Path(scene["md_path"]).write_text(md, encoding="utf-8")
            except OSError as exc:
                _log.warning("Markdown 写入失败: %s", exc)
