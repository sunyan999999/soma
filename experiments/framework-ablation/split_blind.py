#!/usr/bin/env python
"""把 packet.md 拆成可单独评审的批次。

1.4 MB 的全套单次评审装不下，按批给：
    results/blind/batches/batch_01.md … （每批 10 题，约 280 KB）
    results/blind/batches/_template.json （评分回传模板）

另外生成一份「抽样 15 题」版（每类 3 题），适合一次评完。
"""
from __future__ import annotations

import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
BLIND = HERE / "results" / "blind"
BATCH = BLIND / "batches"


def header() -> str:
    return """# 盲评材料：四组 AI 回答质量对照

## 背景

同一个模型（deepseek-chat）回答同一个问题，但**输入构造方式不同**。
四个方案用 甲/乙/丙/丁 标注，**组别已隐藏，顺序已随机打乱**。

## 评分维度（0-5 分）

| 维度 | 含义 | 0 分 | 5 分 |
|---|---|---|---|
| 切题度 | 是否真的回答了被问的问题 | 答非所问 | 精准命中 |
| 洞察深度 | 是否触及本质，而非常识罗列 | 全是废话 | 有非显而易见的洞察 |
| 论证质量 | 论据是否扎实、逻辑是否连贯 | 空洞断言 | 有据可循、环环相扣 |
| 具体性 | 是否有可落地的细节 | 纯抽象 | 能直接照着做 |
| 准确性 | 有无事实错误或误导 | 明显错误 | 准确无误 |
| 结构与可读性 | 组织是否清晰（**只评呈现，不计入内容**） | 混乱 | 层次分明 |

每题再给一个**总体排序**（①②③④）。

## 评分纪律

1. **长度不是质量** —— 按每 1000 字的信息密度评，不是按总字数
2. **格式不是内容** —— 小标题/分点/加粗不等于内容更好；结构分单列
3. **不奖励「看起来深刻」** —— 术语堆砌不算洞察
4. **允许平局** —— 实质相当就给相同分数
5. 判断标准：**有没有说出一个我没预料到、且站得住的点**

## ⚠️ 一个必须知道的技术事实

**部分答案的结尾是被强制截断的**（系统把输出截到 3000 字符，这是被测系统的
既定行为，不是生成失败）。

四份答案里，有的完整收尾、有的戛然而止。**请不要因为「看起来没写完」而扣分**，
按已有内容评分即可 —— 但**结构分**可以反映它：

- 如果一份答案在截断处仍然是连贯的（分段完整、逻辑链完整）→ 结构分不受影响
- 如果截断导致最后一个论点悬空 → 结构分可适当扣减

这是实验设计已知的偏差，会在最终报告里单独披露。

---


---

"""


def render_item(it: dict) -> str:
    lines = [f"## 第 {it['index'] + 1} 题 [{it['category']}]", "",
             f"**问题**：{it['problem']}", ""]
    for a in it["answers"]:
        lines += [f"### {a['label']}（{a['chars']} 字）", "",
                  a["answer"].strip(), ""]
    lines += ["**本题评分表**", "",
              "| 方案 | 切题 | 洞察 | 论证 | 具体 | 准确 | 结构 |",
              "|---|---:|---:|---:|---:|---:|---:|"]
    for a in it["answers"]:
        lines.append(f"| {a['label']} |  |  |  |  |  |  |")
    lines += ["", "**总体排序**：① ___ ② ___ ③ ___ ④ ___", "",
              "**一句话理由**：", "", "---", ""]
    return "\n".join(lines)


def score_template(items: list[dict]) -> dict:
    return {
        "_说明": "把每份答案的 6 个维度分数（0-5）与总体排序填进来，回传即可",
        "items": [
            {
                "index": it["index"],
                "scores": {a["label"]: {
                    "切题": None, "洞察": None, "论证": None,
                    "具体": None, "准确": None, "结构": None,
                } for a in it["answers"]},
                "rank": ["", "", "", ""],
                "reason": "",
            }
            for it in items
        ],
    }


def main():
    packet = json.loads((BLIND / "packet.json").read_text(encoding="utf-8"))
    items = packet["items"]
    BATCH.mkdir(parents=True, exist_ok=True)

    # 1) 按 10 题分批
    for bi in range(0, len(items), 10):
        chunk = items[bi:bi + 10]
        name = f"batch_{bi // 10 + 1:02d}.md"
        body = header() + "\n".join(render_item(it) for it in chunk)
        (BATCH / name).write_text(body, encoding="utf-8")
        tpl = score_template(chunk)
        (BATCH / f"batch_{bi // 10 + 1:02d}_scores.json").write_text(
            json.dumps(tpl, ensure_ascii=False, indent=2), encoding="utf-8")

    # 2) 抽样：每类取前 3 题
    by_cat: dict[str, list] = {}
    for it in items:
        by_cat.setdefault(it["category"], []).append(it)
    sample = []
    for cat, lst in by_cat.items():
        sample.extend(lst[:3])
    sample.sort(key=lambda x: x["index"])
    (BLIND / "packet_sample.md").write_text(
        header() + "\n".join(render_item(it) for it in sample), encoding="utf-8")
    (BLIND / "packet_sample_scores.json").write_text(
        json.dumps(score_template(sample), ensure_ascii=False, indent=2),
        encoding="utf-8")

    for f in sorted(BATCH.glob("*.md")):
        print(f"  {f.name}  {f.stat().st_size/1024:.0f} KB")
    print(f"  抽样版 packet_sample.md  {(BLIND/'packet_sample.md').stat().st_size/1024:.0f} KB"
          f"（{len(sample)} 题）")


if __name__ == "__main__":
    main()
