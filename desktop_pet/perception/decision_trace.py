"""Public numeric evidence allowed to leave the perception controller."""

import math

from .adaptive_engine import APP_CATEGORIES


_ENUMS = {
    "action": {"speak", "propose", "quiet", "expression", "motion"},
    "reason": {"manual_comment", "manual_proposal", "proactive_proposal", "important_event", "companion_event",
               "no_actionable_event", "low_confidence", "context_expression", "low_importance", "no_reply",
               "hourly_limit", "cooldown", "user_away", "user_busy", "user_idle", "low_adaptive_score",
               "invalid_clock", "invalid_settings", "disabled", "invalid_event"},
    "app_category": APP_CATEGORIES,
    "event_kind": {"none", "achievement", "error", "interesting", "work", "media", "other"},
}
_BOUNDS = {
    "score": (-1, 2), "threshold": (0, 1), "importance": (0, 1), "confidence": (0, 1),
    "interruptibility": (0, 1), "preference": (-1, 1), "cooldown_penalty": (0, 1),
}


def _in_range(value, low, high):
    return type(value) in (int, float) and low <= value <= high and math.isfinite(value)


def public_decision_trace(raw):
    if not isinstance(raw, dict):
        return {}
    result = {}
    for key, choices in _ENUMS.items():
        value = raw.get(key)
        if isinstance(value, str) and value in choices:
            result[key] = value
    if not {"action", "reason"} <= result.keys():
        return {}
    if type(raw.get("manual")) is bool:
        result["manual"] = raw["manual"]
    if not result.get("manual"):
        for key, (low, high) in _BOUNDS.items():
            value = raw.get(key)
            if _in_range(value, low, high):
                result[key] = round(value, 4)
    values = raw.get("grid_scores")
    if isinstance(values, (list, tuple)) and len(values) in (0, 16) and all(_in_range(v, 0, 1) for v in values):
        result["grid_scores"] = [round(v, 4) for v in values]
    return result
