from pathlib import Path
from typing import List, Optional, Union

import yaml
from pydantic import BaseModel, Field


class WisdomLaw(BaseModel):
    """单条思维规律"""

    id: str
    name: str
    description: str
    weight: float = Field(ge=0.0, le=1.0)
    triggers: List[str] = Field(default_factory=list)
    relations: List[str] = Field(default_factory=list)


class FrameworkConfig(BaseModel):
    """思维框架配置"""

    name: str
    version: str
    laws: List[WisdomLaw]


class SOMAConfig(BaseModel):
    """SOMA 顶层配置"""

    framework_path: Optional[Path] = None
    episodic_persist_dir: Path = Path("soma_data")
    llm_model: str = "deepseek-chat"
    llm_api_key: str = ""          # v0.9.2: LLM API Key
    llm_base_url: str = ""         # v0.9.2: LLM 自定义 base_url
    default_top_k: int = 5
    recall_threshold: float = 0.3

    # 自适应参数开关（v0.3.2+）
    adaptive_params: bool = True  # 根据数据量自动调整 top_k/threshold

    # LLM 调用缓存（v0.5.0+）
    llm_cache_ttl: int = 600  # 缓存有效期（秒），默认10分钟
    llm_cache_max_size: int = 50  # 最大缓存条目数

    # 因果抽取（v0.6.0+）
    causal_extraction: bool = False  # 是否在回答后自动抽取因果三元组
    causal_extraction_complexity: int = 3  # 最低复杂度阈值（1-3），仅 >= 此值时触发

    # 知识门控配置（v2.0.9+）
    knowledge_gate_strictness: str = "balanced"  # strict | balanced | permissive
    knowledge_gate_min_quality: float = 0.35  # 内容质量最低阈值（低于拒绝）
    knowledge_gate_min_corroboration: float = 0.0  # 事实印证最低阈值（孤立事实降级）

    # 嵌入模型配置（Alpha 新增）
    embedding_model_name: str = "BAAI/bge-small-zh-v1.5"
    use_vector_search: bool = True
    vector_dim: int = 512  # BAAI/bge-small-zh-v1.5 实际输出512维
    # 前置过滤（按 user_id / 条件取向量子集）的单次扫描上限，2026-10-23。
    # 子集超过它就退回「全局检索 + post-filter」，既慢召回又可能不足 ——
    # 生产有单用户 2 万+ 条记忆的账号，原写死 10000 会让那种账号永远走退化路径。
    # 第二道闸 _MAX_FILTER_SHARE（子集占全库 >15% 不做前置过滤）仍在，
    # 所以调高不会让超大账号拖垮查询。
    vector_filter_scan_limit: int = 50000
    embedder_device: str = "cpu"  # "cpu" | "cuda"
    # v2.0.8: 构造时是否立即加载/预热嵌入模型（避免首个请求热路径卡 30-100s）
    warmup_on_init: bool = False
    # v2.0.37：语义三元组注入 prompt 时只取这些 kind（None = 不过滤，回到
    # 2.0.36 行为）。`relation` 是导航/关联边，仍参与图扩展但不进 prompt。
    # 见 docs/guides/namespace-convention_zh.md 与 plan-v2.0.37。
    semantic_inject_kinds: Optional[tuple] = ("fact",)
    # v2.0.44：模型名 provider 前缀（见 normalize_model_name）
    # v2.0.42：知止不殆 —— 收益递减时停止检索。
    # 三个条件同时满足才停（min_foci / 候选饱和 / 权重明显更低）。
    # 见 ActivationHub._should_stop_early。
    # v2.0.51: 检验式框架 —— 生成时附带「自检」指令（说明依据、类比失效处、
    # 无来源不写数字）。关掉就退回 2.0.50 的纯展开行为。
    verify_framework: bool = True
    # v2.0.54: 圣贤表达层开关（不确定分级 + 代价要求 + 反伪精确）。
    # 关掉 = 退回 2.0.50 的表达方式。与 verify_framework 独立，便于分批上线。
    voice_layer: bool = True
    # v2.0.55: 采用模型结果的最小长度（字符）。默认 0 = 非空即采用。
    # 原先硬编码 50，导致「回答短但正确」被静默丢弃、回退成长模板。
    llm_min_answer_chars: int = 0
    # v2.0.56: reason() 最终回答的最大字符数（0 = 不截断）。
    # 2.0.0~2.0.55 硬编码 3000：实验里 50 题有 37 题触及上限、41 题
    # 被截断在句子中间。改为可配，且截断时按段落边界切并标 truncated。
    reason_max_chars: int = 3000
    activation_early_stop: bool = True
    activation_min_foci: int = 1
    activation_saturation_ratio: float = 2.0
    activation_weight_ratio: float = 0.5

    # SQLite 内存映射大小（字节，v2.0.17）
    # 0 = 禁用。历史硬编码 256MB 会让每个连接把整个库映射进进程 RSS —— Linux 上
    # 多专家架构一个实例开 4 个连接，同一个 episodic.db 被映射 4 份，实测每实例
    # 因此多占约 811MB。调大可加速随机读（实测未命中时 p50 约快 3 倍），代价是
    # 常驻内存随映射量增长；多实例 / 多租户常驻服务建议保持 0，单实例 CLI 可调大。
    sqlite_mmap_size: int = 0

    # 框架锚定检测（v0.9.1+）
    enable_frame_detection: bool = False
    frame_detection_window: int = 5

    # 中道引擎（v1.1.2+）v1.1.5: 支持 "auto" 模式，根据问题复杂度自动激活
    enable_zhongdao: Union[bool, str] = False  # True=强制开启 / False=关闭 / "auto"=智能激活（L2+问题自动启用）

    # 中道引擎可调参数（v1.1.3+）
    zhongdao_threshold_ratio: float = 0.40   # 单条规律使用率超过此值触发校正
    zhongdao_penalty_factor: float = 0.20    # 过度使用规律的临时降权比例
    zhongdao_boost_factor: float = 0.15      # 被忽略规律的临时提权比例
    zhongdao_min_samples: int = 5            # 最少采样数才触发校正

    # 多Agent编排（v0.9.2+）
    orchestration_mode: str = "single"      # "single" | "multi"
    orchestration_top_k: int = 3            # 多Agent下最多参与专家数
    orchestration_consensus: str = "voting" # "voting" | "llm_arbitration" | "dialectical_synthesis"

    # 多Agent并行 + 演化（v1.1.0+）
    orchestration_parallel: bool = True          # 多Agent是否并行分发（ThreadPoolExecutor）
    orchestration_evolution_enabled: bool = True # 是否启用分布式权重演化
    orchestration_evolution_interval: int = 10   # 每N次solve后触发全局权重合并

    # ═══ v0.10.0: 记忆分层（L2 Scene + L3 Profile） ═══
    # L2 场景块 — 从多条情节记忆中提取的主题聚合
    #
    # ★★ **2026-10-20 默认改成开启** ★★
    #
    #   v0.10.0 引入时是 `False`，理由是"提取要调 LLM，怕接入方没准备好"。
    #   但结果是：**L2/L3 这两层从来没被启用过** —— 场景不聚合、画像不更新，
    #   而"越用越懂"恰恰全靠这两层（单条情节记忆只能记住"说过什么"，
    #   说不出"这个人是什么样"）。
    #
    #   现在的判断：
    #     · **没有真 LLM 时**会自动降级（extractor 为 None，见 `_ensure_layered_memory`），
    #       不会白跑、不会报错；
    #     · 提取是**批量**的（每 N 条场景一次），不是每句话一次，成本可控；
    #     · 想关的人可以 `disable_layered_memory()` 或改这个配置 —— **能力默认开着，
    #       而不是默认关着等一个永远不会来的"启用"**。
    scene_extraction_enabled: bool = True           # 是否启用自动场景提取
    scene_extraction_warmup: int = 5                # warmup 稳定阈值：N条新记忆后触发
    scene_extraction_warmup_enabled: bool = True    # 是否启用 warmup 递增（1→2→4→N）
    scene_extraction_min_interval: int = 300        # 两次捕获最小间隔（秒）
    scene_extraction_max_interval: int = 3600       # 最大间隔（秒），保底触发
    scene_extraction_idle_timeout: int = 600        # 无新记忆后空闲超时（秒）

    # L3 用户画像 — 从多个场景块中提取稳定用户特征
    #
    # ★ **2026-10-20 一起改成默认开启**：只开 L2（场景）不开 L3（画像）等于
    #   只记住"聊过什么话题"、却永远说不出"这个人是什么样" ——
    #   而"越用越懂"恰恰是后者。两者是一对，拆开没意义。
    #
    #   成本：每 `profile_extraction_scene_interval`（默认 10）个场景才跑一次
    #   LLM 提取，不是每句话一次。没有真 LLM 时 extractor 为 None、自动跳过。
    profile_extraction_enabled: bool = True         # 是否启用自动画像提取
    profile_extraction_scene_interval: int = 10     # 每N个新场景触发一次画像更新

    # 写入质量门控（2026-10-20）—— 挡纯寒暄 / 无内容 / 归一化后重复。
    # 见 `soma/memory/quality.py`。默认开：不挡的话"你好/好的/嗯"会和真正
    # 重要的事在同一个池子里竞争 top_k。要存全量日志的接入方可以关掉。
    memory_quality_gate: bool = True

    # 检索权重 — Scene/Profile 参与 MemoryCore 检索时的 RRF 权重
    scene_retrieval_weight: float = 0.3             # 场景块检索权重
    profile_retrieval_weight: float = 0.5           # 画像条目检索权重

    # ═══ v2.0.18: 自主与稳固 ═══
    # 进化触发节奏 —— 取代此前散落在 respond()/chat()/loop() 里的硬编码 % 5 / % 10 / % 30。
    # 三个入口此前各不相同（respond 每 10 次、chat 每 5 次、loop 只看 % 5），现统一走
    # 同一对配置；另有"脏标记"兜底：自上次进化以来没有新反思样本时直接跳过，
    # 所以间隔调小不会造成空转。
    evolution_interval: int = 5              # 每N次会话触发一次常规进化
    evolution_deep_multiple: int = 6         # 每 N×interval 次触发一次强制深度进化（5×6=30，与原节奏一致）

    # 后台常驻自主循环 —— 默认关闭，必须显式开启。
    # 开启后会有一条 daemon 线程周期性自生成目标并推进，会持续读写真库；
    # 未显式开启时 start_background() 直接拒绝，不静默启动。
    autonomous_background_enabled: bool = False
    autonomous_background_interval: int = 3600      # 两次 tick 的间隔（秒）
    autonomous_background_max_runtime: int = 120    # 单次 tick 最长运行秒数，超出即放弃本轮剩余目标
    autonomous_background_max_goals: int = 1        # 单次 tick 最多推进几个自主目标
    # 后台循环要为其生成目标的用户（v2.0.18.2）。留空 = 单租户语义（不按用户
    # 过滤）；"*" = 每 tick 自动枚举库里的用户轮转；也可写逗号分隔的用户 id。
    # 多租户部署必须显式配置。留空时若库里**确实有多个用户**，循环会拒绝产出
    # 目标（fail-safe，原因见 BackgroundRunner.status()["last_skip_reason"]），
    # 而不是把不同用户的记忆混进同一个目标集。
    autonomous_background_user_ids: str = ""
    autonomous_background_max_users_per_tick: int = 5  # 每 tick 最多覆盖几个用户（轮转）
    autonomous_background_backoff_base: float = 30.0  # 失败退避基数（秒），按失败次数指数增长
    autonomous_background_max_failures: int = 5     # 连续失败达此次数后自动停驻，不再重试

    # 自主目标判定阈值（v2.0.18）
    autonomous_conflict_priority: float = 0.70      # 未解决记忆冲突的优先级
    autonomous_plan_priority: float = 0.60          # 跨会话遗留执行计划的优先级
    autonomous_stale_state_priority: float = 0.50   # 过期状态类记忆的优先级基值
    autonomous_buried_importance: float = 0.70      # 判定"重要却被埋没"的重要性下限
    autonomous_buried_age_days: float = 14.0        # ……且年龄超过此天数

    # 多专家共享 SQLite 连接（v2.0.18）—— 默认关闭。
    # 开启后，同一进程内指向同一 db 文件的连接会复用同一条（引用计数管理），
    # 减少多专家架构下的文件句柄数与 WAL 写锁竞争。单实例场景无收益（各 store
    # 连的是不同文件）。事务语义与适用范围见 soma/db.py 模块文档。
    shared_sqlite_connection: bool = False

    # Lazily loaded framework config
    framework: Optional[FrameworkConfig] = None


