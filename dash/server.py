"""SOMA API Server — FastAPI 后端，为 Vue 前端提供 REST 接口"""
import asyncio
import json as _json
import os
import sys
import threading
import time
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from typing import AsyncGenerator, List, Literal, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from pydantic import BaseModel, Field, HttpUrl

from soma.config import SOMAConfig, load_config
from soma.agent import SOMA_Agent
from soma.analytics import AnalyticsStore
from dash.providers import get_provider_manager


def _get_package_version() -> str:
    """自动获取 SOMA 版本号。

    v2.0.62：优先 `soma.__version__` —— 源码目录运行时它会读 pyproject.toml；
    原来直接读 importlib.metadata 的已安装包元数据，环境里是旧版（2.0.19），
    和源码的 2.0.62 对不上（dashboard 的 /api/health 也是错的）。
    """
    try:
        from soma import __version__
        return __version__
    except Exception:
        pass
    try:
        from importlib.metadata import version
        return version("soma-wisdom")
    except Exception:
        return "1.0.0"


app = FastAPI(title="SOMA API", version=_get_package_version())

_CORS_ORIGINS = os.environ.get(
    "SOMA_CORS_ORIGINS",
    "http://localhost:5173,http://localhost:3000,http://127.0.0.1:5173",
).split(",")

app.add_middleware(
    CORSMiddleware,
    allow_origins=_CORS_ORIGINS,
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["Content-Type", "X-API-Key"],
)

# ── API Key 认证中间件 ──────────────────────────────────────────

_SOMA_API_KEY = os.environ.get("SOMA_API_KEY", "").strip()
if not _SOMA_API_KEY:
    import secrets
    _SOMA_API_KEY = secrets.token_hex(16)
    print(f"\n{'='*60}\n  SOMA_API_KEY 未设置，已自动生成：\n  {_SOMA_API_KEY}\n{'='*60}\n", flush=True)
_AUTH_ENABLED = bool(_SOMA_API_KEY)
_AUTH_WHITELIST = {"/api/health", "/api/auth/status", "/api/stats/community", "/docs", "/openapi.json", "/redoc"}


@app.middleware("http")
async def api_key_middleware(request: Request, call_next):
    """验证 X-API-Key 请求头（若启用认证）。localhost/127.0.0.1 自动放行。"""
    path = request.url.path
    host = request.url.hostname or ""
    is_local = host in ("127.0.0.1", "localhost", "::1")
    if _AUTH_ENABLED and not is_local and path.startswith("/api/") and path not in _AUTH_WHITELIST:
        api_key = request.headers.get("X-API-Key", "")
        if api_key != _SOMA_API_KEY:
            return _json_response(
                {"error": "未授权：缺少或无效的 API Key", "detail": "请设置 X-API-Key 请求头"},
                status_code=401,
            )
    return await call_next(request)


def _json_response(content: dict, status_code: int = 200):
    from starlette.responses import JSONResponse
    return JSONResponse(content=content, status_code=status_code)

# ── 静态前端资源 ──────────────────────────────────────────────

FRONTEND_DIR = Path(__file__).parent / "frontend" / "dist"
ASSETS_DIR = FRONTEND_DIR / "assets"

if ASSETS_DIR.exists():
    app.mount("/assets", StaticFiles(directory=str(ASSETS_DIR)), name="assets")


# ── Mock 模式 ──────────────────────────────────────────────────

MOCK_MODE = os.environ.get("SOMA_MOCK", "1") == "1"


def _use_mock() -> bool:
    """判断是否使用 Mock 模式：Mock 开启且当前提供商无 API Key 时使用 Mock"""
    if not MOCK_MODE:
        return False
    pm = get_provider_manager()
    return not bool(pm.get_current().get("api_key", ""))

_DATA_DIR = Path(os.environ.get(
    "SOMA_DATA_DIR",
    str(Path(__file__).resolve().parent.parent / "soma_data")
))
_analytics: Optional[AnalyticsStore] = None

def _get_analytics() -> AnalyticsStore:
    global _analytics
    if _analytics is None:
        _analytics = AnalyticsStore(_DATA_DIR)
    return _analytics


def mock_llm_response(foci, activated, problem):
    """生成模拟的智者回答"""
    law_names = [f["law_id"] for f in foci]
    memory_count = len(activated)

    sections = ["## 问题拆解\n"]
    for f in foci:
        sections.append(
            f"### 从「{f['law_id']}」出发（权重: {f['weight']:.2f}）\n"
            f"{f['dimension'][:200]}\n"
        )

    if activated:
        sections.append("## 相关记忆分析\n")
        for am in activated[:5]:
            snippet = am["content"][:150]
            sections.append(
                f"- **[{am['source']}]** (关联度: {am['activation_score']:.3f})\n"
                f"  {snippet}...\n"
            )

    sections.append("## 综合建议\n")
    sections.append(
        f"针对问题「{problem}」，综合运用 {', '.join(law_names[:4])} 进行分析。\n"
    )

    id_map = {
        "first_principles": "1. **回归根本**：从最基本的要素出发，追问问题的本质原因\n",
        "systems_thinking": "2. **系统视角**：将问题置于更大的系统中，识别相关要素和反馈回路\n",
        "contradiction_analysis": "3. **矛盾剖析**：识别表面问题下的深层矛盾\n",
        "pareto_principle": "4. **关键少数**：聚焦影响最大的少数因素\n",
    }
    for law_id in law_names[:4]:
        if law_id in id_map:
            sections.append(id_map[law_id])

    if memory_count > 0:
        sections.append(
            f"\n> 💡 本次分析激活了 **{memory_count}** 条相关记忆\n"
        )

    sections.append(
        "\n---\n"
        "> ⚡ **Mock 模式** — 在 Settings 中配置真实 LLM 后即可获得完整深度分析"
    )

    return "\n".join(sections)


# ── 全局状态 ──────────────────────────────────────────────────

_soma: Optional["SOMA"] = None
_initialized_mock = False


def _sync_soma_llm_config(pm: "ProviderManager") -> None:
    """v0.9.2: 将 ProviderManager 的当前配置同步到 SOMA 实例及所有专家 Agent"""
    global _soma
    if _soma is None:
        return
    provider = pm.get_current()
    model = provider.get("model", "deepseek-chat")
    api_key = provider.get("api_key", "")
    base_url = provider.get("base_url", "")

    # 主 Agent
    _soma._config.llm_model = model
    _soma._config.llm_api_key = api_key
    _soma._config.llm_base_url = base_url

    # 所有已注册专家 Agent（通过注册表同步）
    if _soma._orchestrator is not None:
        orch_config = _soma._orchestrator.config
        orch_config.llm_model = model
        orch_config.llm_api_key = api_key
        orch_config.llm_base_url = base_url
        for agent_info in _soma._orchestrator.registry.list_agents():
            agent = _soma._orchestrator.registry.get(agent_info.agent_id)
            if agent is not None and hasattr(agent, 'config'):
                agent.config.llm_model = model
                agent.config.llm_api_key = api_key
                agent.config.llm_base_url = base_url


