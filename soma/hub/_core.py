from typing import Dict, List, Optional, Tuple

from soma.base import ActivatedMemory, Focus
from soma.hub._conflict import ConflictDetector
from soma.hub._frame_detector import FrameAnchoringDetector
from soma.hub._retriever import MemoryRetriever
from soma.hub._scorer import RelevanceScorer
from soma.hub._ranker import MMRRanker


class ActivationHub:
    """双向激活调度器 — 计算关联潜力并返回 Top-K 相关记忆

    可通过 retriever / scorer / ranker 参数注入自定义实现，
    也可通过 pyproject.toml [project.entry-points."soma.plugins"] 注册。
    """

    def __init__(
        self,
        memory_core,
        top_k: int = 5,
        threshold: float = 0.3,
        mmr_lambda: float = 0.7,
        retriever=None,
        scorer=None,
        ranker=None,
        conflict_detector=None,
        frame_detector=None,
        early_stop: bool = True,
        min_foci: int = 1,
        saturation_ratio: float = 2.0,
        weight_ratio: float = 0.5,
    ):
        self.top_k = top_k
        self.threshold = threshold
        self.mmr_lambda = mmr_lambda
        # ── v2.0.42：知止不殆 —— 收益递减时停止检索 ──────────────
        #
        # 「知足不辱，知止不殆，可以长久。」——《道德经》44 章
        #
        # 多焦点激活时，每多查一个 focus 就多付一次检索成本（32k 库上
        # 单次 200~300ms）。当候选池已经饱和、且剩余 focus 的权重明显
        # 更低时，继续查的边际收益趋近于零 —— 该停就停。
        #
        # 三个条件必须**同时**满足才停（缺一个都不停）：
        #   1. 已处理 focus 数 ≥ min_foci
        #   2. 候选数 ≥ top_k × saturation_ratio（池子已满）
        #   3. 当前 focus 权重 < 最高权重 × weight_ratio（明显更低）
        self.early_stop = early_stop
        self.min_foci = min_foci
        self.saturation_ratio = saturation_ratio
        self.weight_ratio = weight_ratio
        # 最近一次激活的停止信息
        self.last_activation_meta: Dict = {}
        self.retriever = retriever or MemoryRetriever(memory_core)
        self.scorer = scorer or RelevanceScorer()
        self.ranker = ranker or MMRRanker(mmr_lambda)
        self.conflict_detector = conflict_detector or ConflictDetector(
            memory_core._embedder,
        )
        self.frame_detector = frame_detector or FrameAnchoringDetector(
            window=5,
        )
        # 最近一次激活检测到的冲突对
        self.last_conflicts: List[Tuple[ActivatedMemory, ActivatedMemory, float]] = []

    def activate(self, foci, user_id="", laws=None, agent_id="", group_id="",
                 max_age_days=None, threshold=None) -> List[ActivatedMemory]:
        """双向激活（接口不变）。早停逻辑与指标见 `activate_with_meta`。"""
        return self.activate_with_meta(
            foci, user_id=user_id, laws=laws, agent_id=agent_id,
            group_id=group_id, max_age_days=max_age_days, threshold=threshold,
        )[0]

    def activate_with_meta(self, foci: List[Focus], user_id: str = "", laws=None,
                           agent_id: str = "", group_id: str = "",
                           max_age_days: Optional[float] = None,
                           threshold: Optional[float] = None):
        """双向激活：对每个 Focus 查询 MemoryCore，全局合并排序。

        1. 每个 Focus 过取 top_k * 2 条结果
        2. 计算 activation_score = focus.weight × memory.relevance_potential()
        3. 多 Focus 命中的记忆获得 0.5× 叠加加成
        4. 按分数降序排列
        5. MMR 多样性重排 + 阈值过滤，返回 Top-K
        6. v0.8.0: 冲突检测降权 + 记忆→焦点反向传播
        v2.0.12: max_age_days 时间窗口硬截断（透传给底层查询）。

        `threshold`（2026-10-23）：**本次调用**的相关度下限，None = 用实例
        默认值（0.3）。默认阈值是给**自动召回**用的 —— 只有足够相关的记忆才
        值得注入 prompt，老的低重要记忆被滤掉是对的。

        但 `query_memory()` 是**用户主动搜索**：用户明确搜"艾灸"，他要的是
        所有含"艾灸"的记忆。按相关度阈值筛会出现「底层查到 2 条、上层返回
        0 条」，用户看到的是"什么都没找到"。实测（100 天前 importance=0.5）：
            query_by_keywords           → 2 条
            activate(threshold=0.3)     → 1 条   ← 老的被滤掉
        所以 `query_memory()` 传 0.0。
        """
        candidates: Dict[str, list] = {}

        # v2.0.42：按权重降序处理 —— 高权重必然先查，早停只会跳过尾部
        ordered = sorted(foci, key=lambda f: f.weight, reverse=True)
        top_weight = ordered[0].weight if ordered else 0.0
        processed = 0
        stopped_early = False
        stop_reason = ""

        for idx, focus in enumerate(ordered):
            if self._should_stop_early(idx, len(candidates), focus.weight, top_weight):
                stopped_early = True
                stop_reason = (
                    f"候选已达 {len(candidates)} 条（≥ top_k×{self.saturation_ratio}），"
                    f"剩余 {len(ordered) - idx} 个焦点权重低于阈值的 "
                    f"{self.weight_ratio:.0%}，边际收益递减，停止检索"
                )
                break

            results = self.retriever.retrieve(
                focus, top_k=self.top_k * 2, user_id=user_id,
                agent_id=agent_id, group_id=group_id,
                max_age_days=max_age_days,
            )

            for am in results:
                mid = am.memory.id
                score = self.scorer.compute_score(focus, am)
                if mid not in candidates:
                    am.activation_score = score
                    candidates[mid] = [am, 1]
                else:
                    prev_am, count = candidates[mid]
                    prev_am.activation_score += score * 0.5
                    candidates[mid] = [prev_am, count + 1]
            processed += 1

        all_activated = [entry[0] for entry in candidates.values()]
        # 次键用 memory.id：分数并列时 SQL 能保证检索顺序，但这里再排一次序，
        # 没有次键就会退化成「输入顺序」，而输入顺序在多 Focus 合并时并不直观。
        all_activated.sort(key=lambda am: (-am.activation_score, am.memory.id))

        # MMR 多样性重排：在较宽的候选池上运行，最后再阈值过滤
        mmr_pool_size = (
            max(self.top_k, len(all_activated))
            if len(all_activated) <= self.top_k * 3
            else self.top_k * 3
        )
        mmr_pool = all_activated[:mmr_pool_size]

        # v0.8.0: 冲突检测 — 仅在完整框架会话中运行，简单查询跳过
        if laws:
            conflicts = self.conflict_detector.find_conflicts(mmr_pool)
            self.last_conflicts = conflicts
            if conflicts:
                penalized: set = set()
                for am_a, am_b, conflict_score in conflicts:
                    penalty = 1.0 - conflict_score * 0.4
                    if id(am_a) not in penalized:
                        am_a.activation_score *= penalty
                        penalized.add(id(am_a))
                    if id(am_b) not in penalized:
                        am_b.activation_score *= penalty
                        penalized.add(id(am_b))
                mmr_pool.sort(key=lambda am: (-am.activation_score, am.memory.id))

        _thr = self.threshold if threshold is None else threshold
        results = self.ranker.rerank(
            mmr_pool, self.top_k, _thr, self.mmr_lambda,
        )

        # v0.8.0: 反向传播 — 高激活记忆建议新的思维焦点
        if laws:
            self._backward_propagate(results, laws)

        # v2.0.42：把「查了几个、跳了几个、为什么停」记下来
        meta = {
            "foci_total": len(ordered),
            "foci_processed": processed,
            "foci_skipped": len(ordered) - processed,
            "stopped_early": stopped_early,
            "stop_reason": stop_reason,
            "candidates": len(candidates),
            "returned": len(results),
            "early_stop_enabled": self.early_stop,
        }
        self.last_activation_meta = meta
        return results, meta

    def _should_stop_early(
        self, index: int, n_candidates: int, weight: float, top_weight: float,
    ) -> bool:
        """收益递减时停止检索（v2.0.42）。

        三个条件**同时**成立才停 —— 任一不满足都继续查：

        1. `index >= min_foci`：至少处理过 min_foci 个焦点
        2. `n_candidates >= top_k * saturation_ratio`：候选池已饱和
        3. `weight < top_weight * weight_ratio`：当前焦点权重明显更低

        第 3 条是安全阀：因为按权重降序处理，`top_weight` 是本次最高的。
        只跳过「明显不如主要焦点」的尾部，不碰任何可能贡献关键记忆的高权重焦点。
        """
        if not self.early_stop:
            return False
        if index < max(1, int(self.min_foci)):
            return False
        if n_candidates < self.top_k * self.saturation_ratio:
            return False
        return weight < top_weight * self.weight_ratio

    def _backward_propagate(self, activated: List[ActivatedMemory], laws) -> None:
        """记忆→焦点反向传播：高激活记忆的领域标签映射到思维规律。

        限制：建议权重不超过任一直接触发规律权重的 50%。
        """
        if not laws:
            return
        max_weight = max((l.weight for l in laws), default=1.0)
        for am in activated:
            domain = (am.memory.context or {}).get("domain", "")
            if not domain or am.activation_score < 0.4:
                continue
            for law in laws:
                if any(domain in t or t in domain for t in law.triggers):
                    suggestion_weight = min(
                        law.weight * 0.5 * am.activation_score,
                        max_weight * 0.5,
                    )
                    am.suggested_focus = Focus(
                        law_id=law.id,
                        dimension=f"记忆反馈：{am.memory.content[:60]} → 建议从「{law.name}」角度审视",
                        keywords=[domain] + law.triggers[:3],
                        weight=suggestion_weight,
                        rationale=f"高激活记忆(领域: {domain})反向激活",
                    )
                    break

    def anti_confirmation_search(
        self, foci: List[Focus], user_id: str = "",
        agent_id: str = "", group_id: str = "",
    ) -> List[ActivatedMemory]:
        """确认偏误检测：为每个聚焦点构造反视角查询，检索反对证据。

        对每个 Focus，用否定词构造反查询（如"不是""反对""反面"），
        从记忆库中检索可能矛盾的记忆片段。
        返回反对视角的记忆列表，供 Prompt 合成时注入。
        """
        from soma.base import Focus as F

        negation_words = ["不是", "反对", "反面", "并非", "错误"]
        anti_memories: Dict[str, ActivatedMemory] = {}

        for focus in foci:
            anti_keywords = focus.keywords[:3] if focus.keywords else []
            if not anti_keywords:
                continue
            for neg in negation_words[:3]:
                anti_dimension = f"反对视角：{neg} {' '.join(anti_keywords)}"
                anti_focus = F(
                    law_id=f"{focus.law_id}_anti",
                    dimension=anti_dimension,
                    keywords=[neg] + anti_keywords,
                    weight=focus.weight * 0.5,
                    rationale=f"确认偏误检测（源于: {focus.law_id}）",
                )
                for am in self.retriever.retrieve(
                    anti_focus, top_k=2, user_id=user_id,
                    agent_id=agent_id, group_id=group_id,
                ):
                    mid = am.memory.id
                    if mid not in anti_memories:
                        am.activation_score = am.memory.relevance_potential() * 0.6
                        am.match_rationale = f"反视角检索（查询: {anti_dimension[:60]}）"
                        anti_memories[mid] = am

        sorted_anti = sorted(
            anti_memories.values(),
            key=lambda am: am.activation_score, reverse=True,
        )
        return sorted_anti[:self.top_k]

    def causal_analyze(self, foci: List[Focus]) -> Dict:
        """当 systems_thinking 律激活时，执行因果推理分析。

        从聚焦点关键词中提取匹配图谱节点的概念，
        找出根因节点和因果链，返回结构化因果上下文。
        """
        result: Dict = {"root_causes": {}, "chains": [], "cycles": []}
        has_systems = any(
            f.law_id == "systems_thinking" for f in foci
        )
        if not has_systems:
            return result

        cg = self.retriever.memory.get_causal_graph()
        edges = cg.get_causal_edges()
        if not edges:
            return result

        all_keywords = set()
        for f in foci:
            all_keywords.update(f.keywords)
        # O(K) 查找避免 O(N) 全图遍历
        graph = cg.store.graph
        matched = [kw for kw in all_keywords if kw in graph]

        for node in matched:
            roots = cg.find_root_causes(node)
            if roots:
                result["root_causes"][node] = roots

        # 如果匹配了多个概念，尝试找它们之间的因果路径
        if len(matched) >= 2:
            for i, a in enumerate(matched):
                for b in matched[i + 1:]:
                    chain = cg.get_causal_chain(a, b)
                    if chain:
                        result["chains"].append({"from": a, "to": b, "path": chain})

        # 检测因果环路
        cycles = cg.detect_cycles()
        if cycles:
            result["cycles"] = [
                " → ".join(c) for c in cycles[:5]
            ]

        return result

    def explain_activation(self, activated: ActivatedMemory) -> Dict:
        """返回激活记忆的详细解释信息

        v2.0.12: 返回时间信息（timestamp/age_days）——记忆串台根因修复：
        此前只返回纯文本，接入方无法感知记忆时间远近，LLM 会把远期旧状态当当前状态。
        """
        mem = activated.memory
        info = {
            "memory_id": mem.id,
            "timestamp": mem.timestamp,          # 记忆创建时间（UTC 秒）
            "age_days": getattr(mem, "age_days", lambda: 0.0)(),
            "memory_type": mem.memory_type,      # episodic/semantic/skill/scene/profile
            "nature": getattr(mem, "nature", "event"),   # state/fact/event 业务性质
            "is_stale": (mem.is_state_stale()
                         if hasattr(mem, "is_state_stale") else False),
            "content_preview": mem.content[:200],
            "content": mem.content,
            "activation_score": activated.activation_score,
            "source": activated.source,
            "match_rationale": activated.match_rationale,
            "relevance_potential": mem.relevance_potential(),
            "importance": mem.importance,
            "context": getattr(mem, "context", {}) or {},
            "access_count": mem.access_count,
        }
        if activated.suggested_focus:
            sf = activated.suggested_focus
            info["suggested_focus"] = {
                "law_id": sf.law_id,
                "dimension": sf.dimension,
                "weight": sf.weight,
                "rationale": sf.rationale,
            }
        return info

    def detect_frame_anchoring(self, recent_turns: List[str]) -> Optional[dict]:
        """检测用户是否过度锁定在单一认知框架中（v0.9.1）。

        Args:
            recent_turns: 最近 N 轮用户输入文本列表（最新的在末尾）

        Returns:
            None 或 {"dominant_frame": str, "ratio": float, "reflection": str}
        """
        if self.frame_detector is None:
            return None
        try:
            return self.frame_detector.detect(recent_turns)
        except Exception:
            # G1: 错误隔离 — 检测器异常不得传播到核心管道
            return None
