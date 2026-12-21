"""v0.8.0 跨领域类比引擎 — 在语义图谱中寻找结构相似的不同领域概念。

原理：
1. 提取查询关键词在图谱中的「结构指纹」— 入边/出边谓词集
2. 搜索图谱中具有相似谓词模式但位于不同领域的节点
3. 返回类比节点，供检索管道作为补充关键词使用
"""

from typing import Dict, FrozenSet, List, Optional, Set, Tuple

from soma.memory.semantic import SemanticStore


def _predicate_sets(store: SemanticStore, node: str) -> Tuple[FrozenSet[str], FrozenSet[str]]:
    """提取节点的结构指纹：(入边谓词集, 出边谓词集)。"""
    in_preds: Set[str] = set()
    out_preds: Set[str] = set()
    if node not in store.graph:
        return frozenset(), frozenset()
    for _, __, data in store.graph.in_edges(node, data=True):
        pred = (data.get("predicate") or "").lower()
        if pred:
            in_preds.add(pred)
    for _, __, data in store.graph.out_edges(node, data=True):
        pred = (data.get("predicate") or "").lower()
        if pred:
            out_preds.add(pred)
    return frozenset(in_preds), frozenset(out_preds)


def _jaccard(a: FrozenSet[str], b: FrozenSet[str]) -> float:
    if not a and not b:
        return 0.0
    if not a or not b:
        return 0.0
    inter = len(a & b)
    union = len(a | b)
    return inter / union if union > 0 else 0.0


class AnalogyEngine:
    """跨领域类比引擎。

    从语义图谱中寻找与目标概念结构相似的其他领域概念，
    用于在直接检索结果不足时补充跨域视角。

    内置结构签名缓存和节点扫描上限，避免大规模图谱上的 O(N×E) 扫描。
    """

    # v2.0.61: 500 → 50000。
    # 下游现网 semantic graph 4,645 节点。原来只扫「前 500 个节点」
    # （networkx 插入顺序），大概率扫不到相关节点 —— 实测 5004 节点的图
    # 查「团队沟通」返回 0 条。
    # 放开到全图：实测 5,004 节点首次 27ms、缓存后 3ms，代价可接受。
    _MAX_SCAN_NODES = 50000
    _MAX_GRAPH_NODES = 2000  # 图谱总节点超过此值直接跳过类比
    # v2.0.62：相似候选过多 → 结构指纹没区分度 → 不算类比。
    #
    # 下游现网数据（2026-12-21）：
    #   4,645 节点只有 40 种结构指纹，最大同指纹簇 1,813 个
    #   99.87% 的边谓词是「关联概念 / 参考指南 / 关联人物」
    #   ⇒ jaccard=1.0 的候选上千个，结构相似度排不出高下
    #   ⇒ top3 基本取决于遍历顺序 —— 返回的是「我执 / 十二长生 / 止观」这种
    #     结构同、语义远的节点。
    #
    # 这种情况下不如不产出：有类比但语义远 = 噪音。
    _MAX_SIMILAR_CANDIDATES = 100

    def __init__(self, semantic_store: SemanticStore):
        self._semantic = semantic_store
        self._min_similarity = 0.3
        self._sig_cache: Dict[str, Tuple[FrozenSet, FrozenSet]] = {}
        self._cache_edge_count = -1  # 用于检测图变更

    def _ensure_cache(self):
        """图未变更时缓存有效，否则清空重建是按需的。"""
        current_edges = self._semantic.count_triples()
        if current_edges != self._cache_edge_count:
            self._sig_cache.clear()
            self._cache_edge_count = current_edges

    def structural_signature(self, node: str) -> Dict:
        """返回节点的结构指纹描述。"""
        in_p, out_p = _predicate_sets(self._semantic, node)
        degree = 0
        if node in self._semantic.graph:
            degree = self._semantic.graph.degree(node)
        return {
            "node": node,
            "in_predicates": sorted(in_p),
            "out_predicates": sorted(out_p),
            "degree": degree,
        }

    def find_analogous_nodes(
        self, keywords: List[str], max_results: int = 5,
    ) -> List[Tuple[str, float, str]]:
        """为给定关键词搜索结构相似的类比节点。"""
        if not keywords or self._semantic.count_triples() == 0:
            return []

        # ★ v2.0.61：去掉「图谱总节点 > 2000 就整图跳过」的硬上限。
        #
        #   下游 DSH 现网 semantic graph 4,645 节点（9,833 边）——
        #   `_MAX_GRAPH_NODES=2000` 让 analogy **永远跳过**，reasoning 恒空。
        #
        #   这个上限本来就是多余的：真正的成本控制是下面的 `_MAX_SCAN_NODES=500`
        #   （扫到第 500 个节点就 break）。而 count_triples() = number_of_edges()
        #   是 O(1)，number_of_nodes() 也是 O(1) —— 整图跳过省不下什么。

        self._ensure_cache()

        all_in_preds: Set[str] = set()
        all_out_preds: Set[str] = set()
        matched_nodes: Set[str] = set()

        for kw in keywords:
            if kw in self._semantic.graph:
                matched_nodes.add(kw)
                if kw not in self._sig_cache:
                    self._sig_cache[kw] = _predicate_sets(self._semantic, kw)
                in_p, out_p = self._sig_cache[kw]
                all_in_preds.update(in_p)
                all_out_preds.update(out_p)

        if not all_in_preds and not all_out_preds:
            return []

        target_in = frozenset(all_in_preds)
        target_out = frozenset(all_out_preds)

        candidates: List[Tuple[str, float]] = []
        scanned = 0
        for node in self._semantic.graph.nodes():
            if node in matched_nodes:
                continue
            if scanned >= self._MAX_SCAN_NODES:
                break
            if node not in self._sig_cache:
                self._sig_cache[node] = _predicate_sets(self._semantic, node)
            node_in, node_out = self._sig_cache[node]
            scanned += 1
            if not node_in and not node_out:
                continue
            in_sim = _jaccard(target_in, node_in)
            out_sim = _jaccard(target_out, node_out)
            sim = in_sim * 0.6 + out_sim * 0.4
            if sim >= self._min_similarity:
                candidates.append((node, sim))

        # ★ v2.0.62：同结构候选过多 = 指纹没有区分度 = 类比是噪音 → 不产出。
        #   （下游现网：最大同指纹簇 1813，超过 100 —— 这一条会让它返回空。）
        if len(candidates) > self._MAX_SIMILAR_CANDIDATES:
            return []

        candidates.sort(key=lambda x: -x[1])
        results: List[Tuple[str, float, str]] = []
        for node, sim in candidates[:max_results]:
            sig = self.structural_signature(node)
            desc = f"入: {', '.join(sig['in_predicates'][:3]) or '无'} | 出: {', '.join(sig['out_predicates'][:3]) or '无'}"
            results.append((node, sim, desc))
        return results

    def analogy_keywords(
        self, keywords: List[str], max_analogies: int = 3,
    ) -> List[str]:
        """返回类比节点的名称列表（可直接作为扩展关键词使用）。"""
        nodes = self.find_analogous_nodes(keywords, max_results=max_analogies)
        return [node for node, _, __ in nodes]