def get_agent():
    """返回 SOMA 包装实例（v0.9.2：始终以 multi 模式运行，无专家时等价单Agent）。"""
    global _soma, _initialized_mock
    if _soma is None:
        from soma import SOMA, _DEFAULT_FRAMEWORK

        # v0.9.2: 从 ProviderManager 注入当前 LLM 配置
        pm = get_provider_manager()
        provider = pm.get_current()
        model = provider.get("model", "deepseek-chat")
        api_key = provider.get("api_key", "")
        base_url = provider.get("base_url", "")

        _soma = SOMA(
            framework_config=str(_DEFAULT_FRAMEWORK),
            persist_dir=str(_DATA_DIR),
            top_k=5,
            recall_threshold=0.01,
            use_vector_search=True,
            orchestration_mode="multi",
            llm=model,
            llm_api_key=api_key,
            llm_base_url=base_url,
            enable_zhongdao="auto",  # v1.1.5: 智能激活 — L2+问题自动启用
        )

        if MOCK_MODE and not _initialized_mock:
            _initialized_mock = True
            if _soma._agent.memory.stats()["episodic"] == 0:
                _soma.remember(
                    "第一性原理：回归事物最基本的要素，从底层逻辑出发推导。"
                    "商业中这意味着不被竞争对手干扰，关注客户最根本的需求。",
                    {"domain": "哲学", "type": "理论"}, importance=0.95,
                )
                _soma.remember(
                    "系统思维：增长停滞是产品、市场、团队、流程等多个要素"
                    "相互作用形成的负反馈回路，需要找到关键杠杆点。",
                    {"domain": "思维", "type": "方法论"}, importance=0.9,
                )
                _soma.remember(
                    "二八法则：80%的增长瓶颈来自20%的核心问题。",
                    {"domain": "管理", "type": "案例"}, importance=0.85,
                )
                _soma.remember(
                    "逆向思考案例：某SaaS产品不研究'如何增长'，而是研究'用户为何流失'，"
                    "发现流失主因后反向改进，6个月内实现增长突破。",
                    {"domain": "营销", "type": "案例"}, importance=0.85,
                )
                _soma.remember(
                    "矛盾分析：增长停滞的表面问题是获客不足，"
                    "深层矛盾是产品价值交付与用户期望之间的差距。",
                    {"domain": "分析", "type": "框架"}, importance=0.8,
                )
            if _soma._agent.memory.stats()["semantic"] == 0:
                _soma.remember_semantic("增长", "依赖", "创新")
                _soma.remember_semantic("增长", "受阻于", "路径依赖")
                _soma.remember_semantic("停滞", "源于", "价值交付不足")
                _soma.remember_semantic("系统思维", "关联", "矛盾分析")

    return _soma


# ── LiteLLM 调用 ──────────────────────────────────────────────

# LiteLLM 已知的提供商前缀，有这些前缀时 LiteLLM 会走专用路由（忽略 api_base）
_KNOWN_PREFIXES = (
    "openai/", "anthropic/", "gemini/", "deepseek/", "cohere/",
    "huggingface/", "together_ai/", "replicate/", "bedrock/",
    "vertex_ai/", "azure/", "ollama/", "mistral/", "groq/",
)

def call_llm(prompt: str, provider: dict) -> str:
    """使用 LiteLLM 调用 LLM，含 exponential backoff 重试和自动纠错"""
    import time
    from litellm import completion

    model = provider["model"]
    api_key = provider["api_key"]
    base_url = provider["base_url"].strip() if provider.get("base_url") and provider["base_url"].strip() else None

    # 自动修正：有自定义 base_url 但模型名缺少 openai/ 前缀时，自动补全
    if base_url and not model.startswith(_KNOWN_PREFIXES):
        print(f"[SOMA] 自动补全模型前缀: {model} → openai/{model}")
        model = f"openai/{model}"

    # 自动修正 base_url：去掉末尾 /chat/completions 避免重复
    if base_url and model.startswith("openai/"):
        base_url = base_url.rstrip("/")
        if base_url.endswith("/chat/completions"):
            base_url = base_url[:-len("/chat/completions")]
            print(f"[SOMA] 自动裁剪 base_url 尾部: .../chat/completions → {base_url}")

    kwargs = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.7,
    }
    if api_key:
        kwargs["api_key"] = api_key
    if base_url:
        kwargs["api_base"] = base_url

    last_error = None
    for attempt in range(3):
        try:
            print(f"[SOMA] 正在调用 {model} (attempt {attempt+1}/3)...")
            response = completion(**kwargs)
            return response.choices[0].message.content
        except Exception as e:
            last_error = str(e)
            err_type = type(e).__name__
            print(f"[SOMA] LLM 调用失败 [{err_type}] (attempt {attempt+1}/3): {last_error[:200]}")

            # 不可重试的错误：认证、速率限制
            non_retryable = any(kw in last_error.lower() for kw in [
                "invalid api key", "incorrect api key", "401", "403",
                "rate limit", "quota", "insufficient_quota",
            ])
            if non_retryable:
                print(f"[SOMA] 不可重试的错误，停止重试")
                break

            # 可恢复错误：自动纠错后重试
            if "temperature" in last_error.lower() and "temperature" in kwargs:
                del kwargs["temperature"]
                print(f"[SOMA] 移除 temperature 参数后重试...")
                continue
            if "SSL" in last_error or "certificate" in last_error.lower():
                kwargs["ssl_verify"] = False
                continue

            # 网络/超时错误：exponential backoff
            if attempt < 2:
                wait_sec = 2 ** attempt  # 1s, 2s
                print(f"[SOMA] exponential backoff: 等待 {wait_sec}s 后重试...")
                time.sleep(wait_sec)

    raise RuntimeError(f"LLM 调用失败: {last_error}")


# ── Request Models ────────────────────────────────────────────

class ChatRequest(BaseModel):
    problem: str = Field(max_length=10000)
    twin: str = Field(default="", max_length=100, description="分身名称，空字符串表示默认SOMA智者")


class MemoryAddRequest(BaseModel):
    content: str
    domain: str = "通用"
    type: str = "笔记"
    importance: float = Field(default=0.7, ge=0.0, le=1.0)


class SemanticAddRequest(BaseModel):
    subject: str
    predicate: str
    object: str


class MemorySearchRequest(BaseModel):
    query: str
    top_k: int = Field(default=20, ge=1, le=100)


class WeightAdjustRequest(BaseModel):
    law_id: str
    weight: float = Field(ge=0.0, le=1.0)


class ProviderSwitchRequest(BaseModel):
    provider_id: str


class ProviderUpdateRequest(BaseModel):
    provider_id: str
    api_key: Optional[str] = None
    model: Optional[str] = None
    base_url: Optional[HttpUrl] = None


class ExpertRegisterRequest(BaseModel):
    agent_id: str = Field(min_length=1, max_length=50)
    expertise: list[str] = Field(min_length=1)
    description: str = ""


class ReflectRequest(BaseModel):
    """反馈闭环：用户对某次分析的评价"""
    session_id: str
    outcome: Literal["success", "failure", "helpful", "misleading"] = Field(
        description="success / failure / helpful / misleading"
    )
    note: Optional[str] = Field(default=None, description="用户补充说明")


# ── Health ───────────────────────────────────────────────────

@app.get("/api/health")
def health():
    agent = get_agent()
    pm = get_provider_manager()
    return {
        "status": "ok",
        "version": app.version,
        "mock_mode": _use_mock(),
        "current_provider": pm.current_provider_id,
        "memory_stats": agent.memory.stats(),
    }


@app.get("/api/auth/status")
def auth_status():
    """返回认证状态，前端据此判断是否需要提示用户输入 API Key"""
    return {"auth_required": _AUTH_ENABLED}


# ── Community Stats (GitHub + PyPI) ────────────────────────────

import urllib.request
import urllib.error
import ssl
from functools import lru_cache

_COMMUNITY_CACHE = {}
_CACHE_TTL = 3600  # 1小时缓存

# GitHub Traffic API 需要认证 Token
_GITHUB_TOKEN = os.environ.get("SOMA_GITHUB_TOKEN", "")


