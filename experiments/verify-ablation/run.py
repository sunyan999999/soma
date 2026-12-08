#!/usr/bin/env python
"""检验式框架对照实验：verify vs expand vs bare。

    组 V  检验式（框架 + 自检 + 记忆）      verify_framework=True
    组 E  展开式（框架，无自检 + 记忆）      verify_framework=False
    组 D  裸模型（无框架无记忆）             _do_llm_call(problem)

## 这个实验要回答什么

2.0.50 的盲评指出，SOMA 组的错误集中在「无依据的断言」：

    「所谓指数衰减缺乏依据」
    「无据断言层级协调成本为 n·log n」
    「40%/25% 这类伪精确占比是无依据的」

2.0.51 加了检验式框架（要求说明依据、类比失效处、无来源不写数字）。

**这个实验测的就是：检验指令有没有真的减少这类问题。**

## 两套指标

1. **客观指标（本脚本自动算）**：无来源数字断言的密度
   规则：抓到「N%」「N 倍」「N 成」这类表述，检查前后 40 字符内
   有没有「据/来源/来自/统计/研究/数据/报告/调查」。没有就是裸数字。

2. **主观指标**：盲评（另做）

用法：
    python run.py --limit 4     # 试水
    python run.py               # 全部 20 题（每类 4 题）
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(ROOT))

RESULTS = HERE / "results"
USER = "expert"

# 复用 2.0.50 实验的记忆语料
CORPUS = ROOT / "experiments" / "framework-ablation" / "corpus" / "expert_notes.md"

GROUPS = {
    "V": "检验式（框架+自检+记忆）",
    "E": "展开式（框架+记忆）",
    "D": "裸模型",
}

# ── 伪精确扫描 ─────────────────────────────────────────
#
# 目标不是判对错，是量化「编数字」的密度。
# 抓到数字后看上下文有没有来源标记，没有就算一次。

_NUM_PAT = re.compile(r"\d+(?:\.\d+)?\s*(?:%|％|倍|成|个百分点)")
_SOURCE_PAT = re.compile(r"据|来源|来自|统计|研究|数据|报告|调查|实测|抽样")
_CTX = 40          # 前后多少字符内找来源标记


# 绝对化表述 —— 检验式要求「拿不准就说」，应该减少这类断言
_ABSOLUTE_PAT = re.compile(
    r"必然|一定会|肯定会|必定|所有人|所有人都会|绝对不会|毫无疑问|"
    r"唯一正确|唯一解|必然导致|100%|一定能")
# 不确定表述 —— 检验式/表达层应该增加这类
_HEDGE_PAT = re.compile(
    r"拿不准|不确定|可能|也许|或许|推测|我的判断是|没有依据|不敢说|"
    r"取决于|视情况|需要看|难以一概而论")


def scan_pseudo_precision(text: str) -> dict:
    """量化三件事：伪精确数字、绝对化断言、不确定表述。"""
    hits, sourced = [], 0
    for m in _NUM_PAT.finditer(text):
        start = max(0, m.start() - _CTX)
        end = min(len(text), m.end() + _CTX)
        if _SOURCE_PAT.search(text[start:end]):
            sourced += 1
        else:
            hits.append(m.group(0).strip())
    total = len(hits) + sourced

    per_k = max(len(text), 1) / 1000.0
    absolute = len(_ABSOLUTE_PAT.findall(text))
    hedge = len(_HEDGE_PAT.findall(text))

    return {
        "numbers_total": total,
        "numbers_sourced": sourced,
        "numbers_bare": len(hits),
        "bare_examples": hits[:6],
        "bare_ratio": round(len(hits) / total, 3) if total else 0.0,
        "absolute_count": absolute,
        "absolute_per_k": round(absolute / per_k, 2),
        "hedge_count": hedge,
        "hedge_per_k": round(hedge / per_k, 2),
    }


def load_notes() -> list[str]:
    notes = []
    for line in CORPUS.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if s and not s.startswith("#") and not s.startswith(">"):
            notes.append(s)
    return notes


def build_soma():
    from soma import SOMA
    key = os.environ.get("DEEPSEEK_API_KEY", "")
    if not key:
        sys.exit("缺少 DEEPSEEK_API_KEY")

    s = SOMA(llm="deepseek-chat", llm_api_key=key,
             persist_dir=str(HERE / "data"),
             use_vector_search=True, warmup_on_init=True, top_k=5)
    if s.stats.get("episodic", 0) < 10:
        notes = load_notes()
        print(f"灌入 {len(notes)} 条记忆…", flush=True)
        for i, n in enumerate(notes):
            s.remember(n, {"domain": "经验", "seq": i}, user_id=USER,
                       auto_capture=False, importance=0.6)
    return s


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--per-category", type=int, default=4)
    ap.add_argument("--out", default="raw.json")
    args = ap.parse_args()

    from soma.benchmarks import _load_test_dataset

    ds = _load_test_dataset()
    if args.limit:
        ds = ds[: args.limit]
    else:
        # 每类取前 N 题
        by_cat: dict[str, list] = {}
        for q in ds:
            by_cat.setdefault(q.get("category", "?"), []).append(q)
        ds = [q for lst in by_cat.values() for q in lst[: args.per_category]]

    RESULTS.mkdir(parents=True, exist_ok=True)
    soma = build_soma()
    agent = soma._agent
    records = []

    try:
        for i, q in enumerate(ds):
            problem = q["problem"]
            print(f"[{i+1}/{len(ds)}] {q.get('category','')} | {problem[:34]}…",
                  flush=True)

            foci = agent.decompose(problem)
            activated = agent.hub.activate(foci, user_id=USER)
            rec = {"index": i, "category": q.get("category", ""),
                   "problem": problem, "groups": {}}

            # V / E：只差 verify_framework 开关
            for g, flag in (("V", True), ("E", False)):
                soma._config.verify_framework = flag
                t0 = time.perf_counter()
                try:
                    r = soma.reason(problem, user_id=USER, use_llm=True)
                    ans = r.get("answer", "")
                    tr = soma._trace_store.get_trace(r["answer_id"]) or {}
                except Exception:
                    ans, tr = f"[ERROR] {traceback.format_exc(limit=2)}", {}
                rec["groups"][g] = {
                    "answer": ans,
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                    "injected": len(tr.get("injected_ids") or []),
                    "framework_mode": tr.get("framework_mode", ""),
                    "confidence": tr.get("confidence", 0),
                    **scan_pseudo_precision(ans),
                }

            # D：裸模型
            t0 = time.perf_counter()
            try:
                ans_d = agent._do_llm_call(problem)
            except Exception:
                ans_d = f"[ERROR] {traceback.format_exc(limit=2)}"
            rec["groups"]["D"] = {
                "answer": ans_d,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                "injected": 0, "framework_mode": "bare", "confidence": 0,
                **scan_pseudo_precision(ans_d),
            }

            records.append(rec)
            print("  " + "  ".join(
                f"{g}: 裸数字 {rec['groups'][g]['numbers_bare']}"
                f"/{rec['groups'][g]['numbers_total']}"
                f" {rec['groups'][g]['elapsed_ms']:.0f}ms" for g in "VED"),
                flush=True)

            (RESULTS / args.out).write_text(json.dumps({
                "meta": {"created": datetime.now().isoformat(timespec="seconds"),
                         "model": "deepseek-chat", "groups": GROUPS},
                "records": records,
            }, ensure_ascii=False, indent=2), encoding="utf-8")
    finally:
        soma.close()

    # 汇总
    print("\n" + "=" * 58)
    print(f"{'组':<3}{'名称':<24}{'裸数字':>8}{'绝对化/千字':>13}{'不确定/千字':>13}{'耗时':>9}")
    for g in "VED":
        rows = [r["groups"][g] for r in records]
        bare = sum(x["numbers_bare"] for x in rows) / len(rows)
        ab = sum(x["absolute_per_k"] for x in rows) / len(rows)
        hd = sum(x["hedge_per_k"] for x in rows) / len(rows)
        ms = sum(x["elapsed_ms"] for x in rows) / len(rows)
        print(f"{g:<3}{GROUPS[g]:<24}{bare:>8.2f}{ab:>13.2f}{hd:>13.2f}{ms:>8.0f}ms")
    print(f"\n→ {RESULTS / args.out}")


if __name__ == "__main__":
    main()
