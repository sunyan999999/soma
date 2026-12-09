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
                final_prompt_chars INTEGER NOT NULL DEFAULT 0,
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
        # v2.0.52 迁移：老库没有 final_prompt_chars（实际送模长度）
        cols = {r[1] for r in self._conn.execute("PRAGMA table_info(answer_traces)")}
        if "final_prompt_chars" not in cols:
            self._conn.execute(
                "ALTER TABLE answer_traces "
                "ADD COLUMN final_prompt_chars INTEGER NOT NULL DEFAULT 0")
        self._conn.commit()

    # ── 写入 ────────────────────────────────────────────

    def record(
        self,
        answer_id: str,
        *,
        user_id: str = "",
        injected: Optional[List[Any]] = None,
        prompt_chars: int = 0,
        final_prompt_chars: Optional[int] = None,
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
                personal_count, global_count, prompt_chars, final_prompt_chars,
                confidence, framework_mode)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                str(answer_id), user_id or "", now,
                json.dumps(ids, ensure_ascii=False),
                json.dumps(ages, ensure_ascii=False),
                personal, global_,
                int(prompt_chars),
                int(final_prompt_chars if final_prompt_chars is not None
                    else prompt_chars),
                float(confidence), framework_mode or "",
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

        ## 三个口径必须分开（v2.0.52 修复）

        v2.0.51 第一版有四处错，下游验收全部抓到：

        1. **`days` 一传就报 `ambiguous column name: created_at`** ——
           JOIN 之后 `created_at` 两张表都有。所有条件现在都带表别名。
        2. **中位数算成「上中位数」** —— `[1, 3]` 返回 3.0，正确是 2.0。
        3. **孤儿反馈进了正评比例** —— 孤儿是埋点没接通的信号，
           不该混进满意度。
        4. **没校验反馈归属** —— A 能给 B 的回答点赞。现在归属不一致记为
           `attribution_mismatch`，并从正评比例里剔除。

        ## 三个率，别混

        · `positive_rate`     —— **有 trace 且归属一致**的反馈里的正评占比
        · `feedback_coverage` —— 有 trace 且有反馈的回答 / trace 总数（≤ 1）
        · `orphan_feedback`   —— answer_id 找不到 trace 的反馈（埋点没接通）
        """
        cutoff = (time.time() - days * 86400) if days is not None else None

        def _w(prefix: str, extra: Optional[str] = None) -> tuple[str, list]:
            """构造带表别名的 WHERE 片段。prefix 形如 'f.' 或 't.'。"""
            parts, vals = ["1=1"], []
            if user_id:
                parts.append(f"{prefix}user_id = ?")
                vals.append(user_id)
            if cutoff is not None:
                parts.append(f"{prefix}created_at >= ?")
                vals.append(cutoff)
            if extra:
                parts.append(extra)
            return " AND ".join(parts), vals

        # ── 1. 反馈总数（所有反馈，含孤儿/归属不一致）
        f_clause, f_vals = _w("f.")
        row = self._conn.execute(
            f"""SELECT COUNT(*), SUM(f.positive) FROM answer_feedback f
                WHERE {f_clause}""", f_vals
        ).fetchone()
        n_feedback = int(row[0] or 0)
        n_positive = int(row[1] or 0)

        # ── 2. 有 trace 且归属一致的反馈（这才是可信的正评分母）
        #
        # ★ v2.0.53：时间窗必须按**回答时间**（t.created_at）卡，不能按反馈时间。
        #   否则会出现「8 天前的回答今天被评价」的情形：
        #     · 分母只数窗口内的回答（1 条）
        #     · 分子却数窗口内的反馈（2 条，含那条 8 天前回答的）
        #     → 覆盖率算出 2.0（>1），下游实测复现。
        #   反馈事件本身的时间窗另报，不混进覆盖率。
        good_clause, good_vals = _w(
            "f.", "t.answer_id IS NOT NULL AND (f.user_id = t.user_id OR f.user_id = '')")
        # 把 f.created_at 的条件换成 t.created_at
        if cutoff is not None:
            good_clause = good_clause.replace(
                "f.created_at >= ?", "t.created_at >= ?")
        crow = self._conn.execute(
            f"""SELECT COUNT(*), SUM(f.positive) FROM answer_feedback f
                JOIN answer_traces t ON f.answer_id = t.answer_id
                WHERE {good_clause}""", good_vals
        ).fetchone()
        n_good, n_good_positive = int(crow[0] or 0), int(crow[1] or 0)

        # ── 3. 孤儿：answer_id 找不到 trace
        orph_clause, orph_vals = _w("f.", "t.answer_id IS NULL")
        n_orphan = int(self._conn.execute(
            f"""SELECT COUNT(*) FROM answer_feedback f
                LEFT JOIN answer_traces t ON f.answer_id = t.answer_id
                WHERE {orph_clause}""", orph_vals
        ).fetchone()[0] or 0)

        # ── 4. 归属不一致：反馈人和回答归属不是同一人
        mism_clause, mism_vals = _w(
            "f.", "t.answer_id IS NOT NULL AND f.user_id != '' AND t.user_id != '' "
                  "AND f.user_id != t.user_id")
        n_mismatch = int(self._conn.execute(
            f"""SELECT COUNT(*) FROM answer_feedback f
                JOIN answer_traces t ON f.answer_id = t.answer_id
                WHERE {mism_clause}""", mism_vals
        ).fetchone()[0] or 0)

        # ── 追踪
        t_clause, t_vals = _w("t.")
        trow = self._conn.execute(
            f"""SELECT COUNT(*), AVG(t.personal_count), AVG(t.global_count),
                       AVG(t.prompt_chars), AVG(t.confidence)
                FROM answer_traces t WHERE {t_clause}""", t_vals
        ).fetchone()
        n_traced = int(trow[0] or 0)

        # ── 注入记忆年龄中位数
        age_rows = self._conn.execute(
            f"""SELECT t.injected_ages FROM answer_traces t WHERE {t_clause}""", t_vals
        ).fetchall()
        ages: List[float] = []
        for (raw,) in age_rows:
            try:
                ages.extend(json.loads(raw or "[]"))
            except Exception:
                continue
        ages.sort()
        if not ages:
            median_age = None
        elif len(ages) % 2 == 1:
            median_age = ages[len(ages) // 2]
        else:
            # ★ 偶数长度必须取中间两个的平均 —— v2.0.51 直接取 len//2 那个，
            #   对 [1,3] 返回 3.0（正确是 2.0）
            mid = len(ages) // 2
            median_age = (ages[mid - 1] + ages[mid]) / 2.0
        if median_age is not None:
            median_age = round(median_age, 3)

        # ── 最终送模长度与追踪长度是否一致（v2.0.52 新增自检）
        # v2.0.51 因为 reason 调了 respond（管道会重新组装 prompt），
        # trace 记的和实际送模的能差 2979 字符。修好后这里应该恒为 0。
        prompt_mismatch = int(self._conn.execute(
            f"""SELECT COUNT(*) FROM answer_traces t
                WHERE {t_clause} AND t.framework_mode != 'template'
                  AND t.prompt_chars > 0 AND t.final_prompt_chars > 0
                  AND t.prompt_chars != t.final_prompt_chars""", t_vals
        ).fetchone()[0] or 0)

        return {
            "answers_traced": n_traced,
            "feedback_count": n_feedback,
            "positive_count": n_positive,
            # ★ 正评比例只用「有 trace 且归属一致」的反馈
            "positive_rate": (round(n_good_positive / n_good, 4)
                              if n_good else None),
            "feedback_coverage": round(n_good / n_traced, 4) if n_traced else 0.0,
            "orphan_feedback": n_orphan,
            "attribution_mismatch": n_mismatch,
            "prompt_len_mismatch": prompt_mismatch,
            "avg_injected_personal": round(trow[1], 2) if trow[1] is not None else 0.0,
            "avg_injected_global": round(trow[2], 2) if trow[2] is not None else 0.0,
            "avg_prompt_chars": round(trow[3], 0) if trow[3] is not None else 0,
            "avg_confidence": round(trow[4], 3) if trow[4] is not None else 0.0,
            "median_memory_age_days": median_age,
            "note": (
                "positive_rate 的分母是「有 trace 且归属一致」的反馈数，"
                "孤儿反馈(orphan_feedback)与归属不一致(attribution_mismatch)都不计入。"
                "feedback_coverage 才是「有多少回答被评过」。"
                "prompt_len_mismatch > 0 说明 trace 记的长度与实际送模不一致（埋点失真）。"
            ),
        }

    def get_trace(self, answer_id: str) -> Optional[Dict[str, Any]]:
        row = self._conn.execute(
            """SELECT answer_id, user_id, created_at, injected_ids, injected_ages,
                      personal_count, global_count, prompt_chars, final_prompt_chars,
                      confidence, framework_mode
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
            "final_prompt_chars": row[8],
            "confidence": row[9],
            "framework_mode": row[10],
        }

    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:
            pass