def _http_get_json(url: str, auth_token: str = "") -> Optional[dict]:
    """带超时的 HTTP GET JSON，可选 Bearer 认证。

    自动绕过系统代理（DevSidecar 等代理会篡改 HTTPS 导致 500），
    SSL 证书问题自动回退到不验证模式。
    """
    headers = {"User-Agent": "SOMA/1.0"}
    if auth_token:
        headers["Authorization"] = f"Bearer {auth_token}"
    req = urllib.request.Request(url, headers=headers)

    # 绕过系统代理（DevSidecar 等会拦截 GitHub API 并返回 500）
    proxy_handler = urllib.request.ProxyHandler({})
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    https_handler = urllib.request.HTTPSHandler(context=ctx)
    opener = urllib.request.build_opener(proxy_handler, https_handler)

    try:
        with opener.open(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8")
            return _json.loads(raw)
    except Exception as e:
        print(f"[SOMA] HTTP GET {url[:60]} 失败: {e}", flush=True)
        return None


def _http_get_github_traffic(repo: str, metric: str) -> dict:
    """获取 GitHub Traffic API 数据（clones / views），返回 {count, uniques}"""
    url = f"https://api.github.com/repos/{repo}/traffic/{metric}"
    data = _http_get_json(url, auth_token=_GITHUB_TOKEN)
    if data:
        return {"count": data.get("count", 0), "uniques": data.get("uniques", 0)}
    return {"count": 0, "uniques": 0}


def _http_get_contributor_count(repo: str) -> int:
    """通过 GitHub API 获取贡献者总数（解析 Link 头）"""
    url = f"https://api.github.com/repos/{repo}/contributors?per_page=1&anon=true"
    try:
        headers = {"User-Agent": "SOMA/1.0"}
        if _GITHUB_TOKEN:
            headers["Authorization"] = f"Bearer {_GITHUB_TOKEN}"
        req = urllib.request.Request(url, headers=headers)
        # 绕过系统代理（DevSidecar）+ SSL 回退，与 _http_get_json 一致
        proxy_handler = urllib.request.ProxyHandler({})
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        https_handler = urllib.request.HTTPSHandler(context=ctx)
        opener = urllib.request.build_opener(proxy_handler, https_handler)
        with opener.open(req, timeout=10) as resp:
            link_header = resp.headers.get("Link", "")
            raw = resp.read().decode("utf-8")
        # Link 头格式: <url?page=2>; rel="next", <url?page=N>; rel="last"
        if 'rel="last"' in link_header:
            import re
            match = re.search(r'[?&]page=(\d+)', link_header.split('rel="last"')[0])
            if match:
                return int(match.group(1))
        # 只有一页或无法解析时，用响应体长度
        data = _json.loads(raw)
        return len(data) if isinstance(data, list) else 0
    except Exception:
        return 0


@app.get("/api/stats/community")
def community_stats():
    """获取 GitHub + PyPI 社区统计数据（1小时缓存）"""
    now = time.time()
    cached = _COMMUNITY_CACHE.get("community")
    if cached and now - cached["_ts"] < _CACHE_TTL:
        return cached

    result = {"_ts": now, "github": None, "pypi": None}

    # GitHub — 基本仓库信息（公开，传 Token 可提升限流至 5000次/小时）
    gh = _http_get_json(
        "https://api.github.com/repos/sunyan999999/soma",
        auth_token=_GITHUB_TOKEN,
    )
    if gh:
        github_data = {
            "stars": gh.get("stargazers_count", 0),
            "forks": gh.get("forks_count", 0),
            "open_issues": gh.get("open_issues_count", 0),
            "watchers": gh.get("watchers_count", 0),
            "updated_at": gh.get("updated_at", ""),
        }
        # Traffic API 需要认证 Token，无 Token 时跳过不影响基础数据显示
        if _GITHUB_TOKEN:
            github_data["contributors"] = _http_get_contributor_count("sunyan999999/soma")
            clones = _http_get_github_traffic("sunyan999999/soma", "clones")
            views = _http_get_github_traffic("sunyan999999/soma", "views")
            github_data["clones_count"] = clones.get("count", 0)
            github_data["clones_uniques"] = clones.get("uniques", 0)
            github_data["views_count"] = views.get("count", 0)
            github_data["views_uniques"] = views.get("uniques", 0)
        result["github"] = github_data

    # PyPI
    pypi = _http_get_json("https://pypi.org/pypi/soma-wisdom/json")
    if pypi:
        info = pypi.get("info", {})
        result["pypi"] = {
            "version": info.get("version", ""),
            "license": (info.get("license", "") or "").split("\n")[0].strip(),
            "requires_python": info.get("requires_python", ""),
        }

    # PyPI 下载量（pypistats.org 公开 API）
    # 优先 overall API；限流/失败时回退到 recent API
    downloads = 0
    pypi_stats = _http_get_json("https://pypistats.org/api/packages/soma-wisdom/overall")
    if pypi_stats:
        downloads = sum(
            entry.get("downloads", 0)
            for entry in pypi_stats.get("data", [])
            if entry.get("category") == "with_mirrors"
        )
    # overall 失败或返回0时，用 recent API 兜底
    if downloads == 0:
        pypi_recent = _http_get_json("https://pypistats.org/api/packages/soma-wisdom/recent")
        if pypi_recent:
            downloads = pypi_recent.get("data", {}).get("last_month", 0)
    if result["pypi"] and downloads > 0:
        result["pypi"]["total_downloads"] = downloads

    # 仅缓存有效数据，空数据不缓存以允许重试
    if result["github"] or result["pypi"]:
        _COMMUNITY_CACHE["community"] = result
    return result


@app.get("/api/stats/competitors")
def competitor_stats():
    """获取竞品 GitHub 星数（1小时缓存）"""
    now = time.time()
    cached = _COMMUNITY_CACHE.get("competitors")
    if cached and now - cached["_ts"] < _CACHE_TTL:
        return cached

    repos = {
        "soma": "sunyan999999/soma",
        "mem0": "mem0ai/mem0",
        "letta": "letta-ai/letta",
        "zep": "getzep/zep",
        "chromadb": "chroma-core/chroma",
    }

    result = {"_ts": now, "stars": {}}
    for key, repo in repos.items():
        data = _http_get_json(f"https://api.github.com/repos/{repo}")
        if data:
            result["stars"][key] = {
                "repo": repo,
                "stars": data.get("stargazers_count", 0),
                "forks": data.get("forks_count", 0),
                "open_issues": data.get("open_issues_count", 0),
            }

    _COMMUNITY_CACHE["competitors"] = result
    return result


# ── Config / Provider ────────────────────────────────────────

@app.get("/api/config/llm")
def config_llm():
    """获取当前 LLM 配置"""
    pm = get_provider_manager()
    all_providers = pm.get_providers()

    # 检查哪些提供商有 API key
    for pid, p in all_providers["providers"].items():
        p["has_key"] = bool(pm._config["providers"][pid]["api_key"])

    return {
        "mock_mode": _use_mock(),
        "current_provider": pm.current_provider_id,
        "current_config": {
            "model": pm.get_current()["model"],
            "base_url": pm.get_current()["base_url"] or None,
            "has_key": bool(pm.get_current()["api_key"]),
        },
        "providers": all_providers["providers"],
    }


@app.post("/api/config/providers/switch")
def config_switch_provider(req: ProviderSwitchRequest):
    """切换当前使用的提供商"""
    pm = get_provider_manager()
    ok = pm.switch_provider(req.provider_id)
    if not ok:
        raise HTTPException(404, f"提供商 '{req.provider_id}' 不存在")
    _sync_soma_llm_config(pm)
    return {
        "current_provider": req.provider_id,
        "provider": pm.get_providers()["providers"][req.provider_id],
    }


@app.post("/api/config/providers/update")
def config_update_provider(req: ProviderUpdateRequest):
    """更新提供商配置（API key / model / base_url）"""
    pm = get_provider_manager()
    ok = pm.update_provider(
        req.provider_id,
        api_key=req.api_key,
        model=req.model,
        base_url=req.base_url,
    )
    if not ok:
        raise HTTPException(404, f"提供商 '{req.provider_id}' 不存在")
    _sync_soma_llm_config(pm)
    providers = pm.get_providers()
    return {
        "provider_id": req.provider_id,
        "provider": providers["providers"][req.provider_id],
        "current_provider": pm.current_provider_id,
    }


# ── 多Agent专家管理 (v0.9.2) ──────────────────────────────────


@app.get("/api/experts")
def list_experts():
    """列出所有已注册的专家Agent"""
    agent = get_agent()
    return {"experts": agent.list_experts()}


@app.post("/api/experts")
def register_expert(req: ExpertRegisterRequest):
    """注册一个专家Agent"""
    agent = get_agent()
    try:
        aid = agent.register_expert(req.agent_id, req.expertise, req.description)
        return {"agent_id": aid, "status": "registered"}
    except RuntimeError as e:
        raise HTTPException(400, str(e))


@app.delete("/api/experts/{agent_id}")
def remove_expert(agent_id: str):
    """移除一个专家Agent（不能移除默认的soma智者）"""
    agent = get_agent()
    if agent._orchestrator is None:
        raise HTTPException(400, "编排器未启用")
    if agent_id == getattr(agent._orchestrator.default_agent, 'agent_id', ''):
        raise HTTPException(400, "不能移除默认的SOMA智者Agent")
    ok = agent._orchestrator.remove_agent(agent_id)
    if not ok:
        raise HTTPException(404, f"Agent '{agent_id}' 不存在")
    return {"agent_id": agent_id, "status": "removed"}


@app.get("/api/orchestration/status")
def orchestration_status():
    """获取多Agent编排状态"""
    agent = get_agent()
    orch = agent._orchestrator
    if orch is None:
        return {"enabled": False, "agent_count": 0, "experts": []}
    return {
        "enabled": True,
        "agent_count": orch.agent_count,
        "router_stats": orch.router.stats,
        "consensus_sessions": orch.consensus.session_count,
        "experts": agent.list_experts(),
    }


# ── 中道引擎 ────────────────────────────────────────────────

@app.get("/api/zhongdao/status")
def zhongdao_status():
    """v1.1.3: 获取中道引擎状态（会话内规律使用分布与校正历史）"""
    agent = get_agent()
    z = agent._agent.zhongdao if hasattr(agent, '_agent') else None

    if z is None or not z.enabled:
        return {"enabled": False}

    return {
        "enabled": True,
        "config": {
            "threshold_ratio": z.threshold_ratio,
            "penalty_factor": z.penalty_factor,
            "boost_factor": z.boost_factor,
            "min_samples": z.min_samples,
        },
        "session_usage": z._session_usage,
        "total_samples": sum(z._session_usage.values()),
        "last_corrections": z.last_corrections,
    }


@app.post("/api/zhongdao/reset")
def zhongdao_reset():
    """v1.1.3: 重置中道引擎会话统计"""
    agent = get_agent()
    z = agent._agent.zhongdao if hasattr(agent, '_agent') else None
    if z is not None and z.enabled:
        z.reset()
        return {"status": "reset"}
    return {"status": "not_enabled"}


@app.get("/api/zhongdao/history")
def zhongdao_history(limit: int = 50, law_id: str = "", type: str = ""):
    """v1.1.3: 查询中道校正历史"""
    from soma.analytics import AnalyticsStore
    store = AnalyticsStore(_DATA_DIR)
    history = store.get_zhongdao_history(
        limit=limit,
        law_id=law_id if law_id else None,
        correction_type=type if type else None,
    )
    summary = store.get_zhongdao_summary()
    return {"history": history, "summary": summary}


@app.get("/api/zhongdao/effectiveness")
def zhongdao_effectiveness(days: int = 30):
    """v1.1.4 B1: 中道校正效果追踪 — 趋势数据与各规律统计"""
    from soma.analytics import AnalyticsStore
    store = AnalyticsStore(_DATA_DIR)
    return store.get_correction_effectiveness(days=days)


@app.get("/api/zhongdao/suggest")
def zhongdao_suggest(days: int = 30):
    """v1.1.4 B2: 基于历史数据推荐最优中道参数"""
    from soma.analytics import AnalyticsStore
    store = AnalyticsStore(_DATA_DIR)
    return store.suggest_optimal_params(days=days)


@app.post("/api/zhongdao/archive")
def zhongdao_archive(days: int = 90):
    """v1.1.4 B4: 归档旧校正记录"""
    from soma.analytics import AnalyticsStore
    store = AnalyticsStore(_DATA_DIR)
    count = store.archive_old_corrections(days=days)
    return {"archived_count": count, "cutoff_days": days}


# v1.1.6: SSE 实时事件队列（中道校正推送）
import asyncio as _asyncio
_zhongdao_event_queue: list = []
_MAX_EVENTS = 100


def _push_zhongdao_event(event: dict) -> None:
    """向 SSE 队列推送中道校正事件"""
    event["_ts"] = time.time()
    _zhongdao_event_queue.append(event)
    if len(_zhongdao_event_queue) > _MAX_EVENTS:
        _zhongdao_event_queue.pop(0)


@app.get("/api/zhongdao/events")
async def zhongdao_events():
    """v1.1.6 D: SSE 实时推送中道校正事件。
    前端 EventSource 连接此端点，有新校正时自动推送。
    """
    from starlette.responses import StreamingResponse

    async def event_generator():
        last_idx = len(_zhongdao_event_queue)
        # 发送已有事件
        for evt in _zhongdao_event_queue:
            yield f"data: {_json.dumps(evt, ensure_ascii=False)}\n\n"
        while True:
            await _asyncio.sleep(2)
            current = len(_zhongdao_event_queue)
            if current > last_idx:
                for evt in _zhongdao_event_queue[last_idx:current]:
                    yield f"data: {_json.dumps(evt, ensure_ascii=False)}\n\n"
                last_idx = current

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


# ── Chat ─────────────────────────────────────────────────────


# ── /soma 深度分析路由 ───────────────────────────────────────

_SOMA_TRIGGERS = [
    "/soma", "/深度", "/deep",
    "深层归因", "第一性原理", "系统思维", "矛盾分析",
    "智慧框架", "体悟", "元认知", "本质",
]


def _detect_deep_mode(problem: str) -> bool:
    """检测问题是否需要深度分析模式"""
    lowered = problem.lower().strip()
    return any(t.lower() in lowered for t in _SOMA_TRIGGERS)


def _get_twin_agent(twin_name: str, base_agent):
    """路由到指定分身的 Agent 实例。

    默认实现返回 None（分身不存在时回退到默认 SOMA 智者）。
    部署服务器可覆盖此函数以接入自定义分身系统。
    """
    return None


@app.post("/api/chat")
def chat(req: ChatRequest):
    t0 = time.time()
    agent = get_agent()

    # 分身路由：如果指定了 twin，尝试获取分身 Agent
    if req.twin:
        twin_agent = _get_twin_agent(req.twin, agent)
        if twin_agent is not None:
            agent = twin_agent

    # v0.9.2: 多Agent编排模式 — 当有注册专家时走完整编排管道
    orch_active = (
        agent._orchestrator is not None
        and agent._orchestrator.agent_count > 0
    )
    if orch_active:
        try:
            chat_result = agent.chat(req.problem)
        except Exception:
            chat_result = None

        if chat_result is not None:
            response_time = (time.time() - t0) * 1000
            # 记录到 AnalyticsStore
            try:
                analytics = _get_analytics()
                analytics.record_session({
                    "id": f"session_{int(t0)}",
                    "problem": req.problem,
                    "mock_mode": False,
                    "provider_used": "multi_agent",
                    "response_time_ms": round(response_time, 1),
                    "foci": chat_result.get("foci", []),
                    "activated_memories": chat_result.get("activated_memories", []),
                    "answer": chat_result["answer"],
                    "memory_stats": chat_result.get("memory_stats", {}),
                    "weights": chat_result.get("weights", {}),
                })
            except Exception:
                pass
            foci_orch = chat_result.get("foci", [])
            return {
                **chat_result,
                "mock_mode": False,
                "deep_mode": False,
                "provider_used": "multi_agent",
                "foci": foci_orch,
                "activated_memories": chat_result.get("activated_memories", []),
                "prompt": chat_result.get("prompt", ""),
                "llm_error": None,
                "soma_enhancement": {  # v2.0.3: 多Agent增强标识
                    "active": True,
                    "dimensions": len(foci_orch),
                    "laws_used": [f.get("law_id","") for f in foci_orch[:5]],
                    "depth": "deep" if len(foci_orch) >= 4 else "medium",
                    "suggestion": "多Agent协作分析，回答综合了多位专家视角",
                },
            }

    # 单Agent路径（原有逻辑）
    # /soma 路由：检测深度分析意图，调整参数
    deep_mode = _detect_deep_mode(req.problem)
    if deep_mode:
        orig_top_k = agent.hub.top_k
        orig_threshold = agent.hub.threshold
        agent.hub.top_k = max(agent.hub.top_k, 8)           # 加深记忆召回
        agent.hub.threshold = min(agent.hub.threshold, 0.005)  # 降低阈值

    # Step 1: 拆解
    foci = agent.decompose(req.problem)
    foci_data = [
        {
            "law_id": f.law_id,
            "dimension": f.dimension,
            "keywords": f.keywords[:8],
            "weight": f.weight,
            "rationale": f.rationale,
        }
        for f in foci
    ]

    # Step 2: 激活
    activated = agent.hub.activate(foci)

    # 恢复深度模式参数
    if deep_mode:
        agent.hub.top_k = orig_top_k
        agent.hub.threshold = orig_threshold

    memory_cards = [
        {
            "id": am.memory.id,
            "content": am.memory.content,
            "activation_score": round(am.activation_score, 4),
            "source": am.source,
            "importance": am.memory.importance,
            "access_count": am.memory.access_count,
            "context": am.memory.context,
        }
        for am in activated
    ]

    # Step 3: 应答 — Mock 或动态 Provider
    use_mock = _use_mock()
    provider_id = "mock"
    llm_error = None
    if use_mock:
        # mock 模式也构建 prompt 供仪表盘可视化
        agent._build_prompt(req.problem, foci, activated)
        answer = mock_llm_response(foci_data, memory_cards, req.problem)
    else:
        pm = get_provider_manager()
        provider = pm.get_current()
        provider_id = pm.current_provider_id
        agent._build_prompt(req.problem, foci, activated)
        try:
            answer = call_llm(agent._last_prompt, provider)
        except Exception as llm_err:
            llm_error = str(llm_err)[:300]
            print(f"[SOMA] LLM 调用失败 [{provider_id}]，回退到 Mock 模式: {llm_error}")
            answer = mock_llm_response(foci_data, memory_cards, req.problem)
            # 回退时标记为 mock 模式
            use_mock = True
            provider_id = "mock"
        else:
            for am in activated:
                if am.source == "episodic":
                    try:
                        agent.memory.episodic.increment_access(am.memory.id)
                    except Exception as db_err:
                        print(f"[SOMA] WARNING: 访问计数更新失败: {db_err}")

    # 写入当前 foci/activated 上下文以追踪进化统计
    agent.evolver.set_current_context(foci, activated)

    agent.reflect(f"api_{len(agent.evolver.get_log())}", "success")

    # 每 5 次成功会话自动触发一次进化
    session_count = len(agent.evolver.get_log())
    if session_count > 0 and session_count % 5 == 0:
        changes = agent.evolve()
        if changes:
            print(f"[SOMA] 自动进化完成: {len(changes)} 项变更")

    response_time = (time.time() - t0) * 1000
    # v2.0.3: SOMA增强标识 — 前端展示分析深度
    law_names = []
    for f in foci_data:
        for law in (getattr(getattr(agent, '_agent', None), 'engine', None).laws if getattr(getattr(agent, '_agent', None), 'engine', None) else []):
            if law.id == f.get("law_id", ""):
                law_names.append(law.name)
                break
        else:
            law_names.append(f.get("law_id", ""))

    soma_enhancement = {
        "active": deep_mode or len(foci_data) >= 3,
        "dimensions": len(foci_data),
        "laws_used": law_names[:5],
        "depth": "deep" if len(foci_data) >= 4 else ("medium" if len(foci_data) >= 2 else "light"),
        "suggestion": "本次分析综合运用了多条思维规律，回答质量已提升" if len(foci_data) >= 3 else None,
    }

    response_data = {
        "problem": req.problem,
        "mock_mode": use_mock,
        "deep_mode": deep_mode,
        "foci": foci_data,
        "activated_memories": memory_cards,
        "answer": answer,
        "prompt": getattr(agent, '_last_prompt', ''),
        "memory_stats": agent.memory.stats(),
        "weights": agent.evolver.get_weights(),
        "provider_used": provider_id,
        "llm_error": llm_error,
        "soma_enhancement": soma_enhancement,  # v2.0.3
        # v0.9.2: 编排状态（单Agent模式下无活跃编排）
        "orchestration": {
            "enabled": agent._orchestrator is not None,
            "agent_count": agent._orchestrator.agent_count if agent._orchestrator else 0,
            "experts": agent.list_experts(),
        },
    }

    # 记录到 AnalyticsStore
    try:
        analytics = _get_analytics()
        analytics.record_session({
            "id": f"session_{int(t0)}",
            "problem": req.problem,
            "mock_mode": use_mock,
            "provider_used": provider_id,
            "response_time_ms": round(response_time, 1),
            "foci": foci_data,
            "activated_memories": memory_cards,
            "answer": answer,
            "memory_stats": agent.memory.stats(),
            "weights": agent.evolver.get_weights(),
        })
    except Exception:
        pass  # analytics 异常不阻塞主流程

    # v1.1.6: 推送中道校正事件到 SSE
    try:
        zd = getattr(getattr(agent, '_agent', None), 'zhongdao', None)
        if zd and zd.last_corrections:
            for c in zd.last_corrections[-3:]:  # 最近3条
                _push_zhongdao_event({
                    "type": c.get("type", "correction"),
                    "law_id": c.get("law_id", ""),
                    "law_name": c.get("law_name", ""),
                    "usage_ratio": c.get("usage_ratio", 0),
                    "old_weight": c.get("old_weight", 0),
                    "new_weight": c.get("new_weight", c.get("weight", 0)),
                })
    except Exception:
        pass

    return response_data


# ── Chat (SSE 流式) ────────────────────────────────────────────

@app.post("/api/chat/stream")
async def chat_stream(req: ChatRequest):
    """流式聊天 — 通过 Server-Sent Events 逐步返回各阶段结果"""
    async def event_generator() -> AsyncGenerator[str, None]:
        t0 = time.time()
        agent = get_agent()
        answer = ""  # 累积流式答案，用于会话记录

        # 分身路由
        if req.twin:
            twin_agent = _get_twin_agent(req.twin, agent)
            if twin_agent is not None:
                agent = twin_agent

        # Phase 1: 拆解
        foci = agent.decompose(req.problem)
        foci_data = [
            {
                "law_id": f.law_id,
                "dimension": f.dimension,
                "keywords": f.keywords[:8],
                "weight": f.weight,
                "rationale": f.rationale,
            }
            for f in foci
        ]
        yield _sse_event("decompose", {"foci": foci_data})
        await asyncio.sleep(0)

        # Phase 2: 激活记忆
        activated = agent.hub.activate(foci)
        memory_cards = [
            {
                "id": am.memory.id,
                "content": am.memory.content,
                "activation_score": round(am.activation_score, 4),
                "source": am.source,
                "importance": am.memory.importance,
            }
            for am in activated
        ]
        yield _sse_event("activate", {"memories": memory_cards, "count": len(memory_cards)})
        await asyncio.sleep(0)

        # Phase 3: LLM 应答 (mock 或真实)
        use_mock = _use_mock()
        provider_id = "mock" if use_mock else get_provider_manager().current_provider_id

        llm_error = None
        if use_mock:
            answer = mock_llm_response(foci_data, memory_cards, req.problem)
            for i in range(0, len(answer), 80):
                chunk = answer[i:i+80]
                yield _sse_event("delta", {"content": chunk})
                await asyncio.sleep(0.02)
        else:
            pm = get_provider_manager()
            provider = pm.get_current()
            prompt = agent._build_prompt(req.problem, foci, activated)
            provider_id = pm.current_provider_id
            try:
                # 流式 LLM，逐 token 产出 delta 事件并累积答案
                async for token in _token_stream(prompt, provider):
                    answer += token
                    yield _sse_event("delta", {"content": token})
                    await asyncio.sleep(0)
            except Exception as llm_err:
                # 回退到非流式
                try:
                    answer = call_llm(prompt, provider)
                    yield _sse_event("delta", {"content": answer})
                except Exception as fallback_err:
                    # 最终兜底：Mock 模式
                    llm_error = str(fallback_err)[:300]
                    print(f"[SOMA] SSE LLM 调用失败 [{provider_id}]，回退到 Mock 模式: {llm_error}")
                    answer = mock_llm_response(foci_data, memory_cards, req.problem)
                    use_mock = True
                    provider_id = "mock"
                    yield _sse_event("delta", {"content": answer})
                    yield _sse_event("llm_fallback", {"message": llm_error})
            else:
                for am in activated:
                    if am.source == "episodic":
                        try:
                            agent.memory.episodic.increment_access(am.memory.id)
                        except Exception as db_err:
                            print(f"[SOMA] WARNING: SSE 访问计数更新失败: {db_err}")

        # 进化上下文
        agent.evolver.set_current_context(foci, activated)
        agent.reflect(f"api_stream_{len(agent.evolver.get_log())}", "success")

        session_count = len(agent.evolver.get_log())
        if session_count > 0 and session_count % 5 == 0:
            changes = agent.evolve()
            if changes:
                yield _sse_event("evolve", {"changes": changes})

        # Phase 4: 完成
        response_time = (time.time() - t0) * 1000
        final_stats = agent.memory.stats()
        final_weights = agent.evolver.get_weights()
        yield _sse_event("done", {
            "provider_used": provider_id,
            "mock_mode": use_mock,
            "response_time_ms": round(response_time, 1),
            "memory_stats": final_stats,
            "weights": final_weights,
        })

        # 记录到 AnalyticsStore
        try:
            analytics = _get_analytics()
            analytics.record_session({
                "id": f"session_{int(t0)}",
                "problem": req.problem,
                "mock_mode": use_mock,
                "provider_used": provider_id,
                "response_time_ms": round(response_time, 1),
                "foci": foci_data,
                "activated_memories": memory_cards,
                "answer": answer,
                "memory_stats": final_stats,
                "weights": final_weights,
            })
        except Exception:
            import logging
            logging.getLogger("soma.dash").warning("SSE 会话记录失败", exc_info=True)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


def _sse_event(event: str, data: dict) -> str:
    """格式化 SSE 事件"""
    payload = _json.dumps(data, ensure_ascii=False)
    # 每个事件一行 event: + 一行 data: + 空行
    return f"event: {event}\ndata: {payload}\n\n"


async def _token_stream(prompt: str, provider: dict) -> AsyncGenerator[str, None]:
    """流式调用 LLM，逐 token 产出原始文本内容（由调用方包装为 SSE 事件）"""
    from litellm import acompletion

    model = provider["model"]
    api_key = provider["api_key"]
    base_url = provider.get("base_url", "").strip()

    _KNOWN_PREFIXES = (
        "openai/", "anthropic/", "gemini/", "deepseek/", "cohere/",
        "huggingface/", "together_ai/", "replicate/", "bedrock/",
        "vertex_ai/", "azure/", "ollama/", "mistral/", "groq/",
    )
    if base_url and not model.startswith(_KNOWN_PREFIXES):
        model = f"openai/{model}"
    if base_url and model.startswith("openai/"):
        base_url = base_url.rstrip("/")
        if base_url.endswith("/chat/completions"):
            base_url = base_url[:-len("/chat/completions")]

    kwargs = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.7,
        "stream": True,
    }
    if api_key:
        kwargs["api_key"] = api_key
    if base_url:
        kwargs["api_base"] = base_url

    response = await acompletion(**kwargs)
    async for chunk in response:
        delta = chunk.choices[0].delta
        if delta.content:
            yield delta.content

