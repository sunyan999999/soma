"""L3 画像的语义收敛（v2.0.46）。

> 「为道日损。损之又损，以至于无为。」——《道德经》48 章

## 为什么需要它

2.0.45 用真实 LLM 跑 100 条记忆，分层结果是：

    L1=100  L2=23  L3=25
    L1→L2 压缩 4.3:1     ← 合理
    L2→L3 压缩 0.9:1     ← 膨胀（画像比场景还多）

根因在 `ProfileStore.upsert_entry` 的去重键：

    WHERE user_id = ? AND trait_type = ? AND trait_key = ?

第三项 `trait_key` 是 **LLM 自由生成的措辞**。同一个特征换个说法就成新条目：

    架构风格偏好        vs  对系统边界的重视
    偏好渐进式演进      vs  主张架构小步演进

每 10 个场景触发一次画像提取，每次都新增一批措辞不同的条目 ——
「提炼」变成了「堆积」。

## 设计原则

1. **先度量、默认不落盘**（dry_run=True），与 `reclassify_*` 同一套安全默认
2. **只在同一 trait_type 内合并** —— `preference` 和 `habit` 语义再近也不并
3. **没有 embedder 就拒绝执行** —— 用字符重叠做相似度会误合并，
   宁可什么都不做
4. 合并时保留 confidence 最高的一条，`evidence_ids` / `source_scene_ids`
   取并集，信息不丢
"""

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

# 默认相似度阈值（v2.0.46 实测标定）。
#
# ⚠️ 这里有个反直觉的实测结果：**同话题不同特征的相似度，可能比同一特征
#    的不同措辞还高**。用真 embedder 测（fastembed）：
#
#      0.949  应合并    架构偏好：清晰边界 | 架构偏好：边界要清楚
#      0.932  应合并    对系统边界的重视：清晰边界优先 | 重视系统边界：边界清晰是首要
#      ─────────────────────────────────────────────
#      0.754  不应合并  写作习惯：先列大纲 | 写作习惯：边写边改
#      0.722  不应合并  架构偏好：清晰边界 | 架构偏好：性能优先
#      0.699  应合并    架构风格偏好：清晰边界 | 对系统边界的重视：清晰边界优先
#
#    0.754（不同特征）> 0.699（同特征不同措辞）—— 让「语义相似 = 同一特征」
#    这个朴素假设失效。低阈值会把「偏好清晰边界」和「偏好性能优先」合并掉。
#
# 所以阈值取 0.92：**只合并措辞几乎相同的条目**。
#
# 这看起来保守，但方向是对的：
#   · 「清晰边界」vs「边界要清楚」是冗余，该合并
#   · 「偏好清晰边界」vs「偏好性能优先」是信息，合并了就丢了
# 后者虽然语义接近，但它描述了人格的不同侧面 —— 那不该叫冗余。
DEFAULT_THRESHOLD = 0.92


def _as_list(value) -> List[str]:
    """evidence_ids / source_scene_ids 可能是 JSON 字符串，也可能已被解析成 list。"""
    if isinstance(value, list):
        return [str(v) for v in value]
    if not value:
        return []
    try:
        parsed = json.loads(value)
        return [str(v) for v in parsed] if isinstance(parsed, list) else []
    except (ValueError, TypeError):
        return []


def _cosine(a, b) -> float:
    """余弦相似度（输入已是归一化向量时就是点积）。"""
    import numpy as np

    va = np.asarray(a, dtype=float)
    vb = np.asarray(b, dtype=float)
    na = float(np.linalg.norm(va))
    nb = float(np.linalg.norm(vb))
    if na == 0 or nb == 0:
        return 0.0
    return float(np.dot(va, vb) / (na * nb))


def _cluster_similar(
    entries: List[Dict], vectors: List, threshold: float,
) -> List[List[int]]:
    """把相似度 ≥ 阈值的条目连成簇（并查集）。返回下标分组。"""
    n = len(entries)
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for i in range(n):
        for j in range(i + 1, n):
            if _cosine(vectors[i], vectors[j]) >= threshold:
                union(i, j)

    groups: Dict[int, List[int]] = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(i)
    return [g for g in groups.values() if len(g) > 1]


