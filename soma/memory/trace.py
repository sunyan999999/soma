"""v2.0.51: 回答级追踪与反馈（可测量性基础设施）。

## 为什么需要这个

下游（零熵智库）的生产数据说明了一件事：

    129 个账号、30,436 条用户消息，**产品里没有点赞/点踩入口**。
    想算「回答好评率」，只能靠自然语言识别 —— 30,355 条回答里
    只识别出 59-77 条正向信号（约 0.3%），负向信号不足 5 个账号。

也就是说，**「用户满意度高」这句话在数据上无法验证**。

同样，线上监控的 `memory_count` 是**候选数**，不是最终进 prompt 的条数：

    2026-12-01~07，27 个账号，713 次激活，每次平均 2.95 条候选

但该用户可能有 336 条存量记忆。**存了 336 条，用了 3 条** ——
这个断层是「记忆很多但感觉不到」的根源，而现有日志无法证明它。

所以在改任何行为之前，先把「注入了什么」和「用户满不满意」变成可查询的事实。

## 两张表

  · `answer_traces`   —— 每次回答最终注入了哪几条记忆（含年龄、来源）
  · `answer_feedback` —— 每条回答的正负反馈

`answer_id` 是两者的连接键。产品层拿到 answer_id 就能挂按钮。
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from soma.db import open_store_connection


class AnswerTraceStore:
    """回答追踪与反馈的存储（append-only）。"""

    def __init__(self, persist_dir: Path, db_name: str = "answer_traces"):
        persist_dir = Path(persist_dir)
        persist_dir.mkdir(parents=True, exist_ok=True)
        self._db_path = persist_dir / f"{db_name}.db"
        self._conn = open_store_connection(self._db_path)
        self._create_tables()

    # ── 建表 ────────────────────────────────────────────

    def _create_tables(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS answer_traces (
                answer_id      TEXT PRIMARY KEY,
                user_id        TEXT NOT NULL DEFAULT '',
                created_at     REAL NOT NULL,
                injected_ids   TEXT NOT NULL DEFAULT '[]',
                injected_ages  TEXT NOT NULL DEFAULT '[]',
                personal_count INTEGER NOT NULL DEFAULT 0,
                global_count   INTEGER NOT NULL DEFAULT 0,
                prompt_chars   INTEGER NOT NULL DEFAULT 0,
                confidence     REAL NOT NULL DEFAULT 0,
                framework_mode TEXT NOT NULL DEFAULT ''
            );

            CREATE INDEX IF NOT EXISTS idx_trace_user_time
                ON answer_traces(user_id, created_at);

            CREATE TABLE IF NOT EXISTS answer_feedback (
                answer_id  TEXT PRIMARY KEY,
                user_id    TEXT NOT NULL DEFAULT '',
                positive   INTEGER NOT NULL,
                created_at REAL NOT NULL,
                note       TEXT NOT NULL DEFAULT ''
            );

            CREATE INDEX IF NOT EXISTS idx_feedback_user
                ON answer_feedback(user_id);
            """
        )
        self._conn.commit()

    # ── 写入 ────────────────────────────────────────────

    def record(
        self,
        answer_id: str,
        *,
        user_id: str = "",
        injected: Optional[List[Any]] = None,
        prompt_chars: int = 0,
        confidence: float = 0.0,
        framework_mode: str = "",
        now: Optional[float] = None,
    ) -> None:
        """记录一次回答最终注入了哪些记忆。

        `injected` 接受 ActivatedMemory / MemoryUnit / 裸 dict 三种形态 ——
        调用方不一定都走同一条路径，这里做归一化。
        """
        injected = injected or []
        ids: List[str] = []
        ages: List[float] = []
        personal = 0
        global_ = 0
        now = now if now is not None else time.time()

        for item in injected:
            mem = getattr(item, "memory", item)
            mid = getattr(mem, "id", None) or (
                mem.get("id") if isinstance(mem, dict) else None)
            if not mid:
                continue
            ids.append(str(mid))

            ts = getattr(mem, "timestamp", None)
            if ts is None and isinstance(mem, dict):
                ts = mem.get("timestamp")
            if isinstance(ts, (int, float)) and ts > 0:
                ages.append(round((now - float(ts)) / 86400.0, 3))

            uid = getattr(mem, "user_id", None)
            if uid is None and isinstance(mem, dict):
                uid = mem.get("user_id", "")
            if uid == "":
                global_ += 1
            else:
                personal += 1

        self._conn.execute(
            """INSERT OR REPLACE INTO answer_traces
               (answer_id, user_id, created_at, injected_ids, injected_ages,
                personal_count, global_count, prompt_chars, confidence, framework_mode)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (
                str(answer_id), user_id or "", now,
                json.dumps(ids, ensure_ascii=False),
                json.dumps(ages, ensure_ascii=False),
                personal, global_,
                int(prompt_chars), float(confidence), framework_mode or "",
            ),
        )
        self._conn.commit()

    def add_feedback(
        self,
        answer_id: str,
        positive: bool,
        *,
        user_id: str = "",
        note: str = "",
        now: Optional[float] = None,
    ) -> bool:
        """写一条回答级反馈。同一 answer_id 后写覆盖前写。

        返回 True 表示该 answer_id 在 trace 里存在（可关联），
        否则仍写入，但标记为孤立反馈 —— 调用方据此判断埋点是否接通。
        """
        now = now if now is not None else time.time()
        known = self._conn.execute(
            "SELECT 1 FROM answer_traces WHERE answer_id = ?", (str(answer_id),)
        ).fetchone() is not None

        self._conn.execute(
            """INSERT OR REPLACE INTO answer_feedback
               (answer_id, user_id, positive, created_at, note)
               VALUES (?,?,?,?,?)""",
            (str(answer_id), user_id or "", 1 if positive else 0, now, note or ""),
        )
        self._conn.commit()
        return known

    # ── 读取 ────────────────────────────────────────────

    def stats(self, user_id: str = "", days: Optional[float] = None) -> Dict[str, Any]:
        """真实好评率 + 注入统计。

        `days` 只统计最近 N 天（None = 全部）。
        好评率的分母是**有效反馈数**，不是回答数 —— 没反馈不等于差评。
        """
        where, params = ["1=1"], []
        if user_id:
            where.append("user_id = ?")
            params.append(user_id)
        clause = " AND ".join(where)

        # 反馈
        f_where = list(where)
        f_params = list(params)
        if days is not None:
            f_where.append("created_at >= ?")
            f_params.append(time.time() - days * 86400)
        f_clause = " AND ".join(f_where)

        row = self._conn.execute(
            f"""SELECT COUNT(*), SUM(positive) FROM answer_feedback
                WHERE {f_clause}""", f_params
        ).fetchone()
        n_feedback = int(row[0] or 0)
        n_positive = int(row[1] or 0)

        # ★ 覆盖率必须用「有 trace 的反馈」，不能用「反馈数 / trace 数」——
        #   产品层传错 answer_id 时会产生孤儿反馈，那样算出来会 > 1（实测 2.0）。
        #   孤儿反馈是埋点没接通的信号，要单独报出来。
        cov_row = self._conn.execute(
            f"""SELECT COUNT(*) FROM answer_feedback f
                JOIN answer_traces t ON f.answer_id = t.answer_id
                WHERE {f_clause.replace('user_id', 'f.user_id')}""",
            f_params,
        ).fetchone()
        n_joined = int(cov_row[0] or 0)

        orphan_row = self._conn.execute(
            f"""SELECT COUNT(*) FROM answer_feedback f
                LEFT JOIN answer_traces t ON f.answer_id = t.answer_id
                WHERE t.answer_id IS NULL
                  AND {f_clause.replace('user_id', 'f.user_id')}""",
            f_params,
        ).fetchone()
        n_orphan = int(orphan_row[0] or 0)

        # 追踪
        t_where = list(where)
        t_params = list(params)
        if days is not None:
            t_where.append("created_at >= ?")
            t_params.append(time.time() - days * 86400)
        t_clause = " AND ".join(t_where)

        trow = self._conn.execute(
            f"""SELECT COUNT(*), AVG(personal_count), AVG(global_count),
                       AVG(prompt_chars), AVG(confidence)
                FROM answer_traces WHERE {t_clause}""", t_params
        ).fetchone()

        # 注入记忆的年龄中位数
        age_row = self._conn.execute(
            f"""SELECT injected_ages FROM answer_traces WHERE {t_clause}""", t_params
        ).fetchall()
        all_ages: List[float] = []
        for (raw,) in age_row:
            try:
                all_ages.extend(json.loads(raw or "[]"))
            except Exception:
                continue
        all_ages.sort()
        median_age = all_ages[len(all_ages) // 2] if all_ages else None

        n_traced = int(trow[0] or 0)
        return {
            "answers_traced": n_traced,
            "feedback_count": n_feedback,
            "positive_count": n_positive,
            "positive_rate": round(n_positive / n_feedback, 4) if n_feedback else None,
            # 覆盖率 = 既有 trace 又有反馈的回答 / 总 trace（恒 ≤ 1）
            "feedback_coverage": round(n_joined / n_traced, 4) if n_traced else 0.0,
            # 孤儿反馈：answer_id 找不到对应 trace —— 埋点没接通
            "orphan_feedback": n_orphan,
            "avg_injected_personal": round(trow[1], 2) if trow[1] is not None else 0.0,
            "avg_injected_global": round(trow[2], 2) if trow[2] is not None else 0.0,
            "avg_prompt_chars": round(trow[3], 0) if trow[3] is not None else 0,
            "avg_confidence": round(trow[4], 3) if trow[4] is not None else 0.0,
            "median_memory_age_days": median_age,
            "note": (
                "positive_rate 的分母是有效反馈数，不是回答数 —— "
                "没反馈不代表差评。feedback_coverage 才是「有多少回答被评过」。"
            ),
        }

    def get_trace(self, answer_id: str) -> Optional[Dict[str, Any]]:
        row = self._conn.execute(
            """SELECT answer_id, user_id, created_at, injected_ids, injected_ages,
                      personal_count, global_count, prompt_chars, confidence, framework_mode
               FROM answer_traces WHERE answer_id = ?""", (str(answer_id),)
        ).fetchone()
        if not row:
            return None
        return {
            "answer_id": row[0],
            "user_id": row[1],
            "created_at": row[2],
            "injected_ids": json.loads(row[3] or "[]"),
            "injected_ages": json.loads(row[4] or "[]"),
            "personal_count": row[5],
            "global_count": row[6],
            "prompt_chars": row[7],
            "confidence": row[8],
            "framework_mode": row[9],
        }

    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:
            pass
