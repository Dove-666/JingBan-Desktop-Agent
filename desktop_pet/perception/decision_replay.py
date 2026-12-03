"""Replay structured decisions with copies of the real policy, never images or API calls."""

from copy import deepcopy
from dataclasses import dataclass, replace

from .adaptive_engine import AdaptiveContext, InteractionPreference, InterruptibilityEstimator, update_preference
from .context_analyzer import ContextEvent, SuggestedAction
from .proactive_agent import ProactiveAgent
from .settings import PerceptionSettings


def make_decision_trace(decision, detail, event, context, change, *, manual=False):
    trace = {
        "action": decision.action, "reason": decision.reason, "event_kind": event.kind,
        "app_category": context.interruptibility.app_category, "manual": manual,
        "grid_scores": [round(v, 4) for v in change.grid_scores] if change else [],
    }
    if detail is not None and not manual:
        trace.update(score=detail.total, threshold=detail.threshold,
                     importance=detail.importance_term, confidence=detail.confidence_term,
                     interruptibility=detail.interruptibility_term, preference=detail.preference_term,
                     cooldown_penalty=detail.cooldown_penalty)
    return trace


@dataclass(frozen=True)
class DecisionReplay:
    policy: ProactiveAgent
    event: ContextEvent
    now: float
    settings: PerceptionSettings
    context: AdaptiveContext
    busy: bool
    idle_seconds: float

    def compare(self, feedback: str, repetitions: int) -> tuple[dict, dict]:
        if feedback not in {"dismiss", "mute_similar", "accept_agent"} or repetitions not in {1, 3}:
            raise ValueError("请选择一种反馈及一次或三次反馈记录。")
        preference = self.context.preference
        for _ in range(repetitions):
            preference = update_preference(preference, preference.app_category, preference.event_kind, feedback)
        results = []
        for context in (self.context, replace(self.context, preference=preference)):
            policy = deepcopy(self.policy)
            decision = policy.decide(self.event, self.now, self.settings, self.busy, self.idle_seconds, context=context)
            results.append(make_decision_trace(decision, policy.last_decision_detail, self.event, context, None))
        return results[0], results[1]

    @classmethod
    def example(cls):
        event = ContextEvent(kind="error", summary="编辑器报告构建失败", reply="要一起检查这条报错吗？",
                             importance=0.72, confidence=0.94, event_key="local-example", valid=True,
                             suggested_action=SuggestedAction("diagnose_error", "解释构建报错", "解释这条编译错误。"))
        assessment = InterruptibilityEstimator().estimate(app_category="coding", switch_count_2m=0,
                                                          dwell_seconds=120, idle_seconds=5, now=100)
        return cls(ProactiveAgent(), event, 100, PerceptionSettings(enabled=True),
                   AdaptiveContext(assessment, InteractionPreference("coding", "error")), False, 5)
