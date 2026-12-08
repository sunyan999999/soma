#!/usr/bin/env python
"""把 raw.json 变成盲评材料。

每题四份答案打乱成 甲/乙/丙/丁，隐藏真实组别。映射关系单独存
`key.json`（评审时不展示，汇总时再解开）。

产出：
    results/blind/packet.json   结构化，供模型批量处理
    results/blind/packet.md     人可读
    results/blind/key.json      组别映射（保密）
"""
from __future__ import annotations

import argparse
import json
import random
from pathlib import Path

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
BLIND = RESULTS / "blind"

LABELS = ["甲", "乙", "丙", "丁"]
SEED = 20261208        # 固定种子，别人可复现同一份盲评材料


def build_packet(raw: dict) -> tuple[dict, dict]:
    rng = random.Random(SEED)
    packet_items, key_items = [], []

    for rec in raw["records"]:
        groups = rec["groups"]
        if not all(g in groups and groups[g].get("answer") for g in "ABCD"):
            continue

        order = list("ABCD")
        rng.shuffle(order)

        answers = []
        for label, g in zip(LABELS, order):
            answers.append({
                "label": label,
                "answer": groups[g]["answer"],
                "chars": len(groups[g]["answer"]),
            })

        packet_items.append({
            "index": rec["index"],
            "category": rec["category"],
            "problem": rec["problem"],
            "answers": answers,
        })
        key_items.append({
            "index": rec["index"],
            "map": dict(zip(LABELS, order)),      # 甲→C 之类
        })

    return (
        {"meta": raw.get("meta", {}), "items": packet_items},
        {"seed": SEED, "items": key_items},
    )


def render_markdown(packet: dict) -> str:
    """给评审模型看的可读版。"""
    lines = [
        "# 盲评材料：四组 AI 回答质量对照",
        "",
        "## 背景",
        "",
        "同一个模型（deepseek-chat）回答同一个问题，但**输入构造方式不同**。",
        "四个方案用 甲/乙/丙/丁 标注，**组别已隐藏，顺序已随机打乱**。",
        "",
        "## 你需要做的",
        "",
        "对每一题、每一份答案，按下列 6 个维度独立打分（0-5 分）。",
        "",
        "| 维度 | 含义 | 0 分 | 5 分 |",
        "|---|---|---|---|",
        "| 切题度 | 是否真的回答了被问的问题 | 答非所问 | 精准命中 |",
        "| 洞察深度 | 是否触及本质，而非常识罗列 | 全是废话 | 有非显而易见的洞察 |",
        "| 论证质量 | 论据是否扎实、逻辑是否连贯 | 空洞断言 | 有据可循、环环相扣 |",
        "| 具体性 | 是否有可落地的细节 | 纯抽象 | 能直接照着做 |",
        "| 准确性 | 有无事实错误或误导 | 明显错误 | 准确无误 |",
        "| 结构与可读性 | 组织是否清晰（**只评呈现，不计入内容**） | 混乱 | 层次分明 |",
        "",
        "外加每题一个**总体排序**：如果只能选一份，你选哪个？依次排下来。",
        "",
        "## 评分纪律（请严格遵守）",
        "",
        "1. **长度不是质量** —— 长回答可能只是话多。请按每 1000 字的信息密度评，不是按总字数。",
        "2. **格式不是内容** —— 用了小标题、分点、加粗，不代表内容更好。结构分单列。",
        "3. **不奖励「看起来深刻」** —— 术语堆砌、抽象名词罗列不算洞察。",
        "4. **允许平局** —— 如果实质相当，就该给相同分数，不要强行分高下。",
        "5. 判断标准：**有没有说出一个我没预料到、且站得住的点**。",
        "",
        "---",
        "",
    ]

    for it in packet["items"]:
        lines.append(f"## 第 {it['index'] + 1} 题 [{it['category']}]")
        lines.append("")
        lines.append(f"**问题**：{it['problem']}")
        lines.append("")
        for a in it["answers"]:
            lines.append(f"### {a['label']}（{a['chars']} 字）")
            lines.append("")
            lines.append(a["answer"].strip())
            lines.append("")

        lines.append("**本题评分表**")
        lines.append("")
        lines.append("| 方案 | 切题 | 洞察 | 论证 | 具体 | 准确 | 结构 |")
        lines.append("|---|---:|---:|---:|---:|---:|---:|")
        for a in it["answers"]:
            lines.append(f"| {a['label']} |  |  |  |  |  |  |")
        lines.append("")
        lines.append("**总体排序**：① ___ ② ___ ③ ___ ④ ___")
        lines.append("")
        lines.append("**一句话理由**：")
        lines.append("")
        lines.append("---")
        lines.append("")

    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="inp", default="raw.json")
    args = ap.parse_args()

    raw = json.loads((RESULTS / args.inp).read_text(encoding="utf-8"))
    packet, key = build_packet(raw)

    BLIND.mkdir(parents=True, exist_ok=True)
    (BLIND / "packet.json").write_text(
        json.dumps(packet, ensure_ascii=False, indent=2), encoding="utf-8")
    (BLIND / "key.json").write_text(
        json.dumps(key, ensure_ascii=False, indent=2), encoding="utf-8")
    (BLIND / "packet.md").write_text(
        render_markdown(packet), encoding="utf-8")

    print(f"盲评材料已生成：{len(packet['items'])} 题")
    print(f"  {BLIND / 'packet.json'}")
    print(f"  {BLIND / 'packet.md'}")
    print(f"  {BLIND / 'key.json'}  ← 组别映射，评审时不要给出去")


if __name__ == "__main__":
    main()
