#!/usr/bin/env python
"""四组对照实验：框架注入 × 记忆注入的消融。

    A  完整 SOMA   （框架 ✓ 记忆 ✓）
    B  只有记忆     （框架 ✗ 记忆 ✓）
    C  只有框架     （框架 ✓ 记忆 ✗）
    D  裸模型       （框架 ✗ 记忆 ✗）

用法：
    python run.py --limit 3          # 先跑 3 题试水
    python run.py                    # 跑全部 50 题
    python run.py --resume           # 断点续跑（跳过已完成的题）

输出：results/raw.json（每题四组答案 + 耗时 + 调用统计）
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(ROOT))

RESULTS = HERE / "results"
USER = "expert"          # 记忆语料归属

GROUP_NAMES = {
    "A": "完整 SOMA（框架+记忆）",
    "B": "只有记忆（无框架）",
    "C": "只有框架（无记忆）",
    "D": "裸模型",
}


# ── 语料 ────────────────────────────────────────────────

def load_notes() -> list[str]:
    """把 corpus/expert_notes.md 拆成一条条记忆。"""
    path = HERE / "corpus" / "expert_notes.md"
    notes = []
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s.startswith(">"):
            continue
        notes.append(s)
    return notes


# ── SOMA ────────────────────────────────────────────────

def build_soma(seed_corpus: bool = True):
    from soma import SOMA

    key = os.environ.get("DEEPSEEK_API_KEY", "")
    if not key:
        sys.exit("缺少 DEEPSEEK_API_KEY 环境变量")

    soma = SOMA(
        llm="deepseek-chat",
        llm_api_key=key,
        persist_dir=str(HERE / "data"),
        use_vector_search=True,
        warmup_on_init=True,
        top_k=5,
    )

    # 灌语料（幂等：已有则跳过）
    if seed_corpus:
        stats = soma.stats
        if stats.get("episodic", 0) < 10:
            notes = load_notes()
            print(f"灌入 {len(notes)} 条记忆语料…", flush=True)
            for i, n in enumerate(notes):
                soma.remember(n, {"domain": "经验", "seq": i},
                              user_id=USER, auto_capture=False,
                              importance=0.6)
            print(f"  完成，库内 {soma.stats.get('episodic', 0)} 条", flush=True)

    return soma


def make_counter(fn):
    """返回 (统计字典, 带计数的包装函数)。

    每次用完必须把 agent._do_llm_call 恢复成原方法 —— 否则包装会层层累积，
    第二题统计的就是「包装的包装」。
    """
    stats = {"calls": 0, "prompt_chars": 0, "answer_chars": 0}

    def wrapped(prompt: str) -> str:
        out = fn(prompt)
        stats["calls"] += 1
        stats["prompt_chars"] += len(prompt)
        stats["answer_chars"] += len(out)
        return out

    return stats, wrapped


# ── 四组 ────────────────────────────────────────────────

def run_four_groups(soma, problem: str) -> dict:
    """同一问题跑四组，返回 {组: {answer, elapsed_ms, llm}}。"""
    agent = soma._agent
    orig_call = agent._do_llm_call      # 原始方法，每次用完都要恢复回去
    out = {}

    # 先算真实焦点与记忆（四组共用，保证 A/C 的框架一致、A/B 的记忆一致）
    foci = agent.decompose(problem)
    activated = agent.hub.activate(foci, user_id=USER)

    # ⚠️ 注入点是 _foci / _activated（带下划线），写成 foci/activated 会
    #    TypeError，而 reason() 外层 try/except 会把它吞成「很短的模板答案」——
    #    最初就踩了这个坑，四组耗时全是 0ms 才发现。
    plan = {
        "A": {"_foci": foci, "_activated": activated},
        "B": {"_foci": [], "_activated": activated},
        "C": {"_foci": foci, "_activated": []},
        "D": None,      # 裸模型，单独处理
    }

    for g, kw in plan.items():
        stats, wrapped = make_counter(orig_call)
        agent._do_llm_call = wrapped
        t0 = time.perf_counter()
        try:
            if g == "D":
                # 裸模型：不经过 reason() 的任何模板
                ans = wrapped(problem)
                meta = {"foci": 0, "memories": 0, "llm_mode": "raw"}
            else:
                r = soma.reason(problem, user_id=USER, use_llm=True, **kw)
                ans = r.get("answer", "")
                meta = {
                    "foci": len(r.get("foci") or []),
                    "memories": r.get("memories", 0),
                    "llm_mode": r.get("llm_mode", ""),
                    "confidence": r.get("confidence", 0),
                }
        except Exception:
            ans = f"[ERROR] {traceback.format_exc(limit=2)}"
            meta = {"error": True}
        finally:
            agent._do_llm_call = orig_call      # 一定要恢复
        out[g] = {
            "answer": ans,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            "llm": dict(stats),
            "meta": meta,
        }

    return out, {"foci": [getattr(f, "law_id", str(f)) for f in foci],
                 "activated": len(activated)}


# ── 主流程 ──────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0, help="只跑前 N 题（0=全部）")
    ap.add_argument("--resume", action="store_true", help="跳过已完成的题")
    ap.add_argument("--out", default="raw.json")
    args = ap.parse_args()

    from soma.benchmarks import _load_test_dataset

    dataset = _load_test_dataset()
    if args.limit:
        dataset = dataset[: args.limit]

    RESULTS.mkdir(parents=True, exist_ok=True)
    out_path = RESULTS / args.out

    done = {}
    if args.resume and out_path.exists():
        prev = json.loads(out_path.read_text(encoding="utf-8"))
        done = {r["index"]: r for r in prev.get("records", [])}
        print(f"续跑：已完成 {len(done)} 题", flush=True)

    soma = build_soma(seed_corpus=True)

    records = list(done.values())
    try:
        for i, q in enumerate(dataset):
            if i in done:
                continue
            problem = q["problem"]
            print(f"[{i+1}/{len(dataset)}] {q.get('category','')} | {problem[:36]}…",
                  flush=True)
            t0 = time.perf_counter()
            try:
                groups, ctx = run_four_groups(soma, problem)
            except Exception:
                print("  失败，跳过：", traceback.format_exc(limit=2), flush=True)
                continue

            for g, d in groups.items():
                if d["meta"].get("error"):
                    print(f"  ⚠️ {g} 组出错：{d['answer'][:160]}", flush=True)

            rec = {
                "index": i,
                "category": q.get("category", ""),
                "problem": problem,
                "context": ctx,
                "groups": groups,
            }
            records.append(rec)
            print(
                f"  A {groups['A']['elapsed_ms']:.0f}ms "
                f"B {groups['B']['elapsed_ms']:.0f}ms "
                f"C {groups['C']['elapsed_ms']:.0f}ms "
                f"D {groups['D']['elapsed_ms']:.0f}ms"
                f"  | 焦点 {len(ctx['foci'])} 记忆 {ctx['activated']}",
                flush=True,
            )

            out_path.write_text(
                json.dumps({
                    "meta": {
                        "created": datetime.now().isoformat(timespec="seconds"),
                        "model": "deepseek-chat",
                        "user": USER,
                        "total": len(dataset),
                        "groups": GROUP_NAMES,
                    },
                    "records": records,
                }, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
    finally:
        soma.close()

    print(f"\n完成 {len(records)} 题 → {out_path}", flush=True)


if __name__ == "__main__":
    main()