def adaptive_top_k(data_count: int) -> int:
    """根据记忆总量自适应调整 top_k

    原则：数据量越大，top_k 越大以捕获更多候选；
    但上限为 10，避免噪声过多。
    """
    if data_count < 500:
        return 3
    elif data_count < 2000:
        return 5
    elif data_count < 10000:
        return 8
    else:
        return 10


def adaptive_recall_threshold(data_count: int) -> float:
    """根据记忆总量自适应调整 recall_threshold

    原则：数据量越大，阈值越低以放宽召回；
    数据量小则严格过滤避免不相关记忆。
    """
    if data_count < 500:
        return 0.05
    elif data_count < 2000:
        return 0.02
    elif data_count < 10000:
        return 0.01
    else:
        return 0.005


def load_config(yaml_path: Path) -> FrameworkConfig:
    """从 YAML 文件加载思维框架配置"""
    if not yaml_path.exists():
        raise FileNotFoundError(f"思维框架配置文件不存在: {yaml_path}")

    with open(yaml_path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f)

    framework_data = raw.get("framework")
    if framework_data is None:
        raise ValueError("YAML 缺少顶层 'framework' 键")

    return FrameworkConfig(**framework_data)


# ── v2.0.44：模型名的 provider 前缀 ────────────────────────────────
#
# litellm 要求 `<provider>/<model>` 形式，但只认得出部分裸模型名：
#
#     gpt-4o        → openai        （能识别，无需前缀）
#     claude-*      → anthropic     （能识别）
#     deepseek-chat → 报错 "LLM Provider NOT provided"
#     qwen-max      → 报错
#     moonshot-*    → 报错
#
# 而 `SOMAConfig.llm_model` 的默认值正是 `deepseek-chat` —— 也就是说
# **默认配置接真实 LLM 必然失败**，报错还看不出原因（"You passed model=
# deepseek-chat"）。这个坑是 2.0.43 做分层实验时踩到的。
#
# 补全规则：
#   1. 已含 `/` 或为内部 `mock` → 原样返回
#   2. 配了 `llm_base_url` → `openai/<model>`（自定义端点走 OpenAI 兼容协议，
#      这是 vLLM / Ollama / 智谱 / 多数国产兼容端点的通用做法）
#   3. 否则按已知裸名前缀映射到原生 provider
#   4. 都不匹配 → 原样返回（交给 litellm 判断，保持既有行为）

_MODEL_PROVIDER_PREFIXES = (
    ("deepseek", "deepseek"),
    ("qwen", "dashscope"),
    ("moonshot", "moonshot"),
)


def normalize_model_name(model: str, base_url: str = "") -> str:
    """把裸模型名补成 litellm 需要的 `provider/model` 形式（v2.0.44）。

    >>> normalize_model_name("deepseek-chat")
    'deepseek/deepseek-chat'
    >>> normalize_model_name("deepseek/deepseek-chat")
    'deepseek/deepseek-chat'
    >>> normalize_model_name("gpt-4o")
    'gpt-4o'
    >>> normalize_model_name("my-model", base_url="http://localhost:8000/v1")
    'openai/my-model'
    """
    m = (model or "").strip()
    if not m or "/" in m or m == "mock":
        return m
    if base_url:
        return f"openai/{m}"
    for prefix, provider in _MODEL_PROVIDER_PREFIXES:
        if m.startswith(prefix):
            return f"{provider}/{m}"
    return m
