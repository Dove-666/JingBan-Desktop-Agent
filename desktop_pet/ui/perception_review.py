"""Native, keyboard-accessible visual evidence for local perception decisions."""

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPalette
from PySide6.QtWidgets import QComboBox, QFormLayout, QHBoxLayout, QLabel, QVBoxLayout, QWidget


class ChangeGrid(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.scores = ()
        self.setMinimumHeight(100)
        self.setAccessibleName("前台窗口四行四列的平均像素差值")

    def set_scores(self, scores):
        values = tuple(scores) if len(scores) == 16 else ()
        if self.scores != values:
            self.scores = values
            self.setAccessibleDescription("，".join(f"{v * 100:.1f}%" for v in values) or "等待同窗口的第二次观察")
            self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        neutral = self.palette().color(QPalette.ColorRole.AlternateBase)
        dark = self.palette().color(QPalette.ColorRole.Window).lightness() < 128
        ink = self.palette().color(QPalette.ColorRole.WindowText)
        accent = QColor("#52bbbf" if dark else "#197b83")
        for i in range(16):
            x, y = i % 4, i // 4
            w, h = self.width() / 4, self.height() / 4
            rect = QRectF(x * w + 2, y * h + 2, w - 4, h - 4)
            value = self.scores[i] if self.scores else 0
            strength = min(1., value ** 0.5 * 1.6)
            fill = QColor.fromRgbF(*(a + (b - a) * strength for a, b in
                                     zip(neutral.getRgbF()[:3], accent.getRgbF()[:3])))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(fill)
            painter.drawRoundedRect(rect, 4, 4)
            painter.setPen(QColor("#ffffff") if fill.lightness() < 135 else QColor("#15343a"))
            if not self.scores:
                painter.setPen(ink)
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, f"{value * 100:.1f}%" if self.scores else "—")


class ScoreMeter(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(16)
        self.trace = {}

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(2, 5, self.width() - 4, 6)
        painter.setPen(Qt.PenStyle.NoPen)
        dark = self.palette().color(QPalette.ColorRole.Window).lightness() < 128
        painter.setBrush(QColor("#35485a" if dark else "#dce7eb"))
        painter.drawRoundedRect(rect, 3, 3)
        if "score" not in self.trace:
            return
        score = min(1., max(0., self.trace["score"]))
        threshold = min(1., max(0., self.trace["threshold"]))
        above = self.trace["score"] >= self.trace["threshold"]
        painter.setBrush(QColor(("#49b2b8" if dark else "#218991") if above else ("#8399ae" if dark else "#788b9e")))
        painter.drawRoundedRect(QRectF(rect.x(), rect.y(), rect.width() * score, rect.height()), 3, 3)
        painter.setPen(QColor("#e2f0f4" if dark else "#173e48"))
        x = int(rect.x() + rect.width() * threshold)
        painter.drawLine(x, 2, x, 13)


class DecisionComparison(QWidget):
    def __init__(self, controller, actions, reasons):
        super().__init__()
        self.controller = controller
        self.actions = actions
        self.reasons = reasons
        self.layout_box = QVBoxLayout(self)
        self.layout_box.setContentsMargins(0, 4, 0, 4)
        form = QFormLayout()
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.source = QComboBox()
        self.source.addItem("内置示例 · 编辑器构建失败", True)
        self.source.addItem("本次最近的自动决策", False)
        form.addRow("事件", self.source)
        self.feedback = QComboBox()
        for label, pair in (("三次少提同类", ("mute_similar", 3)), ("一次少提同类", ("mute_similar", 1)),
                            ("一次这次不用", ("dismiss", 1)), ("一次接受帮助", ("accept_agent", 1))):
            self.feedback.addItem(label, pair)
        form.addRow("假设反馈", self.feedback)
        self.layout_box.addLayout(form)
        row = QHBoxLayout()
        row.setSpacing(14)
        self.outputs = []
        for title in ("原始决策", "加入反馈后"):
            stack = QVBoxLayout()
            heading = QLabel(title)
            heading.setObjectName("adaptiveTileHeading")
            action = QLabel()
            action.setObjectName("adaptiveCardTitle")
            meter = ScoreMeter()
            detail = QLabel()
            detail.setObjectName("adaptiveTileMeta")
            detail.setWordWrap(True)
            stack.addWidget(heading)
            stack.addWidget(action)
            stack.addWidget(meter)
            stack.addWidget(detail)
            stack.addStretch(1)
            row.addLayout(stack, 1)
            self.outputs.append((action, meter, detail))
        self.layout_box.addLayout(row)
        note = QLabel("竖线标记发言门槛。两侧使用同一事件、时刻与发言配额，试算只在本机内存中进行。")
        note.setWordWrap(True)
        note.setObjectName("adaptiveTileMeta")
        self.layout_box.addWidget(note)
        self.source.currentIndexChanged.connect(self.refresh)
        self.feedback.currentIndexChanged.connect(self.refresh)
        self.set_available(False)

    def set_available(self, available):
        self.source.model().item(1).setEnabled(available)
        if not available and self.source.currentIndex() == 1:
            self.source.setCurrentIndex(0)

    def refresh(self):
        compare = getattr(self.controller, "replay_decision", None)
        if not callable(compare):
            return
        before, after = compare(*self.feedback.currentData(), example=self.source.currentData())
        for trace, (label, meter, detail) in zip((before, after), self.outputs):
            label.setText(self.actions.get(trace["action"], trace["action"]))
            meter.trace = trace
            meter.update()
            reason = self.reasons.get(trace["reason"], trace["reason"])
            figures = f"得分 {trace['score']:.3f}  /  门槛 {trace['threshold']:.3f}" if "score" in trace else "提前结束评分"
            detail.setText(f"{figures}\n{reason}")
