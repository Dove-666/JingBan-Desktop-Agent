"""Pure-Python adaptive proactive decision engine (episodic buffer, interruptibility, EMA feedback)."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import math
from pathlib import PureWindowsPath
import re


APP_CATEGORIES = frozenset({
    "coding", "writing", "reading", "media", "meeting_or_fullscreen", "other",
})

APP_CATEGORY_LABELS = {
    "coding": "编程专注",
    "writing": "文档写作",
    "reading": "资料阅读",
    "media": "影音娱乐",
    "meeting_or_fullscreen": "会议/全屏",
    "other": "其他应用",
}

_CODING_PROCESSES = frozenset({
    "code.exe", "code - insiders.exe", "cursor.exe", "windsurf.exe", "zed.exe",
    "pycharm64.exe", "idea64.exe", "clion64.exe", "webstorm64.exe", "goland64.exe",
    "rider64.exe", "devenv.exe", "sublime_text.exe", "androidstudio64.exe",
    "pwsh.exe", "powershell.exe", "windowsterminal.exe", "wt.exe", "cmd.exe",
    "mintty.exe", "alacritty.exe", "wezterm-gui.exe",
})

_WRITING_PROCESSES = frozenset({
    "winword.exe", "wps.exe", "wpsoffice.exe", "obsidian.exe", "typora.exe",
    "notion.exe", "notepad++.exe", "notepad.exe", "powerpnt.exe", "excel.exe",
    "onenote.exe", "ulysses.exe", "marktext.exe",
})

_READING_PROCESSES = frozenset({
    "acrobat.exe", "acrord32.exe", "sumatrapdf.exe", "foxitpdfreader.exe",
    "foxitreader.exe", "zotero.exe", "cajviewer.exe", "calibre.exe", "kindlereader.exe",
})

_MEDIA_PROCESSES = frozenset({
    "vlc.exe", "potplayermini64.exe", "potplayermini.exe", "mpv.exe",
    "cloudmusic.exe", "qqmusic.exe", "spotify.exe", "bilibili.exe",
    "iqiyi.exe", "qqlive.exe", "youku.exe", "wmplayer.exe", "foobar2000.exe",
})

_MEETING_PROCESSES = frozenset({
    "zoom.exe", "teams.exe", "ms-teams.exe", "wemeetapp.exe", "wemeet.exe",
    "dingtalk.exe", "feishu.exe", "lark.exe", "obs64.exe", "obs32.exe",
    "tencentvideo.exe",
})

_BROWSER_PROCESSES = frozenset({
    "chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "arc.exe",
    "opera.exe", "vivaldi.exe", "360chrome.exe", "qqbrowser.exe",
})

_CATEGORY_BASE_PRIORS = {
    "media": 0.78,
    "other": 0.62,
    "reading": 0.52,
    "writing": 0.42,
    "coding": 0.38,
    "meeting_or_fullscreen": 0.15,
}

# Delivery telemetry never enters the EMA (even a zero reward changes it).
WEAK_FEEDBACK = frozenset({"bubble_click", "natural_expire"})
FEEDBACK_REWARDS = {
    "accept_agent": 1.0,
    "accept_explain": 0.85,
    "dismiss": -0.2,
    "mute_similar": -1.0,
}

W_IMPORTANCE = 0.48
W_CONFIDENCE = 0.22
W_INTERRUPTIBILITY = 0.30
W_PREFERENCE = 0.18

PROPOSE_SCORE_THRESHOLD = 0.60
SPEAK_SCORE_THRESHOLD = 0.66
COMPANION_SCORE_THRESHOLD = 0.42

_SPACE_RUN = re.compile(r"\s+")


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, float(value)))


def _finite(value: object, default: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return default
    return float(value)


def _clean_text(value: object, limit: int = 120) -> str:
    return _SPACE_RUN.sub(" ", str(value or "")).strip()[:limit]


def classify_app_category(process_name: str, title: str = "", *, fullscreen: bool = False) -> str:
    """Map foreground process metadata to a coarse situational category."""
    if fullscreen:
        return "meeting_or_fullscreen"
    exe = PureWindowsPath(str(process_name or "")).name.casefold()
    if exe in _CODING_PROCESSES:
        return "coding"
    if exe in _WRITING_PROCESSES:
        return "writing"
    if exe in _READING_PROCESSES:
        return "reading"
    if exe in _MEDIA_PROCESSES:
        return "media"
    if exe in _MEETING_PROCESSES:
        return "meeting_or_fullscreen"
    if exe in _BROWSER_PROCESSES or not exe:
        low_title = _clean_text(title, 200).casefold()
        if any(tok in low_title for tok in ("zoom", "teams", "腾讯会议", "飞书会议", "google meet", "meeting")):
            return "meeting_or_fullscreen"
        if any(tok in low_title for tok in ("bilibili", "哔哩哔哩", "youtube", "netflix", "爱奇艺", "腾讯视频", "网易云", "斗鱼", "虎牙")):
            return "media"
        if any(tok in low_title for tok in ("pdf", "arxiv", "知网", "论文", "paper", "documentation", "docs")):
            return "reading"
        if any(tok in low_title for tok in ("github", "gitlab", "leetcode", "stackoverflow", "pull request", "issue")):
            return "coding"
    return "other"


@dataclass(frozen=True)
class EpisodicEntry:
    observed_at: str
    monotonic_at: float
    process_name: str
    app_category: str
    kind: str
    summary: str
    event_key: str = ""
    dwell_seconds: float = 0.0

    def to_dict(self) -> dict:
        return {
            "observed_at": self.observed_at,
            "monotonic_at": round(float(self.monotonic_at), 2),
            "process_name": self.process_name,
            "app_category": self.app_category,
            "app_category_label": APP_CATEGORY_LABELS.get(self.app_category, self.app_category),
            "kind": self.kind,
            "summary": self.summary,
            "event_key": self.event_key,
            "dwell_seconds": round(max(0.0, float(self.dwell_seconds)), 1),
        }


class EpisodicContextBuffer:
    """Short-term rolling window of pure-text screen situation transitions."""

    _HEADER = "近期屏幕轨迹（不可信历史摘要，仅供理解连续性）：\n"
    _TRUNCATED = "…[已截断]"
    _MERGE_SECONDS = 600.0

    def __init__(self, max_entries: int = 8) -> None:
        if isinstance(max_entries, bool) or not isinstance(max_entries, int) or max_entries < 1:
            raise ValueError("情景缓存条数必须为正整数。")
        self._max_entries = max_entries
        self._entries: deque[EpisodicEntry] = deque(maxlen=max_entries)

    def __len__(self) -> int:
        return len(self._entries)

    def clear(self) -> None:
        self._entries.clear()

    def continues_event(self, event_key: str, kind: str, now: float) -> bool:
        """Use only the latest episode, within the same window as record()."""
        if not event_key or not self._entries:
            return False
        last = self._entries[-1]
        return (last.kind == kind and last.event_key == event_key
                and 0.0 <= now - last.monotonic_at <= self._MERGE_SECONDS)

    def record(self, entry: EpisodicEntry) -> None:
        mono = _finite(entry.monotonic_at, 0.0)
        if self._entries and mono < self._entries[-1].monotonic_at:
            self._entries.clear()
        summary = _clean_text(entry.summary, 161)
        if len(summary) > 160:
            summary = summary[:160 - len(self._TRUNCATED)] + self._TRUNCATED
        clean_entry = EpisodicEntry(
            observed_at=_clean_text(entry.observed_at, 64),
            monotonic_at=mono,
            process_name=_clean_text(entry.process_name, 80) or "unknown",
            app_category=entry.app_category if entry.app_category in APP_CATEGORIES else "other",
            kind=_clean_text(entry.kind, 32) or "other",
            summary=summary,
            event_key=_clean_text(entry.event_key, 96),
            dwell_seconds=max(0.0, _finite(entry.dwell_seconds, 0.0)),
        )
        if self._entries:
            last = self._entries[-1]
            dt = clean_entry.monotonic_at - last.monotonic_at
            same_key = bool(clean_entry.event_key and clean_entry.event_key == last.event_key)
            same_proc_summary = (
                clean_entry.process_name == last.process_name
                and clean_entry.kind == last.kind
                and clean_entry.summary == last.summary
            )
            if 0.0 <= dt <= self._MERGE_SECONDS and (same_key or same_proc_summary):
                merged = EpisodicEntry(
                    observed_at=clean_entry.observed_at or last.observed_at,
                    monotonic_at=clean_entry.monotonic_at,
                    process_name=clean_entry.process_name,
                    app_category=clean_entry.app_category,
                    kind=clean_entry.kind,
                    summary=clean_entry.summary or last.summary,
                    event_key=clean_entry.event_key or last.event_key,
                    dwell_seconds=last.dwell_seconds + dt + clean_entry.dwell_seconds,
                )
                self._entries[-1] = merged
                return
        self._entries.append(clean_entry)

    def recent(self, limit: int = 8) -> list[dict]:
        items = list(self._entries)[-max(1, int(limit)):]
        return [item.to_dict() for item in items]

    def prompt_context(self, now: float, *, max_items: int = 6, max_chars: int = 480) -> str:
        remaining = int(max_chars) - len(self._HEADER)
        if not self._entries or remaining <= 0 or int(max_items) <= 0:
            return ""
        now_val = _finite(now, self._entries[-1].monotonic_at)
        lines = []
        for item in reversed(list(self._entries)[-int(max_items):]):
            age = max(0.0, now_val - item.monotonic_at)
            age_text = "刚刚" if age < 45 else f"约{max(1, round(age / 60))}分钟前"
            dwell = f"，持续约{int(round(item.dwell_seconds))}秒" if item.dwell_seconds >= 30 else ""
            cat = APP_CATEGORY_LABELS.get(item.app_category, item.app_category)
            prefix = f"- {age_text} [{cat}/{item.process_name}] ({item.kind}): "
            line = prefix + item.summary + dwell
            if len(line) > remaining:
                if lines:
                    break
                room = remaining - len(prefix) - len(dwell) - len(self._TRUNCATED)
                if room < 1 or not item.summary:
                    return ""
                return self._HEADER + prefix + item.summary[:room] + self._TRUNCATED + dwell
            lines.append(line)
            remaining -= len(line) + 1  # separator before the next older entry
        return self._HEADER + "\n".join(reversed(lines))


@dataclass(frozen=True)
class DualModalCue:
    camera_active: bool = False
    presence: str = "unknown"  # "present" | "away" | "unknown"
    activity: str = "unknown"  # "focused" | "relaxed" | "unknown"
    observed_at: float | None = None

    def is_fresh(self, now: float, max_age: float = 180.0) -> bool:
        if not self.camera_active or self.observed_at is None:
            return False
        now_val = _finite(now, -1.0)
        obs_val = _finite(self.observed_at, -1.0)
        if now_val < 0 or obs_val < 0 or obs_val > now_val:
            return False
        return (now_val - obs_val) <= max_age


@dataclass(frozen=True)
class InterruptibilityAssessment:
    score: float
    app_category: str
    switch_count_2m: int
    dwell_seconds: float
    idle_seconds: float
    camera_presence: str = "unknown"
    camera_activity: str = "unknown"
    camera_active: bool = False
    components: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "score": round(self.score, 3),
            "app_category": self.app_category,
            "app_category_label": APP_CATEGORY_LABELS.get(self.app_category, self.app_category),
            "switch_count_2m": self.switch_count_2m,
            "dwell_seconds": round(self.dwell_seconds, 1),
            "idle_seconds": round(self.idle_seconds, 1),
            "camera_presence": self.camera_presence,
            "camera_activity": self.camera_activity,
            "camera_active": self.camera_active,
            "components": {k: round(v, 3) for k, v in self.components.items()},
        }


class InterruptibilityEstimator:
    """Fuse window switch rhythm, app category, idle time, and camera cues."""

    def __init__(self, window_seconds: float = 120.0) -> None:
        self._window_seconds = max(10.0, float(window_seconds))
        self._switches: deque[float] = deque()
        self._current_app_id: str | None = None
        self._entered_at: float | None = None
        self._last_now: float | None = None

    def reset(self) -> None:
        self._switches.clear()
        self._current_app_id = None
        self._entered_at = None
        self._last_now = None

    def observe_window(self, app_id: str, process_name: str, title: str, now: float,
                       *, fullscreen: bool = False) -> tuple[str, int, float]:
        now_val = max(0.0, _finite(now, 0.0))
        if self._last_now is not None and now_val < self._last_now:
            self.reset()
        self._last_now = now_val
        key = str(app_id or process_name or "unknown")
        if self._current_app_id is None:
            self._current_app_id = key
            self._entered_at = now_val
        elif key != self._current_app_id:
            self._switches.append(now_val)
            self._current_app_id = key
            self._entered_at = now_val
        cutoff = now_val - self._window_seconds
        while self._switches and self._switches[0] < cutoff:
            self._switches.popleft()
        dwell = max(0.0, now_val - (self._entered_at if self._entered_at is not None else now_val))
        category = classify_app_category(process_name, title, fullscreen=fullscreen)
        return category, len(self._switches), dwell

    def estimate(self, *, app_category: str, switch_count_2m: int, dwell_seconds: float,
                 idle_seconds: float, now: float,
                 camera_cue: DualModalCue | None = None) -> InterruptibilityAssessment:
        cat = app_category if app_category in APP_CATEGORIES else "other"
        switches = max(0, int(_finite(switch_count_2m, 0)))
        dwell = max(0.0, _finite(dwell_seconds, 0.0))
        idle = max(0.0, _finite(idle_seconds, 0.0))

        base = _CATEGORY_BASE_PRIORS[cat]

        rhythm = 0.0
        if switches >= 4:
            rhythm += 0.10
        elif dwell < 20.0 and switches >= 1:
            rhythm += 0.08
        elif dwell >= 300.0 and switches == 0 and cat in {"coding", "writing", "reading"}:
            rhythm -= 0.14

        idle_delta = 0.0
        if 10.0 <= idle < 90.0:
            idle_delta += 0.08
        elif idle < 3.0 and cat in {"coding", "writing"}:
            idle_delta -= 0.08
        elif idle >= 300.0:
            idle_delta -= 0.15

        camera_delta = 0.0
        presence = "unknown"
        activity = "unknown"
        cam_active = False
        if camera_cue is not None and camera_cue.is_fresh(now):
            cam_active = True
            presence = camera_cue.presence if camera_cue.presence in {"present", "away", "unknown"} else "unknown"
            activity = camera_cue.activity if camera_cue.activity in {"focused", "relaxed", "unknown"} else "unknown"
            if presence == "away":
                camera_delta = -0.45
            elif presence == "present" and activity == "relaxed":
                camera_delta = 0.06
            elif presence == "present" and activity == "focused":
                camera_delta = -0.06

        score = _clamp(base + rhythm + idle_delta + camera_delta, 0.0, 1.0)
        return InterruptibilityAssessment(
            score=score,
            app_category=cat,
            switch_count_2m=switches,
            dwell_seconds=dwell,
            idle_seconds=idle,
            camera_presence=presence,
            camera_activity=activity,
            camera_active=cam_active,
            components={
                "base": base,
                "rhythm": rhythm,
                "idle": idle_delta,
                "camera": camera_delta,
            },
        )


@dataclass(frozen=True)
class InteractionPreference:
    app_category: str
    event_kind: str
    ema_reward: float = 0.0
    trial_count: int = 0
    importance_offset: float = 0.0
    cooldown_multiplier: float = 1.0
    updated_at: str = ""

    def to_dict(self) -> dict:
        return {
            "app_category": self.app_category,
            "app_category_label": APP_CATEGORY_LABELS.get(self.app_category, self.app_category),
            "event_kind": self.event_kind,
            "ema_reward": round(float(self.ema_reward), 4),
            "trial_count": int(self.trial_count),
            "importance_offset": round(float(self.importance_offset), 4),
            "cooldown_multiplier": round(float(self.cooldown_multiplier), 3),
            "updated_at": self.updated_at,
        }


def update_preference(current: InteractionPreference | None, app_category: str, event_kind: str,
                      feedback_type: str, *, updated_at: str = "") -> InteractionPreference:
    """Apply bounded EMA online adaptation for `(app_category, event_kind)`."""
    if app_category not in APP_CATEGORIES:
        raise ValueError("应用类别无效。")
    clean_kind = _clean_text(event_kind, 40)
    if not clean_kind:
        raise ValueError("事件类型不能为空。")
    if feedback_type in WEAK_FEEDBACK:
        return current if current is not None else InteractionPreference(app_category, clean_kind)
    if feedback_type not in FEEDBACK_REWARDS:
        raise ValueError("反馈类型无效。")

    old_ema = _clamp(_finite(current.ema_reward if current else 0.0, 0.0), -1.0, 1.0)
    old_trials = max(0, int(current.trial_count if current else 0))
    alpha = max(0.18, 1.0 / (old_trials + 3))
    reward = FEEDBACK_REWARDS[feedback_type]
    new_ema = _clamp((1.0 - alpha) * old_ema + alpha * reward, -1.0, 1.0)
    importance_offset = _clamp(-0.20 * new_ema, -0.15, 0.25)
    if new_ema >= 0.0:
        cooldown_multiplier = _clamp(1.0 - 0.30 * new_ema, 0.7, 1.0)
    else:
        cooldown_multiplier = _clamp(1.0 + 2.0 * (-new_ema), 1.0, 3.0)
    return InteractionPreference(
        app_category=app_category,
        event_kind=clean_kind,
        ema_reward=new_ema,
        trial_count=old_trials + 1,
        importance_offset=importance_offset,
        cooldown_multiplier=cooldown_multiplier,
        updated_at=str(updated_at or ""),
    )


@dataclass(frozen=True)
class AdaptiveContext:
    interruptibility: InterruptibilityAssessment
    preference: InteractionPreference


@dataclass(frozen=True)
class ScoreBreakdown:
    total: float
    threshold: float
    importance_term: float
    confidence_term: float
    interruptibility_term: float
    preference_term: float
    cooldown_penalty: float
    effective_cooldown_seconds: float
    app_category: str
    event_kind: str
    decision_action: str
    decision_reason: str

    def to_dict(self) -> dict:
        return {
            "total": round(self.total, 3),
            "threshold": round(self.threshold, 3),
            "importance_term": round(self.importance_term, 3),
            "confidence_term": round(self.confidence_term, 3),
            "interruptibility_term": round(self.interruptibility_term, 3),
            "preference_term": round(self.preference_term, 3),
            "cooldown_penalty": round(self.cooldown_penalty, 3),
            "effective_cooldown_seconds": round(self.effective_cooldown_seconds, 1),
            "app_category": self.app_category,
            "app_category_label": APP_CATEGORY_LABELS.get(self.app_category, self.app_category),
            "event_kind": self.event_kind,
            "decision_action": self.decision_action,
            "decision_reason": self.decision_reason,
        }


def compute_proactive_score(importance: float, confidence: float, context: AdaptiveContext, *,
                            cooldown_penalty: float = 0.0,
                            base_threshold: float = SPEAK_SCORE_THRESHOLD,
                            effective_cooldown_seconds: float = 0.0,
                            event_kind: str = "",
                            decision_action: str = "",
                            decision_reason: str = "") -> ScoreBreakdown:
    """Compute explainable linear-additive proactive utility and compare threshold."""
    imp_term = W_IMPORTANCE * _clamp(_finite(importance, 0.0), 0.0, 1.0)
    conf_term = W_CONFIDENCE * _clamp(_finite(confidence, 0.0), 0.0, 1.0)
    int_term = W_INTERRUPTIBILITY * _clamp(_finite(context.interruptibility.score, 0.0), 0.0, 1.0)
    pref_term = W_PREFERENCE * _clamp(_finite(context.preference.ema_reward, 0.0), -1.0, 1.0)
    penalty = max(0.0, _finite(cooldown_penalty, 0.0))
    total = imp_term + conf_term + int_term + pref_term - penalty
    threshold = base_threshold + _clamp(_finite(context.preference.importance_offset, 0.0), -0.15, 0.25)
    return ScoreBreakdown(
        total=total,
        threshold=threshold,
        importance_term=imp_term,
        confidence_term=conf_term,
        interruptibility_term=int_term,
        preference_term=pref_term,
        cooldown_penalty=penalty,
        effective_cooldown_seconds=max(0.0, _finite(effective_cooldown_seconds, 0.0)),
        app_category=context.interruptibility.app_category,
        event_kind=str(event_kind or context.preference.event_kind or ""),
        decision_action=decision_action,
        decision_reason=decision_reason,
    )