def consolidate_profiles(
    store,
    embedder,
    user_id: str = "",
    threshold: float = DEFAULT_THRESHOLD,
    dry_run: bool = True,
    backup_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """合并语义相近的画像条目。

    Args:
        store: ProfileStore（需有 `get_entries` / `delete_entry` / `_conn`）
        embedder: 需要 `encode(text) -> vector`。**没有就返回错误** ——
            不用字符相似度替代，那会误合并。
        user_id: 只处理该用户
        threshold: 余弦相似度阈值（默认 0.88）
        dry_run: True 只报告不改库（默认）
        backup_dir: 备份目录，默认画像库同目录下 profile_consolidate_backups/

    Returns:
        {dry_run, scanned, clusters, merged, backup_path, elapsed_ms, samples}
    """
    # `get_entries(user_id="")` 只匹配 user_id 为空的条目（精确匹配），
    # 不是「不过滤」。空串在这里的语义是「处理所有用户」。
    if user_id:
        entries = store.get_entries(user_id=user_id)
    else:
        rows = store._conn.execute("SELECT * FROM profile_entries").fetchall()
        entries = [store._row_to_dict(r) for r in rows]
    if not entries:
        return {"dry_run": dry_run, "scanned": 0, "clusters": 0, "merged": 0,
                "backup_path": None, "elapsed_ms": 0, "samples": []}

    if embedder is None:
        return {
            "dry_run": dry_run,
            "scanned": len(entries),
            "error": "需要 embedder 计算语义相似度。没有它就无法安全合并 —— "
                     "字符重叠会把「架构偏好」和「架构风险」误判成同一条。",
        }

    # ★ 按 (user_id, trait_type) 分组。
    #   跨用户合并是灾难 —— A 的画像并进 B 的账上，而且 trait_key 相同的
    #   前提下 upsert 本来就按用户隔离，合并也必须保持同样的边界。
    by_scope: Dict[tuple, List[Dict]] = {}
    for e in entries:
        by_scope.setdefault((e.get("user_id", ""), e["trait_type"]), []).append(e)

    plan: List[Dict[str, Any]] = []          # 每个要合并的簇
    for (scope_uid, trait_type), group in by_scope.items():
        if len(group) < 2:
            continue
        vectors = [
            embedder.encode(f"{e['trait_key']}：{e['trait_value']}")
            for e in group
        ]
        for idxs in _cluster_similar(group, vectors, threshold):
            members = [group[i] for i in idxs]
            # 保留 confidence 最高的；并列取最早创建的
            keep = max(members, key=lambda m: (m["confidence"], -m["created_at"]))
            plan.append({
                "user_id": scope_uid,
                "trait_type": trait_type,
                "keep": keep,
                "drop": [m for m in members if m["id"] != keep["id"]],
            })

    merged_count = sum(len(p["drop"]) for p in plan)
    result: Dict[str, Any] = {
        "dry_run": dry_run,
        "scanned": len(entries),
        "clusters": len(plan),
        "merged": merged_count,
        "backup_path": None,
        "elapsed_ms": 0,
        "samples": [
            {
                "trait_type": p["trait_type"],
                "keep": f"{p['keep']['trait_key']} = {p['keep']['trait_value'][:40]}",
                "drop": [f"{m['trait_key']} = {m['trait_value'][:40]}"
                         for m in p["drop"][:3]],
            }
            for p in plan[:5]
        ],
    }

    if dry_run or not plan:
        return result

    t0 = time.time()

    # 备份：id → 完整条目，回滚时按此重建
    db_path = getattr(store, "_db_path", None)
    bdir = Path(backup_dir) if backup_dir else (
        Path(db_path).parent if db_path else Path(".")) / "profile_consolidate_backups"
    try:
        bdir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        bpath = bdir / f"profile_consolidate_{stamp}.json"
        bpath.write_text(json.dumps(
            {
                "created": stamp,
                "threshold": threshold,
                "user_id": user_id,
                "plan": [
                    {
                        "keep_id": p["keep"]["id"],
                        "keep": p["keep"],
                        "dropped": p["drop"],
                    }
                    for p in plan
                ],
            },
            ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        result["backup_path"] = str(bpath)
    except OSError as exc:
        result["error"] = f"备份写入失败，已中止：{exc}"
        return result

    conn = store._conn
    applied = 0
    for p in plan:
        keep = p["keep"]
        evidence = set(_as_list(keep.get("evidence_ids")))
        scenes = set(_as_list(keep.get("source_scene_ids")))
        for m in p["drop"]:
            evidence.update(_as_list(m.get("evidence_ids")))
            scenes.update(_as_list(m.get("source_scene_ids")))

        conn.execute(
            "UPDATE profile_entries SET evidence_ids = ?, source_scene_ids = ?, "
            "updated_at = ? WHERE id = ?",
            (json.dumps(sorted(evidence), ensure_ascii=False),
             json.dumps(sorted(scenes), ensure_ascii=False),
             datetime.now(timezone.utc).timestamp(), keep["id"]),
        )
        for m in p["drop"]:
            conn.execute("DELETE FROM profile_entries WHERE id = ?", (m["id"],))
            applied += 1
    conn.commit()

    result["applied"] = applied
    result["elapsed_ms"] = int((time.time() - t0) * 1000)
    return result


def rollback_profiles(store, backup_path: str) -> Dict[str, Any]:
    """按 consolidate_profiles 的备份还原被删除的条目。"""
    conn = store._conn
    data = json.loads(Path(backup_path).read_text(encoding="utf-8"))
    restored = 0
    for item in data.get("plan", []):
        for m in item.get("dropped", []):
            conn.execute(
                "INSERT OR REPLACE INTO profile_entries "
                "(id, user_id, trait_type, trait_key, trait_value, confidence, "
                " evidence_ids, source_scene_ids, created_at, updated_at, md_path) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (m["id"], m.get("user_id", ""), m["trait_type"], m["trait_key"],
                 m["trait_value"], m["confidence"],
                 json.dumps(_as_list(m.get("evidence_ids")), ensure_ascii=False),
                 json.dumps(_as_list(m.get("source_scene_ids")), ensure_ascii=False),
                 m.get("created_at", 0), m.get("updated_at", 0),
                 m.get("md_path", "")),
            )
            restored += 1
    conn.commit()
    return {"restored": restored, "backup_path": backup_path}
