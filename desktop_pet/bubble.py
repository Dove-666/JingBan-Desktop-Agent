"""A readable, input-transparent speech window owned by the pet."""

import math

from PySide6.QtCore import QEvent, QPointF, QRect, QRectF, QSizeF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor, QFont, QFontMetricsF, QImage, QLinearGradient,
    QPainter, QPainterPath, QPen, QPolygonF, QTextLayout, QTextOption,
)
from PySide6.QtWidgets import QMenu, QWidget

from .bubble_placement import place_bubble
from .placement import screen_for_point
from .windows_work_area import work_area
from .ui.styles import PANEL_STYLE
from .ui.theme import color, current_theme, style_widget, theme_manager


BASE_FONT_POINTS = 14.0
MAX_TEXT_WIDTH = 300
MAX_BUBBLE_HEIGHT = 230
MAX_PROPOSAL_WIDTH = 408
MAX_PROPOSAL_HEIGHT = 400
PROPOSAL_MIN_WIDTH = 310
LINE_SPACING = 1.18
TAIL_MARGIN = 12
TAIL_HALF_WIDTH = 5
CORNER_RADIUS = 11
PROPOSAL_CORNER_RADIUS = 14
LINKED_PREVIEW_MAX_CHARS = 220
LINKED_PREVIEW_MAX_PAGES = 2
LONG_REPLY_NOTICE = "回复较长，点击查看完整对话。"
MAX_VISIBLE_MS = 60_000


