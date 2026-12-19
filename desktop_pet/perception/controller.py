"""Qt orchestration: local observation -> optional analysis -> conservative action."""

from collections import OrderedDict
from copy import deepcopy
from pathlib import PureWindowsPath
import threading
import time
import math
from dataclasses import dataclass, replace
from uuid import uuid4
from datetime import datetime, timezone

from PySide6.QtCore import QObject, QRunnable, QThreadPool, QTimer, Signal, Slot
from PySide6.QtGui import QImage

from ..api_client import ApiError, redact_secret
from ..character_cards import CharacterCard
from ..animation_controller import AnimationState
from ..settings_manager import CredentialsError, SettingsError
from .adaptive_engine import (
    APP_CATEGORY_LABELS, AdaptiveContext, DualModalCue, EpisodicContextBuffer, EpisodicEntry,
    WEAK_FEEDBACK, InteractionPreference, InterruptibilityAssessment, InterruptibilityEstimator,
    ScoreBreakdown, classify_app_category, update_preference,
)
from .change_detector import ChangeDetector, ChangeResult, normalize_window_title
from .context_analyzer import ContextAnalyzer, ContextEvent, PROPOSAL_KINDS
from .decision_replay import DecisionReplay, make_decision_trace
from .event_deduplicator import EventDeduplicator, REMINDER_LIFETIME
from .proactive_agent import Decision, MIN_CONFIDENCE, ProactiveAgent
from .screen_observer import ScreenObserver, is_input_pause
from .settings import service_identity


@dataclass(frozen=True)
class _RequestScope:
    identity: str
    started_at: float
    expires_at: float
    association: str = ""

    def current(self, now):
        return self.started_at <= now < self.expires_at


@dataclass(frozen=True)
class _CommentCommit:
    decision: Decision
    event_key: str
    manual: bool
    row: dict
    observation: object
    conversation_id: str
    app_category: str
    visibility_revision: int
    scope: _RequestScope
    require_pause: bool


class _Signals(QObject):
    finished = Signal(int, object, str)


class _DbSignals(QObject):
    done = Signal(object, str)


class _StoreTask(QRunnable):
    def __init__(self, operation):
        super().__init__()
        self.signals = _DbSignals()
        self.operation = operation

    @Slot()
    def run(self):
        result, error = None, ""
        try:
            result = self.operation()
        except Exception as exc:
            error = str(exc)
        try:
            self.signals.done.emit(result, error)
        except RuntimeError:
            pass


class _AnalysisWorker(QRunnable):
    def __init__(self, request_id, analyzer, observation, settings, key,
                 commentary_mode="companion", requested_comment=False, *,
                 character_card=None, episodic_context=""):
        super().__init__()
        self.signals = _Signals()
        self.request_id = request_id
        self.analyzer = analyzer
        self.observation = observation
        self._settings = settings
        self._key = key
        self.commentary_mode = commentary_mode
        self.requested_comment = requested_comment
        self.character_card = character_card
        self.episodic_context = episodic_context
        self.cancelled = threading.Event()

    @Slot()
    def run(self):
        event, error = None, ""
        try:
            if not self.cancelled.is_set():
                extra_options = {}
                if self.character_card is not None:
                    extra_options["character_card"] = self.character_card
                if self.episodic_context:
                    extra_options["episodic_context"] = self.episodic_context
                event = self.analyzer.analyze(
                    self.observation, self._settings, self._key,
                    commentary_mode=self.commentary_mode,
                    requested_comment=self.requested_comment,
                    **extra_options,
                )
        except (ApiError, SettingsError, CredentialsError) as exc:
            error = redact_secret(str(exc), self._key)
        except Exception:
            error = "屏幕分析失败；请确认服务商和模型支持图片输入。桌宠继续运行。"
        finally:
            self._key = ""
            self.observation = None
        try:
            self.signals.finished.emit(self.request_id, event, error)
        except RuntimeError:
            pass  # Qt may already have disposed its receiver during shutdown.


