#!/usr/bin/env python
"""汇总实验数据：成本统计 + （有评分时）质量对比。

用法：
    python analyze.py                 # 只出成本统计
    python analyze.py --scores results/blind/scores.json   # 加上质量对比

评分文件格式（评审模型按此回传）：
    {
      "items": [
        {
          "index": 0,
          "scores": {
            "甲": {"切题": 4, "洞察": 3, "论证": 4, "具体": 3, "准确": 5, "结构": 4},
            "乙": {...}, "丙": {...}, "丁": {...}
          },
          "rank": ["甲", "丙", "乙", "丁"],
          "reason": "……"
        }
      ]
    }
"""
from __future__ import annotations

import argparse
import json
import statistics
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
BLIND = RESULTS / "blind"

GROUPS = {
    "A": "完整 SOMA（框架+记忆）",
    "B": "只有记忆",
    "C": "只有框架",
    "D": "裸模型",
}
CONTENT_DIMS = ["切题", "洞察", "论证", "具体", "准确"]
ALL_DIMS = CONTENT_DIMS + ["结构"]


def cost_stats(raw: dict) -> str:
    """成本统计：耗时、prompt 长度、调用次数。"""
    rows = {g: {"ms": [], "prompt": [], "answer": [], "calls": []} for g in GROUPS}

    for rec in raw["records"]:
        for g in GROUPS:
            d = rec["groups"].get(g)
            if not d or d["meta"].get("error"):
                continue
            rows[g]["ms"].append(d["elapsed_ms"])
            rows[g]["prompt"].append(d["llm"]["prompt_chars"])
            rows[g]["answer"].append(len(d["answer"]))
            rows[g]["calls"].append(d["llm"]["calls"])

    def med(xs):
        return statistics.median(xs) if xs else 0

    out = [
        "### 成本对比（每组中位数）",
        "",
        "| 组 | 名称 | 耗时 | 输入 prompt | 输出答案 | LLM 调用 |",
        "|---|---|---:|---:|---:|---:|",
    ]
    base = None
    for g, name in GROUPS.items():
        r = rows[g]
        p = med(r["prompt"])
        if g == "D":
            base = p
    for g, name in GROUPS.items():
        r = rows[g]
        p = med(r["prompt"])
        ratio = f"{p / base:.0f}×" if base and g != "D" else "1×（基准）"
        out.append(
            f"| {g} | {name} | {med(r['ms']):.0f} ms | "
            f"{p:.0f} 字符（{ratio}） | {med(r['answer']):.0f} 字符 | "
            f"{med(r['calls']):.1f} 次 |"
        )
    out.append("")
    return "\n".join(out)


def quality_stats(raw: dict, scores: dict) -> str:
    """质量对比：各维度均分 + 排名分布。"""
    key = json.loads((BLIND / "key.json").read_text(encoding="utf-8"))
    label2group = {}
    for it in key["items"]:
        for label, g in it["map"].items():
            label2group[(it["index"], label)] = g

    # 收集分数
    per_group = {g: defaultdict(list) for g in GROUPS}
    rank_first = defaultdict(int)      # 排第一的次数
    rank_sum = defaultdict(int)        # 名次之和（越小越好）

    for item in scores.get("items", []):
        idx = item["index"]
        for label, dims in item.get("scores", {}).items():
            g = label2group.get((idx, label))
            if not g:
                continue
            for dim in ALL_DIMS:
                v = dims.get(dim)
                if isinstance(v, (int, float)):
                    per_group[g][dim].append(float(v))

        order = item.get("rank") or []
        for pos, label in enumerate(order):
            g = label2group.get((idx, label))
            if g:
                rank_sum[g] += pos
                if pos == 0:
                    rank_first[g] += 1

    n_items = len(scores.get("items", []))
    out = [
        "### 质量对比（各维度均分，0-5）",
        "",
        "| 组 | " + " | ".join(ALL_DIMS) + " | 内容均分 | 排名第一 | 平均名次 |",
        "|---|" + "---:|" * len(ALL_DIMS) + "---:|---:|---:|",
    ]
    for g, name in GROUPS.items():
        d = per_group[g]
        cells = []
        for dim in ALL_DIMS:
            vals = d[dim]
            cells.append(f"{statistics.mean(vals):.2f}" if vals else "—")
        content_vals = [v for dim in CONTENT_DIMS for v in d[dim]]
        content_mean = f"{statistics.mean(content_vals):.2f}" if content_vals else "—"
        first = rank_first[g]
        avg_rank = f"{rank_sum[g] / n_items:.2f}" if n_items else "—"
        out.append(
            f"| {g} {name} | " + " | ".join(cells) +
            f" | **{content_mean}** | {first} | {avg_rank} |"
        )
    out.append("")
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--raw", default="raw.json")
    ap.add_argument("--scores", default="")
    args = ap.parse_args()

    raw = json.loads((RESULTS / args.raw).read_text(encoding="utf-8"))
    print(f"# 实验汇总\n")
    print(f"题数：{len(raw['records'])}｜模型：{raw['meta'].get('model')}\n")
    print(cost_stats(raw))

    if args.scores:
        scores = json.loads(Path(args.scores).read_text(encoding="utf-8"))
        print(quality_stats(raw, scores))
    else:
        print("### 质量对比\n\n（尚未评分 —— 用 `--scores` 传入评审结果）\n")


if __name__ == "__main__":
    main()