@app.get("/api/memory/stats")
def memory_stats():
    return get_agent().memory.stats()


@app.post("/api/memory/search")
def memory_search(req: MemorySearchRequest):
    results = get_agent().query_memory(req.query, top_k=req.top_k)
    return {"query": req.query, "results": results, "count": len(results)}


@app.post("/api/memory/add")
def memory_add(req: MemoryAddRequest):
    mid = get_agent().remember(
        req.content,
        context={"domain": req.domain, "type": req.type},
        importance=req.importance,
    )
    return {"id": mid, "status": "saved"}


@app.post("/api/memory/semantic")
def memory_add_semantic(req: SemanticAddRequest):
    get_agent().remember_semantic(req.subject, req.predicate, req.object)
    return {"status": "saved"}


# ── v1.1.7: 记忆库管理面板 ───────────────────────────────────

@app.get("/api/memory/list")
def memory_list(limit: int = 50, offset: int = 0, query: str = ""):
    """分页列出记忆，支持关键词过滤"""
    agent = get_agent()
    results = agent.query_memory(query or "", top_k=limit)
    total = agent.memory.stats().get("episodic", len(results))
    return {
        "items": [
            {
                "id": m.get("id", m.get("memory_id", str(i))),
                "content": m.get("content", m.get("content_preview", str(m)))[:500],
                "score": m.get("activation_score", 0),
                "source": m.get("source", "episodic"),
            }
            for i, m in enumerate(results)
        ],
        "total": total,
        "offset": offset,
        "limit": limit,
    }