class PerceptionController(QObject):
    settings_changed = Signal(object)
    status_changed = Signal(str)
    details_changed = Signal(object)
    preview_changed = Signal(QImage)
    history_changed = Signal(object)
    paused_changed = Signal(bool)
    presentation_changed = Signal(bool)
    service_changed = Signal()
    runtime_changed = Signal(object)
    adaptive_state_changed = Signal(object)
    settings_requested = Signal()

    def __init__(self, settings_manager, pet_controller, chat_controller, observer=None,
                 analyzer_factory=None, clock=time.monotonic, parent=None, *,
                 source_kind="screen", settings_loader=None, settings_saver=None):
        super().__init__(parent)
        self._store = settings_manager
        if source_kind not in ("screen", "camera"):
            raise ValueError("未知的视觉来源。")
        self.source_kind = source_kind
        self.source_label = "摄像头" if source_kind == "camera" else "屏幕"
        self._settings_loader = settings_loader or self._store.load_perception_settings
        self._settings_saver = settings_saver or self._store.save_perception_settings
        self.pet_controller = pet_controller
        self.chat = chat_controller
        self.observer = observer if observer is not None else ScreenObserver()
        self._analyzer_factory = analyzer_factory or ContextAnalyzer
        self._clock = clock
        self.settings = self._settings_loader()
        self.detector = ChangeDetector(self.settings.change_threshold)
        self.deduplicator = EventDeduplicator()
        self.agent = ProactiveAgent()
        self.episodic_buffer = EpisodicContextBuffer(max_entries=8)
        self.interruptibility = InterruptibilityEstimator()
        self._preferences: dict[tuple[str, str], InteractionPreference] = {}
        self._store_tasks = set()
        self._message_context_map: OrderedDict[str, tuple[str, str]] = OrderedDict()
        self._feedback_recorded: OrderedDict[str, None] = OrderedDict()
        self._last_decision_reason = ""
        self._last_assessment: InterruptibilityAssessment | None = None
        self._last_decision_detail: ScoreBreakdown | None = None
        self._last_replay: DecisionReplay | None = None
        self._app_snoozes: dict[str, str] = {}
        self._preference_revision = 0
        self._last_change: ChangeResult | None = None
        self._pending_change: ChangeResult | None = None
        self._funnel_stats: dict[str, int] = self._empty_funnel_stats()
        self.status = "屏幕感知已关闭；未截图、未外发。"
        self.details = {}
        self.preview = QImage()
        self._last_valid_details = {}
        self._last_observation = None
        self.history = []
        self.busy = False
        self._paused = False
        self.presenting = False
        self._local_observation_pending = False
        self._closed = False
        self._context_revoked = threading.Event()
        self._worker = None
        self._pending = None
        self._pending_scope = None
        self._conversation_id = getattr(self.chat, "current_conversation_id", None)
        self._saving_comment = None
        self._saving_comment_revision = None
        self._visibility_revision = getattr(getattr(self.pet_controller, "pet", None), "visibility_revision", 0)
        self._comment_commit = None
        self._preview_at = None
        self._preview_wall_time = ""
        self._last_successful_analysis_at = None
        self._request_id = 0
        self._last_analysis_at = None
        self._last_user_chat_at = None
        self._chat_revision = 0
        self._analysis_error = ""
        self._permission_save_failed = False
        self._persistence_warning = ""
        self._timer = QTimer(self)
        self._timer.timeout.connect(self.poll)
        changed = getattr(self._store, "api_service_changed", None)
        if changed is not None:
            changed.connect(self._service_changed)
        self.chat.busy_changed.connect(self._chat_busy)
        if hasattr(self.chat, "screen_comment_finished"):
            self.chat.screen_comment_finished.connect(self._screen_comment_finished)
        if hasattr(self.chat, "conversation_invalidated"):
            self.chat.conversation_invalidated.connect(self._conversation_invalidated)
        if hasattr(self.chat, "conversation_changed"):
            self.chat.conversation_changed.connect(self._conversation_changed)
        self._apply_timer()
        self._runtime_timer = QTimer(self)
        self._runtime_timer.setInterval(1000)
        self._runtime_timer.timeout.connect(self._publish_runtime)
        self._runtime_timer.start()
        if self.source_kind == "screen":
            QTimer.singleShot(0, self._load_preferences_async)

    def _submit_store_task(self, operation, on_done=None):
        if self._closed:
            return
        task = _StoreTask(operation)
        self._store_tasks.add(task)

        def finished(result, error):
            self._store_tasks.discard(task)
            if callable(on_done) and not self._closed:
                on_done(result, error)

        task.signals.done.connect(finished)
        QThreadPool.globalInstance().start(task)

    def _load_preferences_async(self):
        store = getattr(self.chat, "store", None)
        list_snoozes = getattr(store, "list_app_snoozes", None)
        if callable(list_snoozes) and not self._closed:
            try:
                self._app_snoozes = dict(list_snoozes())
            except Exception:
                self._record_persistence_warning("暂时无法读取应用静音记录。")
        loader = getattr(store, "list_interaction_preferences", None)
        if self._closed or self.source_kind != "screen" or not callable(loader):
            return

        revision = self._preference_revision

        def loaded(rows, error):
            if error or not isinstance(rows, list) or revision != self._preference_revision:
                return
            changed = False
            for row in rows:
                if not isinstance(row, dict):
                    continue
                cat = row.get("app_category")
                kind = row.get("event_kind")
                if not cat or not kind:
                    continue
                key = (cat, kind)
                if key in self._preferences:
                    continue
                self._preferences[key] = InteractionPreference(
                    app_category=cat,
                    event_kind=kind,
                    ema_reward=float(row.get("ema_reward", 0.0)),
                    trial_count=int(row.get("trial_count", 0)),
                    importance_offset=float(row.get("importance_offset", 0.0)),
                    cooldown_multiplier=float(row.get("cooldown_multiplier", 1.0)),
                    updated_at=str(row.get("updated_at") or ""),
                )
                changed = True
            if changed:
                self.adaptive_state_changed.emit(self.adaptive_snapshot())
                self._publish_runtime()

        self._submit_store_task(loader, loaded)

    def _dual_modal_cue(self) -> DualModalCue:
        other = getattr(self, "other_visual_controller", None)
        cue_fn = getattr(other, "dual_modal_cue", None)
        if callable(cue_fn):
            cue = cue_fn()
            if isinstance(cue, DualModalCue):
                return cue
        return DualModalCue(camera_active=False)

    def _preference_for(self, app_category: str, event_kind: str) -> InteractionPreference:
        key = (app_category, event_kind)
        return self._preferences.get(key) or InteractionPreference(app_category=app_category, event_kind=event_kind)

    def _current_cooldown_multiplier(self) -> float:
        if self._last_decision_detail is not None:
            key = (self._last_decision_detail.app_category, self._last_decision_detail.event_kind)
            pref = self._preferences.get(key)
            if pref is not None:
                return pref.cooldown_multiplier
        return 1.0

    @staticmethod
    def _empty_funnel_stats() -> dict[str, int]:
        return {
            "evaluated": 0,
            "passed_to_vlm": 0,
            "filtered_stable": 0,
            "filtered_localized": 0,
            "filtered_perceptual": 0,
            "filtered_exact_dedup": 0,
        }

    def adaptive_snapshot(self) -> dict:
        assessment = (self._last_assessment.to_dict() if self._last_assessment is not None else {
            "score": None, "app_category": "other", "app_category_label": "等待首次观测",
            "switch_count_2m": 0, "dwell_seconds": 0.0, "idle_seconds": 0.0,
            "camera_presence": "unknown", "camera_activity": "unknown", "camera_active": False,
            "components": {},
        })
        decision = self._last_decision_detail.to_dict() if self._last_decision_detail is not None else None
        reason = self._last_decision_reason
        if self._comment_commit is not None:
            reason = "saving"
        if decision and reason in {"saving", "save_failed", "saved_only", "not_displayed", "cancelled"}:
            decision.update(decision_action="saving" if reason == "saving" else "quiet", decision_reason=reason)
        prefs = [
            pref.to_dict()
            for pref in sorted(self._preferences.values(), key=lambda p: (-p.trial_count, p.app_category, p.event_kind))
        ]
        change = self._last_change
        stats = dict(self._funnel_stats)
        evaluated = stats["evaluated"]
        filtered_total = (
            stats["filtered_stable"]
            + stats["filtered_localized"]
            + stats["filtered_perceptual"]
            + stats["filtered_exact_dedup"]
        )
        funnel = {
            "last_layer": change.funnel_layer if change is not None else "idle",
            "last_reason": change.reason if change is not None else "idle",
            "active_cells": change.active_cells if change is not None else 0,
            "total_cells": change.total_cells if change is not None else 0,
            "dhash": change.dhash if change is not None else "",
            "dhash_usable": change.dhash_usable if change is not None else False,
            "dhash_distance": change.dhash_distance if change is not None else None,
            "grid_scores": list(change.grid_scores) if change is not None else [],
            "stats": stats,
            "filtered_total": filtered_total,
            "saved_ratio": round(filtered_total / evaluated, 3) if evaluated > 0 else None,
        }
        return {
            "assessment": assessment,
            "decision": decision,
            "decision_reason": reason,
            "episodic": self.episodic_buffer.recent(8),
            "episodicCount": len(self.episodic_buffer),
            "preferences": prefs,
            "snoozes": self.active_snoozes(),
            "has_replay": self._last_replay is not None,
            "funnel": funnel,
        }

    def remote_origin(self) -> str:
        try:
            getter = getattr(self._store, "api_origin", None)
            return getter() if callable(getter) else service_identity(self._store.load_api_settings().base_url)
        except (AttributeError, ValueError, TypeError, OSError):
            return ""

    @property
    def remote_authorized(self) -> bool:
        # An unbound legacy checkbox cannot identify an approved destination.
        approved = self.settings.approved_service
        return bool(self.settings.allow_remote and approved and approved == self.remote_origin())

    def visual_context_grant(self, base_url: str) -> threading.Event | None:
        """Snapshot permission on the UI thread. Workers only see revocation."""
        if (self._closed or self.paused or not self.settings.enabled or not self.remote_authorized
                or self.remote_origin() != service_identity(base_url)):
            return None
        return self._context_revoked

    def _service_changed(self):
        if self._closed:
            return
        self.cancel_local_observation()
        self._cancel_analysis()
        self._dismiss_visual_bubble()
        self._clear_prompt_context()
        self._clear_observation()
        self._apply_timer()
        self.service_changed.emit()

    def _dismiss_visual_bubble(self):
        bubble = getattr(getattr(self.pet_controller, "pet", None), "bubble", None)
        link = getattr(bubble, "_conversation_link", None)
        if isinstance(link, dict) and link.get("source_kind") == self.source_kind:
            bubble.dismiss()

    def replay_decision(self, feedback="mute_similar", repetitions=3, *, example=False):
        replay = DecisionReplay.example() if example or self._last_replay is None else self._last_replay
        return replay.compare(feedback, repetitions)

    @staticmethod
    def _snooze_active(until):
        try:
            return datetime.fromisoformat(until) > datetime.now(timezone.utc)
        except (TypeError, ValueError):
            return False

    def active_snoozes(self):
        return {name: until for name, until in self._app_snoozes.items() if self._snooze_active(until)}

    def snooze_app(self, app_name, until=None):
        """Reload the committed end time; acknowledgements may arrive after restart."""
        name = PureWindowsPath(str(app_name)).name.casefold()
        lookup = getattr(getattr(self.chat, "store", None), "get_app_snooze", None)
        if callable(lookup):
            try:
                until = lookup(name)
            except Exception:
                self._record_persistence_warning("暂时无法核对应用静音记录。")
        if self._snooze_active(until):
            self._app_snoozes[name] = until
            self.deduplicator.discard_reminder()
        else:
            self._app_snoozes.pop(name, None)
        self.adaptive_state_changed.emit(self.adaptive_snapshot())
        return name in self._app_snoozes

    def _is_app_quiet(self, name):
        if self.source_kind != "screen":
            return False
        name = PureWindowsPath(str(name)).name.casefold()
        lookup = getattr(getattr(self.chat, "store", None), "get_app_snooze", None)
        try:
            until = lookup(name) if callable(lookup) else self._app_snoozes.get(name)
        except Exception:
            self._record_persistence_warning("无法核对应用静音状态，已暂停主动提醒。")
            return True
        return self._snooze_active(until)

    def clear_app_snooze(self, app_name):
        store = getattr(self.chat, "store", None)
        try:
            store.clear_app_snooze(app_name)
            self.snooze_app(app_name)
            return True
        except Exception:
            self._set_status("暂时无法解除应用静音，请重试。")
            return False

    def apply_persisted_preference(self, row):
        if self._closed or not isinstance(row, dict):
            return
        fields = InteractionPreference.__dataclass_fields__
        preference = InteractionPreference(**{key: row[key] for key in fields if key in row})
        self._preferences[(preference.app_category, preference.event_kind)] = preference
        self.adaptive_state_changed.emit(self.adaptive_snapshot())
        self._publish_runtime()

    def reset_single_preference(self, category, kind):
        try:
            self.chat.store.delete_interaction_preference(category, kind)
        except Exception:
            self._set_status("这类偏好尚未恢复，请重试。")
            return False
        self._preference_revision += 1
        self._preferences.pop((category, kind), None)
        self.adaptive_state_changed.emit(self.adaptive_snapshot())
        self._publish_runtime()
        return True

    def _record_visual_signal(self, message_id, outcome, conversation_id):
        recorder = getattr(getattr(self.chat, "store", None), "record_visual_signal", None)
        if callable(recorder):
            try:
                return recorder(message_id, outcome, conversation_id=conversation_id)
            except Exception:
                # The separate receipt can fail after a real display. Do not retry
                # the bubble or undo the actual speech charge in that case.
                self._set_status("本次气泡状态未能写入本地记录。")
        return False

    def record_user_feedback(self, message_id: str, feedback_type: str, *,
                             conversation_id=None, app_category: str = "", event_kind: str = "",
                             from_history: bool = False) -> dict | None:
        # A deliberate local choice in an open archive remains available
        # during a pause. Ignore late bubble signals from the previous grant.
        if (self._closed or (self.paused and not from_history)
                or not isinstance(message_id, str) or not message_id or not isinstance(feedback_type, str)):
            return None
        if feedback_type in WEAK_FEEDBACK:
            self._record_visual_signal(message_id, feedback_type, conversation_id)
            return None
        if (self.source_kind != "screen" or feedback_type not in {"mute_similar", "dismiss"}
                or message_id in self._feedback_recorded):
            return None
        store = getattr(self.chat, "store", None)
        if store is not None:
            try:
                row = store.record_message_feedback(message_id, feedback_type, conversation_id=conversation_id)
            except Exception:
                self._set_status("本次提醒反馈未能保存。")
                return None
            if not row:
                return None
            updated = InteractionPreference(**row)
        else:
            # Archive-free hosts must supply the original event or have its
            # saved mapping. The currently active window cannot identify it.
            app_category, event_kind = self._message_context_map.get(message_id, (app_category, event_kind))
            if app_category not in APP_CATEGORY_LABELS or not isinstance(event_kind, str) or not event_kind.strip():
                return None
            updated = update_preference(self._preferences.get((app_category, event_kind)), app_category,
                                        event_kind, feedback_type, updated_at=datetime.now(timezone.utc).isoformat())
        self._feedback_recorded[message_id] = None
        if len(self._feedback_recorded) > 256:
            self._feedback_recorded.popitem(last=False)
        self._preferences[(updated.app_category, updated.event_kind)] = updated
        self.adaptive_state_changed.emit(self.adaptive_snapshot())
        self._publish_runtime()
        return updated.to_dict()

    def reset_adaptive_preferences(self) -> bool:
        if self._closed or self.source_kind != "screen":
            return False
        resetter = getattr(getattr(self.chat, "store", None), "reset_interaction_preferences", None)
        if callable(resetter):
            try:
                resetter()
            except Exception:
                self._set_status("提醒偏好未能重置，请重试。")
                return False
        self._preferences.clear()
        self._preference_revision += 1
        self._feedback_recorded.clear()
        self._last_decision_detail = None
        self.adaptive_state_changed.emit(self.adaptive_snapshot())
        self._publish_runtime()
        return True

    def runtime_snapshot(self):
        now = self._clock()
        quota = self.agent.quota_snapshot(now, self.settings, cooldown_multiplier=self._current_cooldown_multiplier())
        remaining = self._timer.remainingTime()
        snapshot = {"enabled": self.settings.enabled, "allowRemote": self.remote_authorized,
                    "presenting": self.presenting, "serviceOrigin": self.remote_origin(),
                    "paused": self.paused, "busy": self.busy, "status": self.status, **quota,
                    "analysisError": self._analysis_error,
                    "permissionSaveFailed": self._permission_save_failed,
                    "persistenceWarning": self._persistence_warning,
                    "nextObservationSeconds": max(0, math.ceil(remaining / 1000)) if remaining >= 0 else None,
                    "nextAnalysisSeconds": math.ceil(max(0, self.settings.analysis_interval_seconds -
                                                        (now - self._last_analysis_at)))
                        if self._last_analysis_at is not None else 0,
                    "previewAgeSeconds": max(0, int(now - self._preview_at)) if self._preview_at is not None else None,
                    "previewObservedAt": self._preview_wall_time,
                    "lastAnalysisAgeSeconds": max(0, int(now - self._last_successful_analysis_at))
                        if self._last_successful_analysis_at is not None else None}
        if self.source_kind == "screen":
            snapshot["adaptive"] = self.adaptive_snapshot()
        return snapshot

    def _publish_runtime(self):
        if not self._closed:
            # The timer may expire a reminder. It cannot cause analysis or delivery.
            self.deduplicator.pending_reminder(self._clock())
            self.runtime_changed.emit(self.runtime_snapshot())

    def _conversation_changed(self):
        current = getattr(self.chat, "current_conversation_id", None)
        if self._closed or self._conversation_id == current:
            return
        self._conversation_id = current
        self.deduplicator.discard_reminder()
        self.episodic_buffer.clear()
        self._last_replay = None
        if self.busy:
            self._cancel_analysis()
            self._set_status("会话已切换，已取消尚未展示的画面提醒。")

    def _conversation_invalidated(self, conversation_id):
        if conversation_id == self._conversation_id:
            self.deduplicator.discard_reminder()
            self.episodic_buffer.clear()
        if ((self._pending and self._pending[5] == conversation_id)
                or (self._comment_commit and self._comment_commit.conversation_id == conversation_id)):
            self._cancel_analysis()
            self._set_status("关联会话正在清空或删除，已取消这次画面分析。")

    def _chat_busy(self, busy):
        if busy:
            self._last_user_chat_at = self._clock()
            self._chat_revision += 1
        self.status_changed.emit(self.status)

    def _set_status(self, message):
        if self.source_kind == "camera":
            message = (message.replace("屏幕", "摄像头").replace("前台窗口", "摄像头画面")
                       .replace("低分辨率前台画面", "低分辨率摄像头画面"))
        self.status = message
        self.status_changed.emit(message)
        self._publish_runtime()

    def _append_runtime_event(self, reason, status):
        row = {"时间": datetime.now().astimezone().isoformat(timespec="seconds"),
               "来源": self.source_label, "动作": "quiet", "原因": reason, "状态": status}
        self.history = (self.history + [row])[-30:]
        self.history_changed.emit([dict(item) for item in self.history])

    def _record_analysis_error(self, message):
        message = str(message)
        if message != self._analysis_error:
            self._append_runtime_event("analysis_failed", message)
        self._analysis_error = message

    def _clear_analysis_error(self):
        if self._analysis_error:
            self._analysis_error = ""
            self._append_runtime_event("analysis_recovered", "已成功取得有效识别结果；上次识别错误已解除。")

    def _record_persistence_warning(self, message, *, permission_failed=False):
        if message != self._persistence_warning:
            self._append_runtime_event("permission_save_failed", message)
        self._persistence_warning = message
        self._permission_save_failed = self._permission_save_failed or permission_failed

    def _clear_persistence_warning(self):
        self._persistence_warning = ""
        self._permission_save_failed = False

    def _set_preview(self, image):
        self.preview = QImage(image)
        self.preview_changed.emit(QImage(self.preview))

    def _clear_observation(self, reason=""):
        # A private/unknown foreground must also evict the previous safe image,
        # so reopening AURA cannot accidentally redisplay an earlier title.
        self.deduplicator.discard_reminder()
        self._last_valid_details = {}
        self.detector.reset()
        self._last_replay = None
        self._last_change = None
        self._last_decision_detail = None
        self._last_decision_reason = ""
        if self.source_kind == "screen":
            self.adaptive_state_changed.emit(self.adaptive_snapshot())
        self._last_observation = None
        self._preview_at = None
        self._preview_wall_time = ""
        self.details = {"reason": reason} if reason else {}
        self.details_changed.emit(dict(self.details))
        self._set_preview(QImage())

    def _show_previous_observation(self, reason):
        self.deduplicator.discard_reminder()
        self.details = dict(self._last_valid_details)
        self.details["preview_retained"] = not self.preview.isNull()
        self.details["status"] = (
            "上次有效观察（当前前台为鲸伴，已跳过）"
            if not self.preview.isNull() else "当前前台为鲸伴，已跳过；尚无外部窗口预览"
        )
        self.details["reason"] = reason
        self.details_changed.emit(dict(self.details))
        self.preview_changed.emit(QImage(self.preview))
        self._set_status(reason + (" 正在显示上次有效观察；本次观察未截图、未外发。"
                                  if not self.preview.isNull() else " 请先切换到要观察的应用。"))

    def _apply_timer(self):
        self._timer.setInterval(self.settings.observation_interval_seconds * 1000)
        if self.paused:
            self._timer.stop()
            self._set_status("演示中，已暂停本地观察、远程分析和主动提醒。" if self.presenting else
                             "屏幕感知已暂停，不采集、不发起分析。可在设置中恢复，原配置保留。")
        elif self.settings.enabled and not self._closed:
            self._timer.start()
            self._set_status("本地观察已启用，等待下一次定时观察。" + (
                "远程分析已允许。" if self.remote_authorized else
                "当前接收服务尚未授权，仅本地观察。" if self.settings.allow_remote else "远程发送关闭。"))
        else:
            self._timer.stop()
            self._set_status("屏幕感知已关闭；未截图、未外发。")

    @property
    def paused(self):
        return self._paused or self.presenting

    def set_paused(self, paused):
        """A runtime privacy switch; consent and saved preferences stay explicit."""
        if self._closed or self.presenting or self._paused == bool(paused):
            return
        self._paused = bool(paused)
        self._apply_pause()

    def set_presentation_mode(self, enabled: bool):
        """Keep each source's independent pause underneath the common privacy switch."""
        if self._closed or not isinstance(enabled, bool) or self.presenting == enabled:
            return
        controllers = (self, getattr(self, "other_visual_controller", None))
        active = [c for c in controllers if c is not None and not c._closed]
        # Block both sources before handling any signals or device callbacks.
        for controller in active:
            controller.presenting = enabled
        for controller in active:
            controller._apply_pause()
            controller.presentation_changed.emit(enabled)

    def _apply_pause(self):
        self.cancel_local_observation()
        self._cancel_analysis()
        self._dismiss_visual_bubble()
        if not self.paused:
            # A failed revocation must never be undone by an older on-disk grant.
            try:
                saved = self._settings_loader()
                saved.validate()
                checked = replace(saved, enabled=saved.enabled and self.settings.enabled,
                                  allow_remote=(saved.allow_remote and self.settings.allow_remote
                                                and saved.remote_origin == self.settings.remote_origin))
            except Exception:
                checked = replace(self.settings, enabled=False, allow_remote=False)
                self._record_persistence_warning("无法重新核对观察授权，已停止采集。", permission_failed=True)
            if checked != self.settings:
                self._apply_runtime_settings(checked)
                self.paused_changed.emit(self.paused)
                return
        self._clear_observation()
        self._apply_timer()
        self.paused_changed.emit(self.paused)

    def _cancel_analysis(self):
        self._context_revoked.set()
        self._context_revoked = threading.Event()
        self._request_id += 1
        self.deduplicator.discard_reminder()
        worker = self._worker
        self._worker = None
        self._pending = None
        self._pending_change = None
        self._pending_scope = None
        self._saving_comment = None
        if self._comment_commit:
            self._comment_commit.row.update({"动作": "quiet", "原因": "cancelled",
                                             "状态": "已取消展示，未消耗发言次数"})
            self._last_decision_reason = "cancelled"
        self._comment_commit = None
        self.busy = False
        if worker is not None:
            worker.cancelled.set()
            try:
                worker.analyzer.shutdown()
            except Exception:
                # Logical cancellation is already effective. A transport's
                # cleanup failure must never prevent permission revocation.
                pass

    def _apply_runtime_settings(self, settings):
        self.cancel_local_observation()
        self._cancel_analysis()
        if not settings.enabled or not settings.allow_remote:
            self._dismiss_visual_bubble()
        if self.source_kind == "screen" and (
                settings.selected_window_only != self.settings.selected_window_only or
                (self.settings.enabled and not settings.enabled) or
                (self.settings.allow_remote and not settings.allow_remote)):
            self._clear_prompt_context()
        self.settings = settings
        if not settings.selected_window_only and hasattr(self.observer, "select_window"):
            self.observer.select_window(None)
        self.detector.threshold = settings.change_threshold
        self.detector.reset()
        self._clear_observation()
        self.settings_changed.emit(settings)
        self._apply_timer()

    def _clear_prompt_context(self):
        self.episodic_buffer.clear()
        self.interruptibility.reset()
        self._last_assessment = None
        self.deduplicator.reset()
        self.history = []
        self.history_changed.emit([])

    def revoke_permissions(self, *, local=False, remote=False) -> bool:
        """Deny first, then persist; a failed disk write cannot retain consent."""
        if self._closed or not (local or remote):
            return False
        denied = replace(
            self.settings,
            enabled=False if local else self.settings.enabled,
            allow_remote=False if remote else self.settings.allow_remote,
            remote_origin="" if remote else self.settings.remote_origin,
        )
        self._apply_runtime_settings(denied)
        scope = "本地观察" if local else "远程发送"
        try:
            self._settings_saver(denied)
        except Exception:
            message = (
                f"{scope}已立即关闭，后续请求已停止、晚到结果已禁用。"
                "关闭状态未能保存；本次运行保持关闭，下次启动请先检查权限。"
            )
            self._record_persistence_warning(message, permission_failed=True)
            self._set_status(message)
            return False
        self._clear_persistence_warning()
        self._set_status(f"{scope}已立即关闭，后续请求已停止、晚到结果已禁用；关闭状态已保存。")
        return True

    def update_settings(self, settings) -> bool:
        self.cancel_local_observation()
        if self._closed:
            return False
        try:
            settings.validate()
            if settings.allow_remote and not self.settings.allow_remote and not settings.remote_origin:
                settings = replace(settings, remote_origin=self.remote_origin())
                settings.validate()
        except (ValueError, SettingsError, OSError):
            self._set_status("感知参数未保存，请检查范围和本地配置权限。")
            return False
        revoke_local = self.settings.enabled and not settings.enabled
        revoke_remote = self.settings.allow_remote and not settings.allow_remote
        if revoke_local or revoke_remote:
            self._apply_runtime_settings(replace(
                self.settings,
                enabled=False if revoke_local else self.settings.enabled,
                allow_remote=False if revoke_remote else self.settings.allow_remote,
            ))
        if settings.allow_remote and (not self.settings.allow_remote
                                      or settings.remote_origin != self.settings.remote_origin):
            if not settings.remote_origin or settings.approved_service != self.remote_origin():
                self._set_status("接收服务已变化，请核对地址并重新允许发送。")
                return False
        try:
            self._settings_saver(settings)
        except Exception:
            message = (
                "感知参数未保存；权限撤销已立即生效，本次运行保持关闭，下次启动请先检查权限。"
                if revoke_local or revoke_remote else "感知参数未保存，请检查范围和本地配置权限。"
            )
            if self._permission_save_failed and not (revoke_local or revoke_remote):
                message = self._persistence_warning
            self._record_persistence_warning(message, permission_failed=bool(revoke_local or revoke_remote))
            self._set_status(message)
            return False
        self._clear_persistence_warning()
        self._apply_runtime_settings(settings)
        return True

    def begin_local_observation(self) -> bool:
        """Reserve a preview-only observation ahead of a UI countdown.

        The automatic timer keeps its cadence, but poll() cannot capture or
        start analysis until the reservation is completed or cancelled.
        Existing analysis workers are never interrupted by this reservation.
        """
        if self._closed or self.paused or not self.settings.enabled:
            self._set_status("请先启用本地观察并保存参数。")
            return False
        if self.busy:
            self._set_status("屏幕分析正在进行，请等待完成后再启动本地观察。")
            return False
        if self._local_observation_pending:
            return False
        self._local_observation_pending = True
        self._set_status("已预约本地观察，请切换到目标应用；倒计时期间暂停自动观察，不调用 API。")
        return True

    def cancel_local_observation(self) -> None:
        """Release only the preview reservation; leave API budgets unchanged."""
        self._local_observation_pending = False

    def observe_now(self) -> bool:
        """Explicit preview only. This button never makes a network request."""
        self.cancel_local_observation()
        return self._observe(allow_analysis=False)

    def poll(self) -> bool:
        if self._local_observation_pending:
            return False
        return self._observe(allow_analysis=True)

    @property
    def comment_available(self) -> bool:
        """Cheap UI availability check; request-time privacy is checked separately."""
        return bool(
            not self._closed and not self.paused and self.settings.enabled and self.remote_authorized
            and not self.busy and not self.chat.busy and not self._local_observation_pending
            and self._last_observation is not None and not self.preview.isNull()
            and self.pet_controller.pet.animation.state != AnimationState.DRAGGING
        )

    def _manual_context_allowed(self, observation) -> bool:
        # Explicitly commenting the last safe preview is allowed while viewing
        # AURA. Other foreground changes still invalidate that preview.
        code = self.observer.current_blocked_code(self.settings)
        return code == "own_window" or (
            not code and self.observer.is_current(observation, self.settings)
        )

    def comment_current_preview(self) -> bool:
        """User-requested API comment, without taking another screenshot.

        Automatic significance, deduplication and speech quotas do not apply to
        this explicit request. Their counters are preserved, not reset.
        """
        if self.settings.allow_remote and not self.remote_authorized:
            self._set_status("接收服务已变化或缺少有效授权，请核对地址并重新允许发送。")
            return False
        if not self.comment_available:
            self._set_status("暂不能评论：需要启用并保存观察和远程发送、取得安全预览，并等待当前操作完成。")
            return False
        observation = self._last_observation
        if not self._manual_context_allowed(observation):
            reason = "前台窗口已变化或触发隐私规则，请重新取得安全预览后再评论。"
            self._clear_observation(reason)
            self._set_status(reason)
            return False
        app_id = f"{observation.info.process_name}:{observation.info.hwnd}"
        change = self._last_change or self.detector.evaluate(
            observation.image, app_id, window_title=observation.info.title, now=self._clock(),
        )
        return self._start_analysis(
            observation, app_id, change.fingerprint, requested_comment=True, change=change,
        )

    def _observe(self, allow_analysis):
        if self._closed or self.paused or not self.settings.enabled:
            return False
        if self.busy:
            self._set_status("屏幕分析进行中，跳过重叠观察。")
            return False
        choose = getattr(self.observer, "choose_for_local_preview", None)
        if not allow_analysis and self.settings.selected_window_only and callable(choose):
            previous_window = self.observer.selected_window
            observation = choose(self.settings)
            if previous_window != self.observer.selected_window:
                self._clear_prompt_context()
                self._clear_observation()
        else:
            observation = self.observer.observe(self.settings)
        if observation.blocked_reason or observation.image is None:
            reason = observation.blocked_reason or "没有可用画面。"
            if getattr(observation, "blocked_code", "") == "own_window":
                # Looking at the debug panel is not a new screen context.
                # Keep the accepted detector baseline and the safe preview.
                self._show_previous_observation(reason)
                return False
            self._clear_observation(reason)
            self._set_status(reason)
            return False
        app_id = f"{observation.info.process_name}:{observation.info.hwnd}"
        now_obs = self._clock()
        if self.deduplicator.enter_scope(self._observation_identity(observation)):
            self._last_decision_reason = ""
        self.deduplicator.pending_reminder(now_obs)
        change = self.detector.evaluate(
            observation.image, app_id, window_title=observation.info.title, now=now_obs,
            allow_persistent_local=(self.source_kind == "screen" and
                                    classify_app_category(observation.info.process_name, observation.info.title) != "media"),
        )
        self._last_change = change
        layer_labels = {
            "metadata": "元数据语义门",
            "spatial_grid": "4×4 空间网格",
            "perceptual_hash": "dHash 感知哈希",
        }
        self.details = {"process_name": observation.info.process_name, "title": observation.info.title,
                        "change_score": round(change.score, 4), "reason": change.reason,
                        "预筛选层级": layer_labels.get(change.funnel_layer, change.funnel_layer),
                        "image_size": f"{observation.image.width()} × {observation.image.height()}",
                        "空闲秒数": round(observation.info.idle_seconds, 1)}
        if change.total_cells > 0:
            self.details["活跃网格"] = f"{change.active_cells}/{change.total_cells}"
        if change.dhash:
            dhash_text = change.dhash
            if change.dhash_distance is not None:
                dhash_text += f"（汉明距 {change.dhash_distance}）"
            self.details["感知哈希"] = dhash_text
        self._preview_at = now_obs
        self._preview_wall_time = datetime.now().astimezone().isoformat(timespec="seconds")
        self.details["observed_at"] = self._preview_wall_time
        if getattr(observation, "capture_method", ""):
            self.details["截图方式"] = observation.capture_method
        if self.source_kind == "screen":
            app_cat, switches, dwell = self.interruptibility.observe_window(
                app_id, observation.info.process_name, observation.info.title, now_obs,
            )
            assessment = self.interruptibility.estimate(
                app_category=app_cat,
                switch_count_2m=switches,
                dwell_seconds=dwell,
                idle_seconds=observation.info.idle_seconds,
                now=now_obs,
                camera_cue=self._dual_modal_cue(),
            )
            self._last_assessment = assessment
            self.details["应用类别"] = APP_CATEGORY_LABELS.get(app_cat, app_cat)
            self.details["可打扰评分"] = round(assessment.score, 3)
            self.adaptive_state_changed.emit(self.adaptive_snapshot())
        self._last_valid_details = dict(self.details)
        self._last_observation = observation
        self.details_changed.emit(dict(self.details))
        self._set_preview(observation.image)
        if not allow_analysis or not self.remote_authorized:
            self._set_status("本地观察完成；没有调用 API。")
            # Keep cumulative reference until remote becomes allowed; changing
            # consent resets it anyway. Local observations compare with a baseline.
            if not self.remote_authorized:
                self.deduplicator.discard_reminder()
                if change.changed:
                    self.detector.accept(
                        observation.image, app_id, window_title=observation.info.title, now=now_obs,
                    )
            return True
        if self._is_app_quiet(observation.info.process_name):
            self.deduplicator.discard_reminder()
            self._set_status("此应用在静音时段内，本次只做本地预览。")
            return True
        now = self._clock()
        self._funnel_stats["evaluated"] += 1
        if not change.changed:
            if change.reason == "localized_motion":
                self._funnel_stats["filtered_localized"] += 1
                msg = "仅局部区块微动（4×4 网格过滤），未调用 API。"
            elif change.reason == "perceptual_similar":
                self._funnel_stats["filtered_perceptual"] += 1
                msg = "画面结构与基准近似（dHash 过滤），未调用 API。"
            else:
                self._funnel_stats["filtered_stable"] += 1
                msg = "画面基本静止，未调用 API。"
            if self.source_kind == "screen":
                self.adaptive_state_changed.emit(self.adaptive_snapshot())
            self._set_status(msg)
            return True
        if self.chat.busy:
            self._funnel_stats["evaluated"] = max(0, self._funnel_stats["evaluated"] - 1)
            self._set_status("用户正在聊天，暂不发起屏幕分析。")
            return True
        if self._last_analysis_at is not None and now - self._last_analysis_at < self.settings.analysis_interval_seconds:
            self._funnel_stats["evaluated"] = max(0, self._funnel_stats["evaluated"] - 1)
            self._set_status("画面有变化；尚在模型请求间隔内，未调用 API。")
            return True
        dedup_scope = f"{app_id.strip().casefold()}|{change.normalized_title}"
        if self.deduplicator.is_duplicate("frame:" + change.fingerprint, now):
            self.detector.accept(
                observation.image, app_id, window_title=observation.info.title, now=now,
            )
            self._funnel_stats["filtered_exact_dedup"] += 1
            if self.source_kind == "screen":
                self.adaptive_state_changed.emit(self.adaptive_snapshot())
            self._set_status("近期已分析过这个画面，未重复调用 API。")
            return True
        if (change.dhash_usable and change.reason not in {"title_changed", "persistent_local_change"}
                and self.deduplicator.is_similar_frame(dedup_scope, change.dhash_int, change.mean_rgb, now)):
            self.detector.accept(
                observation.image, app_id, window_title=observation.info.title, now=now,
            )
            self._funnel_stats["filtered_perceptual"] += 1
            if self.source_kind == "screen":
                self.adaptive_state_changed.emit(self.adaptive_snapshot())
            self._set_status("近期已有近似画面（dHash 感知去重），未重复调用 API。")
            return True
        if not self._start_analysis(observation, app_id, change.fingerprint, change=change):
            self._funnel_stats["evaluated"] = max(0, self._funnel_stats["evaluated"] - 1)
            return True
        self._funnel_stats["passed_to_vlm"] += 1
        if self.source_kind == "screen":
            self.adaptive_state_changed.emit(self.adaptive_snapshot())
        return True

    def _observation_identity(self, observation):
        info = observation.info
        # Until there is a specific task ID, the authorized window and its
        # stable document title distinguish tasks within the current session.
        task = getattr(self.chat, "current_task_id", None) or normalize_window_title(info.title)
        return self.deduplicator.identity(
            self.source_kind, self.remote_origin(), getattr(self.chat, "current_conversation_id", None),
            info.hwnd, info.pid, info.process_name.casefold(), task)

    def _request_scope(self, observation, manual):
        identity = self._observation_identity(observation)
        self.deduplicator.enter_scope(identity)
        now = self._clock()
        if manual or self.source_kind != "screen":
            self.deduplicator.discard_reminder()
            return _RequestScope(identity, now, math.inf)
        reminder = self.deduplicator.pending_reminder(now)
        if reminder:
            return _RequestScope(identity, now, reminder.expires_at, reminder.association)
        return _RequestScope(identity, now, now + REMINDER_LIFETIME)

    def _current_pause(self, observation):
        if not is_input_pause(observation.info.idle_seconds):
            return False
        check = getattr(self.observer, "is_current_pause", self.observer.is_current)
        return check(observation, self.settings)

    def _has_new_evidence(self, event, reminder, change, now):
        progress = event.progress
        if progress in ("editing", "unchanged", "resolved"):
            return False
        if progress == "retry_failed":
            return reminder is not None and (change is None or change.reason != "title_changed")
        rows = getattr(change, "row_change", "")
        if reminder is not None:
            # Only an omitted field permits this fallback. An explicit
            # unknown, even on a repeated block, is still inconclusive.
            return not progress and event.kind == "error" and rows == "appended_repeat"
        if progress in ("", "unknown"):
            if event.kind == "error" and rows == "scroll":
                return False  # A reworded summary may have changed the key.
            # Expiry cannot turn an uninterrupted old episode into a first
            # failure. No reminder is restored and no display TTL is spent.
            if self._last_decision_reason in {"user_busy", "cooldown", "no_new_evidence", "resolved"}:
                return not self.episodic_buffer.continues_event(event.event_key, event.kind, now)
        return True

    def _delivery_current(self, request_id, scope, conversation_id):
        if (request_id != self._request_id or self._closed or self.paused
                or not self.settings.enabled or not self.remote_authorized or not scope.current(self._clock())
                or getattr(self.chat, "current_conversation_id", None) != conversation_id):
            return False
        return not self._comment_commit or self._commit_current(self._comment_commit)

    def _commit_current(self, commit):
        if (not commit.scope.current(self._clock())
                or self._observation_identity(commit.observation) != commit.scope.identity
                or getattr(self.chat, "current_conversation_id", None) != commit.conversation_id):
            return False
        if commit.manual:
            return self._manual_context_allowed(commit.observation)
        if self._is_app_quiet(commit.observation.info.process_name):
            return False
        if commit.require_pause:
            return self._current_pause(commit.observation)
        return self.observer.is_current(commit.observation, self.settings)

    def _start_analysis(self, observation, app_id, fingerprint, requested_comment=False, *, change=None):
        if self._closed or self.paused or self.busy or not self.settings.enabled:
            return False
        if not self.remote_authorized:
            self._set_status("接收服务已变化或缺少有效授权，请核对地址并重新允许发送。")
            return False
        other = getattr(self, "other_visual_controller", None)
        if other is not None and other.busy:
            self._set_status("另一视觉识别正在进行，请稍后再试。")
            return False
        try:
            api_settings = self._store.load_api_settings()
            api_settings.validate(require_model=True)
            if service_identity(api_settings.base_url) != self.settings.approved_service:
                self._set_status("接收服务已变化，本次未发送画面。")
                return False
            key = self._store.get_api_key()
            if not key:
                raise SettingsError("请先在 API 设置中保存密钥。")
            loader = getattr(self._store, "load_character_card", None)
            character_card = loader() if callable(loader) else None
            if character_card is not None and not isinstance(character_card, CharacterCard):
                raise SettingsError("角色资料无效，请重新选择角色后再试。")
        except (SettingsError, CredentialsError) as exc:
            message = str(exc)
            self._record_analysis_error(message)
            self._set_status("仅本地观察：" + message)
            return False
        self._request_id += 1
        self._pending_scope = self._request_scope(observation, requested_comment)
        episodic_ctx = self.episodic_buffer.prompt_context(self._clock()) if self.source_kind == "screen" else ""
        worker = _AnalysisWorker(
            self._request_id, self._analyzer_factory(), observation, api_settings, key,
            commentary_mode=self.settings.commentary_mode, requested_comment=requested_comment,
            **({"character_card": character_card} if character_card is not None else {}),
            **({"episodic_context": episodic_ctx} if episodic_ctx else {}),
        )
        worker.signals.finished.connect(self._finished)
        self._worker = worker
        owner = getattr(self.pet_controller, "pet", None)
        self._visibility_revision = (getattr(owner, "visibility_revision", 0)
                                     if getattr(owner, "isVisible", lambda: True)() else -1)
        self._pending = (observation, app_id, fingerprint, requested_comment, self._chat_revision,
                         getattr(self.chat, "current_conversation_id", None),
                         self._preview_wall_time or datetime.now(timezone.utc).isoformat())
        self._pending_change = change
        self._last_analysis_at = self._clock()  # Failures are rate-limited as well.
        self.busy = True
        self._set_status("正在请求评论最近一次安全预览；桌宠仍可操作。" if requested_comment
                         else "正在异步分析低分辨率前台画面；桌宠仍可操作。")
        QThreadPool.globalInstance().start(worker)
        return True

    @Slot(int, object, str)
    def _finished(self, request_id, event, error):
        if self._closed or self.paused or request_id != self._request_id:
            return
        pending = self._pending
        pending_change = self._pending_change
        scope, self._pending_scope = self._pending_scope, None
        self._worker = None
        self._pending = None
        self._pending_change = None
        self.busy = False
        if not pending:
            return
        observation, app_id, fingerprint, requested_comment, chat_revision, conversation_id, observed_at = pending
        if not self.settings.enabled or not self.remote_authorized:
            self.deduplicator.discard_reminder()
            return
        scope = scope or self._request_scope(observation, requested_comment)
        if (conversation_id != getattr(self.chat, "current_conversation_id", None)
                or scope.identity != self._observation_identity(observation)):
            self.deduplicator.discard_reminder()
            self._set_status("窗口、会话或服务已变化，丢弃晚到结果。")
            return
        if not requested_comment and self._is_app_quiet(observation.info.process_name):
            self.deduplicator.discard_reminder()
            self._set_status("此应用已静音，本次分析不再触发提醒。")
            return
        context_allowed = (self._manual_context_allowed(observation) if requested_comment
                           else self.observer.is_current(observation, self.settings))
        if not context_allowed:
            current_code = getattr(self.observer, "current_blocked_code", lambda settings: "")(self.settings)
            if current_code == "own_window" and not requested_comment:
                # Keep the successful analysis as a handled frame without
                # playing a stale action while the user is inspecting AURA.
                if not error and isinstance(event, ContextEvent) and event.valid:
                    now_late = self._clock()
                    self.detector.accept(
                        observation.image, app_id, window_title=observation.info.title, now=now_late,
                    )
                    self.deduplicator.remember("frame:" + fingerprint, now_late)
                    if pending_change is not None and pending_change.dhash_usable:
                        frame_scope = f"{app_id.strip().casefold()}|{pending_change.normalized_title}"
                        self.deduplicator.remember_frame(
                            frame_scope, pending_change.dhash_int, pending_change.mean_rgb, now_late,
                        )
                reason = "当前前台为鲸伴，跳过观察；晚到分析未触发动作。"
                if error:
                    self._record_analysis_error(error)
                    reason = "屏幕分析未完成：" + error + " " + reason
                self._show_previous_observation(reason)
            else:
                reason = "当前窗口已变化或触发隐私规则，丢弃晚到结果。"
                self._clear_observation(reason)
                self._set_status(reason)
            return
        if error:
            self._record_analysis_error(error)
            self._set_status("屏幕分析未完成：" + error)
            return
        if not isinstance(event, ContextEvent) or not event.valid:
            message = "未得到有效的结构化情境，请检查模型是否支持图片与结构化输出后重试。"
            self._record_analysis_error(message)
            self._set_status(message)
            return
        self._clear_analysis_error()
        now = self._clock()
        if not requested_comment and self.deduplicator.is_duplicate("frame:" + fingerprint, now):
            self._set_status("画面已经处理，未发现新的进展。")
            return
        self._last_successful_analysis_at = now
        self.detector.accept(
            observation.image, app_id, window_title=observation.info.title, now=now,
        )
        self.deduplicator.remember("frame:" + fingerprint, now)
        if pending_change is not None and pending_change.dhash_usable:
            frame_scope = f"{app_id.strip().casefold()}|{pending_change.normalized_title}"
            self.deduplicator.remember_frame(
                frame_scope, pending_change.dhash_int, pending_change.mean_rgb, now,
            )
        # A different, newly analyzed event has its own freshness window.
        if scope.association and scope.association != self.deduplicator.association(event.event_key, event.kind):
            scope = replace(scope, expires_at=scope.started_at + REMINDER_LIFETIME, association="")
        if not scope.current(now):
            self.deduplicator.discard_reminder()
            self._set_status("这次情境已过期，未触发提醒。")
            return
        automatic_screen = self.source_kind == "screen" and not requested_comment
        reminder = (self.deduplicator.match_reminder(event.event_key, event.kind, now)
                    if automatic_screen else None)
        # Compare to the previous episode before recording this result.
        no_progress = automatic_screen and not self._has_new_evidence(event, reminder, pending_change, now)
        if self.source_kind == "camera":
            cue_recorder = getattr(self, "_record_camera_context_cue", None)
            if callable(cue_recorder):
                cue_recorder(event, now)
            app_cat = "other"
            adaptive_ctx = None
            assessment = None
        else:
            app_cat, switches, dwell = self.interruptibility.observe_window(
                app_id, observation.info.process_name, observation.info.title, now,
            )
            assessment = self.interruptibility.estimate(
                app_category=app_cat,
                switch_count_2m=switches,
                dwell_seconds=dwell,
                idle_seconds=observation.info.idle_seconds,
                now=now,
                camera_cue=self._dual_modal_cue(),
            )
            self._last_assessment = assessment
            self.episodic_buffer.record(EpisodicEntry(
                observed_at=observed_at,
                monotonic_at=now,
                process_name=observation.info.process_name,
                app_category=app_cat,
                kind=event.kind,
                summary=event.summary,
                event_key=event.event_key,
            ))
            adaptive_ctx = AdaptiveContext(assessment, self._preference_for(app_cat, event.kind))
        if not requested_comment and self.deduplicator.is_duplicate("event:" + event.event_key, now):
            self.deduplicator.discard_reminder()
            if self.source_kind == "screen":
                self.adaptive_state_changed.emit(self.adaptive_snapshot())
            self._set_status("识别为重复事件，保持安静。")
            return
        dragging = self.pet_controller.pet.animation.state == AnimationState.DRAGGING
        recently_chatting = self._last_user_chat_at is not None and now - self._last_user_chat_at < 60
        progress = event.progress if automatic_screen else ""
        require_pause = reminder is not None or progress == "first_failure"
        if requested_comment:
            suggested = getattr(event, "suggested_action", None)
            if self.chat.busy or dragging or chat_revision != self._chat_revision:
                decision = Decision("quiet", "user_busy")
            elif event.kind == "none" and not event.express:
                decision = Decision("quiet", "no_actionable_event")
            elif event.confidence < MIN_CONFIDENCE:
                decision = Decision("quiet", "low_confidence")
            elif event.express and (event.kind == "none" or not event.reply.strip()):
                decision = Decision("expression", "context_expression")
            elif not event.reply.strip():
                decision = Decision("quiet", "no_reply")
            elif (self.source_kind == "screen" and event.kind in PROPOSAL_KINDS
                  and suggested is not None and event.reply.strip()):
                decision = Decision("propose", "manual_proposal")
            else:
                decision = Decision("speak", "manual_comment")
        elif no_progress:
            decision = Decision("quiet", "resolved" if progress == "resolved" else "no_new_evidence")
            self._last_replay = None
        else:
            decide_kwargs = {"context": adaptive_ctx} if adaptive_ctx is not None else {}
            busy = self.chat.busy or dragging or recently_chatting or chat_revision != self._chat_revision
            if require_pause:
                busy = busy or not self._current_pause(observation)
            if adaptive_ctx is not None and isinstance(self.agent, ProactiveAgent):
                self._last_replay = DecisionReplay(deepcopy(self.agent), event, now, self.settings,
                                                   adaptive_ctx, busy, observation.info.idle_seconds)
            decision = self.agent.decide(
                event, now, self.settings,
                busy=busy,
                idle_seconds=observation.info.idle_seconds,
                **decide_kwargs,
            )
        if automatic_screen:
            if (decision.reason in {"user_busy", "cooldown"} and event.kind not in {"none", "private", "sensitive"}
                    and event.reply.strip() and event.confidence >= MIN_CONFIDENCE):
                self.deduplicator.defer(event.event_key, event.kind, now)
            elif decision.reason != "no_new_evidence":
                self.deduplicator.discard_reminder()
        if self.source_kind == "screen":
            self._last_decision_detail = (None if requested_comment or no_progress
                                          else getattr(self.agent, "last_decision_detail", None))
            self._last_decision_reason = decision.reason
        row = {"时间": datetime.now().astimezone().isoformat(timespec="seconds"),
               "来源": self.source_label, "情境": event.summary, "动作": decision.action, "原因": decision.reason,
               "分类": event.kind, "重要度": event.importance, "置信度": event.confidence}
        if assessment is not None:
            row["应用类别"] = APP_CATEGORY_LABELS.get(assessment.app_category, assessment.app_category)
            row["可打扰度"] = round(assessment.score, 3)
            if self._last_decision_detail is not None:
                row["综合评分"] = f"{self._last_decision_detail.total:.2f}/{self._last_decision_detail.threshold:.2f}"
        saving = False
        if decision.action in ("speak", "propose"):
            if conversation_id and hasattr(self.chat, "record_screen_comment"):
                record_kwargs = {"source_kind": "camera"} if self.source_kind == "camera" else {}
                record_kwargs["delivery_current"] = lambda: self._delivery_current(request_id, scope, conversation_id)
                if adaptive_ctx is not None:
                    record_kwargs["decision_trace"] = make_decision_trace(
                        decision, self._last_decision_detail, event, adaptive_ctx, pending_change, manual=requested_comment)
                suggested = getattr(event, "suggested_action", None)
                if decision.action == "propose" and suggested is not None:
                    record_kwargs["proposal"] = suggested.to_dict()
                try:
                    reference = self.chat.record_screen_comment(
                        conversation_id, event.reply, event_id=str(uuid4()),
                        app_name=observation.info.process_name, context_summary=event.summary,
                        event_type=event.kind, emotion=event.emotion, observed_at=observed_at,
                        **record_kwargs)
                except Exception:
                    reference = None
                if reference:
                    self._saving_comment = reference["message_id"]
                    self._saving_comment_revision = self._chat_revision
                    self._comment_commit = _CommentCommit(
                        decision, event.event_key, requested_comment, row, observation,
                        conversation_id, app_cat, self._visibility_revision, scope, require_pause)
                    self.busy = True
                    saving = True
                    row["动作"] = "saving"
                    row["状态"] = "提案已生成，等待保存" if decision.action == "propose" else "评论已生成，等待保存"
                else:
                    row.update({"动作": "quiet", "原因": "save_failed", "状态": "未能提交保存；未消耗发言次数"})
            else:
                shown = (self._visibility_revision == getattr(self.pet_controller.pet, "visibility_revision", 0)
                         and self.pet_controller.respond(event.reply, event.emotion) is True)
                if shown and not requested_comment:
                    self.agent.record(decision, now)
                    self.deduplicator.remember("event:" + event.event_key, now)
                if not shown:
                    row.update({"动作": "quiet", "原因": "not_displayed", "状态": "未展示，未消耗发言次数"})
        elif decision.action == "motion":
            if callable(getattr(self.pet_controller, "apply_context_expression", None)):
                self.pet_controller.play_motion(event.emotion, source=self.source_kind)
            else:
                self.pet_controller.play_motion(event.emotion)
        elif decision.action == "expression":
            apply_expression = getattr(self.pet_controller, "apply_context_expression", None)
            applied = bool(apply_expression and apply_expression(event.emotion, source=self.source_kind))
            if not applied:
                row.update({"动作": "quiet", "原因": "auto_expression_disabled"})
        if getattr(event, "suggested_action", None) is not None:
            row["建议动作"] = event.suggested_action.title
        if event.reply:
            row["候选评论"] = event.reply
        if row["动作"] in ("speak", "propose"):
            row["鲸鱼娘"] = event.reply
        if self.source_kind == "screen":
            self._last_decision_reason = row["原因"]
        self.history = (self.history + [row])[-30:]
        self.history_changed.emit([dict(item) for item in self.history])
        descriptions = {
            "manual_comment": "已按你的请求发表评论", "companion_event": "已发表评论，陪你看看画面",
            "important_event": "发现重要情境，已发表评论", "proactive_proposal": "发现可协助情境，已发起主动提案",
            "manual_proposal": "已按你的请求分析并生成主动提案", "cooldown": "主动发言冷却中，本次只做动作",
            "hourly_limit": "已达到每小时主动发言上限，本次只做动作",
            "no_actionable_event": "模型未发现适合评论的内容，保持安静",
            "no_reply": "模型未提供评论内容", "low_confidence": "画面识别置信度不足，保持安静",
            "low_importance": "当前模式下内容重要度不足，本次只做动作",
            "low_adaptive_score": "综合可打扰评分未达动态阈值，本次仅作轻交互",
            "user_away": "摄像头检测到暂时离席，暂停打扰",
            "user_busy": "用户正在操作，暂不打扰", "user_idle": "长时间无操作，暂不打扰",
            "resolved": "问题已解决，已取消提醒", "no_new_evidence": "暂无同一任务的新失败证据，保持安静",
            "context_expression": "已按当前语境更新表情，不发表评论",
            "auto_expression_disabled": "自动表情已关闭，保留手动表情",
        }
        if self.source_kind == "screen":
            self.adaptive_state_changed.emit(self.adaptive_snapshot())
        if saving:
            self._set_status("提案已生成，正在保存；尚未显示气泡或消耗发言次数。"
                             if decision.action == "propose"
                             else "评论已生成，正在保存；尚未显示气泡或消耗发言次数。")
        elif row["原因"] == "save_failed":
            self._set_status("屏幕评论未能提交保存；未显示气泡，发言次数与冷却未消耗。")
        else:
            reason = row["原因"]
            description = descriptions.get(reason, "情境分析完成")
            if decision.action == "expression" and row["动作"] == "expression":
                description = "API 已按当前语境选择表情，本次不发表评论"
            self._set_status(f"{description}（{reason}）。")
        self._publish_runtime()

    def _screen_comment_finished(self, reference, error):
        commit = self._comment_commit
        if (self._closed or not commit or not isinstance(reference, dict)
                or reference.get("message_id") != self._saving_comment
                or reference.get("conversation_id") != commit.conversation_id
                or reference.get("source_kind", self.source_kind) != self.source_kind):
            return
        # Consume the matching completion before taking any action that can
        # synchronously emit another signal (the camera shares this channel).
        self._saving_comment = self._comment_commit = None
        self.busy = False
        row = commit.row
        mid = reference["message_id"]
        if not error and self.source_kind == "screen":
            self._message_context_map[mid] = (commit.app_category, row["分类"])
            while len(self._message_context_map) > 64:
                self._message_context_map.popitem(last=False)
        owner = self.pet_controller.pet
        shown = (
            not error and not reference.get("delivery_cancelled") and not self.paused
            and self.settings.enabled and self.remote_authorized and self._commit_current(commit)
            and not self.chat.busy and self._saving_comment_revision == self._chat_revision
            and getattr(owner, "visibility_revision", 0) == commit.visibility_revision
            and owner.animation.state != AnimationState.DRAGGING
            and self.pet_controller.respond(reference["content"], reference["emotion"],
                                            conversation_link=reference) is True
        )
        if error:
            row.update({"动作": "quiet", "原因": "save_failed", "状态": "保存失败，未消耗发言次数"})
            self._set_status("屏幕评论未保存，未显示气泡；发言次数与冷却未消耗：" + error)
        elif shown:
            if not commit.manual:
                now = self._clock()
                self.agent.record(commit.decision, now)
                self.deduplicator.remember("event:" + commit.event_key, now)
            is_proposal = commit.decision.action == "propose"
            row.update({"动作": commit.decision.action, "鲸鱼娘": reference["content"],
                        "状态": "已保存并展示提案" if is_proposal else "已保存并显示"})
            self._set_status(
                "提案已保存。点击气泡查看方案，在聊天卡片中确认范围后继续。"
                if is_proposal else "评论已保存到对应对话；点击气泡可以围绕这次屏幕情境继续聊天。"
            )
            self._record_visual_signal(mid, "displayed", commit.conversation_id)
        else:
            row.update({"动作": "quiet", "原因": "saved_only", "状态": "已保存，未弹气泡或消耗次数"})
            self._set_status("评论已保存在关联会话，未展示气泡。")
        if self.source_kind == "screen":
            self._last_decision_reason = row["原因"]
            self.adaptive_state_changed.emit(self.adaptive_snapshot())
        self.history_changed.emit([dict(item) for item in self.history])
        self._publish_runtime()

    def reset_session(self):
        self.cancel_local_observation()
        self._cancel_analysis()
        self.detector.reset()
        self.deduplicator.reset()
        if self.source_kind == "screen":
            self.episodic_buffer.clear()
            self.interruptibility.reset()
            self._last_assessment = None
            self._last_decision_detail = None
            self._last_change = None
            self._funnel_stats = self._empty_funnel_stats()
            self.adaptive_state_changed.emit(self.adaptive_snapshot())
        # Do not reset speech budgets/rate limits or learned preferences;
        # clearing the UI must not bypass configured limits.
        self.history = []
        self._clear_observation()
        self.history_changed.emit([])
        self._set_status("本次情境和预览已清空；发言及请求冷却继续生效。")

    def shutdown(self):
        if self._closed:
            return
        self._closed = True
        self._runtime_timer.stop()
        self.cancel_local_observation()
        self._timer.stop()
        self._cancel_analysis()
        self.history = []
        self._clear_observation()
        self._set_status("屏幕感知已停止。")
