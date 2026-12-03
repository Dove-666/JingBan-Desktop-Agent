"""Compare tiny in-memory RGB samples with a 3-layer pre-filter funnel; never touches disk."""

from dataclasses import dataclass
import hashlib
import math
import re

from PySide6.QtCore import Qt
from PySide6.QtGui import QImage


_LEADING_DIRTY_RE = re.compile(r"^[\*\u2022\s]+")
_BADGE_COUNT_RE = re.compile(r"(?:^|\s)[\(\[]\s*\d{1,5}\s*[\)\]]")
_TIMESTAMP_RE = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b")
_PERCENT_RE = re.compile(r"\b\d{1,3}%")
_SPACE_RUN_RE = re.compile(r"\s+")


def normalize_window_title(title: str) -> str:
    """Normalize window titles by stripping volatile counters, clocks, and percentages."""
    text = str(title or "").strip()
    if not text:
        return ""
    text = _LEADING_DIRTY_RE.sub("", text)
    text = _BADGE_COUNT_RE.sub(" ", text)
    text = _TIMESTAMP_RE.sub(" ", text)
    text = _PERCENT_RE.sub(" ", text)
    return _SPACE_RUN_RE.sub(" ", text).strip().casefold()


def hamming_distance(a: int, b: int) -> int:
    """Return 64-bit Hamming distance between two perceptual hashes."""
    return (int(a) ^ int(b)).bit_count()


def compute_dhash(image: QImage) -> tuple[int, str, bool]:
    """Compute a 64-bit horizontal gradient difference hash (9x8 grayscale).

    Marks near-uniform frames (`max_luma - min_luma < 12` or degenerate bit patterns)
    as `usable=False` so flat solid frames cannot collide falsely.
    """
    if not isinstance(image, QImage) or image.isNull():
        return 0, "", False
    gray = image.scaled(
        9, 8, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation,
    ).convertToFormat(QImage.Format.Format_Grayscale8)
    raw = bytes(gray.constBits())
    stride = gray.bytesPerLine()
    bits = 0
    min_luma = 255
    max_luma = 0
    for row in range(8):
        offset = row * stride
        line = raw[offset:offset + 9]
        if len(line) < 9:
            return 0, "", False
        for px in line:
            if px < min_luma:
                min_luma = px
            if px > max_luma:
                max_luma = px
        for col in range(8):
            bits = (bits << 1) | (1 if line[col] > line[col + 1] else 0)
    ones = bits.bit_count()
    usable = (max_luma - min_luma) >= 12 and 2 <= ones <= 62
    return bits, f"{bits:016x}", usable


@dataclass(frozen=True)
class ChangeResult:
    changed: bool
    score: float
    reason: str
    fingerprint: str
    dhash: str = ""
    dhash_int: int = 0
    dhash_usable: bool = False
    dhash_distance: int | None = None
    active_cells: int = 0
    total_cells: int = 0
    max_cell_score: float = 0.0
    funnel_layer: str = "metadata"
    normalized_title: str = ""
    mean_rgb: tuple[int, int, int] = (0, 0, 0)
    grid_scores: tuple[float, ...] = ()


@dataclass(frozen=True)
class _Sample:
    pixels: bytes
    width: int
    height: int
    application_id: str
    source_size: tuple[int, int]
    fingerprint: str
    normalized_title: str
    dhash_int: int
    dhash_hex: str
    dhash_usable: bool
    mean_rgb: tuple[int, int, int]
    accepted_at: float | None = None


