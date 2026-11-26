#!/usr/bin/env python3
"""下游升级兼容性检查 — 把 soma-agent 对 SOMA 的调用全量核一遍。

## 为什么需要它

下游（soma-agent）钉在 `soma-wisdom==2.0.19`，而底座已经到 2.0.40+。
跨 20 多个版本升级时，「某个 API 还在不在、参数还认不认」靠人肉读
CHANGELOG 很容易漏 —— 尤其是桥接层用到的**内部路径**
（`_agent.evolver` / `_agent.memory.skill` / `_config.llm_model`），
它们不在兼容承诺范围内，变化时不会写进「破坏性变更」。

这个脚本把下游的实际调用签名固定成一份清单，逐项检查。

## 用法

    # 在装了目标版本 SOMA 的环境里跑
    python scripts/check_downstream_compat.py

    # 指定调用清单（默认内置 soma-agent 的清单）
    python scripts/check_downstream_compat.py --manifest my_calls.json

## 输出

    OK   / 存在
    MISS / 不存在
    FAIL / 存在但参数不认

退出码：0 = 全部兼容，1 = 有问题。
"""
from __future__ import annotations

import argparse
import inspect
import json
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

# soma-agent（2.0.19 时代）实际调用的接口与参数。
# 每个条目：("点分路径", ["必须能作为关键字传入的参数"], ["仅位置传入的参数"])
DEFAULT_MANIFEST: List[Dict[str, Any]] = [
    {"path": "respond", "kwargs": ["user_id", "skip_record"], "positional": ["problem"]},
    {"path": "chat", "kwargs": ["user_id"], "positional": ["problem"]},
    {"path": "reason", "kwargs": ["user_id", "use_llm"], "positional": ["problem"]},
    {"path": "run_autonomous", "kwargs": ["max_rounds"], "positional": ["goal"]},
    {"path": "decompose", "kwargs": [], "positional": ["problem"]},
    {"path": "remember", "kwargs": ["context", "importance", "user_id", "session_id", "nature"],
     "positional": ["content"]},
    {"path": "remember_table",
     "kwargs": ["data", "title", "markdown_table", "csv_text", "importance", "user_id", "nature"],
     "positional": []},
    {"path": "query_memory", "kwargs": ["top_k", "user_id"], "positional": ["query"]},
    {"path": "get_scenes", "kwargs": ["user_id", "top_k"], "positional": []},
    {"path": "get_profile", "kwargs": ["user_id"], "positional": []},
    {"path": "capture_scenes", "kwargs": ["user_id", "force"], "positional": []},
    {"path": "get_layered_stats", "kwargs": ["user_id"], "positional": []},
    {"path": "memory_health", "kwargs": [], "positional": []},
    {"path": "learn_from_external", "kwargs": [], "positional": ["content"]},
    {"path": "reflect", "kwargs": [], "positional": ["task_id", "outcome"]},
    {"path": "get_weights", "kwargs": [], "positional": []},
    {"path": "recent_usage", "kwargs": [], "positional": []},
    {"path": "memories.list",
     "kwargs": ["user_id", "nature", "order_by", "limit", "preview"], "positional": []},
    {"path": "memories.get", "kwargs": ["user_id"], "positional": ["memory_id"]},
    {"path": "memories.update", "kwargs": ["user_id"], "positional": ["memory_id"]},
    {"path": "memories.delete",
     "kwargs": ["user_id", "hard", "reason"], "positional": ["memory_id"]},
    {"path": "memories.archived", "kwargs": ["user_id", "limit"], "positional": []},
    {"path": "memories.restore", "kwargs": ["user_id"], "positional": ["memory_id"]},
    {"path": "memories.search", "kwargs": ["top_k", "user_id"], "positional": ["query"]},
    {"path": "memories.export_memories",
     "kwargs": ["user_id", "path", "limit"], "positional": []},
    {"path": "usage.on_usage", "kwargs": [], "positional": ["cb"]},
    # 内部路径：不承诺兼容，但下游在用，变化时应当被发现
    {"path": "_agent._call_llm", "kwargs": [], "positional": [], "internal": True},
    {"path": "_agent.engine.laws", "kwargs": [], "positional": [], "internal": True},
    {"path": "_agent.evolver", "kwargs": [], "positional": [], "internal": True},
    {"path": "_agent.memory.skill", "kwargs": [], "positional": [], "internal": True},
    {"path": "_config.llm_model", "kwargs": [], "positional": [], "internal": True},
]


def _resolve(obj: Any, dotted: str):
    for part in dotted.split("."):
        if not hasattr(obj, part):
            return None
        obj = getattr(obj, part)
    return obj