# ── v2.0.9: 外部知识门控 ─────────────────────────────────────

class KnowledgeLearnRequest(BaseModel):
    """外部知识门控请求"""
    contents: List[str] = Field(..., description="外部内容列表")
    problem_context: str = Field("", description="问题上下文，用于相关性判断")
    source_name: str = Field("external", description="来源标识 web/document/rag/manual")
    strictness: str = Field("", description="严格度 strict/balanced/permissive，空用默认")
    source_url: str = Field("", description="来源 URL（提供时过层0来源可信度）")


class SourceTrustRequest(BaseModel):
    """来源可信度评估请求"""
    url: str = Field(..., description="要评估的 URL")


@app.post("/api/knowledge/learn")
def knowledge_learn(req: KnowledgeLearnRequest):
    """外部知识门控：五层质量过滤后分级存储"""
    result = get_agent().learn_from_external(
        req.contents,
        problem_context=req.problem_context,
        source_name=req.source_name,
        strictness=req.strictness,
    )
    return {
        "status": "completed",
        "stats": result.stats,
        "accepted": [
            {"content": ek.content[:200], "quality": ek.quality_score,
             "corroboration": ek.corroboration_score}
            for ek in result.accepted
        ],
        "quarantined": [
            {"content": ek.content[:200], "reason": ek.reject_reason}
            for ek in result.quarantined
        ],
        "rejected": [
            {"content": ek.content[:200], "reason": ek.reject_reason}
            for ek in result.rejected
        ],
    }


