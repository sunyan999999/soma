"""FTS5 + LIKE 关键词搜索共享工具。

episodic / skill 两个 store 的 query_by_keywords()
有相同的双路径搜索模式（FTS5 → LIKE 降级），此模块提取公共逻辑。

semantic store 因 FTS 列结构（subject/predicate/object 三列分开）
和 edge_id 去重逻辑差异较大，保持独立实现。
"""
from typing import Any, Callable, List, Optional
import sqlite3
import logging
from datetime import datetime, timezone

_log = logging.getLogger(__name__)


def fts5_keyword_search(
    conn: sqlite3.Connection,
    keywords: List[str],
    *,
    table_name: str,
    fts_table: str,
    search_cols: List[str],
    id_col: str = "id",
    time_col: str = "timestamp",
    importance_col: Optional[str] = "importance",
    user_col: str = "user_id",
    row_converter: Callable[[sqlite3.Row], Any],
    top_k: int = 5,
    user_id: str = "",
    max_age_days: Optional[float] = None,
    agent_col: str = "",
    agent_id: str = "",
    group_col: str = "",
    group_id: str = "",
    max_like_keywords: int = 3,
    include_global: bool = False,
) -> List[Any]:
    """FTS5 trigram + LIKE 降级的双路径关键词搜索。

    `include_global`（v2.0.49）：为 True 时，除了该用户自己的行，
    **还包含 `user_id = ''` 的公共知识**。

    为什么需要：语义三元组在 2.0.33 支持了 `include_global`，但这条情节
    记忆的检索路径一直单通道 —— `user_id=''` 的公共知识库对带 user_id
    的查询**完全不可见**。下游为此自打补丁，并指出删掉那套补丁会让公共
    知识库从所有用户检索里消失（2026-08-24「隔离修太狠、知识检索也没了」）。

    路径1: FTS5 MATCH（≥3字关键词，毫秒级）
    路径2: LIKE 兜底（1-2字短关键词）
    路径3: 纯 LIKE 回退（无FTS关键词时）

    支持三层隔离过滤：
    - user_id: 用户级隔离（精确匹配）
    - agent_id + group_id: agent级隔离（agent自己的 OR 组共享的）

    search_cols 指定 LIKE 搜索的目标列，例如 ["content", "context_json"]。
    FTS 搜索使用 fts_table MATCH，列已在 FTS 虚拟表定义中固定。

    `max_like_keywords`（2026-11-25，下游生产实测）：LIKE `%x%` 用不上索引，
    每个短词都要在**每一行**上评估 —— 成本 O(词数 × 行数)。32k 库实测
    4 词 55ms / 8 词 94ms / 10 词 111ms，而一次 activate 会传 8~20 个
    2 字词。截到前 N 个（调用方保证主关键词排前面）能砍掉大头。
    """
    if not keywords:
        return []

    fts_keywords = [kw for kw in keywords if len(kw) >= 3]
    # 短词走 LIKE 全表扫描，数量必须封顶（见 docstring）
    like_keywords = [kw for kw in keywords if len(kw) < 3][:max(1, max_like_keywords)]

    seen_ids: set = set()
    results: List[Any] = []

    # ── 排序子句 ──────────────────────────────────────
    order_clause = f"t.{time_col} DESC"
    if importance_col is not None:
        order_clause += f", t.{importance_col} DESC"
    # 稳定次键：时间和重要度都可能并列，没有它时 LIMIT 边界上返回哪几条
    # 由 SQLite 的执行计划决定（未定义），同一查询重复跑就能拿到不同结果。
    #
    # 用 rowid 而不是 id：episodic 的主键是 UUID 文本，按字符串排序虽然也
    # 稳定，但顺序是任意的；rowid 是插入顺序，等于「并列时后写入的优先」。
    order_clause += ", t.rowid DESC"

    # ── 时间窗口 / 用户 / Agent 过滤 ──────────────────
    time_clause = ""
    time_params: list = []
    if max_age_days is not None:
        min_ts = datetime.now(timezone.utc).timestamp() - max_age_days * 86400.0
        time_clause = f"AND t.{time_col} >= ?"
        time_params = [min_ts]

    user_clause = ""
    user_params: list = []
    if user_id:
        if include_global:
            user_clause = f"AND (t.{user_col} = ? OR t.{user_col} = '')"
        else:
            user_clause = f"AND t.{user_col} = ?"
        user_params = [user_id]

    agent_clause = ""
    agent_params: list = []
    if agent_id and group_id:
        agent_clause = f"AND (t.{agent_col} = ? OR t.{group_col} = ?)"
        agent_params = [agent_id, group_id]
    elif agent_id:
        agent_clause = f"AND t.{agent_col} = ?"
        agent_params = [agent_id]

    # ── 路径1: FTS5 trigram 全文搜索 ──────────────────
    if fts_keywords:
        fts_query = " OR ".join(
            '"' + kw.replace('"', '""') + '"' for kw in fts_keywords
        )
        try:
            params = [fts_query] + time_params + user_params + agent_params + [top_k]
            # 2.0.18.2：这里必须是 rowid IN (子查询)，不能写成
            # `JOIN {fts_table} fts ON t.rowid = fts.rowid`。
            # 后者的写法会让 SQLite 选成「t 驱动 → 逐行去 FTS 虚拟表探」，带
            # user_id 时就是该用户有多少行就探多少次；实测**一条都没命中也要
            # 固定付 38ms**（27000 条库 / 130 用户），稠密命中时到 137ms。
            # 改成子查询后 SQLite 会把 FTS 命中物化成 rowid 列表（必要时带
            # bloom filter），再用 idx_episodic_user 扫该用户的行去比对，
            # 同条件实测 16ms / 0.45ms，且 `fts.rowid` 在 external-content 表下
            # 与主表 rowid 等价，语义不变。
            sql = f"""
                SELECT t.* FROM {table_name} t
                WHERE t.rowid IN (
                    SELECT rowid FROM {fts_table} WHERE {fts_table} MATCH ?
                )
                {time_clause} {user_clause} {agent_clause}
                ORDER BY {order_clause}
                LIMIT ?
            """
            rows = conn.execute(sql, params).fetchall()
            for r in rows:
                obj = row_converter(r)
                oid = getattr(obj, id_col) if hasattr(obj, id_col) else obj.get(id_col)
                if oid not in seen_ids:
                    seen_ids.add(oid)
                    results.append(obj)
        except sqlite3.OperationalError:
            _log.info("FTS5 搜索语法错误，降级到 LIKE 搜索")

    # ── 路径2: LIKE 兜底（短关键词 1-2 字）────────────
    remaining = top_k - len(results)
    if like_keywords and remaining > 0:
        conditions: List[str] = []
        params: list = []

        if max_age_days is not None:
            conditions.append(f"{time_col} >= ?")
            params.extend(time_params)
        if user_id:
            if include_global:
                conditions.append(f"({user_col} = ? OR {user_col} = '')")
            else:
                conditions.append(f"{user_col} = ?")
            params.append(user_id)
        if agent_id and group_id:
            conditions.append(f"({agent_col} = ? OR {group_col} = ?)")
            params.extend([agent_id, group_id])
        elif agent_id:
            conditions.append(f"{agent_col} = ?")
            params.append(agent_id)
        if seen_ids:
            placeholders = ",".join("?" * len(seen_ids))
            conditions.append(f"{id_col} NOT IN ({placeholders})")
            params.extend(seen_ids)

        kw_conds: List[str] = []
        for kw in like_keywords:
            pattern = f"%{kw}%"
            col_conds = " OR ".join(f"{col} LIKE ?" for col in search_cols)
            kw_conds.append(f"({col_conds})")
            params.extend([pattern] * len(search_cols))
        conditions.append("(" + " OR ".join(kw_conds) + ")")

        like_order = f"{time_col} DESC"
        if importance_col is not None:
            like_order += f", {importance_col} DESC"
        like_order += ", rowid DESC"  # 稳定次键，见上方 order_clause 说明
        sql = f"""
            SELECT * FROM {table_name}
            WHERE {' AND '.join(conditions)}
            ORDER BY {like_order}
            LIMIT ?
        """
        params.append(remaining)
        rows = conn.execute(sql, params).fetchall()
        for r in rows:
            obj = row_converter(r)
            oid = getattr(obj, id_col) if hasattr(obj, id_col) else obj.get(id_col)
            if oid not in seen_ids:
                seen_ids.add(oid)
                results.append(obj)

    # ── 路径3: 纯 LIKE 回退 ──────────────────────────
    if not results and not fts_keywords:
        results = _like_only(
            conn,
            keywords,
            table_name=table_name,
            search_cols=search_cols,
            id_col=id_col,
            time_col=time_col,
            importance_col=importance_col,
            user_col=user_col,
            row_converter=row_converter,
            top_k=top_k,
            user_id=user_id,
            max_age_days=max_age_days,
            agent_col=agent_col,
            agent_id=agent_id,
            group_col=group_col,
            group_id=group_id,
            include_global=include_global,
        )

    return results