class SpeechBubble(QWidget):
    conversation_requested = Signal(str, str)
    proposal_action_requested = Signal(str, str, str)
    feedback_observed = Signal(str, str, str)

    def __init__(self, parent: QWidget) -> None:
        # An owned tool window can grow beyond a small character canvas. Create
        # it once; showing a comment never recreates a native window.
        super().__init__(parent, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowStaysOnTopHint
                         | Qt.WindowType.WindowDoesNotAcceptFocus
                         | Qt.WindowType.WindowTransparentForInput)
        self.setObjectName("petSpeechBubble")
        self.setAccessibleName("鲸鱼娘说的话")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._text = ""
        self._source_text = ""
        self._conversation_link = None
        self._proposal = None
        self._proposal_event_type = "work"
        self._proposal_badge_rect = QRectF()
        self._proposal_close_rect = QRectF()
        self._proposal_title_pos = QPointF()
        self._proposal_title_layout = QTextLayout()
        self._proposal_risk_rect = QRectF()
        self._proposal_risk_pos = QPointF()
        self._proposal_risk_layout = QTextLayout()
        self._proposal_buttons: list[tuple[str, str, QRectF]] = []
        self._proposal_title_font = QFont(self.font())
        self._proposal_meta_font = QFont(self.font())
        self._proposal_button_font = QFont(self.font())
        self._hovered_button: str | None = None
        self._pressed_button: str | None = None
        self._compact_reply = False
        self._scale = 1.0
        self._character_scale = 1.0
        self._font_points = int(BASE_FONT_POINTS)
        self._hover_paused = False
        self._paused_hide_ms = 0
        self._paused_page_ms = 0
        self._previous_page_rect = QRectF()
        self._next_page_rect = QRectF()
        self._layout = QTextLayout()
        self._text_rect = QRectF()
        self._body_rect = QRectF()
        self._pages = [""]
        self._page_index = 0
        self._page_text = ""
        self._tail_side = None
        self._tail_target = QPointF()
        self._tail_polygon = QPolygonF()
        self._layout_key = None
        self._page_layout_key = None
        self._text_layer = QImage()
        self._text_layer_key = None
        self._raster_refresh_timer = QTimer(self)
        self._raster_refresh_timer.setSingleShot(True)
        self._raster_refresh_timer.timeout.connect(self.reposition)
        self._speech_sequence = -1
        self._placement = None
        self._tail_margin = float(TAIL_MARGIN)
        self._padding = 12.0
        self._footer_height = 0.0
        self._page_timer = QTimer(self)
        self._page_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._page_timer.setSingleShot(True)
        self._page_timer.timeout.connect(self._next_page)
        self.hide_timer = QTimer(self)
        self.hide_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.hide_timer.setSingleShot(True)
        self.hide_timer.timeout.connect(self._timeout_dismiss)
        # Unlike the reading timer this deadline never pauses on hover or
        # restarts on page changes, movement, reflow, or theme changes.
        self._deadline_timer = QTimer(self)
        self._deadline_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._deadline_timer.setSingleShot(True)
        self._deadline_timer.timeout.connect(self._timeout_dismiss)
        self.set_font_points(int(BASE_FONT_POINTS))
        manager = theme_manager()
        if manager is not None:
            manager.theme_changed.connect(self._theme_changed)
        self.hide()

    def _theme_changed(self, _theme):
        # Repaint the glyph cache only. Keep the reader's page, placement and
        # remaining display timers intact when the application theme changes.
        self._text_layer_key = None
        self._text_layer = QImage()
        self.update()

    @staticmethod
    def _theme_color(light, role):
        if current_theme() == "dark":
            resolved = color(role)
            if role == "surface" and resolved.lower() == "#ffffff":
                return "#151c26"
            if role == "border" and resolved.lower() == "#e6eaf0":
                return "#2c3b4f"
            if role == "text" and resolved.lower() == "#344054":
                return "#e6edf5"
            if role == "muted" and resolved.lower() == "#667386":
                return "#a7b5c8"
            if role == "accent" and resolved.lower() == "#4d82b8":
                return "#8cb8e8"
            return resolved
        return light

    def say(self, text: str, duration_ms: int, *, conversation_link=None, compact=False) -> bool:
        """Report a visible bubble, without claiming that the user read it."""
        owner = self.parentWidget()
        if not text.strip() or not owner.isVisible() or owner.isMinimized():
            self._omit_reply()
            return False
        clickable = bool(conversation_link and conversation_link.get("conversation_id")
                         and conversation_link.get("message_id"))
        raw_proposal = conversation_link.get("proposal") if clickable else None
        proposal = (dict(raw_proposal) if isinstance(raw_proposal, dict)
                    and raw_proposal.get("status", "pending") == "pending"
                    and isinstance(raw_proposal.get("title"), str)
                    and bool(raw_proposal["title"].strip()) else None)
        self._compact_reply = bool(
            compact or (clickable and conversation_link.get("source_kind", "chat") == "chat")
        )
        if proposal is not None:
            self._compact_reply = False
        if self._compact_reply and len(text.strip()) > LINKED_PREVIEW_MAX_CHARS:
            self._omit_reply()
            return False
        had_interactive = bool(self._conversation_link)
        had_proposal = self._proposal is not None
        if clickable != had_interactive or (proposal is not None) != had_proposal:
            # Only linked proactive comments accept a click. Ordinary feedback
            # keeps the established native input-transparent behavior.
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, not clickable)
            self.setWindowFlag(Qt.WindowType.WindowTransparentForInput, not clickable)
            self.setMouseTracking(proposal is not None)
            self.setCursor(Qt.CursorShape.PointingHandCursor if clickable else Qt.CursorShape.ArrowCursor)
        self._conversation_link = dict(conversation_link) if clickable else None
        self._proposal = proposal
        self._proposal_event_type = str(conversation_link.get("event_type") or "work") if proposal else "work"
        self._hovered_button = None
        self._pressed_button = None
        if proposal is not None:
            self.setToolTip("查看方案后确认操作范围，或在“更多”中调整提醒偏好")
        else:
            self.setToolTip("点击查看完整对话" if clickable else "")
        self._source_text = text
        self._text = (LONG_REPLY_NOTICE if not self._compact_reply and clickable and proposal is None
                      and len(text) > LINKED_PREVIEW_MAX_CHARS else text)
        self.setAccessibleDescription(f"{proposal['title']}：{self._text}" if proposal else self._text)
        self._speech_sequence += 1
        self._placement = None
        self._page_index = 0
        self._layout_key = None
        self._page_timer.stop()
        self.hide_timer.stop()
        self._deadline_timer.stop()
        self._hover_paused = False
        self._paused_hide_ms = self._paused_page_ms = 0
        self.reposition()
        # A hidden owner must not leave an independent visible speech window.
        if not self._text or not owner.isVisible() or owner.isMinimized():
            self._omit_reply()
            return False
        self.show()
        if not self.isVisible() or not owner.isVisible() or owner.isMinimized():
            self._omit_reply()
            return False
        self.update()
        duration = max(duration_ms, self._reading_time() if len(self._pages) > 1 else duration_ms)
        self.hide_timer.start(duration)
        self._deadline_timer.start(MAX_VISIBLE_MS)
        self._schedule_page()
        return True

    def _clear_proposal_geometry(self) -> None:
        self._proposal = None
        self._proposal_event_type = "work"
        self._proposal_badge_rect = QRectF()
        self._proposal_close_rect = QRectF()
        self._proposal_title_pos = QPointF()
        self._proposal_title_layout = QTextLayout()
        self._proposal_risk_rect = QRectF()
        self._proposal_risk_pos = QPointF()
        self._proposal_risk_layout = QTextLayout()
        self._proposal_buttons = []
        self._hovered_button = None
        self._pressed_button = None

    def proposal_button_rect(self, choice: str) -> QRectF:
        """Return logical hitbox inside the bubble for a proposal button or 'close'."""
        if choice == "close":
            return QRectF(self._proposal_close_rect)
        for action_id, _label, rect in self._proposal_buttons:
            if action_id == choice:
                return QRectF(rect)
        return QRectF()

    def _hit_proposal_target(self, pos: QPointF) -> str | None:
        if self._proposal is None:
            return None
        if not self._proposal_close_rect.isEmpty() and self._proposal_close_rect.contains(pos):
            return "close"
        for action_id, _label, rect in self._proposal_buttons:
            if rect.contains(pos):
                return action_id
        return None

    def _omit_reply(self) -> None:
        """Long chat replies remain in the transcript, with no leftover bubble."""
        self.dismiss()
        self._text = self._source_text = self._page_text = ""
        self._pages = [""]
        self._page_index = 0
        self._conversation_link = None
        self._clear_proposal_geometry()
        self._paused_hide_ms = self._paused_page_ms = 0
        self._previous_page_rect = self._next_page_rect = QRectF()
        self._layout_key = self._page_layout_key = self._text_layer_key = None
        self._text_layer = QImage()
        self.setAccessibleDescription("")
        self.setToolTip("")
        self.setMouseTracking(False)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setWindowFlag(Qt.WindowType.WindowTransparentForInput, True)
        self.setCursor(Qt.CursorShape.ArrowCursor)

    def mouseMoveEvent(self, event):
        if self._proposal is not None:
            hit = self._hit_proposal_target(event.position())
            if hit != self._hovered_button:
                self._hovered_button = hit
                self.update()
        super().mouseMoveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._proposal is not None:
            hit = self._hit_proposal_target(event.position())
            if hit != self._pressed_button:
                self._pressed_button = hit
                self.update()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._conversation_link:
            if self._proposal is not None:
                hit = self._hit_proposal_target(event.position())
                pressed = self._pressed_button
                self._pressed_button = None
                if hit is not None and (pressed is None or pressed == hit):
                    link = self._conversation_link
                    if hit == "close":
                        # Close only hides this preview. Explicit refusal is a
                        # separate proposal action and keeps its own transaction.
                        self.dismiss()
                    elif hit == "preferences":
                        self._open_reminder_menu(link)
                    else:
                        self.proposal_action_requested.emit(link["conversation_id"], link["message_id"], hit)
                        self.dismiss()
                    event.accept()
                    return
                self.update()
            if self._previous_page_rect.contains(event.position()):
                self._previous_page()
                event.accept()
                return
            if self._next_page_rect.contains(event.position()):
                self._next_page()
                event.accept()
                return
            link = self._conversation_link
            self._emit_feedback("bubble_click")
            self.conversation_requested.emit(link["conversation_id"], link["message_id"])
            self.dismiss()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def _open_reminder_menu(self, link):
        menu = QMenu(self)
        style_widget(menu, PANEL_STYLE)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        menu.setAccessibleName("提醒偏好")
        for choice, label in (("snooze_app", "此应用安静一小时"), ("less_often", "以后少提同类")):
            action = menu.addAction(label)
            def choose(checked=False, choice=choice):
                self.proposal_action_requested.emit(link["conversation_id"], link["message_id"], choice)
                if self._conversation_link == link:
                    self.dismiss()
            action.triggered.connect(choose)
        menu.popup(self.mapToGlobal(self.proposal_button_rect("preferences").bottomLeft().toPoint()))

    def enterEvent(self, event) -> None:
        if self._conversation_link and not self._hover_paused:
            self._hover_paused = True
            self._paused_hide_ms = max(0, self.hide_timer.remainingTime())
            self._paused_page_ms = max(0, self._page_timer.remainingTime())
            self.hide_timer.stop()
            self._page_timer.stop()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        if self._hovered_button is not None or self._pressed_button is not None:
            self._hovered_button = None
            self._pressed_button = None
            self.update()
        if self._hover_paused:
            self._hover_paused = False
            if self.isVisible():
                self.hide_timer.start(max(1, self._paused_hide_ms))
                if self._page_index + 1 < len(self._pages):
                    self._page_timer.start(max(1, self._paused_page_ms or self._page_reading_time()))
        super().leaveEvent(event)

    def wheelEvent(self, event) -> None:
        if self._conversation_link and event.angleDelta().y():
            (self._previous_page if event.angleDelta().y() > 0 else self._next_page)()
            event.accept()
            return
        super().wheelEvent(event)

    def _emit_feedback(self, outcome: str) -> None:
        # An open or timeout is a local receipt, including on proposal cards.
        link = self._conversation_link
        if not isinstance(link, dict) or link.get("source_kind") not in ("screen", "camera"):
            return
        cid = link.get("conversation_id")
        mid = link.get("message_id")
        if isinstance(cid, str) and cid and isinstance(mid, str) and mid:
            self.feedback_observed.emit(cid, mid, outcome)

    def _timeout_dismiss(self) -> None:
        if self.isVisible():
            self._emit_feedback("natural_expire")
        self.dismiss()

    def dismiss(self) -> None:
        self._page_timer.stop()
        self.hide_timer.stop()
        self._deadline_timer.stop()
        self._hover_paused = False
        self._hovered_button = None
        self._pressed_button = None
        self.hide()

    def hideEvent(self, event) -> None:
        self._page_timer.stop()
        self.hide_timer.stop()
        self._deadline_timer.stop()
        super().hideEvent(event)

    def set_scale(self, factor: float) -> None:
        """Track role scale without shrinking its independently readable speech."""
        if not math.isfinite(factor) or factor <= 0:
            raise ValueError("Speech scale must be finite and positive")
        self._character_scale = factor

    @property
    def font_points(self) -> int:
        return self._font_points

    def set_font_points(self, points: int) -> None:
        if type(points) is not int or not 12 <= points <= 22:
            raise ValueError("Speech font must be an integer from 12 to 22 pt")
        font = QFont("Microsoft YaHei UI")
        font.setPointSizeF(points)
        font.setHintingPreference(QFont.HintingPreference.PreferFullHinting)
        font.setStyleStrategy(QFont.StyleStrategy.PreferAntialias | QFont.StyleStrategy.NoSubpixelAntialias)
        if self._font_points == points and self.font() == font:
            return
        self._font_points = points
        self._scale = points / BASE_FONT_POINTS
        self.setFont(font)
        self._layout_key = None
        if self._text:
            self.reposition()
        self.update()

    def event(self, event) -> bool:
        result = super().event(event)
        if (event.type() in (QEvent.Type.DevicePixelRatioChange, QEvent.Type.ScreenChangeInternal,
                             QEvent.Type.FontChange)
                and hasattr(self, "_text_layer_key")):
            # A monitor/scale change needs newly hinted glyphs, not a stretched
            # copy of the old monitor's text. Defer reflow until Qt updates DPI.
            self._layout_key = self._page_layout_key = self._text_layer_key = None
            if self._text and self.isVisible():
                self._raster_refresh_timer.start(0)
        return result

    def _device_key(self) -> tuple:
        return (self.devicePixelRatioF(), self.logicalDpiX(), self.logicalDpiY())

    def _snap_text_pixel(self, value: float) -> float:
        ratio = self.devicePixelRatioF()
        return round(value * ratio) / ratio

    def _text_origin(self) -> QPointF:
        return QPointF(self._snap_text_pixel(self._text_rect.left()),
                       self._snap_text_pixel(self._text_rect.top()))

    def _make_layout(self, text: str, width: float, *, font: QFont | None = None) -> QTextLayout:
        layout = QTextLayout(text.replace("\n", "\u2028"), font or self.font(), self)
        option = QTextOption()
        option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        layout.setTextOption(option)
        layout.beginLayout()
        height = 0.0
        while True:
            line = layout.createLine()
            if not line.isValid():
                break
            line.setLineWidth(width)
            # Align the baseline, not just the line box: ascent is fractional
            # at many Windows display scales. Round up to retain drawing room.
            ratio = self.devicePixelRatioF()
            baseline = math.ceil((height + line.ascent()) * ratio - 1e-8) / ratio
            top = baseline - line.ascent()
            line.setPosition(QPointF(0, top))
            height = top + line.height() * LINE_SPACING
        layout.endLayout()
        return layout

    def _paginate(self, layout: QTextLayout, width: float, height: float) -> list[str]:
        # Measure each page as it will actually be drawn. A slice ending in a
        # paragraph break adds an empty line when laid out on its own.
        encoded = self._text.encode("utf-16-le")
        pages = []
        start = previous_end = 0
        for index in range(layout.lineCount()):
            line = layout.lineAt(index)
            end = line.textStart() + line.textLength()
            if end <= previous_end:
                continue
            candidate = encoded[start * 2:end * 2].decode("utf-16-le")
            if (previous_end > start
                    and self._make_layout(candidate, width).boundingRect().height() > height):
                pages.append(encoded[start * 2:previous_end * 2].decode("utf-16-le"))
                start = previous_end
            previous_end = end
        pages.append(encoded[start * 2:].decode("utf-16-le"))
        return pages

    def _relayout_proposal(self, available: QRect, key: tuple) -> bool:
        self._layout_key = key
        scale = self._scale
        edge = max(1.0, 4 * scale)
        maximum_width = max(1, math.floor(available.width() - 2 * edge))
        maximum_height = max(1, math.floor(min(available.height() - 2 * edge, MAX_PROPOSAL_HEIGHT * scale)))

        base_font = self.font()
        meta_font = QFont(base_font)
        meta_font.setPointSizeF(max(10.0, self._font_points * 0.78))
        meta_font.setWeight(QFont.Weight.DemiBold)
        title_font = QFont(base_font)
        title_font.setWeight(QFont.Weight.DemiBold)
        button_font = QFont(base_font)
        button_font.setPointSizeF(max(10.5, self._font_points * 0.84))
        button_font.setWeight(QFont.Weight.Medium)
        self._proposal_meta_font = meta_font
        self._proposal_title_font = title_font
        self._proposal_button_font = button_font

        meta_metrics = QFontMetricsF(meta_font, self)
        button_metrics = QFontMetricsF(button_font, self)
        specs = (("agent", "查看方案"), ("explain", "解释原因"), ("dismiss", "这次不用"), ("preferences", "更多"))
        btn_gap = 8 * scale
        btn_widths = {}
        for action_id, label in specs:
            pad_lr = 24 * scale if action_id == "agent" else 20 * scale
            btn_widths[action_id] = math.ceil(button_metrics.horizontalAdvance(label) + pad_lr)
        row_needed = sum(btn_widths.values()) + btn_gap * (len(specs) - 1)
        base_inset = 2 * (min(TAIL_MARGIN * scale, 48.0) + min(14 * scale, 48.0))
        target_width = max(PROPOSAL_MIN_WIDTH * scale, min(MAX_PROPOSAL_WIDTH * scale, row_needed + base_inset + 2))
        width = min(maximum_width, math.ceil(max(min(maximum_width, PROPOSAL_MIN_WIDTH * scale), target_width)))

        self._tail_margin = min(TAIL_MARGIN * scale, width * .12, maximum_height * .12)
        self._padding = min(14 * scale, width * .10, maximum_height * .10)
        inset = 2 * (self._padding + self._tail_margin)
        inner_width = max(80.0, width - inset)

        accent_strip = 3.5 * scale
        x0 = self._tail_margin + self._padding
        y = self._tail_margin + self._padding + accent_strip

        close_size = max(20.0, 22.0 * scale)
        badge_text = "检测到异常 · 主动提案" if self._proposal_event_type == "error" else "情境协助 · 主动提案"
        header_h = max(close_size, meta_metrics.height() + 8 * scale)
        badge_w = min(max(40.0, inner_width - close_size - 8 * scale),
                      meta_metrics.horizontalAdvance(badge_text) + 20 * scale)
        self._proposal_badge_rect = QRectF(x0, y, badge_w, header_h)
        self._proposal_close_rect = QRectF(
            x0 + inner_width - close_size,
            y + (header_h - close_size) / 2,
            close_size,
            close_size,
        )
        y += header_h + 9 * scale

        title_text = self._proposal["title"]
        self._proposal_title_layout = self._make_layout(title_text, inner_width, font=title_font)
        self._proposal_title_pos = QPointF(self._snap_text_pixel(x0), self._snap_text_pixel(y))
        y += self._proposal_title_layout.boundingRect().height() + 6 * scale

        self._pages = [self._text]
        self._page_index = 0
        self._page_layouts = [self._make_layout(self._text, inner_width)]
        body_h = self._page_layouts[0].boundingRect().height()
        self._text_rect = QRectF(x0, y, inner_width, body_h)
        self._footer_height = 0.0
        y += body_h

        risk_hint = str(self._proposal.get("risk_hint") or "").strip()
        if risk_hint:
            y += 9 * scale
            pad_left, pad_right, pad_y = 14 * scale, 10 * scale, 7 * scale
            self._proposal_risk_layout = self._make_layout(
                "提示：" + risk_hint, max(40.0, inner_width - pad_left - pad_right), font=meta_font,
            )
            risk_h = self._proposal_risk_layout.boundingRect().height() + 2 * pad_y
            self._proposal_risk_rect = QRectF(x0, y, inner_width, risk_h)
            self._proposal_risk_pos = QPointF(
                self._snap_text_pixel(x0 + pad_left),
                self._snap_text_pixel(y + pad_y),
            )
            y += risk_h
        else:
            self._proposal_risk_rect = QRectF()
            self._proposal_risk_layout = QTextLayout()

        y += 12 * scale
        btn_h = max(30.0, button_metrics.height() + 13 * scale)
        buttons = []
        cursor_x, cursor_y = x0, y
        for action_id, label in specs:
            btn_w = min(inner_width, btn_widths[action_id])
            if cursor_x > x0 and cursor_x + btn_w > x0 + inner_width + 0.5:
                cursor_x = x0
                cursor_y += btn_h + btn_gap
            buttons.append((action_id, label, QRectF(cursor_x, cursor_y, btn_w, btn_h)))
            cursor_x += btn_w + btn_gap
        self._proposal_buttons = buttons
        y = cursor_y + btn_h

        total_height = min(max(1, math.floor(available.height() - 2 * edge)),
                           math.ceil(y + self._padding + self._tail_margin))
        self.resize(width, total_height)
        return False

    def _relayout(self, available: QRect) -> bool:
        pages_changed = False
        proposal_key = ((
            self._proposal_event_type,
            self._proposal["title"],
            self._proposal.get("risk_hint", ""),
        ) if self._proposal is not None else None)
        key = (self._text, self.font().key(), self._device_key(), self._scale,
               available.width(), available.height(), proposal_key)
        if key != self._layout_key:
            if self._proposal is not None:
                pages_changed = self._relayout_proposal(available, key)
            else:
                self._clear_proposal_geometry()
                self._layout_key = key
                metrics = QFontMetricsF(self.font(), self)
                scale = self._scale
                edge = max(1.0, 4 * scale)
                maximum_width = max(1, math.floor(available.width() - 2 * edge))
                maximum_height = max(1, math.floor(min(available.height() - 2 * edge, MAX_BUBBLE_HEIGHT * scale)))
                natural_width = max((metrics.horizontalAdvance(line) for line in self._text.splitlines()), default=0)
                width = min(maximum_width, math.ceil(max(64 * scale, min(MAX_TEXT_WIDTH * scale, natural_width + 48 * scale))))
                self._tail_margin = min(TAIL_MARGIN * scale, width * .16, maximum_height * .16)
                self._padding = min(12 * scale, width * .12, maximum_height * .12)
                # An unusually short work area still needs room for a text line
                # and the page hint. Reduce decoration before clipping either one.
                vertical_budget = max(0.0, (maximum_height - 2 * metrics.height()) / 2 - .5)
                decoration = self._tail_margin + self._padding
                if decoration > vertical_budget:
                    ratio = vertical_budget / decoration
                    self._tail_margin *= ratio
                    self._padding *= ratio
                inset = 2 * (self._padding + self._tail_margin)
                text_width = max(1.0, width - inset)
                text_height = max(1.0, maximum_height - inset)
                full = self._make_layout(self._text, text_width)
                previous_pages = self._pages
                reading_offset = sum(len(page) for page in previous_pages[:self._page_index])
                if full.boundingRect().height() > text_height:
                    text_height = max(1.0, text_height - metrics.height())
                    self._pages = self._paginate(full, text_width, text_height)
                else:
                    self._pages = [self._text]
                if self._compact_reply and len(self._pages) > 1:
                    # Line breaks, larger fonts and small work areas can overflow
                    # even when the character count is short. Never show a page
                    # carousel or a replacement notice for an ordinary reply.
                    self._omit_reply()
                    return self._relayout(available)
                if (self._conversation_link and len(self._pages) > LINKED_PREVIEW_MAX_PAGES
                        and self._text != LONG_REPLY_NOTICE):
                    # Only the small preview changes. The stored chat message is
                    # still reached through its original conversation/message IDs.
                    self._text = LONG_REPLY_NOTICE
                    self.setAccessibleDescription(self._text)
                    self._page_index = 0
                    self._layout_key = None
                    return self._relayout(available)
                pages_changed = self._pages != previous_pages
                # Reflow can change page lengths. Keep the current reading position
                # in view rather than reusing a page number that may skip sentences.
                self._page_index = 0
                page_end = 0
                for index, page in enumerate(self._pages):
                    page_end += len(page)
                    if page_end > reading_offset:
                        self._page_index = index
                        break
                self._page_layouts = [self._make_layout(page, text_width) for page in self._pages]
                self._footer_height = metrics.height() if len(self._pages) > 1 else 0.0
                # Keep the card still as pages advance, even when the final page is short.
                content_height = max([metrics.height()] + [item.boundingRect().height() for item in self._page_layouts])
                self.resize(width, min(maximum_height, math.ceil(content_height + inset + self._footer_height)))
        page_key = (key, self._page_index)
        if page_key == self._page_layout_key:
            return pages_changed
        self._page_layout_key = page_key
        self._page_text = self._pages[self._page_index]
        self._layout = self._page_layouts[self._page_index]
        return pages_changed

    def reposition(self) -> None:
        owner = self.parentWidget()
        if owner is None:
            return
        if hasattr(owner, "speech_anchor_geometry"):
            speaker, head, anchor = owner.speech_anchor_geometry()
        else:
            sprite = owner.sprite_rect
            speaker = QRectF(QRect(owner.mapToGlobal(sprite.topLeft()), sprite.size()))
            head, anchor = QRectF(), speaker.center()
        available = work_area(screen_for_point(anchor.toPoint()))
        pages_changed = self._relayout(available)
        edge = min(max(1.0, 4 * self._scale), available.width() * .04, available.height() * .04)
        safe = QRectF(available).adjusted(edge, edge, -edge, -edge)
        self._placement = place_bubble(safe, speaker, QSizeF(self.size()), anchor=anchor, head=head,
                                       gap=4 * self._scale, tail_margin=self._tail_margin,
                                       sequence=self._speech_sequence, previous=self._placement)
        position = self._placement.rect.topLeft().toPoint()
        if self.pos() != position:
            self.move(position)
        margin = self._tail_margin
        self._body_rect = QRectF(self.rect()).adjusted(margin, margin, -margin, -margin)
        if self._proposal is None:
            self._text_rect = self._body_rect.adjusted(self._padding, self._padding, -self._padding,
                                                      -self._padding - self._footer_height)
        self._previous_page_rect = self._next_page_rect = QRectF()
        if self._proposal is None and len(self._pages) > 1 and self._conversation_link:
            footer_y = self._text_rect.bottom()
            button_width = min(self._text_rect.width() * .32, QFontMetricsF(self.font(), self).horizontalAdvance("‹ 上页") + 10)
            self._previous_page_rect = QRectF(self._text_rect.left(), footer_y, button_width, self._footer_height)
            self._next_page_rect = QRectF(self._text_rect.right() - button_width, footer_y,
                                          button_width, self._footer_height)
        self._aim_tail(self._placement.target)
        if pages_changed and self.isVisible() and (self.hide_timer.isActive() or self._hover_paused):
            # Moving to a smaller work area can create pages after say(). Keep
            # every remaining page reachable without restarting on plain moves.
            self._page_timer.stop()
            remaining = sum(max(4000, len(page) * 140) for page in self._pages[self._page_index:])
            if self._hover_paused:
                self._paused_hide_ms = max(self._paused_hide_ms, remaining)
            else:
                self.hide_timer.start(max(self.hide_timer.remainingTime(), remaining))
            self._schedule_page()
        self.update()

    def _aim_tail(self, anchor) -> None:
        """Aim from the final bubble position, including after edge clamping."""
        point = anchor.center() if isinstance(anchor, (QRect, QRectF)) else anchor
        target = QPointF(point) - QPointF(self.pos())
        self._tail_target = target
        self._tail_polygon = QPolygonF()
        self._tail_side = None
        # In a work area too small for separate placement, an outward arrow
        # would point away from an overlapping pet. Keep just the speech body.
        if QRectF(self.rect()).contains(target):
            return
        body = self._body_rect
        delta = target - body.center()
        half_width = TAIL_HALF_WIDTH * self._scale
        clearance = min((CORNER_RADIUS + TAIL_HALF_WIDTH + 2) * self._scale,
                        min(body.width(), body.height()) * .45)
        horizontal = abs(delta.x()) * body.height() > abs(delta.y()) * body.width()
        if horizontal:
            self._tail_side = "right" if delta.x() > 0 else "left"
            x = body.right() if delta.x() > 0 else body.left()
            y = max(body.top() + clearance, min(target.y(), body.bottom() - clearance))
            base = QPointF(x, y)
            half_base = QPointF(0, half_width)
        else:
            self._tail_side = "bottom" if delta.y() > 0 else "top"
            x = max(body.left() + clearance, min(target.x(), body.right() - clearance))
            y = body.bottom() if delta.y() > 0 else body.top()
            base = QPointF(x, y)
            half_base = QPointF(half_width, 0)
        direction = target - base
        shadow_room = min(3 * self._scale, self._tail_margin * .3)
        outer = QRectF(self.rect()).adjusted(shadow_room, shadow_room, -shadow_room, -shadow_room)
        limits = []
        if direction.x():
            edge = outer.right() if direction.x() > 0 else outer.left()
            limits.append((edge - base.x()) / direction.x())
        if direction.y():
            edge = outer.bottom() if direction.y() > 0 else outer.top()
            limits.append((edge - base.y()) / direction.y())
        distance = min([1.0] + [limit for limit in limits if limit > 0])
        tip = base + direction * distance
        self._tail_polygon = QPolygonF([base - half_base, base + half_base, tip])

    def _reading_time(self) -> int:
        return sum(max(4000, len(page) * 140) for page in self._pages)

    def _page_reading_time(self) -> int:
        return max(4000, len(self._page_text) * 140)

    def _schedule_page(self) -> None:
        if self._page_index + 1 < len(self._pages):
            if self._hover_paused:
                self._paused_page_ms = self._page_reading_time()
            else:
                self._page_timer.start(self._page_reading_time())

    def _change_page(self, delta: int) -> None:
        target = self._page_index + delta
        if not 0 <= target < len(self._pages):
            return
        self._page_timer.stop()
        self._page_index = target
        self.reposition()
        # Manual backwards navigation must leave enough time to read the
        # revisited page. Position-only reflows never restart these timers.
        remaining = sum(max(4000, len(page) * 140) for page in self._pages[self._page_index:])
        if self._hover_paused:
            self._paused_hide_ms = max(self._paused_hide_ms, remaining)
        elif self.isVisible():
            self.hide_timer.start(max(self.hide_timer.remainingTime(), remaining))
        self._schedule_page()

    def _next_page(self) -> None:
        self._change_page(1)

    def _previous_page(self) -> None:
        self._change_page(-1)

    def _draw_footer_text(self, painter: QPainter, text: str, rectangle: QRectF,
                          *, centered: bool = True, bottom: bool = False) -> None:
        metrics = QFontMetricsF(self.font(), self)
        width = metrics.horizontalAdvance(text)
        x = (rectangle.center().x() - width / 2 if centered else rectangle.right() - width)
        baseline = (rectangle.bottom() - metrics.descent() if bottom else
                    rectangle.center().y() + (metrics.ascent() - metrics.descent()) / 2)
        painter.drawText(QPointF(self._snap_text_pixel(x), self._snap_text_pixel(baseline)), text)

    def _ensure_text_layer(self) -> None:
        proposal_state = ((
            self._proposal_event_type,
            self._proposal["title"],
            self._proposal.get("risk_hint", ""),
            tuple((action_id, tuple(rect.getCoords())) for action_id, _label, rect in self._proposal_buttons),
        ) if self._proposal is not None else None)
        key = (self._page_layout_key, self.size().width(), self.size().height(), self._device_key(),
               self._text_rect, len(self._pages), self._page_index, bool(self._conversation_link),
               current_theme(), proposal_state)
        if key == self._text_layer_key and not self._text_layer.isNull():
            return
        ratio = self.devicePixelRatioF()
        layer = QImage(math.ceil(self.width() * ratio), math.ceil(self.height() * ratio),
                       QImage.Format.Format_ARGB32_Premultiplied)
        layer.setDevicePixelRatio(ratio)
        layer.setDotsPerMeterX(round(self.logicalDpiX() / .0254))
        layer.setDotsPerMeterY(round(self.logicalDpiY() / .0254))
        # DirectWrite can otherwise use RGB subpixel coverage over the painted
        # white card, leaving colored/soft edges on this translucent window.
        # Transparent native-resolution text uses grayscale coverage and keeps
        # colored emoji. This layer is never enlarged or reduced for display.
        layer.fill(Qt.GlobalColor.transparent)
        text = QPainter(layer)
        text.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        if self._proposal is not None:
            dark = current_theme() == "dark"
            is_error = self._proposal_event_type == "error"
            badge_text = "检测到异常 · 主动提案" if is_error else "情境协助 · 主动提案"
            text.setFont(self._proposal_meta_font)
            text.setPen(QColor(("#f4a688" if dark else "#be4520") if is_error else ("#a9cef4" if dark else "#1e5b89")))
            text.drawText(self._proposal_badge_rect, Qt.AlignmentFlag.AlignCenter, badge_text)
            text.setPen(QColor("#99aac0" if dark else "#65788d"))
            text.drawText(self._proposal_close_rect, Qt.AlignmentFlag.AlignCenter, "×")
            text.setFont(self._proposal_title_font)
            text.setPen(QColor("#edf4fd" if dark else "#182b3e"))
            self._proposal_title_layout.draw(text, self._proposal_title_pos)
            text.setFont(self.font())
            text.setPen(QColor("#cad8e8" if dark else "#35495e"))
            self._layout.draw(text, self._text_origin())
            if not self._proposal_risk_rect.isEmpty():
                text.setFont(self._proposal_meta_font)
                text.setPen(QColor("#a4b6cb" if dark else "#4f667c"))
                self._proposal_risk_layout.draw(text, self._proposal_risk_pos)
            text.setFont(self._proposal_button_font)
            for action_id, label, rect in self._proposal_buttons:
                if action_id == "agent":
                    text.setPen(QColor("#102033" if dark else "#ffffff"))
                elif action_id == "explain":
                    text.setPen(QColor("#c7dff8" if dark else "#1f5a87"))
                else:
                    text.setPen(QColor("#9eb0c4" if dark else "#53677a"))
                text.drawText(rect, Qt.AlignmentFlag.AlignCenter, label)
        else:
            text.setFont(self.font())
            text.setPen(QColor(self._theme_color("#243449", "text")))
            self._layout.draw(text, self._text_origin())
            if len(self._pages) > 1:
                text.setPen(QColor(self._theme_color("#65788d", "muted")))
                footer = QRectF(self._text_rect.left(), self._text_rect.bottom(),
                                self._text_rect.width(), self._footer_height)
                self._draw_footer_text(text, f"{self._page_index + 1} / {len(self._pages)}", footer,
                                       centered=bool(self._conversation_link), bottom=True)
                if self._conversation_link:
                    for rectangle, label, enabled in ((self._previous_page_rect, "‹ 上页", self._page_index > 0),
                            (self._next_page_rect, "下页 ›", self._page_index + 1 < len(self._pages))):
                        text.setPen(QColor(self._theme_color("#415d78", "accent") if enabled
                                           else self._theme_color("#a4afba", "muted")))
                        self._draw_footer_text(text, label, rectangle)
        text.end()
        self._text_layer, self._text_layer_key = layer, key

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        painter.fillRect(self.rect(), Qt.GlobalColor.transparent)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        body = self._body_rect
        radius = (PROPOSAL_CORNER_RADIUS if self._proposal is not None else CORNER_RADIUS) * self._scale
        outline = QPainterPath()
        outline.addRoundedRect(body, radius, radius)
        if not self._tail_polygon.isEmpty():
            tail = QPainterPath()
            tail.addPolygon(self._tail_polygon)
            tail.closeSubpath()
            outline = outline.united(tail)
        painter.save()
        painter.translate(0, self._scale)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        for spread, alpha in ((5, 4), (3.5, 6), (2, 9)):
            shadow = QColor(0, 0, 0, alpha * 3) if current_theme() == "dark" else QColor(28, 49, 72, alpha)
            pen = QPen(shadow, spread * self._scale)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.drawPath(outline)
        painter.restore()
        dark = current_theme() == "dark"
        if self._proposal is not None:
            surface_color = QColor("#17212f" if dark else "#fcfdff")
            border_color = QColor("#2c3f56" if dark else "#d4e3f0")
        else:
            surface_color = QColor(self._theme_color("#fcfdff", "surface"))
            border_color = QColor(self._theme_color("#d7e3ee", "border"))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(surface_color)
        painter.drawPath(outline)
        if self._proposal is not None:
            is_error = self._proposal_event_type == "error"
            body_clip = QPainterPath()
            body_clip.addRoundedRect(body, radius, radius)
            painter.save()
            painter.setClipPath(body_clip)
            strip_rect = QRectF(body.left(), body.top(), body.width(), 3.5 * self._scale)
            accent_grad = QLinearGradient(strip_rect.topLeft(), strip_rect.topRight())
            if is_error:
                accent_grad.setColorAt(0.0, QColor("#e67b52" if dark else "#e16a3f"))
                accent_grad.setColorAt(1.0, QColor("#d96544" if dark else "#cc4d29"))
            else:
                accent_grad.setColorAt(0.0, QColor("#7fb4ea" if dark else "#2878b4"))
                accent_grad.setColorAt(1.0, QColor("#5c9ee0" if dark else "#3b92d0"))
            painter.fillRect(strip_rect, accent_grad)
            painter.restore()
        painter.setPen(QPen(border_color, max(.55, .85 * self._scale)))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(outline)
        if self._proposal is not None:
            is_error = self._proposal_event_type == "error"
            badge_bg = QColor(("#36221d" if dark else "#fff1eb") if is_error else ("#1c2e43" if dark else "#e7f2fb"))
            badge_border = QColor(("#59372e" if dark else "#f7d4c6") if is_error else ("#2f4763" if dark else "#cfe3f4"))
            painter.setPen(QPen(badge_border, max(.5, .75 * self._scale)))
            painter.setBrush(badge_bg)
            painter.drawRoundedRect(self._proposal_badge_rect, self._proposal_badge_rect.height() / 2,
                                    self._proposal_badge_rect.height() / 2)

            if self._hovered_button == "close":
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor("#223246" if dark else "#eaf2f9"))
                painter.drawEllipse(self._proposal_close_rect)

            if not self._proposal_risk_rect.isEmpty():
                risk_radius = 8.5 * self._scale
                painter.setPen(QPen(QColor("#2b3c52" if dark else "#dce8f3"), max(.5, .75 * self._scale)))
                painter.setBrush(QColor("#1c293a" if dark else "#f4f8fc"))
                painter.drawRoundedRect(self._proposal_risk_rect, risk_radius, risk_radius)
                bar_rect = QRectF(
                    self._proposal_risk_rect.left() + 5 * self._scale,
                    self._proposal_risk_rect.top() + 6 * self._scale,
                    3 * self._scale,
                    max(4.0, self._proposal_risk_rect.height() - 12 * self._scale),
                )
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(("#e7835e" if dark else "#df683f") if is_error else ("#7bb2e8" if dark else "#2b7cb8")))
                painter.drawRoundedRect(bar_rect, 1.5 * self._scale, 1.5 * self._scale)

            btn_radius = 8.5 * self._scale
            for action_id, _label, rect in self._proposal_buttons:
                hovered = self._hovered_button == action_id
                pressed = self._pressed_button == action_id
                if action_id == "agent":
                    grad = QLinearGradient(rect.topLeft(), rect.bottomRight())
                    if dark:
                        c1 = QColor("#b7d7f7" if hovered else "#9bc4ee")
                        c2 = QColor("#9dc4ee" if hovered else "#7faee4")
                    else:
                        c1 = QColor("#1f649a" if pressed else "#246da5" if hovered else "#2d82c2")
                        c2 = QColor("#1a5585" if pressed else "#1e5d8f" if hovered else "#246da5")
                    grad.setColorAt(0.0, c1)
                    grad.setColorAt(1.0, c2)
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(grad)
                elif action_id == "explain":
                    painter.setPen(QPen(QColor("#3c5573" if dark else "#c9dff2"), max(.55, .8 * self._scale)))
                    fill = (QColor("#2d435e" if hovered else "#223449") if dark
                            else QColor("#d9ebf9" if hovered else "#e7f2fb"))
                    painter.setBrush(fill)
                else:
                    painter.setPen(QPen(QColor("#2e3f54" if dark else "#d8e3ed"), max(.55, .8 * self._scale)))
                    fill = (QColor("#213042" if hovered else "#182331") if dark
                            else QColor("#edf4fa" if hovered else "#f8fbfe"))
                    painter.setBrush(fill)
                painter.drawRoundedRect(rect, btn_radius, btn_radius)
        self._ensure_text_layer()
        painter.drawImage(QPointF(0, 0), self._text_layer)

