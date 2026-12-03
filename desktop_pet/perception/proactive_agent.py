"""Pure, conservative decisions for optional proactive pet interaction.

Context events are data only. This module neither executes model output nor
accesses a GUI, network, screenshot, file, or clock on its own.
"""

from collections import deque
from dataclasses import dataclass
import math
from typing import Literal

from .settings import PerceptionSettings
from .context_analyzer import PROPOSAL_INTENTS, PROPOSAL_KINDS
from .adaptive_engine import (
    AdaptiveContext, COMPANION_SCORE_THRESHOLD, InteractionPreference, InterruptibilityAssessment,
    PROPOSE_SCORE_THRESHOLD, SPEAK_SCORE_THRESHOLD, ScoreBreakdown, compute_proactive_score,
)


MIN_CONFIDENCE = 0.60
SPEAK_IMPORTANCE = 0.65
COMPANION_IMPORTANCE = 0.10
PROPOSE_IMPORTANCE = 0.50
PROPOSE_CONFIDENCE = 0.70
SPEECH_WINDOW_SECONDS = 3600


@dataclass(frozen=True)
class Decision:
    action: Literal["quiet", "expression", "motion", "speak", "propose"]
    reason: str


def _finite_number(value: object) -> bool:
    return (not isinstance(value, bool) and isinstance(value, (int, float))
            and math.isfinite(value))


def _has_valid_proposal(event) -> bool:
    if getattr(event, "kind", "") not in PROPOSAL_KINDS:
        return False
    proposal = getattr(event, "suggested_action", None)
    if proposal is None:
        return False
    intent = getattr(proposal, "intent", None)
    title = getattr(proposal, "title", None)
    draft_prompt = getattr(proposal, "draft_prompt", None)
    return (
        isinstance(intent, str) and intent in PROPOSAL_INTENTS
        and isinstance(title, str) and bool(title.strip())
        and isinstance(draft_prompt, str) and bool(draft_prompt.strip())
    )