class ChangeDetector:
    """3-layer local visual change pre-filter (metadata -> 4x4 grid -> dHash).

    Evaluates without committing; callers must invoke `accept()` only once an
    observation has actually been handled. Retaining only a tiny RGB sample and
    64-bit dHash keeps memory bounded and never writes screenshots to disk.
    """

    def __init__(self, threshold: float = 0.08, sample_size: tuple[int, int] = (64, 36), *,
                 dhash_max_distance: int = 5, max_localized_cells: int = 2,
                 title_jitter_seconds: float = 2.0) -> None:
        if (
            not isinstance(sample_size, tuple) or len(sample_size) != 2
            or any(isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 256
                   for value in sample_size)
        ):
            raise ValueError("检测采样尺寸必须由两个 1～256 范围内的整数构成。")
        if isinstance(dhash_max_distance, bool) or not isinstance(dhash_max_distance, int) or not 0 <= dhash_max_distance <= 32:
            raise ValueError("dHash 阈值必须为 0～32 范围内的整数。")
        if isinstance(max_localized_cells, bool) or not isinstance(max_localized_cells, int) or not 0 <= max_localized_cells <= 8:
            raise ValueError("局部微动网格上限必须为 0～8 范围内的整数。")
        if (isinstance(title_jitter_seconds, bool) or not isinstance(title_jitter_seconds, (int, float))
                or not math.isfinite(title_jitter_seconds) or title_jitter_seconds < 0):
            raise ValueError("标题抖动窗口必须为非负有限秒数。")
        self._sample_size = sample_size
        self._dhash_max_distance = dhash_max_distance
        self._max_localized_cells = max_localized_cells
        self._title_jitter_seconds = float(title_jitter_seconds)
        self._baseline: _Sample | None = None
        self._local_candidate: tuple[_Sample, float] | None = None
        self.threshold = threshold

    @property
    def threshold(self) -> float:
        return self._threshold

    @threshold.setter
    def threshold(self, value: float) -> None:
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or not 0.01 <= value <= 1):
            raise ValueError("画面变化阈值必须为 0.01～1 范围内的有限数值。")
        self._threshold = float(value)

    def _grid_bounds(self, width: int, height: int) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
        cols = min(4, width)
        rows = min(4, height)
        x_ranges = [(c * width // cols, (c + 1) * width // cols) for c in range(cols)]
        y_ranges = [(r * height // rows, (r + 1) * height // rows) for r in range(rows)]
        return x_ranges, y_ranges

    def _grid_metrics(self, current: _Sample, previous: _Sample) -> tuple[float, ...]:
        x_ranges, y_ranges = self._grid_bounds(current.width, current.height)
        scores = []
        row_bytes = current.width * 3
        cur_px = current.pixels
        prev_px = previous.pixels
        for y0, y1 in y_ranges:
            for x0, x1 in x_ranges:
                diff_sum = 0
                byte_count = (y1 - y0) * (x1 - x0) * 3
                for y in range(y0, y1):
                    row_start = y * row_bytes + x0 * 3
                    row_end = y * row_bytes + x1 * 3
                    for a, b in zip(cur_px[row_start:row_end], prev_px[row_start:row_end]):
                        diff_sum += abs(a - b)
                scores.append(diff_sum / (byte_count * 255))
        return tuple(scores)

    def _sample(self, image: QImage, application_id: str, window_title: str = "") -> _Sample | None:
        if not isinstance(image, QImage) or image.isNull():
            return None
        normalized = image.scaled(
            *self._sample_size, Qt.AspectRatioMode.IgnoreAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        ).convertToFormat(QImage.Format.Format_RGB888)
        # RGB scanlines may contain padding, so exclude it from both distance
        # and hash calculations. Its contents need not be deterministic.
        raw = bytes(normalized.constBits())
        stride = normalized.bytesPerLine()
        width = normalized.width()
        height = normalized.height()
        row_length = width * 3
        pixels = b"".join(raw[row * stride:row * stride + row_length] for row in range(height))
        pixel_count = width * height
        mean_rgb = (
            (sum(pixels[0::3]) // pixel_count, sum(pixels[1::3]) // pixel_count, sum(pixels[2::3]) // pixel_count)
            if pixel_count > 0 else (0, 0, 0)
        )
        dhash_int, dhash_hex, dhash_usable = compute_dhash(image)
        app = str(application_id).strip().casefold()
        source_size = (image.width(), image.height())
        digest = hashlib.sha256()
        digest.update(app.encode("utf-8", errors="replace"))
        digest.update(f"\0{source_size[0]}x{source_size[1]}\0".encode("ascii"))
        digest.update(pixels)
        return _Sample(
            pixels=pixels,
            width=width,
            height=height,
            application_id=app,
            source_size=source_size,
            fingerprint=digest.hexdigest(),
            normalized_title=normalize_window_title(window_title),
            dhash_int=dhash_int,
            dhash_hex=dhash_hex,
            dhash_usable=dhash_usable,
            mean_rgb=mean_rgb,
        )

    def evaluate(self, image: QImage, application_id: str, *,
                 window_title: str = "", now: float | None = None,
                 allow_persistent_local: bool = True) -> ChangeResult:
        sample = self._sample(image, application_id, window_title=window_title)
        if sample is None:
            return ChangeResult(False, 0.0, "empty_image", "", funnel_layer="metadata")
        x_ranges, y_ranges = self._grid_bounds(sample.width, sample.height)
        total_cells = len(x_ranges) * len(y_ranges)
        baseline = self._baseline
        if baseline is None or sample.application_id != baseline.application_id or sample.source_size != baseline.source_size:
            self._local_candidate = None
        if baseline is None:
            return ChangeResult(
                True, 1.0, "initial", sample.fingerprint,
                dhash=sample.dhash_hex, dhash_int=sample.dhash_int, dhash_usable=sample.dhash_usable,
                total_cells=total_cells, funnel_layer="metadata",
                normalized_title=sample.normalized_title, mean_rgb=sample.mean_rgb,
            )
        if sample.application_id != baseline.application_id:
            return ChangeResult(
                True, 1.0, "application_changed", sample.fingerprint,
                dhash=sample.dhash_hex, dhash_int=sample.dhash_int, dhash_usable=sample.dhash_usable,
                total_cells=total_cells, funnel_layer="metadata",
                normalized_title=sample.normalized_title, mean_rgb=sample.mean_rgb,
            )
        if sample.source_size != baseline.source_size:
            return ChangeResult(
                True, 1.0, "geometry_changed", sample.fingerprint,
                dhash=sample.dhash_hex, dhash_int=sample.dhash_int, dhash_usable=sample.dhash_usable,
                total_cells=total_cells, funnel_layer="metadata",
                normalized_title=sample.normalized_title, mean_rgb=sample.mean_rgb,
            )

        score = sum(abs(current - previous) for current, previous in zip(
            sample.pixels, baseline.pixels,
        )) / (len(sample.pixels) * 255)
        grid_scores = self._grid_metrics(sample, baseline)
        active_cells = sum(value >= max(0.04, self._threshold * 0.75) for value in grid_scores)
        max_cell_score = max(grid_scores)
        hotspots = [index for index, value in enumerate(grid_scores) if value >= 0.045]
        previous_candidate = self._local_candidate
        self._local_candidate = None
        persistent = False
        if (allow_persistent_local and now is not None and math.isfinite(now) and 0.003 <= score < self._threshold
                and 1 <= len(hotspots) <= 4):
            if previous_candidate is not None:
                previous, started = previous_candidate
                drift = self._grid_metrics(sample, previous)
                # Compare actual pixels in the affected cells: two equal-energy
                # animation frames need not contain the same visual change.
                if 0 <= now - started <= 90 and max(drift[i] for i in hotspots) < 0.012:
                    self._local_candidate = previous_candidate
                    persistent = now - started >= 1.0
            if self._local_candidate is None:
                self._local_candidate = (sample, now)
        dhash_dist = (
            hamming_distance(sample.dhash_int, baseline.dhash_int)
            if sample.dhash_usable and baseline.dhash_usable else None
        )

        # Layer 1 semantic title switch: subtle content change when tab/file changed.
        title_changed = bool(
            sample.normalized_title and baseline.normalized_title
            and sample.normalized_title != baseline.normalized_title
        )
        is_title_jitter = (
            now is not None and baseline.accepted_at is not None
            and 0.0 <= (float(now) - baseline.accepted_at) < self._title_jitter_seconds
        )
        if title_changed and not is_title_jitter and score >= max(0.02, self._threshold * 0.45):
            return ChangeResult(
                True, score, "title_changed", sample.fingerprint,
                dhash=sample.dhash_hex, dhash_int=sample.dhash_int, dhash_usable=sample.dhash_usable,
                dhash_distance=dhash_dist, active_cells=active_cells, total_cells=total_cells,
                max_cell_score=max_cell_score, funnel_layer="metadata", grid_scores=grid_scores,
                normalized_title=sample.normalized_title, mean_rgb=sample.mean_rgb,
            )

        # Layer 2 global MAD floor + localized corner motion suppression.
        if score < self._threshold:
            return ChangeResult(
                persistent, score, "persistent_local_change" if persistent else "stable", sample.fingerprint,
                dhash=sample.dhash_hex, dhash_int=sample.dhash_int, dhash_usable=sample.dhash_usable,
                dhash_distance=dhash_dist, active_cells=active_cells, total_cells=total_cells,
                max_cell_score=max_cell_score, funnel_layer="spatial_grid", grid_scores=grid_scores,
                normalized_title=sample.normalized_title, mean_rgb=sample.mean_rgb,
            )

        if (total_cells >= 9 and 1 <= active_cells <= self._max_localized_cells
                and score < min(1.0, max(self._threshold * 2.0, 0.16))):
            return ChangeResult(
                False, score, "localized_motion", sample.fingerprint,
                dhash=sample.dhash_hex, dhash_int=sample.dhash_int, dhash_usable=sample.dhash_usable,
                dhash_distance=dhash_dist, active_cells=active_cells, total_cells=total_cells,
                max_cell_score=max_cell_score, funnel_layer="spatial_grid", grid_scores=grid_scores,
                normalized_title=sample.normalized_title, mean_rgb=sample.mean_rgb,
            )

        # Layer 3 perceptual hash similarity suppression against micro-scroll / clock jitter.
        color_diff = max(abs(a - b) for a, b in zip(sample.mean_rgb, baseline.mean_rgb))
        if (dhash_dist is not None and dhash_dist <= self._dhash_max_distance
                and color_diff <= 24 and not title_changed
                and score < min(1.0, max(self._threshold * 2.2, 0.22))):
            return ChangeResult(
                False, score, "perceptual_similar", sample.fingerprint,
                dhash=sample.dhash_hex, dhash_int=sample.dhash_int, dhash_usable=sample.dhash_usable,
                dhash_distance=dhash_dist, active_cells=active_cells, total_cells=total_cells,
                max_cell_score=max_cell_score, funnel_layer="perceptual_hash", grid_scores=grid_scores,
                normalized_title=sample.normalized_title, mean_rgb=sample.mean_rgb,
            )

        return ChangeResult(
            True, score, "scene_changed", sample.fingerprint,
            dhash=sample.dhash_hex, dhash_int=sample.dhash_int, dhash_usable=sample.dhash_usable,
            dhash_distance=dhash_dist, active_cells=active_cells, total_cells=total_cells,
            max_cell_score=max_cell_score, funnel_layer="spatial_grid", grid_scores=grid_scores,
            normalized_title=sample.normalized_title, mean_rgb=sample.mean_rgb,
        )

    def accept(self, image: QImage, application_id: str, *,
               window_title: str = "", now: float | None = None) -> None:
        sample = self._sample(image, application_id, window_title=window_title)
        if sample is not None:
            self._local_candidate = None
            accepted = (
                float(now)
                if now is not None and not isinstance(now, bool) and math.isfinite(now)
                else None
            )
            self._baseline = _Sample(
                pixels=sample.pixels,
                width=sample.width,
                height=sample.height,
                application_id=sample.application_id,
                source_size=sample.source_size,
                fingerprint=sample.fingerprint,
                normalized_title=sample.normalized_title,
                dhash_int=sample.dhash_int,
                dhash_hex=sample.dhash_hex,
                dhash_usable=sample.dhash_usable,
                mean_rgb=sample.mean_rgb,
                accepted_at=accepted,
            )

    def reset(self) -> None:
        self._baseline = None
        self._local_candidate = None
