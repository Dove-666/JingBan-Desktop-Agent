"""Independent frame filters, displayed-event history and a short-lived reminder."""

from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import json
import math
import secrets


REMINDER_LIFETIME = 90.0


@dataclass(frozen=True, slots=True)
class DeferredReminder:
    association: str
    category: str
    created_at: float
    expires_at: float


class EventDeduplicator:
    def __init__(self, max_entries: int = 256, ttl_seconds: float = 600) -> None:
        if isinstance(max_entries, bool) or not isinstance(max_entries, int) or max_entries < 1:
            raise ValueError("事件去重缓存容量必须为正整数。")
        self._validate_seconds(ttl_seconds)
        self.max_entries = max_entries
        self.ttl_seconds = float(ttl_seconds)
        self._events: OrderedDict[str, float] = OrderedDict()
        self._exact_frames: OrderedDict[str, float] = OrderedDict()
        self._frames: OrderedDict[tuple[str, int, tuple[int, int, int]], float] = OrderedDict()
        self._last_now: float | None = None
        self._salt = secrets.token_bytes(16)
        self._scope = ""
        self._reminder: DeferredReminder | None = None

    def identity(self, *parts) -> str:
        """Only the temporary digest survives. Titles and event text stay out of reminders."""
        encoded = json.dumps(parts, separators=(",", ":"), default=str).encode("utf-8")
        return hashlib.blake2s(encoded, key=self._salt, digest_size=16).hexdigest()

    def enter_scope(self, scope: str) -> bool:
        if scope == self._scope:
            return False
        self.discard_reminder()
        self._scope = scope
        return True

    def discard_reminder(self) -> None:
        self._reminder = None

    def association(self, event_key: str, category: str) -> str:
        return self.identity(self._scope, category, event_key)

    def pending_reminder(self, now: float) -> DeferredReminder | None:
        reminder = self._reminder
        if reminder and not reminder.created_at <= now < reminder.expires_at:
            self.discard_reminder()
        return self._reminder

    def match_reminder(self, event_key: str, category: str, now: float) -> DeferredReminder | None:
        reminder = self.pending_reminder(now)
        if reminder and reminder.association != self.association(event_key, category):
            self.discard_reminder()
        return self._reminder

    def defer(self, event_key: str, category: str, now: float) -> None:
        if not self._scope or not event_key or not math.isfinite(now):
            return
        if not self.match_reminder(event_key, category, now):
            self._reminder = DeferredReminder(self.association(event_key, category), category,
                                              now, now + REMINDER_LIFETIME)

    @staticmethod
    def _validate_seconds(value: float) -> None:
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or value <= 0):
            raise ValueError("事件去重有效期必须为正的有限秒数。")

    def _prepare(self, now: float) -> None:
        if (isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(now)):
            raise ValueError("事件时间必须为有限数值。")
        if self._last_now is not None and now < self._last_now:
            self.reset()
        self._last_now = float(now)
        self.pending_reminder(now)

    @staticmethod
    def _expire(cache, now, ttl_seconds):
        for key, recorded_at in list(cache.items()):
            if now - recorded_at >= ttl_seconds:
                del cache[key]

    def _cache_entry(self, key):
        if key.startswith("frame:"):
            return self._exact_frames, key
        return self._events, self.identity(self._scope, key)

    def is_duplicate(self, event_key: str, now: float, ttl_seconds: float | None = None) -> bool:
        ttl = self.ttl_seconds if ttl_seconds is None else ttl_seconds
        self._validate_seconds(ttl)
        self._prepare(now)
        if not isinstance(event_key, str) or not event_key.strip():
            return False
        cache, key = self._cache_entry(event_key)
        self._expire(cache, now, ttl)
        if key not in cache:
            return False
        # A lookup affects LRU eviction, but does not extend the event's TTL.
        cache.move_to_end(key)
        return True

    def remember(self, event_key: str, now: float) -> None:
        self._prepare(now)
        if not isinstance(event_key, str) or not event_key.strip():
            return
        cache, key = self._cache_entry(event_key)
        self._expire(cache, now, self.ttl_seconds)
        cache[key] = float(now)
        cache.move_to_end(key)
        while len(cache) > self.max_entries:
            cache.popitem(last=False)

    def remember_frame(self, scope: str, dhash: int, mean_rgb: tuple[int, int, int], now: float) -> None:
        self._prepare(now)
        self._expire(self._frames, now, self.ttl_seconds)
        clean_scope = str(scope or "").strip().casefold()
        if not clean_scope:
            return
        rgb = (int(mean_rgb[0]), int(mean_rgb[1]), int(mean_rgb[2]))
        key = (self.identity(clean_scope), int(dhash), rgb)
        self._frames[key] = float(now)
        self._frames.move_to_end(key)
        while len(self._frames) > self.max_entries:
            self._frames.popitem(last=False)

    def is_similar_frame(self, scope: str, dhash: int, mean_rgb: tuple[int, int, int], now: float, *,
                         max_distance: int = 5, max_color_diff: int = 24,
                         ttl_seconds: float | None = None) -> bool:
        ttl = self.ttl_seconds if ttl_seconds is None else ttl_seconds
        self._validate_seconds(ttl)
        self._prepare(now)
        self._expire(self._frames, now, ttl)
        clean_scope = str(scope or "").strip().casefold()
        if not clean_scope:
            return False
        rgb = (int(mean_rgb[0]), int(mean_rgb[1]), int(mean_rgb[2]))
        target_hash = int(dhash)
        scope_id = self.identity(clean_scope)
        for key in reversed(list(self._frames.keys())):
            item_scope, item_hash, item_rgb = key
            if item_scope != scope_id:
                continue
            if (item_hash ^ target_hash).bit_count() <= max_distance and max(
                abs(a - b) for a, b in zip(item_rgb, rgb)
            ) <= max_color_diff:
                self._frames.move_to_end(key)
                return True
        return False

    def reset(self) -> None:
        self.discard_reminder()
        self._scope = ""
        self._events.clear()
        self._exact_frames.clear()
        self._frames.clear()
        self._last_now = None