class ProactiveAgent:
    def __init__(self) -> None:
        self._speeches: deque[float] = deque()
        self._last_speech_at: float | None = None
        self._last_now: float | None = None
        self.last_decision_detail: ScoreBreakdown | None = None

    def _prepare(self, now: float) -> None:
        if self._last_now is not None and now < self._last_now:
            self.reset()
        self._last_now = float(now)
        while self._speeches and now - self._speeches[0] >= SPEECH_WINDOW_SECONDS:
            self._speeches.popleft()

    @staticmethod
    def _neutral_context(kind: str, idle_seconds: float) -> AdaptiveContext:
        return AdaptiveContext(
            interruptibility=InterruptibilityAssessment(
                score=0.5,
                app_category="other",
                switch_count_2m=0,
                dwell_seconds=0.0,
                idle_seconds=max(0.0, float(idle_seconds)) if _finite_number(idle_seconds) else 0.0,
            ),
            preference=InteractionPreference(app_category="other", event_kind=str(kind or "other")),
        )

    def _finish(self, decision: Decision, *, importance: float = 0.0, confidence: float = 0.0,
                context: AdaptiveContext | None = None, base_threshold: float = SPEAK_SCORE_THRESHOLD,
                cooldown_penalty: float = 0.0, effective_cooldown: float = 0.0,
                event_kind: str = "") -> Decision:
        ctx = context if context is not None else self._neutral_context(event_kind, 0.0)
        self.last_decision_detail = compute_proactive_score(
            importance,
            confidence,
            ctx,
            cooldown_penalty=cooldown_penalty,
            base_threshold=base_threshold,
            effective_cooldown_seconds=effective_cooldown,
            event_kind=event_kind,
            decision_action=decision.action,
            decision_reason=decision.reason,
        )
        return decision

    def decide(self, event, now: float, settings: PerceptionSettings,
               busy: bool = False, idle_seconds: float = 0, *,
               context: AdaptiveContext | None = None) -> Decision:
        self.last_decision_detail = None
        if not _finite_number(now) or not _finite_number(idle_seconds) or idle_seconds < 0:
            return Decision("quiet", "invalid_clock")
        try:
            settings.validate()
        except (AttributeError, ValueError, TypeError):
            return Decision("quiet", "invalid_settings")
        self._prepare(now)
        if not settings.enabled:
            return Decision("quiet", "disabled")
        if busy:
            return Decision("quiet", "user_busy")
        if idle_seconds >= settings.idle_pause_seconds:
            return Decision("quiet", "user_idle")
        kind = getattr(event, "kind", "")
        if not isinstance(kind, str):
            return Decision("quiet", "invalid_event")
        express = getattr(event, "express", False) is True
        if kind in {"no_change", "private", "sensitive"} or kind == "none" and not express:
            return self._finish(Decision("quiet", "no_actionable_event"), context=context, event_kind=kind)
        confidence = getattr(event, "confidence", None)
        importance = getattr(event, "importance", None)
        if (not _finite_number(confidence) or not 0 <= confidence <= 1
                or not _finite_number(importance) or not 0 <= importance <= 1):
            return Decision("quiet", "invalid_event")
        if confidence < MIN_CONFIDENCE:
            return self._finish(Decision("quiet", "low_confidence"), importance=importance,
                                confidence=confidence, context=context, event_kind=kind)
        if kind == "none" and express:
            return self._finish(Decision("expression", "context_expression"), importance=importance,
                                confidence=confidence, context=context, event_kind=kind)

        silent_action = "expression" if express else "motion"
        companion_event = (
            settings.commentary_mode == "companion"
            and kind in {"media", "interesting"}
            and importance >= COMPANION_IMPORTANCE
        )
        has_proposal = (not companion_event and _has_valid_proposal(event)
                        and confidence >= PROPOSE_CONFIDENCE)

        if context is None:
            proposal_event = has_proposal and importance >= PROPOSE_IMPORTANCE
            if importance < SPEAK_IMPORTANCE and not companion_event and not proposal_event:
                return self._finish(Decision(silent_action, "low_importance"), importance=importance,
                                    confidence=confidence, event_kind=kind)
            reply = getattr(event, "reply", None)
            if not isinstance(reply, str) or not reply.strip():
                return self._finish(Decision(silent_action, "no_reply"), importance=importance,
                                    confidence=confidence, event_kind=kind)
            if len(self._speeches) >= settings.max_speeches_per_hour:
                return self._finish(Decision(silent_action, "hourly_limit"), importance=importance,
                                    confidence=confidence, event_kind=kind,
                                    effective_cooldown=settings.speech_cooldown_seconds)
            if (self._last_speech_at is not None
                    and now - self._last_speech_at < settings.speech_cooldown_seconds):
                return self._finish(Decision(silent_action, "cooldown"), importance=importance,
                                    confidence=confidence, event_kind=kind,
                                    effective_cooldown=settings.speech_cooldown_seconds)
            if proposal_event:
                return self._finish(Decision("propose", "proactive_proposal"), importance=importance,
                                    confidence=confidence, base_threshold=PROPOSE_SCORE_THRESHOLD,
                                    event_kind=kind, effective_cooldown=settings.speech_cooldown_seconds)
            return self._finish(
                Decision("speak", "companion_event" if companion_event else "important_event"),
                importance=importance,
                confidence=confidence,
                base_threshold=COMPANION_SCORE_THRESHOLD if companion_event else SPEAK_SCORE_THRESHOLD,
                event_kind=kind,
                effective_cooldown=settings.speech_cooldown_seconds,
            )

        # Adaptive multi-signal decision engine path
        effective_cooldown = float(settings.speech_cooldown_seconds) * float(context.preference.cooldown_multiplier)
        base_threshold = (
            PROPOSE_SCORE_THRESHOLD if (has_proposal and importance >= 0.40)
            else COMPANION_SCORE_THRESHOLD if companion_event
            else SPEAK_SCORE_THRESHOLD
        )
        cooldown_penalty = 0.0
        if self._last_speech_at is not None and effective_cooldown > 0:
            elapsed = now - self._last_speech_at
            if effective_cooldown <= elapsed < 2.0 * effective_cooldown:
                cooldown_penalty = 0.10 * (1.0 - (elapsed - effective_cooldown) / effective_cooldown)

        if context.interruptibility.camera_presence == "away":
            return self._finish(Decision("quiet", "user_away"), importance=importance,
                                confidence=confidence, context=context, base_threshold=base_threshold,
                                cooldown_penalty=cooldown_penalty, effective_cooldown=effective_cooldown,
                                event_kind=kind)
        if not companion_event and not (has_proposal and importance >= 0.40) and importance < 0.35:
            return self._finish(Decision(silent_action, "low_importance"), importance=importance,
                                confidence=confidence, context=context, base_threshold=base_threshold,
                                cooldown_penalty=cooldown_penalty, effective_cooldown=effective_cooldown,
                                event_kind=kind)
        reply = getattr(event, "reply", None)
        if not isinstance(reply, str) or not reply.strip():
            return self._finish(Decision(silent_action, "no_reply"), importance=importance,
                                confidence=confidence, context=context, base_threshold=base_threshold,
                                cooldown_penalty=cooldown_penalty, effective_cooldown=effective_cooldown,
                                event_kind=kind)
        if len(self._speeches) >= settings.max_speeches_per_hour:
            return self._finish(Decision(silent_action, "hourly_limit"), importance=importance,
                                confidence=confidence, context=context, base_threshold=base_threshold,
                                cooldown_penalty=cooldown_penalty, effective_cooldown=effective_cooldown,
                                event_kind=kind)
        if self._last_speech_at is not None and now - self._last_speech_at < effective_cooldown:
            return self._finish(Decision(silent_action, "cooldown"), importance=importance,
                                confidence=confidence, context=context, base_threshold=base_threshold,
                                cooldown_penalty=cooldown_penalty, effective_cooldown=effective_cooldown,
                                event_kind=kind)

        preview_score = compute_proactive_score(
            importance,
            confidence,
            context,
            cooldown_penalty=cooldown_penalty,
            base_threshold=base_threshold,
            effective_cooldown_seconds=effective_cooldown,
            event_kind=kind,
        )
        if preview_score.total < preview_score.threshold:
            return self._finish(Decision(silent_action, "low_adaptive_score"), importance=importance,
                                confidence=confidence, context=context, base_threshold=base_threshold,
                                cooldown_penalty=cooldown_penalty, effective_cooldown=effective_cooldown,
                                event_kind=kind)
        if has_proposal and importance >= 0.40:
            return self._finish(Decision("propose", "proactive_proposal"), importance=importance,
                                confidence=confidence, context=context, base_threshold=base_threshold,
                                cooldown_penalty=cooldown_penalty, effective_cooldown=effective_cooldown,
                                event_kind=kind)
        return self._finish(
            Decision("speak", "companion_event" if companion_event else "important_event"),
            importance=importance,
            confidence=confidence,
            context=context,
            base_threshold=base_threshold,
            cooldown_penalty=cooldown_penalty,
            effective_cooldown=effective_cooldown,
            event_kind=kind,
        )

    def record(self, decision: Decision, now: float) -> None:
        """Count only an action that the UI has actually performed."""
        if not _finite_number(now):
            raise ValueError("主动交互时间必须为有限数值。")
        self._prepare(now)
        if decision.action in ("speak", "propose"):
            self._speeches.append(float(now))
            self._last_speech_at = float(now)

    def reset(self) -> None:
        self._speeches.clear()
        self._last_speech_at = None
        self._last_now = None
        self.last_decision_detail = None

    def quota_snapshot(self, now: float, settings: PerceptionSettings, *,
                       cooldown_multiplier: float = 1.0) -> dict:
        """Expose the real remaining limits without recording a new action."""
        self._prepare(now)
        mult = float(cooldown_multiplier) if _finite_number(cooldown_multiplier) and cooldown_multiplier > 0 else 1.0
        effective = float(settings.speech_cooldown_seconds) * mult
        cooldown = (max(0.0, effective - (now - self._last_speech_at))
                    if self._last_speech_at is not None else 0.0)
        return {"cooldownSeconds": math.ceil(cooldown),
                "hourlyRemaining": max(0, settings.max_speeches_per_hour - len(self._speeches))}
