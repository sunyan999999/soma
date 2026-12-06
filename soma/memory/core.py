import logging
import time as _time_module
from typing import Any, Dict, List, Optional, Set

_log = logging.getLogger(__name__)

from soma.base import RECENCY_HALF_LIFE_DAYS, ActivatedMemory, Focus, MemoryUnit
from soma.config import SOMAConfig
from soma.memory.causal import CausalGraph
from soma.memory.episodic import EpisodicStore
from soma.memory.semantic import SemanticStore
from soma.memory.skill import SkillStore


class MemoryCore:
    """统一记忆存储门面"""

    # ★ 2026-11-24：FTS 查询的关键词上限。图谱扩展的邻居只做辅助，
    #   截到 3 个；送给 FTS 的整表截到 10 个（focus 自带词排在前面）。
    #   依据：FTS5 trigram 的 OR 查询成本随词数近似线性（4 词 13ms → 18 词 62ms），
    #   下游 32k 库实测这一项占激活耗时 60%+。
    #
    #   v2.0.34：4 → 3。下游在 32k 生产库上 A/B 过，召回条数几乎不变、
    #   单次再省约 8ms。依据是图谱邻居本来就只是辅助通道：1 跳邻居权重高、
    #   排在前面，第 4 个之后被截掉的绝大多数是 2 跳，而它们的命中率很低。
    #   `tests/test_keyword_cap.py::test_one_hop_neighbours_survive` 盯着
    #   「1 跳邻居不能被截掉」这条底线。
    #
    #   ⚠️ 这两个是**类属性默认值**，实例可覆盖（构造 MemoryCore 后赋值即可），
    #   用于接入方做「封顶 vs 不封顶」的 A/B 对照：
    #       core._GRAPH_KEYWORD_CAP = 999
    #       core._FTS_KEYWORD_CAP = 999
    _GRAPH_KEYWORD_CAP = 3
    _FTS_KEYWORD_CAP = 10

    def __init__(
        self,
        config: SOMAConfig,
        embedder=None,
        scene_store=None,
        profile_store=None,
    ):
        # v2.0.37：注入时按 kind 过滤，配置从 config 读（None = 不过滤）
        self.config = config
        use_vector = config.use_vector_search and embedder is not None
        # 关键词上限做成实例属性（类默认值见类定义），便于接入方做 A/B 对照
        self._GRAPH_KEYWORD_CAP = type(self)._GRAPH_KEYWORD_CAP
        self._FTS_KEYWORD_CAP = type(self)._FTS_KEYWORD_CAP
        self.episodic = EpisodicStore(
            config.episodic_persist_dir,
            embedder=embedder,
            use_vector_search=use_vector,
            mmap_size=config.sqlite_mmap_size,  # v2.0.17
            # 2026-10-23: 前置过滤扫描上限（生产有单用户 2 万+ 条记忆）
            filter_scan_limit=getattr(
                config, "vector_filter_scan_limit", None),
        )
        self.semantic = SemanticStore(config.episodic_persist_dir)
        self.skill = SkillStore(config.episodic_persist_dir)
        self._embedder = embedder
        self._analogy_engine = None

        # v0.10.0: 分层记忆存储（可选注入）
        self.scene_store = scene_store
        self.profile_store = profile_store
        self._scene_retrieval_weight = config.scene_retrieval_weight
        self._profile_retrieval_weight = config.profile_retrieval_weight
        # ★ 写入质量门控（2026-10-20）—— 见 `soma/memory/quality.py`。
        #   默认开：不挡的话"你好/好的/嗯"会和真正重要的事在同一个池子里
        #   竞争 top_k，噪音压倒信号。
        self._quality_gate = bool(getattr(config, "memory_quality_gate", True))

    def attach_stores(self, scene_store=None, profile_store=None) -> None:
        """v0.10.0: 延迟注入分层记忆存储（供 SOMA._ensure_layered_memory 调用）"""
        if scene_store is not None:
            self.scene_store = scene_store
        if profile_store is not None:
            self.profile_store = profile_store

    def remember(
        self,
        content: str,
        context: Optional[Dict[str, Any]] = None,
        importance: float = 0.5,
        user_id: str = "",
        session_id: str = "",
        agent_id: str = "",
        shared_group_id: str = "",
        nature: str = "event",
    ) -> str:
        """存储情节记忆

        v2.0.14: nature 业务性质（state 状态类/时效强 / fact 事实技能类/长期 / event 事件）。
        v2.0.20: **写入质量门控**（`memory_quality_gate`，默认开）。

        ## 门控挡什么、不挡什么

        挡：**纯寒暄**（"你好"/"好的"/"嗯"）、**无实质内容**（"。。。"）、
        **归一化后与最近记忆完全相同**（用户把同一句话说两遍）。

        **不按长度挡** —— "用户叫孙岩"只有 6 个字，但它是这个库里最值钱的东西。

        被挡时返回**空串**（不是 id），并在日志里记一行原因 ——
        用户问"我刚才说的你怎么没记住"时，要查得到为什么。

        关掉：`config.memory_quality_gate = False`（有些接入方要存全量日志）。
        """
        if self._quality_gate:
            from soma.memory.quality import should_store
            ok, why = should_store(
                content,
                recent=self.episodic.recent_contents(
                    user_id=user_id, agent_id=agent_id, limit=5),
            )
            if not ok:
                _log.info("[记忆门控] 未写入（%s）：%s", why, str(content)[:60])
                return ""
        return self.episodic.add(
            content, context, importance,
            user_id=user_id, session_id=session_id,
            agent_id=agent_id, shared_group_id=shared_group_id,
            nature=nature,
        )

    def share_to_group(
        self,
        content: str,
        context: Optional[Dict[str, Any]] = None,
        importance: float = 0.5,
        user_id: str = "",
        group_id: str = "",
        session_id: str = "",
        nature: str = "event",
    ) -> str:
        """将记忆共享到公共记忆区——同组所有agent可见"""
        return self.episodic.add(
            content, context, importance,
            user_id=user_id, session_id=session_id,
            agent_id="", shared_group_id=group_id,
            nature=nature,
        )

    def remember_semantic(
        self,
        subject: str,
        predicate: str,
        object_: str,
        confidence: float = 1.0,
        namespace: str = "",
        kind: str = "fact",
    ) -> None:
        """存储语义三元组。

        `kind`（v2.0.37）：`fact`（默认，会注入 prompt）或 `relation`
        （导航/关联边，只参与图扩展）。写文章关联图、目录结构这类「A 和 B
        有关」的边时请显式传 `kind="relation"`。
        """
        self.semantic.add_triple(subject, predicate, object_, confidence,
                                 namespace=namespace, kind=kind)

    def _expand_via_semantic_graph(self, keywords: List[str], max_terms: int = 8) -> List[str]:
        """通过语义图谱扩展关键词：从匹配节点沿图遍历获取邻居概念。"""
        if not keywords or self.semantic.count_triples() == 0:
            return []
        # O(K) 查找，避免 list_nodes() 的 O(N) 全量遍历
        graph = self.semantic.graph
        matched = [kw for kw in keywords if kw in graph]
        if not matched:
            return []
        expanded = self.semantic.expand_query_terms(matched, depth=2, max_terms=max_terms)
        return [t for t in expanded if t not in keywords]

    def _hybrid_search(
        self, focus: Focus, top_k: int,
        user_id: str = "",
        agent_id: str = "",
        group_id: str = "",
        graph_keywords: Optional[List[str]] = None,
        max_age_days: Optional[float] = None,
    ) -> List[ActivatedMemory]:
        """混合搜索：加权 RRF 融合 + 时间衰减因子 + 图谱扩展关键词

        v2.0.12: max_age_days 时间窗口硬截断透传。
        """
        import math
        import time as _time
        keywords = focus.keywords
        rrf_k = 60
        now_ts = _time.time()

        # 1. 向量语义搜索（更多候选，带用户+agent/group隔离）
        query_vec = self._embedder.encode(focus.dimension)
        vec_results = self.episodic.query_by_vector(
            query_vec, top_k * 3, user_id=user_id,
            agent_id=agent_id, group_id=group_id,
            max_age_days=max_age_days,
            include_global=True,   # v2.0.50：与关键词通道对齐
        )
        vec_rank = {mem.id: i + 1 for i, mem in enumerate(vec_results)}
        vec_mem = {mem.id: mem for mem in vec_results}

        # 2. 关键词精确匹配（带用户+agent/group隔离）
        kw_results = self.episodic.query_by_keywords(
            keywords, top_k * 3, user_id=user_id,
            agent_id=agent_id, group_id=group_id,
            max_age_days=max_age_days,
            include_global=True,   # v2.0.49：公共知识对带 user 的查询也应可见
        )
        kw_rank = {mem.id: i + 1 for i, mem in enumerate(kw_results)}
        kw_mem = {mem.id: mem for mem in kw_results}

        # 2.5 图谱扩展关键词检索（权重低于直接匹配）
        graph_kw_rank: Dict[str, int] = {}
        graph_kw_mem: Dict[str, MemoryUnit] = {}
        if graph_keywords:
            gk_results = self.episodic.query_by_keywords(
                graph_keywords, top_k * 2, user_id=user_id,
                agent_id=agent_id, group_id=group_id,
                max_age_days=max_age_days,
                include_global=True,
            )
            graph_kw_rank = {mem.id: i + 1 for i, mem in enumerate(gk_results)}
            graph_kw_mem = {mem.id: mem for mem in gk_results}

        # 3. 加权 RRF 融合 + 时间衰减因子
        # RRF base: 向量权重 ×2, 关键词 ×1, 图谱扩展词 ×0.5
        all_ids = set(vec_rank.keys()) | set(kw_rank.keys()) | set(graph_kw_rank.keys())
        rrf_scores = {}
        for mid in all_ids:
            score = 0.0
            if mid in vec_rank:
                score += 2.0 / (rrf_k + vec_rank[mid])
            if mid in kw_rank:
                score += 1.0 / (rrf_k + kw_rank[mid])
            if mid in graph_kw_rank:
                score += 0.5 / (rrf_k + graph_kw_rank[mid])
            # 时间衰减因子 + 重要性
            #
            # ★★ 2026-10-20 修（"越用越懂"的机制基础）★★
            #
            #   原来这两行是：
            #       time_penalty = exp(-days / 7)      # 半衰期写死 7 天
            #       score *= time_penalty              # **不乘 importance**
            #
            #   两个后果叠在一起：
            #     · 30 天后任何记忆权重都不足 1.4%（`exp(-30/7)`）；
            #     · 排序时**不知道哪条重要** —— "用户叫孙岩"和"今天天气不错"
            #       被乘上同一个系数。
            #
            #   结果就是用户说的「越用越不懂」：聊了三个月，它不记得你是谁。
            #
            #   现在：
            #     · 半衰期用 `mem.effective_half_life()`（重要性 / 性质 / 回忆次数
            #       都参与，见 `base.MemoryUnit`）；
            #     · 再乘一次 `importance`，让"重要的"在同样新旧时排得更前。
            #       这一项和 `MemoryUnit.relevance_potential()` 的口径一致 ——
            #       两套衰减机制以前不一致，那是审计 C01 那类问题的来源。
            mem = vec_mem.get(mid) or kw_mem.get(mid) or graph_kw_mem.get(mid)
            if mem is not None:
                days = (now_ts - mem.timestamp) / 86400.0
                half_life = mem.effective_half_life()
                time_penalty = math.exp(-max(days, 0) / half_life)
                importance = max(0.0, min(1.0, float(mem.importance or 0.0)))
                # 重要性作为**权重**而不是**闸门**：importance 低的记忆不是
                # 被排除，只是排得靠后（0.1 仍然有 10% 的权重，不是 0）。
                score *= time_penalty * (0.3 + 0.7 * importance)
            rrf_scores[mid] = score

        # 4. 按 RRF 分数降序排列
        ranked = sorted(rrf_scores.items(), key=lambda x: x[1], reverse=True)
        ranked = ranked[:top_k]

        # 5. 构建 ActivatedMemory
        all_mem = {**vec_mem, **kw_mem, **graph_kw_mem}
        activated = []
        for mid, rrf_score in ranked:
            mem = all_mem.get(mid)
            if mem is None:
                continue
            in_vec = mid in vec_rank
            in_kw = mid in kw_rank
            in_graph = mid in graph_kw_rank
            parts = []
            if in_vec and in_kw:
                parts.append(f"混合匹配(RRF): {rrf_score:.4f}")
            elif in_vec:
                vec_score = mem.context.get("_vector_score", 0)
                parts.append(f"语义相似度: {vec_score:.4f}")
            elif in_kw:
                matched = [kw for kw in keywords if kw.lower() in mem.content.lower()]
                parts.append(f"关键词: {', '.join(matched[:3])}")
            if in_graph and graph_keywords:
                matched_gk = [kw for kw in graph_keywords if kw.lower() in mem.content.lower()]
                if matched_gk:
                    parts.append(f"图谱扩展: {', '.join(matched_gk[:2])}")
            activated.append(
                ActivatedMemory(
                    memory=mem,
                    activation_score=0.0,
                    source="episodic",
                    match_rationale="; ".join(parts) if parts else "匹配",
                )
            )

        return activated

    def query(
        self, focus: Focus, top_k: int = 5,
        user_id: str = "",
        agent_id: str = "",
        group_id: str = "",
        max_age_days: Optional[float] = None,
    ) -> List[ActivatedMemory]:
        """对单个 Focus 跨三个子库查询，返回 ActivatedMemory 列表

        支持多层隔离：
        - user_id: 用户级隔离
        - agent_id + group_id: agent级隔离（agent自己的 OR 组共享的）

        v0.8.0: 通过语义图谱扩展关键词，打破检索孤岛。
        v2.0.12: max_age_days 时间窗口硬截断（情节记忆）。
        """
        keywords = focus.keywords

        # v0.8.0: 语义图谱扩展关键词 — 邻居概念参与检索
        #
        # ★ 2026-11-24（下游生产 32k 条实测）：图谱扩展会把关键词从 4~6 个
        #   膨胀到**中位 21 个、最多 37 个**，而 `semantic.query_by_keywords`
        #   内部是 FTS5 trigram 的 OR 查询，成本随词数近似线性：
        #       4 词 13.1ms / 8 词 24.2ms / 14 词 46.4ms / 18 词 61.7ms
        #   实测 58.5ms/次 × 6 次/激活 = 351ms，是激活里最大的一块。
        #
        #   两层截断，主关键词优先：
        #     · 图谱邻居只保留 4 个（它本来就是辅助通道）
        #     · 传给 FTS 的列表截到 10 个（focus 自带词在前，天然优先）
        #   `all_keywords` 仍保留完整列表用于 match_rationale 展示。
        graph_keywords = self._expand_via_semantic_graph(
            keywords, max_terms=self._GRAPH_KEYWORD_CAP)
        all_keywords = list(dict.fromkeys(keywords + graph_keywords))
        fts_keywords = all_keywords[:self._FTS_KEYWORD_CAP]

        # 查询情节记忆 — 混合搜索或关键词
        if self.episodic.use_vector and self._embedder is not None:
            activated = self._hybrid_search(
                focus, top_k, user_id=user_id,
                agent_id=agent_id, group_id=group_id,
                graph_keywords=graph_keywords,
                max_age_days=max_age_days,
            )
        else:
            activated: List[ActivatedMemory] = []
            episodic_results = self.episodic.query_by_keywords(
                fts_keywords, top_k, user_id=user_id,
                agent_id=agent_id, group_id=group_id,
                max_age_days=max_age_days,
                include_global=True,
            )
            for mem in episodic_results:
                matched = [kw for kw in all_keywords if kw.lower() in mem.content.lower()]
                activated.append(
                    ActivatedMemory(
                        memory=mem,
                        activation_score=0.0,
                        source="episodic",
                        match_rationale=f"关键词匹配: {', '.join(matched[:3])}",
                    )
                )

        # 查询语义记忆（namespace 编码隔离: agent_id 或 user_id）
        sem_namespace = agent_id or user_id
        # ★ 2026-11-25（下游生产实测）：必须 `include_global=True`。
        #   他们的 15,312 条三元组全部 namespace=''（全局知识），而这里传
        #   `agent_id or user_id` —— 查 namespace='1' 返回 0 行，知识图谱
        #   对真实用户完全没生效，每次只是空转。
        # v2.0.37：注入只取 `fact`。导航/关联边（kind='relation'）仍然
        # 参与上方的图扩展，但不再作为「知识」进入 prompt —— 下游实测
        # 1.5 万条 wiki 关联图曾把用户情节记忆挤出 70%。
        # `semantic_inject_kinds=None` 可回到 2.0.36 行为。
        semantic_results = self.semantic.query_by_keywords(
            fts_keywords, top_k, namespace=sem_namespace, include_global=True,
            include_kinds=getattr(self.config, "semantic_inject_kinds", None),
        )
        for mem in semantic_results:
            matched = [kw for kw in all_keywords if kw.lower() in mem.content.lower()]
            activated.append(
                ActivatedMemory(
                    memory=mem,
                    activation_score=0.0,
                    source="semantic",
                    match_rationale=f"图谱匹配: {', '.join(matched[:3])}",
                )
            )

        # 查询技能记忆（user_id + agent/group 隔离）
        skill_results = self.skill.query_by_keywords(
            all_keywords, top_k, user_id=user_id,
            agent_id=agent_id, group_id=group_id,
        )
        for mem in skill_results:
            activated.append(
                ActivatedMemory(
                    memory=mem,
                    activation_score=0.0,
                    source="skill",
                    match_rationale="技能模式匹配",
                )
            )

        # v0.8.0: 跨域类比 — 直接检索结果稀疏时触发
        episodic_count = sum(1 for am in activated if am.source == "episodic")
        if episodic_count < 3 and keywords:
            analogy_kw = self.get_analogy_engine().analogy_keywords(keywords, max_analogies=3)
            if analogy_kw:
                analogy_results = self.episodic.query_by_keywords(
                    analogy_kw, top_k=3, user_id=user_id,
                    agent_id=agent_id, group_id=group_id,
                    include_global=True,
                )
                for mem in analogy_results:
                    activated.append(
                        ActivatedMemory(
                            memory=mem,
                            activation_score=0.0,
                            source="analogy",
                            match_rationale=f"跨域类比: {', '.join(analogy_kw[:3])}",
                        )
                    )

        # v0.10.0: Scene 检索 — 搜索用户场景块
        if self.scene_store is not None:
            scene_results = self.scene_store.get_scenes(
                user_id=user_id, top_k=max(top_k // 2, 2),
            )
            for s in scene_results:
                content = f"{s.get('title', '')}: {s.get('summary', '')}"
                if keywords and not any(
                    kw.lower() in content.lower() for kw in keywords[:5]
                ):
                    continue
                mem = MemoryUnit(
                    id=s.get("id", ""),
                    content=content,
                    memory_type="scene",
                    importance=s.get("importance", 0.5),
                    user_id=user_id,
                )
                mem.timestamp = s.get("created_at", _time_module.time())
                activated.append(
                    ActivatedMemory(
                        memory=mem,
                        activation_score=s.get("importance", 0.5) * self._scene_retrieval_weight,
                        source="scene",
                        match_rationale=f"场景匹配: {s.get('title', '')}",
                    )
                )

        # v0.10.0: Profile 检索 — 匹配用户画像特征
        if self.profile_store is not None:
            profile_entries = self.profile_store.get_entries(
                user_id=user_id, min_confidence=0.3,
            )
            for p in profile_entries[:top_k]:
                content = (
                    f"[{p.get('trait_type', '')}] {p.get('trait_key', '')}"
                    f" = {p.get('trait_value', '')}"
                )
                if keywords and not any(
                    kw.lower() in content.lower() for kw in keywords[:5]
                ):
                    continue
                mem = MemoryUnit(
                    id=p.get("id", ""),
                    content=content,
                    memory_type="profile",
                    importance=p.get("confidence", 0.5),
                    user_id=user_id,
                )
                mem.timestamp = p.get("updated_at", _time_module.time())
                activated.append(
                    ActivatedMemory(
                        memory=mem,
                        activation_score=p.get("confidence", 0.5) * self._profile_retrieval_weight,
                        source="profile",
                        match_rationale=(
                            f"画像匹配: {p.get('trait_key', '')}"
                            f"={p.get('trait_value', '')}"
                        ),
                    )
                )

        return activated

    def get_causal_graph(self) -> CausalGraph:
        """返回因果推理图（惰性构建）"""
        return CausalGraph(self.semantic)

    def get_analogy_engine(self):
        """返回跨域类比引擎（惰性构建，实例缓存复用结构签名缓存）"""
        if self._analogy_engine is None:
            from soma.analogy import AnalogyEngine
            self._analogy_engine = AnalogyEngine(self.semantic)
        return self._analogy_engine

    def query_root_causes(self, node: str, max_depth: int = 10) -> List[str]:
        """因果根因分析：找出 node 的所有根因节点"""
        return self.get_causal_graph().find_root_causes(node, max_depth)

    def query_causal_chain(
        self, start: str, end: str, max_depth: int = 10,
    ) -> Optional[List[str]]:
        """查找 start→end 的因果路径"""
        return self.get_causal_graph().get_causal_chain(start, end, max_depth)

    def reclassify_nature(
        self,
        classifier=None,
        dry_run: bool = True,
        backup_dir: Optional[str] = None,
        user_id: str = "",
        only_nature: str = "event",
        limit: Optional[int] = None,
    ) -> Dict[str, Any]:
        """批量重分类存量记忆的 nature（v2.0.15）。详见 soma.nature.reclassify_nature"""
        from soma.nature import reclassify_nature

        return reclassify_nature(
            self.episodic, classifier=classifier, dry_run=dry_run,
            backup_dir=backup_dir, user_id=user_id,
            only_nature=only_nature, limit=limit,
        )

    def rollback_nature(self, backup_path: str) -> Dict[str, Any]:
        """按备份回滚一次 nature 重分类（v2.0.15）"""
        from soma.nature import rollback_nature

        return rollback_nature(self.episodic, backup_path)

    def reload(self) -> Dict[str, Any]:
        """重载记忆索引，使外部进程的写入对本实例可见（v2.0.15）。

        SQLite 读写本身是实时的，需要刷新的是内存里的 faiss 向量索引 ——
        外部写入的新记忆不在旧索引里，语义检索会漏。
        """
        indexed = self.episodic.reload_index()
        return {"reloaded_vectors": indexed, "total": self.episodic.count()}

    def close(self) -> None:
        """关闭所有子存储的连接"""
        self.episodic.close()
        self.semantic.close()
        self.skill.close()
        if self.scene_store is not None:
            self.scene_store.close()
        if self.profile_store is not None:
            self.profile_store.close()

    def __enter__(self) -> "MemoryCore":
        return self

    def __exit__(self, *args) -> None:
        self.close()

    def _ensure_layered_stores(self) -> None:
        """按需打开分层存储（v2.0.49）。

        ## 为什么需要

        分层组件是**懒初始化**的：`SOMA` 只在 `_ensure_layered_memory()` 时
        才 `attach_stores`。一个刚创建、还没触发过捕获的实例直接调
        `layered_compression_stats()`，会读到 `scene_store is None`，
        于是报告 `L2=0, L3=0` —— 而磁盘上其实有几十条场景和画像。

        下游实测踩过：新进程里读到 `{"L1": 33334, "L2": 0, "L3": 0}`，
        note 还写着「分层提炼还没开始」，查了 scenes.db 才发现数据都在。

        这里只打开**只读用途**的存储；写入路径仍然由 SOMA 的
        `_ensure_layered_memory()` 负责（它还要建 CapturePipeline）。
        """
        persist = getattr(self.config, "episodic_persist_dir", None)
        if persist is None:
            return
        if self.scene_store is None:
            try:
                from soma.memory.scene import SceneStore
                self.scene_store = SceneStore(persist)
            except Exception:      # 打不开就当没有，不阻断统计
                self.scene_store = None
        if self.profile_store is None:
            try:
                from soma.memory.profile import ProfileStore
                self.profile_store = ProfileStore(persist)
            except Exception:
                self.profile_store = None

    def layered_compression_stats(self, user_id: str = "") -> Dict[str, Any]:
        """分层压缩的度量（v2.0.43）。

        > 「为道日损。损之又损，以至于无为。」——《道德经》48 章

        ## 这一版不删任何数据

        它只回答一个问题：**我的记忆在提炼，还是在等比例膨胀？**

        L1（情节）→ L2（场景）→ L3（画像）本来就是一条压缩链，但此前没有
        任何指标能说明压缩是否真的发生。没有度量就直接「损」，等于蒙着眼睛
        删数据 —— 这一版先把尺子立起来。

        Args:
            user_id: 只统计某用户的分层；空串 = 全库（L1 的 count 不分用户）

        Returns:
            {
              "tiers": {"L1": 1200, "L2": 35, "L3": 12},
              "compression_ratio": {"L1_to_L2": 34.3, "L2_to_L3": 2.9},
              "coverage": {
                  "L1_covered": 980, "L1_uncovered": 220, "L1_rate": 0.817,
                  "L2_covered_by_L3": 20, "L2_rate": 0.571,
              },
              "note": "...",
            }

        ⚠️ `L1_covered` 是「被场景引用过的记忆 id 去重计数」。如果被引用的
        记忆后来被删除，这里会略微高估 —— 对「是否在提炼」的判断无影响。
        """
        # v2.0.49：先确保分层存储已打开，否则新进程里会误报 L2/L3=0
        self._ensure_layered_stores()

        l1_total = self.episodic.count()
        l2_total = self.scene_store.count(user_id) if self.scene_store else 0
        l3_total = self.profile_store.count(user_id) if self.profile_store else 0

        covered_l1: set = set()
        covered_l2: set = set()
        if self.scene_store:
            covered_l1 = set(self.scene_store.evidence_refs(user_id))
        if self.profile_store:
            covered_l2 = set(self.profile_store.source_scene_refs(user_id))

        l1_covered = min(len(covered_l1), l1_total) if l1_total else 0
        l2_covered = min(len(covered_l2), l2_total) if l2_total else 0
        l1_rate = round(l1_covered / l1_total, 3) if l1_total else 0.0
        l2_rate = round(l2_covered / l2_total, 3) if l2_total else 0.0

        ratio_l1_l2 = round(l1_total / l2_total, 1) if l2_total else 0.0
        ratio_l2_l3 = round(l2_total / l3_total, 1) if l3_total else 0.0

        if l1_total and not l2_total:
            # v2.0.43：mock 模式下**永远不会**产出 L2/L3。
            # `SceneExtractor._default_extract` 在无 LLM 时返回空列表 ——
            # CLI（SOMA_LLM 默认 mock）、测试、benchmark 都走这条路。
            # 不说明的话，用户会以为分层坏了。
            if getattr(self.config, "llm_model", "") == "mock":
                note = (f"{l1_total} 条情节记忆未被概括。当前是 **mock 模式**"
                        f"（无 LLM），场景提取被跳过 —— 这是预期行为，"
                        f"不是分层故障。用真实 LLM 才会产出 L2/L3。")
            else:
                note = (f"{l1_total} 条情节记忆尚未被任何场景概括 —— "
                        f"分层提炼还没开始，或捕获阈值尚未达到。")
        elif l1_total >= 50 and l1_rate < 0.3:
            note = (f"只有 {l1_rate:.0%} 的情节记忆被场景覆盖，"
                    f"{l1_total - l1_covered} 条是孤岛 —— 提炼在发生，但覆盖面窄。")
        elif l2_total and not l3_total:
            note = (f"{l2_total} 个场景尚未沉淀出画像 —— L3 还空着。")
        else:
            note = (f"L1→L2 压缩 {ratio_l1_l2}:1，L2→L3 压缩 {ratio_l2_l3}:1，"
                    f"情节覆盖 {l1_rate:.0%}。")

        return {
            "tiers": {"L1": l1_total, "L2": l2_total, "L3": l3_total},
            "compression_ratio": {
                "L1_to_L2": ratio_l1_l2,
                "L2_to_L3": ratio_l2_l3,
            },
            "coverage": {
                "L1_covered": l1_covered,
                "L1_uncovered": max(0, l1_total - l1_covered),
                "L1_rate": l1_rate,
                "L2_covered_by_L3": l2_covered,
                "L2_rate": l2_rate,
            },
            "note": note,
        }

    def stats(self) -> Dict[str, int]:
        result = {
            "episodic": self.episodic.count(),
            "semantic": self.semantic.count_triples(),
            "skill": self.skill.count(),
            "indexed_vectors": self.episodic.count_indexed(),
        }
        if self.scene_store is not None:
            result["scenes"] = self.scene_store.count()
        if self.profile_store is not None:
            result["profile_entries"] = self.profile_store.count()
        return result