def _can_bind(fn, kwargs: List[str], positional: List[str]) -> tuple[bool, str]:
    """检查给定参数名能否填进签名（位置参数按顺序对应）。"""
    try:
        sig = inspect.signature(fn)
    except (ValueError, TypeError):
        return True, ""  # 内建/不可自省，跳过

    params = list(sig.parameters.values())
    # 去掉 self（绑定方法通常已去掉，保险处理）
    if params and params[0].name in ("self", "cls"):
        params = params[1:]

    has_var_kw = any(p.kind == p.VAR_KEYWORD for p in params)
    has_var_pos = any(p.kind == p.VAR_POSITIONAL for p in params)
    named = {p.name for p in params}
    positional_kinds = (inspect.Parameter.POSITIONAL_ONLY,
                        inspect.Parameter.POSITIONAL_OR_KEYWORD)

    # 位置参数：要么名字在签名里按顺序对得上，要么签名接受可变位置参数
    pos_params = [p for p in params if p.kind in positional_kinds]
    if positional and not has_var_pos:
        if len(pos_params) < len(positional):
            return False, f"位置参数不足（需要 {len(positional)}，签名只有 {len(pos_params)}）"
        for got, want in zip(positional, pos_params):
            if got != want.name:
                # 名字不同但位置能对上，是兼容的 —— 只提示
                pass

    for kw in kwargs:
        if kw not in named and not has_var_kw:
            return False, f"缺关键字参数 {kw}"
        p = next((x for x in params if x.name == kw), None)
        if p is not None and p.kind == inspect.Parameter.POSITIONAL_ONLY:
            return False, f"参数 {kw} 只能位置传入"
    return True, ""


def main() -> int:
    ap = argparse.ArgumentParser(description="检查下游对 SOMA 的调用是否仍兼容")
    ap.add_argument("--manifest", type=str, default="",
                    help="自定义调用清单 JSON（默认内置 soma-agent 的清单）")
    ap.add_argument("--soma-import", type=str, default="soma",
                    help="要检查的包路径（默认 soma）")
    args = ap.parse_args()

    if args.manifest:
        manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    else:
        manifest = DEFAULT_MANIFEST

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    import importlib
    pkg = importlib.import_module(args.soma_import)
    SOMA = getattr(pkg, "SOMA")

    # ⚠️ `soma.__version__` 优先读**已安装包**的元数据。在源码目录里跑、而
    # 环境里还装着旧版时，它会显示旧版本号 —— 容易让人以为检查的是旧代码。
    # 所以同时报：实际 import 的路径 + pyproject 里的源码版本。
    src_root = Path(pkg.__file__).resolve().parent.parent
    src_version = "?"
    try:
        import re
        pj = (src_root / "pyproject.toml").read_text(encoding="utf-8")
        m = re.search(r'^version\s*=\s*"([^"]+)"', pj, re.M)
        if m:
            src_version = m.group(1)
    except OSError:
        pass

    print(f"import 路径: {pkg.__file__}")
    print(f"源码版本:    {src_version}   （pyproject.toml）")
    print(f"运行时版本:  {getattr(pkg, '__version__', '?')}   "
          f"（来自已安装包元数据；与源码版本不同则说明环境里装着旧版）")

    instance = SOMA(llm="mock", persist_dir=tempfile.mkdtemp(prefix="compat_"))
    misses: List[str] = []
    fails: List[str] = []
    try:
        for item in manifest:
            path = item["path"]
            tag = "internal" if item.get("internal") else "public"
            obj = _resolve(instance, path)
            if obj is None:
                misses.append(f"[{tag}] {path}: 不存在")
                continue
            if callable(obj):
                ok, why = _can_bind(obj, item.get("kwargs", []), item.get("positional", []))
                if not ok:
                    fails.append(f"[{tag}] {path}: {why}")
    finally:
        try:
            instance.close()
        except Exception:
            pass

    total = len(manifest)
    print(f"检查项: {total}（公共 {sum(1 for i in manifest if not i.get('internal'))}"
          f" / 内部 {sum(1 for i in manifest if i.get('internal'))}）")

    if misses:
        print("\n不存在：")
        for m in misses:
            print("  MISS", m)
    if fails:
        print("\n签名不兼容：")
        for f in fails:
            print("  FAIL", f)

    if misses or fails:
        print(f"\n✗ {len(misses) + len(fails)} 项有问题")
        return 1

    print("\n✓ 全部兼容")
    return 0


if __name__ == "__main__":
    sys.exit(main())
