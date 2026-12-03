"""A bounded, expiring set of events and perceptual frames actually handled."""

from collections import OrderedDict
import math


class EventDeduplicator:
    def __init__(self, max_entries: int = 256, ttl_seconds: float = 600) -> None:
        if isinstance(max_entries, bool) or not isinstance(max_entries, int) or max_entries < 1:
            raise ValueError("事件去重缓存容量必须为正整数。")
        self._validate_seconds(ttl_seconds)
        self.max_entries = max_entries
        self.ttl_seconds = float(ttl_seconds)
        self._events: OrderedDict[str, float] = OrderedDict()
        self._frames: OrderedDict[tuple[str, int, tuple[int, int, int]], float] = OrderedDict()
        self._last_now: float | None = None

    @staticmethod
    def _validate_seconds(value: float) -> None:
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or value <= 0):
            raise ValueError("事件去重有效期必须为正的有限秒数。")

    def _prepare(self, now: float, ttl_seconds: float) -> None:
        if (isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(now)):
            raise ValueError("事件时间必须为有限数值。")
        if self._last_now is not None and now < self._last_now:
            self.reset()
        self._last_now = float(now)
        for key, recorded_at in list(self._events.items()):
            if now - recorded_at >= ttl_seconds:
                del self._events[key]
        for key, recorded_at in list(self._frames.items()):
            if now - recorded_at >= ttl_seconds:
                del self._frames[key]

    def is_duplicate(self, event_key: str, now: float, ttl_seconds: float | None = None) -> bool:
        ttl = self.ttl_seconds if ttl_seconds is None else ttl_seconds
        self._validate_seconds(ttl)
        self._prepare(now, ttl)
        if not isinstance(event_key, str) or not event_key.strip() or event_key not in self._events:
            return False
        # A lookup affects LRU eviction, but does not extend the event's TTL.
        self._events.move_to_end(event_key)
        return True

    def remember(self, event_key: str, now: float) -> None:
        self._prepare(now, self.ttl_seconds)
        if not isinstance(event_key, str) or not event_key.strip():
            return
        self._events[event_key] = float(now)
        self._events.move_to_end(event_key)
        while len(self._events) > self.max_entries:
            self._events.popitem(last=False)

    def remember_frame(self, scope: str, dhash: int, mean_rgb: tuple[int, int, int], now: float) -> None:
        self._prepare(now, self.ttl_seconds)
        clean_scope = str(scope or "").strip().casefold()
        if not clean_scope:
            return
        rgb = (int(mean_rgb[0]), int(mean_rgb[1]), int(mean_rgb[2]))
        key = (clean_scope, int(dhash), rgb)
        self._frames[key] = float(now)
        self._frames.move_to_end(key)
        while len(self._frames) > self.max_entries:
            self._frames.popitem(last=False)

    def is_similar_frame(self, scope: str, dhash: int, mean_rgb: tuple[int, int, int], now: float, *,
                         max_distance: int = 5, max_color_diff: int = 24,
                         ttl_seconds: float | None = None) -> bool:
        ttl = self.ttl_seconds if ttl_seconds is None else ttl_seconds
        self._validate_seconds(ttl)
        self._prepare(now, ttl)
        clean_scope = str(scope or "").strip().casefold()
        if not clean_scope:
            return False
        rgb = (int(mean_rgb[0]), int(mean_rgb[1]), int(mean_rgb[2]))
        target_hash = int(dhash)
        for key in reversed(list(self._frames.keys())):
            item_scope, item_hash, item_rgb = key
            if item_scope != clean_scope:
                continue
            if (item_hash ^ target_hash).bit_count() <= max_distance and max(
                abs(a - b) for a, b in zip(item_rgb, rgb)
            ) <= max_color_diff:
                self._frames.move_to_end(key)
                return True
        return False

    def reset(self) -> None:
        self._events.clear()
        self._frames.clear()
        self._last_now = None