def _like_only(
    conn: sqlite3.Connection,
    keywords: List[str],
    *,
    table_name: str,
    search_cols: List[str],
    id_col: str,
    time_col: str,
    importance_col: Optional[str],
    user_col: str,
    row_converter: Callable[[sqlite3.Row], Any],
    top_k: int,
    user_id: str,
    max_age_days: Optional[float],
    agent_col: str = "",
    agent_id: str = "",
    group_col: str = "",
    group_id: str = "",
    include_global: bool = False,
) -> List[Any]:
    """纯 LIKE 搜索（无 FTS5 可用时）。"""
    conditions: List[str] = []
    params: list = []
    if max_age_days is not None:
        min_ts = datetime.now(timezone.utc).timestamp() - max_age_days * 86400.0
        conditions.append(f"{time_col} >= ?")
        params.append(min_ts)
    if user_id:
        if include_global:
            conditions.append(f"({user_col} = ? OR {user_col} = '')")
        else:
            conditions.append(f"{user_col} = ?")
        params.append(user_id)
    if agent_id and group_id:
        conditions.append(f"({agent_col} = ? OR {group_col} = ?)")
        params.extend([agent_id, group_id])
    elif agent_id:
        conditions.append(f"{agent_col} = ?")
        params.append(agent_id)
    for kw in keywords:
        pattern = f"%{kw}%"
        col_conds = " OR ".join(f"{col} LIKE ?" for col in search_cols)
        conditions.append(f"({col_conds})")
        params.extend([pattern] * len(search_cols))
    order_clause = f"{time_col} DESC"
    if importance_col is not None:
        order_clause += f", {importance_col} DESC"
    order_clause += ", rowid DESC"  # 稳定次键，见上方 order_clause 说明
    sql = f"""
        SELECT * FROM {table_name}
        WHERE {' AND '.join(conditions)}
        ORDER BY {order_clause}
        LIMIT ?
    """
    params.append(top_k)
    rows = conn.execute(sql, params).fetchall()
    return [row_converter(r) for r in rows]