def cross_domain_analogy(
    problem: str,
    law_id: str,
    activated,
    *,
    memory=None,
    keywords=None,
) -> str:
    """给 ``reason()`` 用的跨域类比桥（v2.0.60）。

    ## 为什么需要这个函数

    v1.1.9 引入 `reason()` 时写了这么一行：

        from soma.analogy import cross_domain_analogy

    但 `analogy.py` 里只有 `AnalogyEngine` 类，**从来没有这个函数** ——
    于是 import 直接失败，被 `reason()` 的 `try/except: pass` 静默吞掉。

    结果：每个 focus 的 `reasoning` 列表**恒为空**（三条来源全落空）。
    下游 DSH 2026-12-21 从生产数据追到：
        317 条 soma_reason_signal 里 314 条 llm_called=False（99.1% 模板）。

    这个函数把 `reason()` 的调用接到现有的 `AnalogyEngine.analogy_keywords()` 上。

    ## 参数

    · memory   —— `SOMA_Agent.memory`（带 `get_analogy_engine()`）
    · keywords —— 当前 focus 的关键词（`Focus.keywords`）
    · activated —— 已激活记忆（保留参数，暂不用于提取关键词）

    返回：以「、」连接的类比节点名；找不到时返回空串。
    """
    if memory is None:
        return ""
    try:
        engine = memory.get_analogy_engine()
    except Exception:
        return ""

    kws = [str(k) for k in (keywords or []) if k]
    if not kws:
        return ""

    try:
        nodes = engine.analogy_keywords(kws, max_analogies=3)
    except Exception:
        nodes = []

    if not nodes:
        # ★ v2.0.61：keywords 是**分词**（['团队','沟通','成本']），
        #   而 semantic graph 的节点是组合词（'团队沟通'）——
        #   直接传进去永远匹配不上（实测 analogy_keywords 恒返回 []）。
        #   这里做一层子串匹配：graph 节点里凡是包含某个 keyword 的，拿来当输入。
        try:
            graph = getattr(getattr(engine, "_semantic", None), "graph", None)
            graph_nodes = list(graph.nodes()) if graph is not None else []
            matched = [n for n in graph_nodes
                       if any(k in str(n) or str(n) in k for k in kws)]
            if matched:
                nodes = engine.analogy_keywords(matched[:10], max_analogies=3)
        except Exception:
            nodes = []

    if not nodes:
        return ""
    return "、".join(str(n) for n in nodes)
