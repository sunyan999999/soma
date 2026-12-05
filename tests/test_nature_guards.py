"""v2.0.47: nature 分类的三道守卫。

## 背景

2.0.40 只移除了 5 个误判词（221 → 36），但下游逐条核对 36 条后发现：
**数字降了，误判只是换了一类** —— 关键词仍然会命中：

  · 叙事语境：「后面，是我们的新娘发言环节…紧张」
  · 转述第三人：「妹妹说今天凌晨做噩梦…状态不好」
  · 疑问句：「…这是背后是什么原理？」
  · 请求指令：「请尽可能详细讲解「文化赋能」的完整方法论」
  · SOMA 自己的输出：「反思结论: ## 问题拆解…」

下游的结论值得记下来：

  「具体状态词可以 apply」在长对话语料上不成立 —— 关键词命中 ≠ 记忆本身是状态。

## ★ 最重要的安全边界

收紧规则很容易误伤**长句真状态**：

    「最近这段时间工作压力确实很大……真的不知道该怎么办才好」

第一版加了「怎么办」到疑问提示、「最近」到叙事标记，这三句全部被误判成 event。
而 state 影响 `is_stale` 提示 —— 误判成 event 会让过时状态不被提醒。

**误伤真状态比漏掉误判更糟。** 所以「怎么办/怎么做」和「最近」都已移除。

## 注入自证

  · 去掉守卫                → TestGuards 全红
  · 把「怎么办」加回疑问提示  → TestNoOverFilter 红
  · 把「最近」加回叙事标记    → TestNoOverFilter 红
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from soma.nature import NATURE_EVENT, NATURE_FACT, NATURE_STATE, NatureClassifier


@pytest.fixture(scope="module")
def clf():
    return NatureClassifier()


class TestGuards:
    @pytest.mark.parametrize("text", [
        "为什么会这么忙？请从底层逻辑上和我说一下",
        "请尽可能详细、完整地讲解「文化赋能」的完整方法论",
        "我的惯性思维不太会区分和定义问题，可以怎么练习",
    ])
    def test_question_or_request_is_event(self, clf, text):
        """疑问 / 请求不是「用户的陈述」。"""
        nature, reason = clf.classify_with_reason(text)
        assert nature == NATURE_EVENT, (nature, reason)
        assert reason == "guard:question_or_request"

    @pytest.mark.parametrize("text", [
        "反思结论: ## 问题拆解 从 7 个维度分析…",
        "问题：睡不好",
        "奇门遁甲分析： 问题：睡不好",
    ])
    def test_soma_output_is_event(self, clf, text):
        """SOMA 自己生成的反思/分析输出，不能被当成用户事实。"""
        nature, reason = clf.classify_with_reason(text)
        assert nature == NATURE_EVENT, (nature, reason)
        assert reason == "guard:soma_output"

    @pytest.mark.parametrize("text", [
        "老师们和姐妹们是今天过来的，这次老师和姐妹们过来，我没有那么紧张，"
        "不知所措，人很轻松，也把饭做的很顺大家都夸我做的饭菜好吃",
        "后面，是我们的新娘发言环节，这次的主题是敬自己，我想对过去的自己说什么，"
        "我想对现在的自己承诺什么，我想对未来的自己祝福什么",
    ])
    def test_long_narrative_is_event(self, clf, text):
        """长文本 + 叙事标记 = 讲故事，不是陈述状态。"""
        nature, reason = clf.classify_with_reason(text)
        assert nature == NATURE_EVENT, (nature, reason)
        assert reason == "guard:narrative"


class TestNoOverFilter:
    """★ 安全边界：真状态不能被守卫误伤。"""

    @pytest.mark.parametrize("text", [
        # 「怎么办」是状态描述，不是请求
        "最近这段时间工作压力确实很大，晚上总是翻来覆去睡不好，白天也没精神，"
        "感觉自己整个人都快撑不住了，真的不知道该怎么办才好",
        # 「最近」是真状态的高频词
        "最近失眠越来越严重了，每天晚上都要躺很久才能睡着，白天上班的时候"
        "头昏昏沉沉的，注意力也集中不了，想去看医生",
        "这段时间焦虑得厉害，一想到下周的汇报就心慌，晚上睡不着，白天也没胃口",
    ])
    def test_long_true_state_survives(self, clf, text):
        nature, reason = clf.classify_with_reason(text)
        assert nature == NATURE_STATE, (
            f"长句真状态被误伤成 {nature}（{reason}）—— "
            f"state 影响 is_stale 提示，误判的代价比漏判更大")

    @pytest.mark.parametrize("text", [
        "今天又失眠了，三点才睡着",
        "感觉现在的我很懒，做什么事都没精神",
        "这就睡觉，这两天有点头晕晕的，刚量了血压",
        "用户最近压力大，晚上睡不好",
    ])
    def test_short_state_survives(self, clf, text):
        assert clf.classify_with_reason(text)[0] == NATURE_STATE

    def test_true_fact_survives(self, clf):
        text = "用户擅长 Python 后端开发，偏好简洁的接口设计"
        assert clf.classify_with_reason(text)[0] == NATURE_FACT

    def test_plain_event_stays_event(self, clf):
        assert clf.classify("用户昨天参加了产品评审会") == NATURE_EVENT


class TestDownstreamCorpus:
    """用下游真实 36 条清单做回归（文件不在时跳过）。"""

    CANDIDATES = Path(
        r"C:\Projects\LingshangWorkspace\_workspace\somabench"
        r"\nature_candidates_2040.json")

    @pytest.mark.skipif(not CANDIDATES.exists(), reason="下游清单不在本机")
    def test_blocks_majority_of_real_false_positives(self, clf):
        import json

        items = json.loads(self.CANDIDATES.read_text(encoding="utf-8"))
        guards = 0
        for it in items:
            _, reason = clf.classify_with_reason(it["content"], None)
            if reason.startswith("guard:"):
                guards += 1

        # 2.0.47 实测：23/36。低于 20 说明规则退化
        assert guards >= 20, (
            f"只排除了 {guards}/{len(items)} 条 —— 守卫规则可能退化了")
