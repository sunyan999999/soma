#!/usr/bin/env python
"""长期记忆增量价值实验 —— 四组对照 × 20 轮对话。

    A  完整 SOMA   （记忆 ✓ 框架 ✓）
    B  只有框架     （记忆 ✗ 框架 ✓）  ← 每轮换 user_id，什么都记不住
    C  只有记忆     （记忆 ✓ 框架 ✗）  ← verify/voice 关掉
    D  裸模型       （记忆 ✗ 框架 ✗）

评测：第 20 轮的答案引用了多少条前 19 轮的关键信息（满分 8 条）。

用法：
    python run.py --groups A          # 只跑一组（试水）
    python run.py                     # 四组全跑（约 15-20 分钟）
    python run.py --groups A,D --out quick.json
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
sys.path.insert(0, str(HERE))

from dialogue import SCRIPT, KEY_INFO, count_citations  # noqa: E402

RESULTS = HERE / "results"

GROUPS = {
    "A": {"memory": True,  "framework": True,  "name": "完整 SOMA"},
    "B": {"memory": False, "framework": True,  "name": "只有框架"},
    "C": {"memory": True,  "framework": False, "name": "只有记忆"},
    "D": {"memory": False, "framework": False, "name": "裸模型"},
}


def build_soma(persist_dir: Path, framework: bool):
    from soma import SOMA

    key = os.environ.get("DEEPSEEK_API_KEY", "")
    if not key:
        sys.exit("缺少 DEEPSEEK_API_KEY 环境变量")

    return SOMA(
        llm="deepseek-chat",
        llm_api_key=key,
        persist_dir=str(persist_dir),
        use_vector_search=True,
        warmup_on_init=True,
        verify_framework=framework,
        voice_layer=framework,
        # ★ v2: adaptive_params 会把 <500 条库的 top_k 压到 3
        #   （adaptive_top_k 的实现），导致第 20 轮只能激活 3 条。
        #   所以关掉自适应、固定 top_k=10。
        top_k=10,
        adaptive_params=False,
    )


def run_group(g: str, config: dict) -> dict:
    """跑一组的 20 轮对话。"""
    persist = HERE / "data" / g
    soma = build_soma(persist, config["framework"])
    name = config["name"]
    transcript = []

    try:
        for t, msg in enumerate(SCRIPT):
            # 无记忆组：每轮一个全新 user_id → 下一轮什么都查不到
            uid = f"user_{g}" if config["memory"] else f"user_{g}_t{t}"

            # ★ v2: 最后一条是评测题本身（不是用户的补充信息），不能写进记忆——
            #   否则它会自我匹配、白占 top_k 一个位置（第一版就犯了这个错）。
            if config["memory"] and t < len(SCRIPT) - 1:
                soma.remember(msg, {"turn": t}, user_id=uid,
                              auto_capture=False, importance=0.6)

            t0 = time.perf_counter()
            try:
                r = soma.reason(msg, user_id=uid, use_llm=True)
                ans = r.get("answer", "")
            except Exception:
                ans = f"[ERROR] {traceback.format_exc(limit=2)}"
            ms = round((time.perf_counter() - t0) * 1000, 1)

            transcript.append({"turn": t, "user": msg, "answer": ans, "ms": ms})
            if t == len(SCRIPT) - 1:
                print(f"  [{g}] 第 {t+1} 轮（评测题）: {ms:.0f}ms  "
                      f"len={len(ans)}", flush=True)
            else:
                print(f"  [{g}] {t+1}/20", end="", flush=True)
                if (t + 1) % 5 == 0:
                    print("", flush=True)
    finally:
        soma.close()

    final = transcript[-1]
    cit = count_citations(final["answer"])
    return {
        "group": g,
        "name": name,
        "config": config,
        "transcript": transcript,
        "final": {
            "answer": final["answer"],
            "length": len(final["answer"]),
            "ms": final["ms"],
            "citations": cit,
        },
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--groups", default="A,B,C,D")
    ap.add_argument("--out", default="raw.json")
    args = ap.parse_args()

    results_dir = RESULTS
    results_dir.mkdir(parents=True, exist_ok=True)
    out_path = results_dir / args.out

    groups = [g.strip().upper() for g in args.groups.split(",") if g.strip()]
    data = {"meta": {"created": datetime.now().isoformat(timespec="seconds"),
                     "model": "deepseek-chat",
                     "turns": len(SCRIPT),
                     "key_info": [k[0] for k in KEY_INFO]},
            "groups": {}}

    for g in groups:
        if g not in GROUPS:
            print(f"未知组 {g}")
            continue
        print(f"\n=== 组 {g}: {GROUPS[g]['name']} ===", flush=True)
        try:
            data["groups"][g] = run_group(g, GROUPS[g])
        except Exception:
            print(f"组 {g} 失败:\n{traceback.format_exc(limit=3)}", flush=True)
            continue
        out_path.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                            encoding="utf-8")

    # 汇总
    print("\n" + "=" * 62)
    print(f"{'组':<3}{'名称':<12}{'引用条数':>8}{'共 8 条':>8}{'答案长度':>10}")
    for g in groups:
        r = data["groups"].get(g)
        if not r:
            continue
        c = r["final"]["citations"]
        print(f"{g:<3}{r['name']:<12}{c['cited']:>8}{'/ 8':>8}"
              f"{r['final']['length']:>10}")
    print(f"\n→ {out_path}")


if __name__ == "__main__":
    main()