@app.get("/api/knowledge/config")
def knowledge_config():
    """知识门控当前配置"""
    gate = get_agent().knowledge_gate
    return {
        "strictness": gate._strictness,
        "min_quality": gate._min_quality,
        "min_corroboration": gate._min_corroboration,
        "relevance_threshold": gate._relevance_threshold,
        "style_threshold": gate._style_threshold,
        "max_conflicts": gate._max_conflicts,
        "whitelist": sorted(gate._trust._config.whitelist.keys()),
        "blacklist": sorted(gate._trust._config.blacklist),
    }


@app.post("/api/knowledge/source-trust")
def knowledge_source_trust(req: SourceTrustRequest):
    """评估来源可信度"""
    score, verdict = get_agent().knowledge_gate._trust.rate(req.url)
    return {"url": req.url, "score": score, "verdict": verdict}

@app.put("/api/memory/{memory_id}")
def memory_update(memory_id: str, content: str = "", importance: float = 0.7):
    """更新一条记忆的内容或重要性"""
    agent = get_agent()
    try:
        agent.memory.update(memory_id, content=content, importance=importance)
        return {"status": "updated", "id": memory_id}
    except Exception as e:
        raise HTTPException(404, f"更新失败: {e}")


@app.delete("/api/memory/{memory_id}")
def memory_delete(memory_id: str):
    """删除一条记忆"""
    agent = get_agent()
    try:
        agent.memory.delete(memory_id)
        return {"status": "deleted", "id": memory_id}
    except Exception as e:
        raise HTTPException(404, f"删除失败: {e}")


@app.get("/api/memory/tiers")
def memory_tiers():
    """v1.1.7: 三层记忆体系可视化数据"""
    agent = get_agent()
    stats = agent.memory.stats()
    layers = {
        "L1_episodic": {
            "label": "L1 情节碎片 / Episodic Fragments",
            "count": stats.get("episodic", 0),
            "description": "原始交易记录、决策、对话碎片",
        },
        "L2_scenes": {
            "label": "L2 场景块 / Scene Blocks",
            "count": stats.get("scenes", 0),
            "description": "自动聚合的主题场景（如同类交易模式）",
        },
        "L3_profile": {
            "label": "L3 用户画像 / User Profile",
            "count": stats.get("profile_entries", 0),
            "description": "从场景提炼的长期特征（偏好、风险倾向等）",
        },
    }
    return {
        "tiers": layers,
        "total": sum(v["count"] for v in layers.values()),
        "semantic": stats.get("semantic", 0),
        "skill": stats.get("skill", 0),
        "indexed_vectors": stats.get("indexed_vectors", 0),
    }


# ── Framework ────────────────────────────────────────────────

@app.get("/api/framework/weights")
def framework_weights():
    return get_agent().evolver.get_weights()


@app.post("/api/framework/adjust-weight")
def framework_adjust(req: WeightAdjustRequest):
    ok = get_agent().evolver.adjust_weight(req.law_id, req.weight)
    if not ok:
        raise HTTPException(404, f"规律 '{req.law_id}' 不存在")
    return {"law_id": req.law_id, "new_weight": req.weight}


@app.post("/api/framework/evolve")
def framework_evolve():
    agent = get_agent()
    changes = agent.evolve()
    weights = agent.get_weights()
    return {"changes": changes, "weights": weights}


@app.get("/api/framework/stats")
def framework_stats():
    return get_agent().evolver.get_stats()


@app.get("/api/framework/log")
def framework_log():
    log = get_agent().evolver.get_log()
    return {"entries": list(reversed(log[-50:])), "total": len(log)}


@app.delete("/api/framework/log")
def framework_clear_log():
    get_agent().evolver.clear_log()
    return {"status": "cleared"}


@app.post("/api/reflect")
def reflect(req: ReflectRequest):
    """反馈闭环 — 用户对分析结果的评价写入进化器"""
    agent = get_agent()
    outcome = req.outcome.strip().lower()

    # 规范化 outcome
    if outcome in ("helpful", "useful", "good"):
        normalized = "success"
    elif outcome in ("misleading", "wrong", "bad"):
        normalized = "failure"
    else:
        normalized = outcome

    agent.evolver.reflect(req.session_id, normalized)

    # 立即检查是否需要进化
    log = agent.evolver.get_log()
    if len(log) > 0 and len(log) % 5 == 0:
        changes = agent.evolve()
        return {
            "status": "recorded",
            "outcome": normalized,
            "evolution_triggered": True,
            "changes": changes,
            "weights": agent.evolver.get_weights(),
        }

    return {
        "status": "recorded",
        "outcome": normalized,
        "note_saved": req.note is not None,
    }


class DiscoverLawsRequest(BaseModel):
    llm_model: Optional[str] = None


class ApproveLawRequest(BaseModel):
    candidate: dict


@app.post("/api/framework/discover-laws")
def framework_discover_laws(req: Optional[DiscoverLawsRequest] = None):
    """从高关联记忆簇中自动发现新思维规律。

    返回候选规律 dict（供人工审核），或 None 表示当前无条件生成。
    建议每 50 次会话调用一次。
    """
    agent = get_agent()
    if req and req.llm_model:
        llm_model = req.llm_model
    else:
        pm = get_provider_manager()
        llm_model = None if _use_mock() else pm.get_current().get("model", None)

    candidate = agent.evolver.discover_laws(
        embedder=agent.embedder,
        llm_model=llm_model,
    )
    if candidate is None:
        return {"status": "no_discovery", "candidate": None}
    return {"status": "discovered", "candidate": candidate}


@app.post("/api/framework/approve-law")
def framework_approve_law(req: ApproveLawRequest):
    """审批通过一条候选规律，将其加入思维框架。"""
    agent = get_agent()
    ok = agent.evolver.approve_law(req.candidate, embedder=agent.embedder)
    if not ok:
        raise HTTPException(400, "审批失败：候选规律无效或嵌入器未就绪")
    return {"status": "approved", "law_id": req.candidate.get("id", "unknown")}


# ── Analytics ────────────────────────────────────────────────

@app.get("/api/analytics/summary")
def analytics_summary():
    """获取汇总统计"""
    return _get_analytics().get_summary()


@app.get("/api/analytics/sessions")
def analytics_sessions(
    limit: int = 50,
    offset: int = 0,
    provider: Optional[str] = None,
    mock_only: Optional[bool] = None,
):
    """分页查询会话列表"""
    return _get_analytics().get_sessions(
        limit=limit, offset=offset, provider=provider, mock_only=mock_only
    )


@app.get("/api/analytics/session/{session_id}")
def analytics_session(session_id: str):
    """获取单次会话完整数据"""
    data = _get_analytics().get_session(session_id)
    if data is None:
        raise HTTPException(404, f"会话 '{session_id}' 不存在")
    return data


@app.get("/api/analytics/compare")
def analytics_compare():
    """返回对比分析数据（供图表使用）"""
    return _get_analytics().get_comparison_data()


@app.delete("/api/analytics/sessions")
def analytics_clear(keep: int = 200):
    """清理旧会话"""
    removed = _get_analytics().delete_old_sessions(keep)
    return {"removed": removed, "remaining": _get_analytics().count()}


# ── Benchmarks ──────────────────────────────────────────────

_BENCHMARK_MIN_INTERVAL = 300  # 两次基准测试最小间隔（秒），防重复触发
_BENCHMARK_MAX_RUNTIME = 600   # 单次基准测试最大运行时间（秒），超时强制终止
_benchmark_lock = threading.Lock()
_benchmark_running = False
_last_benchmark_ts: float = 0


@app.get("/api/benchmarks/latest")
def benchmarks_latest():
    """获取最近一次基准测试结果"""
    result = _get_analytics().get_latest_benchmark()
    if result is None:
        raise HTTPException(404, "暂无基准测试数据，请先运行 benchmark")
    return result


@app.get("/api/benchmarks/history")
def benchmarks_history(limit: int = 20):
    """获取基准测试历史记录"""
    return _get_analytics().get_benchmark_history(limit=limit)


@app.get("/api/benchmarks/compare")
def benchmarks_compare():
    """获取 SOMA + 竞品对比数据"""
    return _get_analytics().get_benchmark_compare()


@app.post("/api/benchmarks/run")
def benchmarks_run():
    """触发一次完整基准测试（带冷却保护 + 超时控制）"""
    global _benchmark_running, _last_benchmark_ts

    # 第一层：检查是否已有基准测试在运行
    if _benchmark_running:
        raise HTTPException(409, "基准测试已在运行中，请等待完成后再试")

    # 第二层：冷却时间检查
    with _benchmark_lock:
        elapsed = time.time() - _last_benchmark_ts
        if elapsed < _BENCHMARK_MIN_INTERVAL:
            remaining = int(_BENCHMARK_MIN_INTERVAL - elapsed)
            raise HTTPException(
                429,
                f"请等待 {remaining} 秒后再发起基准测试（冷却间隔 {_BENCHMARK_MIN_INTERVAL} 秒）",
            )

    # 第三层：在后台线程中运行，带超时保护
    _benchmark_running = True
    result_holder = {"run": None, "error": None}

    def _run_benchmark():
        try:
            from soma.benchmarks import run_full_benchmark
            agent = get_agent()
            ablation_path = _DATA_DIR / "ablation_results.json"
            ablation_data = None
            if ablation_path.exists():
                with open(ablation_path, "r", encoding="utf-8") as f:
                    ablation_data = _json.load(f)
            result_holder["run"] = run_full_benchmark(agent, ablation_data, version=app.version)
        except Exception as e:
            result_holder["error"] = str(e)[:300]

    thread = threading.Thread(target=_run_benchmark, daemon=True)
    thread.start()
    thread.join(timeout=_BENCHMARK_MAX_RUNTIME)

    _benchmark_running = False
    _last_benchmark_ts = time.time()

    if thread.is_alive():
        # 超时：线程仍在运行，但不再等待
        raise HTTPException(
            500,
            f"基准测试超时（>{_BENCHMARK_MAX_RUNTIME}秒），后台线程仍在运行。"
            f"请等待 {_BENCHMARK_MIN_INTERVAL} 秒冷却后重试。",
        )

    if result_holder["error"]:
        raise HTTPException(500, f"基准测试运行失败: {result_holder['error']}")

    run = result_holder["run"]
    if run is None:
        raise HTTPException(500, "基准测试未产生结果")

    run_id = _get_analytics().record_benchmark(run)
    return {
        "run_id": run_id,
        "scores": run.scores,
        "memory": asdict(run.memory),
        "wisdom": asdict(run.wisdom),
        "evolution": asdict(run.evolution),
        "scalability": asdict(run.scalability),
    }


# ── Test Reports ──────────────────────────────────────────────

_REPORTS_DIR = Path(__file__).parent.parent / "reports"


def _parse_report_frontmatter(text: str) -> dict:
    """解析 markdown 文件的 YAML frontmatter"""
    if not text.startswith("---"):
        return {}
    end = text.find("---", 3)
    if end == -1:
        return {}
    try:
        import yaml
        return yaml.safe_load(text[3:end])
    except Exception:
        return {}


@app.get("/api/reports")
def list_reports():
    """列出所有测试报告"""
    reports = []
    if _REPORTS_DIR.exists():
        for f in sorted(_REPORTS_DIR.glob("*.md"), reverse=True):
            content = f.read_text(encoding="utf-8")
            meta = _parse_report_frontmatter(content)
            # 提取摘要：第一个 # 标题后的第一段
            summary = ""
            lines = content.split("\n")
            in_content = False
            for line in lines:
                if line.startswith("# ") and not in_content:
                    in_content = True
                    continue
                if in_content and line.startswith("> "):
                    summary = line[2:].strip()
                    break
            reports.append({
                "id": meta.get("id", f.stem),
                "filename": f.name,
                "date": meta.get("date", ""),
                "version": meta.get("version", ""),
                "title": meta.get("title", f.stem),
                "title_en": meta.get("title_en", ""),
                "models": meta.get("models", []),
                "summary": summary,
            })
    return {"reports": reports, "total": len(reports)}


@app.get("/api/reports/{report_id}")
def get_report(report_id: str):
    """获取单篇报告完整内容 (Markdown)"""
    if not _REPORTS_DIR.exists():
        raise HTTPException(404, "报告目录不存在")

    for f in _REPORTS_DIR.glob("*.md"):
        content = f.read_text(encoding="utf-8")
        meta = _parse_report_frontmatter(content)
        if meta.get("id", f.stem) == report_id:
            return {
                "id": report_id,
                "filename": f.name,
                "meta": meta,
                "content": content,
            }
    raise HTTPException(404, f"报告 '{report_id}' 不存在")


# ── SPA 路由回退 ──────────────────────────────────────────────

@app.get("/{full_path:path}")
async def spa_fallback(full_path: str):
    """将所有非 API 路径回退到 Vue SPA 入口，注入 API Key 配置"""
    index_html = FRONTEND_DIR / "index.html"
    if index_html.exists():
        html = index_html.read_text(encoding="utf-8")
        # 不注入 API Key 到 HTML（安全：页面源码可见）。
        # 前端通过 /api/auth/status 检测认证状态后提示用户输入。
        return HTMLResponse(html)
    raise HTTPException(404, "Frontend not built. Run `npm run build` in dash/frontend.")


# ── Entrypoint ───────────────────────────────────────────────

def main():
    """CLI 入口: soma-dash 命令"""
    import uvicorn
    is_prod = os.environ.get("SOMA_PROD", "").lower() in ("1", "true", "yes")
    print(f"\n  SOMA Dashboard v{app.version}")
    print(f"  模式: {'生产' if is_prod else '开发'}")
    print(f"  地址: http://localhost:8765")
    if is_prod:
        uvicorn.run("dash.server:app", host="0.0.0.0", port=8765,
                    reload=False, workers=1, log_level="warning")
    else:
        uvicorn.run("dash.server:app", host="0.0.0.0", port=8765,
                    reload=True, reload_dirs=[str(Path(__file__).parent)])


if __name__ == "__main__":
    import uvicorn

    pm = get_provider_manager()
    is_prod = os.environ.get("SOMA_PROD", "").lower() in ("1", "true", "yes")
    print(f"\n{'='*50}")
    print(f"  SOMA API Server v{app.version}")
    print(f"  运行模式: {'🚀 生产' if is_prod else '🔧 开发 (reload)'}")
    print(f"  Mock 模式: {'✅ 开启' if _use_mock() else '❌ 关闭（使用真实模型）'}")
    if not MOCK_MODE:
        p = pm.get_current()
        print(f"  当前模型: {p['name']} ({p['model']})")
        print(f"  API Base: {p['base_url'] or '默认'}")
        print(f"  API Key:  {'已配置' if p['api_key'] else '❌ 未配置'}")
    print(f"{'='*50}\n")

    if is_prod:
        uvicorn.run(
            "dash.server:app",
            host="0.0.0.0",
            port=8765,
            reload=False,
            workers=1,                     # SQLite WAL 单 worker 避免锁冲突
            timeout_keep_alive=30,         # 空闲连接 30s 关闭
            limit_concurrency=20,          # 最大并发连接数
            limit_max_requests=500,        # 每个 worker 处理 500 请求后重启（防内存泄漏）
            log_level="warning",
        )
    else:
        uvicorn.run(
            "dash.server:app",
            host="0.0.0.0",
            port=8765,
            reload=True,
            reload_dirs=[str(Path(__file__).parent)],
        )
