"""Explicit, local-first controls for the optional perception controller.

This widget never captures the desktop, calls an API, or persists an image.
The controller supplies already filtered details and session events.
"""

from dataclasses import replace
from datetime import datetime
import re

from PySide6.QtCore import QEvent, QTimer, Qt
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView, QBoxLayout, QComboBox, QDoubleSpinBox, QFormLayout, QFrame, QGroupBox,
    QHBoxLayout, QHeaderView, QLabel, QMessageBox, QPlainTextEdit, QProgressBar,
    QPushButton, QScrollArea, QSizePolicy, QSpinBox, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

from .settings_widgets import CollapsibleSection, SettingsToggle
from .perception_review import ChangeGrid, DecisionComparison
from .theme import style_widget


def _label(text: str, name: str = "hint") -> QLabel:
    label = QLabel(text)
    label.setObjectName(name)
    label.setWordWrap(True)
    label.setTextFormat(Qt.TextFormat.PlainText)
    return label


def _terms(text: str) -> tuple[str, ...]:
    """Accept comma/newline lists while keeping user order and useful casing."""
    result = []
    seen = set()
    for value in re.split(r"[,，\r\n]+", text):
        value = value.strip()
        if value and value.casefold() not in seen:
            seen.add(value.casefold())
            result.append(value)
    return tuple(result)


def _one_line(value: object, maximum: int = 600) -> str:
    return " ".join(str(value).split())[:maximum]


_ACTIONS = {"quiet": "保持安静", "expression": "更新表情", "motion": "只做动作", "speak": "发表评论", "propose": "主动提案", "saving": "正在保存评论"}
_REASONS = {
    "no_actionable_event": "模型未发现适合互动的内容",
    "low_importance": "内容重要度较低",
    "low_confidence": "识别置信度不足",
    "no_reply": "模型没有提供评论内容",
    "cooldown": "主动发言冷却中",
    "hourly_limit": "已达到每小时主动发言上限",
    "important_event": "发现重要情境",
    "companion_event": "发现适合陪伴评论的内容",
    "proactive_proposal": "发现可协助情境，发起主动提案",
    "manual_proposal": "按请求分析并生成主动提案",
    "low_adaptive_score": "综合可打扰评分未达动态阈值",
    "user_away": "摄像头检测到暂时离席，暂停打扰",
    "user_busy": "用户正在操作，暂不打扰",
    "resolved": "问题已解决，取消提醒",
    "no_new_evidence": "没有新失败证据，保持安静",
    "cancelled": "已取消展示，未消耗发言次数",
    "user_idle": "用户长时间无操作，暂停互动",
    "disabled": "屏幕感知尚未启用",
    "invalid_clock": "计时信息异常",
    "invalid_settings": "感知设置无效",
    "invalid_event": "模型分析结果无效",
    "manual_comment": "用户请求评论当前画面",
    "saving": "正在保存，尚未展示气泡",
    "save_failed": "评论保存失败，未消耗发言次数",
    "saved_only": "已存入对话，未展示气泡",
    "not_displayed": "未展示气泡，未消耗发言次数",
    "analysis_failed": "识别请求失败",
    "analysis_recovered": "识别已恢复",
    "permission_save_failed": "设置保存失败",
    "device_error": "摄像头设备错误",
    "context_expression": "按语境更新表情",
    "auto_expression_disabled": "自动表情已关闭",
}


ADAPTIVE_CARD_STYLE = """
QComboBox::drop-down { border: 0px; background: transparent; width: 24px; }
QFrame#adaptiveEngineCard {
    background: qlineargradient(x1:0, y1:0, x2:0.4, y2:1, stop:0 #ffffff, stop:0.6 #f6fafe, stop:1 #eef6fd);
    border: 1px solid #d5e4f1;
    border-radius: 14px;
}
QLabel#adaptiveCardTitle {
    font-size: 14px;
    font-weight: 600;
    color: #182b3e;
    background: transparent;
}
QLabel#adaptiveCardSubtitle {
    font-size: 11px;
    color: #536b82;
    background: transparent;
}
QPushButton#resetAdaptivePreferences {
    background: #ffffff;
    border: 1px solid #cfdfee;
    border-radius: 8px;
    padding: 4px 10px;
    font-size: 12px;
    color: #35587a;
}
QPushButton#resetAdaptivePreferences:hover:enabled {
    background: #e9f3fc;
    border-color: #aac9e6;
}
QFrame#adaptiveTileInterruptibility, QFrame#adaptiveTileDualModal, QFrame#adaptiveTileScore {
    background: rgba(255, 255, 255, 0.85);
    border: 1px solid #ddeaf5;
    border-radius: 10px;
}
QLabel#adaptiveTileHeading {
    font-size: 11px;
    font-weight: 600;
    color: #5a7188;
    background: transparent;
}
QLabel#adaptiveInterruptValue, QLabel#adaptiveScoreValue {
    font-size: 19px;
    font-weight: 700;
    color: #1d5785;
    background: transparent;
}
QLabel#adaptiveCategoryBadge, QLabel#adaptiveDualBadge, QLabel#adaptiveDecisionTag {
    background: #e7f2fb;
    border: 1px solid #cce1f3;
    border-radius: 9px;
    padding: 2px 8px;
    font-size: 11px;
    font-weight: 600;
    color: #1f5b89;
}
QLabel#adaptiveDualBadge[state="away"] {
    background: #fff1eb;
    border-color: #f4d2c5;
    color: #b84420;
}
QLabel#adaptiveDualBadge[state="relaxed"] {
    background: #e8f6ef;
    border-color: #c5e6d4;
    color: #1e6b48;
}
QLabel#adaptiveDecisionTag[outcome="propose"] {
    background: #fff0ea;
    border-color: #f4d2c5;
    color: #be4722;
}
QLabel#adaptiveDecisionTag[outcome="speak"] {
    background: #e8f6ef;
    border-color: #c5e6d4;
    color: #1e6b48;
}
QLabel#adaptiveTileMeta {
    font-size: 11px;
    color: #52687e;
    background: transparent;
}
QProgressBar#adaptiveInterruptBar {
    background: #e4eef7;
    border: none;
    border-radius: 3px;
    max-height: 6px;
    min-height: 6px;
}
QProgressBar#adaptiveInterruptBar::chunk {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #2878b4, stop:1 #52a4df);
    border-radius: 3px;
}
QPlainTextEdit#adaptiveTimelineView, QTableWidget#adaptivePreferencesTable {
    background: rgba(255, 255, 255, 0.94);
    border: 1px solid #dbe7f3;
    border-radius: 8px;
    font-size: 12px;
    color: #2c4156;
    gridline-color: transparent;
}
QTableWidget#adaptivePreferencesTable::item {
    padding: 4px 6px;
    border-bottom: 1px solid #ebf2f9;
}
QHeaderView::section {
    background: #eff6fc;
    color: #3f5b76;
    border: none;
    border-bottom: 1px solid #dbe7f3;
    padding: 5px 6px;
    font-size: 11px;
    font-weight: 600;
}
QWidget#adaptiveDetailsSection QToolButton {
    background: #e9f3fc;
    border: 1px solid #cfe0f0;
    border-radius: 9px;
    padding: 6px 10px;
    color: #1f4f78;
    font-size: 12px;
    font-weight: 600;
    text-align: left;
}
QWidget#adaptiveDetailsSection QToolButton:hover {
    background: #dfeefb;
    border-color: #b7d2eb;
}
QFrame#adaptiveFunnelStrip {
    background: rgba(255, 255, 255, 0.78);
    border: 1px solid #dbe8f4;
    border-radius: 10px;
}
QLabel#adaptiveFunnelBadge {
    background: #e7f2fb;
    border: 1px solid #cce1f3;
    border-radius: 8px;
    padding: 2px 8px;
    font-size: 11px;
    font-weight: 600;
    color: #1f5b89;
}
QLabel#adaptiveFunnelBadge[state="filtered"] {
    background: #e8f6ef;
    border-color: #c5e6d4;
    color: #1e6b48;
}
QLabel#adaptiveFunnelBadge[state="passed"] {
    background: #eff5fd;
    border-color: #c8ddf4;
    color: #1d5785;
}
QLabel#adaptiveFunnelMeta {
    font-size: 11px;
    color: #52687e;
    background: transparent;
}
QLabel#adaptiveFunnelSavings {
    font-size: 11px;
    font-weight: 600;
    color: #1e6b48;
    background: transparent;
}
QFrame#adaptiveEngineCard[auraTheme="dark"] {
    background: qlineargradient(x1:0, y1:0, x2:0.4, y2:1, stop:0 #1b2738, stop:1 #131c29);
    border: 1px solid #2b3f57;
}
QFrame#adaptiveEngineCard[auraTheme="dark"] QLabel#adaptiveCardTitle {
    color: #edf4fd;
}
QFrame#adaptiveEngineCard[auraTheme="dark"] QLabel#adaptiveCardSubtitle {
    color: #9cb0c7;
}
QFrame#adaptiveEngineCard[auraTheme="dark"] QPushButton#resetAdaptivePreferences {
    background: #202f43;
    border-color: #354c68;
    color: #c7dff8;
}
QFrame#adaptiveEngineCard[auraTheme="dark"] QPushButton#resetAdaptivePreferences:hover:enabled {
    background: #2b405a;
}
QFrame#adaptiveEngineCard[auraTheme="dark"] QFrame#adaptiveTileInterruptibility,
QFrame#adaptiveEngineCard[auraTheme="dark"] QFrame#adaptiveTileDualModal,
QFrame#adaptiveEngineCard[auraTheme="dark"] QFrame#adaptiveTileScore {
    background: rgba(18, 28, 40, 0.88);
    border-color: #2b3e55;
}
QFrame#adaptiveEngineCard[auraTheme="dark"] QLabel#adaptiveTileHeading {
    color: #91a6be;
}
QFrame#adaptiveEngineCard[auraTheme="dark"] QLabel#adaptiveInterruptValue,
QFrame#adaptiveEngineCard[auraTheme="dark"] QLabel#adaptiveScoreValue {
    color: #9ac6f2;
}
QFrame#adaptiveEngineCard[auraTheme="dark"] QLabel#adaptiveCategoryBadge,
QFrame#adaptiveEngineCard[auraTheme="dark"] QLabel#adaptiveDualBadge,
QFrame#adaptiveEngineCard[auraTheme="dark"] QLabel#adaptiveDecisionTag {
    background: #1f3248;
    border-color: #355070;
    color: #b7d7f8;
}
QFrame#adaptiveEngineCard[auraTheme="dark"] QLabel#adaptiveDualBadge[state="away"],
QFrame#adaptiveEngineCard[auraTheme="dark"] QLabel#adaptiveDecisionTag[outcome="propose"] {
    background: #3a241f;
    border-color: #673e34;
    color: #f6b399;
}
QFrame#adaptiveEngineCard[auraTheme="dark"] QLabel#adaptiveDualBadge[state="relaxed"],
QFrame#adaptiveEngineCard[auraTheme="dark"] QLabel#adaptiveDecisionTag[outcome="speak"] {
    background: #1c352a;
    border-color: #2f5c49;
    color: #9be0bd;
}
QFrame#adaptiveEngineCard[auraTheme="dark"] QLabel#adaptiveTileMeta {
    color: #9eb2c8;
}
QFrame#adaptiveEngineCard[auraTheme="dark"] QProgressBar#adaptiveInterruptBar {
    background: #233348;
}
QFrame#adaptiveEngineCard[auraTheme="dark"] QProgressBar#adaptiveInterruptBar::chunk {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #6ca5e3, stop:1 #9bc7f4);
}
QFrame#adaptiveEngineCard[auraTheme="dark"] QPlainTextEdit#adaptiveTimelineView,
QFrame#adaptiveEngineCard[auraTheme="dark"] QTableWidget#adaptivePreferencesTable {
    background: #131d2a;
    border-color: #2b3e55;
    color: #d6e4f2;
    gridline-color: transparent;
}
QFrame#adaptiveEngineCard[auraTheme="dark"] QTableWidget#adaptivePreferencesTable::item {
    border-bottom: 1px solid #223246;
}
QFrame#adaptiveEngineCard[auraTheme="dark"] QHeaderView::section {
    background: #1a2738;
    color: #b2c5db;
    border-bottom-color: #2b3e55;
}
QFrame#adaptiveEngineCard[auraTheme="dark"] QWidget#adaptiveDetailsSection QToolButton {
    background: #1b293b;
    border: 1px solid #2d435d;
    color: #b8d5f2;
}
QFrame#adaptiveEngineCard[auraTheme="dark"] QWidget#adaptiveDetailsSection QToolButton:hover {
    background: #23354c;
    border-color: #3b587a;
}
QFrame#adaptiveEngineCard[auraTheme="dark"] QFrame#adaptiveFunnelStrip {
    background: rgba(18, 28, 40, 0.85);
    border-color: #2b3e55;
}
QFrame#adaptiveEngineCard[auraTheme="dark"] QLabel#adaptiveFunnelBadge {
    background: #1f3248;
    border-color: #355070;
    color: #b7d7f8;
}
QFrame#adaptiveEngineCard[auraTheme="dark"] QLabel#adaptiveFunnelBadge[state="filtered"] {
    background: #1c352a;
    border-color: #2f5c49;
    color: #9be0bd;
}
QFrame#adaptiveEngineCard[auraTheme="dark"] QLabel#adaptiveFunnelBadge[state="passed"] {
    background: #1c2f46;
    border-color: #335175;
    color: #a9d0f7;
}
QFrame#adaptiveEngineCard[auraTheme="dark"] QLabel#adaptiveFunnelMeta {
    color: #9eb2c8;
}
QFrame#adaptiveEngineCard[auraTheme="dark"] QLabel#adaptiveFunnelSavings {
    color: #9be0bd;
}
"""


def _event_value(key: object, value: object) -> str:
    text = _one_line(value)
    labels = _ACTIONS if key in ("动作", "action") else _REASONS if key in ("原因", "reason") else {}
    return f"{labels[text]}（{text}）" if text in labels else text


class PerceptionPanel(QWidget):
    """An embeddable fourth tab; settings remain owned by the controller."""

    def __init__(self, controller, parent=None, *, embedded=False) -> None:
        super().__init__(parent)
        self.controller = controller
        self._preview_image = QImage()
        self._preview_retained = False
        self._countdown_remaining = 0
        self._revoking_permissions = False
        self._observation_timer = QTimer(self)
        self._observation_timer.setInterval(1000)
        self._observation_timer.timeout.connect(self._advance_observation_countdown)
        self.setObjectName("perceptionPanel")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self._runtime_info = {}
        runtime_row = QHBoxLayout()
        self.runtime_label = _label("屏幕感知状态由控制器实时提供。", "status")
        self.runtime_label.setObjectName("perceptionRuntimeSummary")
        runtime_row.addWidget(self.runtime_label, 1)
        self.pause_button = QPushButton("暂停感知")
        self.pause_button.setObjectName("togglePerceptionPause")
        setter = getattr(controller, "set_paused", None)
        self.pause_button.setEnabled(callable(setter))
        if callable(setter):
            self.pause_button.clicked.connect(lambda: setter(not getattr(controller, "paused", False)))
        runtime_row.addWidget(self.pause_button)
        outer.addLayout(runtime_row)
        self.runtime_error_label = _label("", "error")
        self.runtime_error_label.setObjectName("perceptionRuntimeError")
        self.runtime_error_label.hide()
        outer.addWidget(self.runtime_error_label)
        self.pause_notice = QWidget()
        pause_row = QHBoxLayout(self.pause_notice)
        pause_row.setContentsMargins(12, 6, 12, 6)
        self.pause_text = _label("本次运行已暂停屏幕感知，不截图、不发起分析。", "status")
        pause_row.addWidget(self.pause_text, 1)
        self.resume_button = QPushButton("恢复感知")
        self.resume_button.setObjectName("resumePerceptionButton")
        self.resume_button.clicked.connect(lambda: self.controller.set_paused(False))
        pause_row.addWidget(self.resume_button)
        outer.addWidget(self.pause_notice)
        self.pause_notice.setVisible(bool(getattr(controller, "paused", False)))
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        outer.addWidget(self.scroll)
        contents = QWidget()
        self.scroll.setWidget(contents)
        layout = QVBoxLayout(contents)
        layout.setContentsMargins(*((0, 2, 6, 12) if embedded else (18, 18, 18, 18)))
        layout.setSpacing(14)

        consent = QGroupBox("观察权限")
        consent_layout = QVBoxLayout(consent)
        self.enabled_checkbox = SettingsToggle("观察当前屏幕")
        self.enabled_checkbox.setObjectName("perceptionEnabled")
        self.enabled_checkbox.setToolTip("仅观察前台窗口，预览只保留在内存。重新开启后需保存设置。")
        self.enabled_checkbox.toggled.connect(self._enabled_toggled)
        consent_layout.addWidget(self.enabled_checkbox)
        self.remote_checkbox = SettingsToggle("允许发送画面给模型")
        self.remote_checkbox.setObjectName("perceptionAllowRemote")
        self.remote_checkbox.setToolTip("允许向已配置 API 发送低分辨率前台画面和窗口标题；开启时需单独确认。")
        self.remote_checkbox.toggled.connect(self._confirm_remote)
        consent_layout.addWidget(self.remote_checkbox)
        self.scope_checkbox = SettingsToggle("仅观察选定窗口")
        self.scope_checkbox.setToolTip("保存后用三秒倒计时选择前台窗口。重新启动后要再次选择。")
        consent_layout.addWidget(self.scope_checkbox)
        self.consent_hint = _label("")
        consent_layout.addWidget(self.consent_hint)
        self._approved_origin = ""
        layout.addWidget(consent)

        interaction = QFormLayout()
        self.commentary_mode_combo = QComboBox()
        self.commentary_mode_combo.setObjectName("perceptionCommentaryMode")
        self.commentary_mode_combo.setAccessibleName("屏幕感知互动风格")
        self.commentary_mode_combo.addItem("陪伴评论", "companion")
        self.commentary_mode_combo.addItem("只在重要时说话", "quiet")
        self.commentary_mode_combo.setToolTip("陪伴评论会回应视频等日常内容；安静模式只在重要时说话。")
        interaction.addRow("互动风格", self.commentary_mode_combo)

        parameters = QWidget()
        form = QFormLayout(parameters)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.observation_interval_input = self._spin("observationInterval", 5, 30)
        form.addRow("本地观察间隔（秒）", self.observation_interval_input)
        self.analysis_interval_input = self._spin("analysisInterval", 30, 600)
        form.addRow("远程分析最短间隔（秒）", self.analysis_interval_input)
        self.change_threshold_input = QDoubleSpinBox()
        self.change_threshold_input.setObjectName("perceptionChangeThreshold")
        self.change_threshold_input.setRange(0.01, 1.0)
        self.change_threshold_input.setDecimals(2)
        self.change_threshold_input.setSingleStep(0.01)
        form.addRow("画面变化阈值", self.change_threshold_input)
        self.speech_cooldown_input = self._spin("speechCooldown", 30, 1800)
        form.addRow("主动发言冷却（秒）", self.speech_cooldown_input)
        self.max_speeches_input = self._spin("maxSpeechesPerHour", 1, 30)
        form.addRow("每小时主动发言上限", self.max_speeches_input)
        self.idle_pause_input = self._spin("idlePause", 60, 7200)
        form.addRow("用户无操作暂停阈值（秒）", self.idle_pause_input)
        form.addRow(_label("与摄像头共享主动发言次数；手动评论不消耗次数。"))
        self.frequency_section = CollapsibleSection("更多选项", content=parameters)
        self.frequency_section.setObjectName("perceptionFrequencyOptions")

        privacy = QWidget()
        privacy_form = QFormLayout(privacy)
        privacy_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        privacy_form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        privacy_form.addRow(_label("隐私过滤可能遗漏敏感内容，可在此排除应用和窗口。"))
        self.privacy_keywords_input = QPlainTextEdit()
        self.privacy_keywords_input.setObjectName("perceptionPrivacyKeywords")
        self.privacy_keywords_input.setFixedHeight(70)
        self.privacy_keywords_input.setPlaceholderText("敏感窗口标题关键词，用逗号或换行分隔")
        privacy_form.addRow("敏感关键词", self.privacy_keywords_input)
        self.excluded_apps_input = QPlainTextEdit()
        self.excluded_apps_input.setObjectName("perceptionExcludedApps")
        self.excluded_apps_input.setFixedHeight(70)
        self.excluded_apps_input.setPlaceholderText("进程名称，例如 password-manager.exe；用逗号或换行分隔")
        privacy_form.addRow("排除进程", self.excluded_apps_input)
        self.privacy_section = CollapsibleSection("隐私保护", content=privacy)
        self.privacy_section.setObjectName("perceptionPrivacyOptions")

        buttons = QHBoxLayout()
        self.save_button = QPushButton("保存参数")
        self.save_button.setObjectName("savePerceptionSettings")
        self.save_button.clicked.connect(self._save)
        buttons.addWidget(self.save_button)
        self.observe_button = QPushButton("3 秒后本地观察")
        self.observe_button.setObjectName("observeLocallyNow")
        self.observe_button.clicked.connect(self._observe_now)
        buttons.addWidget(self.observe_button)
        self.comment_button = QPushButton("评论当前画面")
        self.comment_button.setObjectName("commentCurrentPreview")
        self.comment_button.clicked.connect(self._comment_current_preview)
        buttons.addWidget(self.comment_button)
        self.reset_button = QPushButton("清空本次事件")
        self.reset_button.setObjectName("resetPerceptionSession")
        self.reset_button.clicked.connect(self._reset_session)
        layout.addLayout(buttons)
        self.feedback_label = _label("", "error")
        self.feedback_label.hide()
        layout.addWidget(self.feedback_label)
        self.status_label = _label("", "status")
        self.status_label.setAccessibleName("屏幕感知状态")
        layout.addWidget(self.status_label)

        self.preview_label = _label("尚无本地预览。敏感或排除窗口不会显示画面。")
        self.preview_label.setObjectName("perceptionPreview")
        self.preview_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview_label.setMinimumHeight(160)
        self.preview_label.setMaximumHeight(250)
        self.preview_label.setMinimumWidth(1)
        self.preview_label.installEventFilter(self)
        layout.addWidget(self.preview_label)
        self.preview_status_label = _label("")
        self.preview_status_label.setObjectName("perceptionPreviewStatus")
        layout.addWidget(self.preview_status_label)
        self.observe_button.setToolTip("点击后切到目标应用。3 秒后仅做本地观察，不调用 API；返回这里可查看预览。")
        self.comment_button.setToolTip("将最近的安全预览发送给已配置模型。请先检查预览是否包含敏感内容。")

        self.adaptive_card = self._build_adaptive_card()
        layout.addWidget(self.adaptive_card)
        layout.addLayout(interaction)
        layout.addWidget(self.frequency_section)
        layout.addWidget(self.privacy_section)

        self.diagnostics_section = CollapsibleSection("运行详情")
        self.diagnostics_section.setObjectName("perceptionRuntimeDetails")
        diagnostics_layout = QVBoxLayout(self.diagnostics_section.content)
        diagnostics_layout.setContentsMargins(0, 4, 0, 4)
        diagnostics_layout.addWidget(_label("当前观察详情（经隐私过滤）"))
        self.details_view = QPlainTextEdit()
        self.details_view.setObjectName("perceptionDetails")
        self.details_view.setReadOnly(True)
        self.details_view.setFixedHeight(110)
        diagnostics_layout.addWidget(self.details_view)
        event_heading = QHBoxLayout()
        event_heading.addWidget(_label("本次事件（最近 30 条，不写入聊天历史）"), 1)
        event_heading.addWidget(self.reset_button)
        diagnostics_layout.addLayout(event_heading)
        self.history_view = QPlainTextEdit()
        self.history_view.setObjectName("perceptionHistory")
        self.history_view.setReadOnly(True)
        self.history_view.setFixedHeight(150)
        diagnostics_layout.addWidget(self.history_view)
        layout.addWidget(self.diagnostics_section)
        layout.addStretch()

        controller.settings_changed.connect(self._load_settings)
        service_signal = getattr(controller, "service_changed", None)
        if service_signal is not None:
            service_signal.connect(self._service_changed)
        controller.status_changed.connect(self._status_changed)
        controller.details_changed.connect(self._details_changed)
        controller.preview_changed.connect(self._preview_changed)
        controller.history_changed.connect(self._history_changed)
        self._load_settings(controller.settings)
        paused_signal = getattr(controller, "paused_changed", None)
        if paused_signal is not None:
            paused_signal.connect(self._paused_changed)
        self._status_changed(controller.status)
        self._preview_changed(getattr(controller, "preview", QImage()))
        self._details_changed(controller.details)
        self._history_changed(controller.history)
        runtime_signal = getattr(controller, "runtime_changed", None)
        if runtime_signal is not None:
            runtime_signal.connect(self._runtime_changed)
        adaptive_signal = getattr(controller, "adaptive_state_changed", None)
        if adaptive_signal is not None:
            adaptive_signal.connect(self._adaptive_changed)
        snapshot = getattr(controller, "runtime_snapshot", None)
        if callable(snapshot):
            self._runtime_changed(snapshot())
        adaptive_snapshot = getattr(controller, "adaptive_snapshot", None)
        if callable(adaptive_snapshot):
            self._adaptive_changed(adaptive_snapshot())
        self.scroll.viewport().installEventFilter(self)
        self._fit_evidence()

    def _build_adaptive_card(self) -> QFrame:
        card = QFrame()
        card.setObjectName("adaptiveEngineCard")
        style_widget(card, ADAPTIVE_CARD_STYLE)
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(14, 13, 14, 13)
        card_layout.setSpacing(10)

        header = QHBoxLayout()
        header.setSpacing(8)
        title_box = QVBoxLayout()
        title_box.setSpacing(2)
        title = QLabel("鲸鱼娘为什么开口")
        title.setObjectName("adaptiveCardTitle")
        self.daily_reason = _label("有了第一条屏幕事件后，这里会说明本次决定。", "adaptiveCardSubtitle")
        title_box.addWidget(title)
        title_box.addWidget(self.daily_reason)
        header.addLayout(title_box, 1)

        self.reset_preferences_button = QPushButton("重置学习偏好")
        self.reset_preferences_button.setObjectName("resetAdaptivePreferences")
        self.reset_preferences_button.setEnabled(callable(getattr(self.controller, "reset_adaptive_preferences", None)))
        self.reset_preferences_button.clicked.connect(self._reset_adaptive_preferences)
        card_layout.addLayout(header)
        self.replay_section = CollapsibleSection("比较同一事件的两次决策")
        replay_layout = QVBoxLayout(self.replay_section.content)
        replay_layout.setContentsMargins(0, 0, 0, 0)
        self.replay = DecisionComparison(self.controller, _ACTIONS, _REASONS)
        replay_layout.addWidget(self.replay)
        self.replay_section.expandedChanged.connect(lambda opened: self.replay.refresh() if opened else None)
        self.replay_section.setVisible(callable(getattr(self.controller, "replay_decision", None)))
        card_layout.addWidget(self.replay_section)

        self.evidence_section = CollapsibleSection("查看变化热图与评分依据")
        evidence = QVBoxLayout(self.evidence_section.content)
        evidence.setContentsMargins(0, 4, 0, 2)

        tiles_row = self.evidence_tiles = QHBoxLayout()
        tiles_row.setSpacing(8)

        # Tile 1: Interruptibility
        t1 = QFrame()
        t1.setObjectName("adaptiveTileInterruptibility")
        t1.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        t1l = QVBoxLayout(t1)
        t1l.setContentsMargins(10, 9, 10, 9)
        t1l.setSpacing(5)
        h1 = QLabel("当前可打扰度")
        h1.setObjectName("adaptiveTileHeading")
        t1l.addWidget(h1)
        r1 = QHBoxLayout()
        r1.setSpacing(6)
        self.adaptive_interrupt_value = QLabel("--")
        self.adaptive_interrupt_value.setObjectName("adaptiveInterruptValue")
        self.adaptive_category_badge = QLabel("等待观测")
        self.adaptive_category_badge.setObjectName("adaptiveCategoryBadge")
        r1.addWidget(self.adaptive_interrupt_value)
        r1.addWidget(self.adaptive_category_badge)
        r1.addStretch(1)
        t1l.addLayout(r1)
        self.adaptive_interrupt_bar = QProgressBar()
        self.adaptive_interrupt_bar.setObjectName("adaptiveInterruptBar")
        self.adaptive_interrupt_bar.setRange(0, 100)
        self.adaptive_interrupt_bar.setValue(0)
        self.adaptive_interrupt_bar.setTextVisible(False)
        t1l.addWidget(self.adaptive_interrupt_bar)
        self.adaptive_rhythm_label = QLabel("2 分钟切换 0 次 · 停留 0 秒")
        self.adaptive_rhythm_label.setObjectName("adaptiveTileMeta")
        self.adaptive_rhythm_label.setWordWrap(True)
        t1l.addWidget(self.adaptive_rhythm_label)
        tiles_row.addWidget(t1, 1)

        # Tile 2: Dual-modal & Episodic Buffer
        t2 = QFrame()
        t2.setObjectName("adaptiveTileDualModal")
        t2.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        t2l = QVBoxLayout(t2)
        t2l.setContentsMargins(10, 9, 10, 9)
        t2l.setSpacing(6)
        h2 = QLabel("双模态融合 · 情景")
        h2.setObjectName("adaptiveTileHeading")
        t2l.addWidget(h2)
        self.adaptive_dual_badge = QLabel("屏幕单独观测")
        self.adaptive_dual_badge.setObjectName("adaptiveDualBadge")
        self.adaptive_dual_badge.setProperty("state", "neutral")
        self.adaptive_dual_badge.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        t2l.addWidget(self.adaptive_dual_badge)
        self.adaptive_episodic_summary = QLabel("短期情景轨迹：0 / 8 条")
        self.adaptive_episodic_summary.setObjectName("adaptiveTileMeta")
        t2l.addWidget(self.adaptive_episodic_summary)
        self.adaptive_last_action_label = QLabel("当前轨迹：暂无记录")
        self.adaptive_last_action_label.setObjectName("adaptiveTileMeta")
        self.adaptive_last_action_label.setWordWrap(True)
        t2l.addWidget(self.adaptive_last_action_label)
        t2l.addStretch(1)
        tiles_row.addWidget(t2, 1)

        # Tile 3: Score breakdown
        t3 = QFrame()
        t3.setObjectName("adaptiveTileScore")
        t3.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        t3l = QVBoxLayout(t3)
        t3l.setContentsMargins(10, 9, 10, 9)
        t3l.setSpacing(5)
        h3 = QLabel("综合决策打分")
        h3.setObjectName("adaptiveTileHeading")
        t3l.addWidget(h3)
        r3 = QHBoxLayout()
        r3.setSpacing(6)
        self.adaptive_score_value = QLabel("--")
        self.adaptive_score_value.setObjectName("adaptiveScoreValue")
        self.adaptive_decision_tag = QLabel("待评估")
        self.adaptive_decision_tag.setObjectName("adaptiveDecisionTag")
        self.adaptive_decision_tag.setProperty("outcome", "quiet")
        r3.addWidget(self.adaptive_score_value)
        r3.addWidget(self.adaptive_decision_tag)
        r3.addStretch(1)
        t3l.addLayout(r3)
        self.adaptive_score_breakdown = QLabel("重要 -- · 置信 -- · 可打扰 -- · 偏好 --")
        self.adaptive_score_breakdown.setObjectName("adaptiveTileMeta")
        self.adaptive_score_breakdown.setWordWrap(True)
        t3l.addWidget(self.adaptive_score_breakdown)
        self.adaptive_cooldown_label = QLabel("有效冷却：按默认策略")
        self.adaptive_cooldown_label.setObjectName("adaptiveTileMeta")
        t3l.addWidget(self.adaptive_cooldown_label)
        t3l.addStretch(1)
        tiles_row.addWidget(t3, 1)

        evidence.addLayout(tiles_row)

        funnel_strip = QFrame()
        funnel_strip.setObjectName("adaptiveFunnelStrip")
        f_layout = self.funnel_layout = QHBoxLayout(funnel_strip)
        f_layout.setContentsMargins(10, 7, 10, 7)
        f_layout.setSpacing(8)
        self.adaptive_funnel_badge = QLabel("三层预筛选 · 待观测")
        self.adaptive_funnel_badge.setObjectName("adaptiveFunnelBadge")
        self.adaptive_funnel_badge.setProperty("state", "idle")
        self.adaptive_funnel_badge.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.adaptive_funnel_grid_label = QLabel("4×4 网格：-- · dHash：--")
        self.adaptive_funnel_grid_label.setWordWrap(True)
        self.adaptive_funnel_grid_label.setObjectName("adaptiveFunnelMeta")
        self.adaptive_funnel_savings_label = QLabel("本地拦截 0 / 0 次")
        self.adaptive_funnel_savings_label.setObjectName("adaptiveFunnelSavings")
        f_layout.addWidget(self.adaptive_funnel_badge)
        f_layout.addWidget(self.adaptive_funnel_grid_label, 1)
        f_layout.addWidget(self.adaptive_funnel_savings_label)
        evidence.addWidget(funnel_strip)
        self.change_grid = ChangeGrid()
        evidence.addWidget(self.change_grid)
        evidence.addWidget(_label("每格显示相对同窗口基准帧的平均像素差。首次观察或切换窗口时没有可比较的基准。", "adaptiveTileMeta"))
        card_layout.addWidget(self.evidence_section)

        self.adaptive_details_section = CollapsibleSection("近期情景与提醒偏好")
        self.adaptive_details_section.setObjectName("adaptiveDetailsSection")
        dl = QVBoxLayout(self.adaptive_details_section.content)
        dl.setContentsMargins(0, 4, 0, 2)
        dl.setSpacing(6)
        dl.addWidget(_label("近期屏幕情景时间线（仅纯文本摘要，传给 VLM 辅助连续性理解）"))
        self.adaptive_timeline_view = QPlainTextEdit()
        self.adaptive_timeline_view.setObjectName("adaptiveTimelineView")
        self.adaptive_timeline_view.setReadOnly(True)
        self.adaptive_timeline_view.setFixedHeight(74)
        self.adaptive_timeline_view.setPlainText("暂无短期情景轨迹。")
        dl.addWidget(self.adaptive_timeline_view)

        dl.addWidget(_label("选择一行可恢复该类提醒的初始偏好。"))
        self.adaptive_preferences_table = QTableWidget(0, 6)
        self.adaptive_preferences_table.setObjectName("adaptivePreferencesTable")
        self.adaptive_preferences_table.setHorizontalHeaderLabels([
            "场景类别", "事件类型", "样本数", "EMA 奖励", "门槛偏移", "冷却倍率",
        ])
        self.adaptive_preferences_table.setShowGrid(False)
        self.adaptive_preferences_table.verticalHeader().setVisible(False)
        self.adaptive_preferences_table.verticalHeader().setDefaultSectionSize(29)
        self.adaptive_preferences_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.adaptive_preferences_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.adaptive_preferences_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.adaptive_preferences_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.adaptive_preferences_table.setMinimumHeight(106)
        self.adaptive_preferences_table.setMaximumHeight(152)
        dl.addWidget(self.adaptive_preferences_table)
        pref_buttons = QHBoxLayout()
        self.restore_preference = QPushButton("恢复选中偏好")
        self.restore_preference.setEnabled(False)
        self.restore_preference.clicked.connect(self._restore_selected)
        self.adaptive_preferences_table.itemSelectionChanged.connect(
            lambda: self.restore_preference.setEnabled(bool(self.adaptive_preferences_table.selectedItems())))
        pref_buttons.addWidget(self.restore_preference)
        pref_buttons.addStretch()
        pref_buttons.addWidget(self.reset_preferences_button)
        dl.addLayout(pref_buttons)
        self.snooze_controls = QWidget()
        snooze_row = QHBoxLayout(self.snooze_controls)
        snooze_row.setContentsMargins(0, 0, 0, 0)
        self.snooze_list = QComboBox()
        self.snooze_list.setAccessibleName("静音中的应用与恢复时间")
        snooze_row.addWidget(self.snooze_list, 1)
        restore = QPushButton("提前解除静音")
        restore.clicked.connect(lambda: self.controller.clear_app_snooze(self.snooze_list.currentData()))
        snooze_row.addWidget(restore)
        self.snooze_controls.hide()
        dl.addWidget(self.snooze_controls)
        card_layout.addWidget(self.adaptive_details_section)
        return card

    def _fit_evidence(self):
        direction = (QBoxLayout.Direction.TopToBottom if self.scroll.viewport().width() < 680
                     else QBoxLayout.Direction.LeftToRight)
        self.evidence_tiles.setDirection(direction)
        self.funnel_layout.setDirection(direction)

    def _restore_selected(self):
        table = self.adaptive_preferences_table
        item = table.item(table.currentRow(), 0)
        restore = getattr(self.controller, "reset_single_preference", None)
        if item is not None and callable(restore):
            restore(*item.data(Qt.ItemDataRole.UserRole))

    def _reset_adaptive_preferences(self) -> None:
        resetter = getattr(self.controller, "reset_adaptive_preferences", None)
        if not callable(resetter):
            return
        answer = QMessageBox.question(
            self, "重置自适应学习偏好",
            "确定清除已学习的分场景 EMA 偏好权重并恢复默认打扰阈值吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            resetter()

    def _runtime_changed(self, info):
        if not isinstance(info, dict):
            return
        self._runtime_info = info
        messages = [str(info.get("persistenceWarning") or "")]
        if info.get("analysisError"):
            messages.append("上次识别失败：" + str(info["analysisError"]) + " 请检查 API 设置后重新评论；成功识别后会解除提示。")
        self.runtime_error_label.setText("\n".join(message for message in messages if message))
        self.runtime_error_label.setVisible(any(messages))
        presenting = bool(info.get("presenting"))
        mode = "演示中" if presenting else "已暂停" if info.get("paused") else ("观察中" if info.get("enabled") else "已关闭")
        remote = "允许远程" if info.get("allowRemote") else "仅本地"
        next_observation = info.get("nextObservationSeconds")
        observation = f"下次观察 {next_observation} 秒" if next_observation is not None else "观察计时已停止"
        last = info.get("lastAnalysisAgeSeconds")
        success = f"上次分析 {last} 秒前" if last is not None else "尚无成功分析"
        self.runtime_label.setText(
            f"{mode} · {remote} · {observation}\n"
            f"发言冷却 {info.get('cooldownSeconds', 0)} 秒 · 本小时剩余 {info.get('hourlyRemaining', 0)} 次 · "
            f"分析间隔剩余 {info.get('nextAnalysisSeconds', 0)} 秒 · {success}"
        )
        self.pause_button.setText("演示中" if presenting else "恢复感知" if info.get("paused") else "暂停感知")
        self.pause_button.setEnabled(not presenting and callable(getattr(self.controller, "set_paused", None)))
        self.resume_button.setVisible(not presenting)
        self.pause_text.setText("演示中。请在托盘或常规设置结束演示，已发出的请求无法撤回。"
                                if presenting else "本次运行已暂停屏幕感知，不截图、不发起分析。")
        self._refresh_consent_hint()
        self._update_preview_status()
        if isinstance(info.get("adaptive"), dict):
            self._adaptive_changed(info["adaptive"])

    @staticmethod
    def _repolish(widget) -> None:
        style = widget.style()
        if style is not None:
            style.unpolish(widget)
            style.polish(widget)
        widget.update()

    def _adaptive_changed(self, data) -> None:
        if not isinstance(data, dict):
            return
        assessment = data.get("assessment") if isinstance(data.get("assessment"), dict) else {}
        score = assessment.get("score")
        if isinstance(score, (int, float)):
            self.adaptive_interrupt_value.setText(f"{float(score):.2f}")
            self.adaptive_interrupt_bar.setValue(max(0, min(100, int(round(float(score) * 100)))))
        else:
            self.adaptive_interrupt_value.setText("--")
            self.adaptive_interrupt_bar.setValue(0)
        cat_label = str(assessment.get("app_category_label") or "等待观测")
        self.adaptive_category_badge.setText(cat_label)
        switches = int(assessment.get("switch_count_2m") or 0)
        dwell = int(round(float(assessment.get("dwell_seconds") or 0.0)))
        self.adaptive_rhythm_label.setText(f"2 分钟切换 {switches} 次 · 停留 {dwell} 秒")

        cam_active = bool(assessment.get("camera_active"))
        presence = str(assessment.get("camera_presence") or "unknown")
        activity = str(assessment.get("camera_activity") or "unknown")
        if not cam_active:
            dual_text, dual_state = "屏幕单独观测", "neutral"
        elif presence == "away":
            dual_text, dual_state = "双模态 · 检测到离席", "away"
        elif activity == "relaxed":
            dual_text, dual_state = "双模态 · 在席放松", "relaxed"
        elif activity == "focused":
            dual_text, dual_state = "双模态 · 在席专注", "neutral"
        else:
            dual_text, dual_state = "双模态 · 摄像头已协同", "neutral"
        self.adaptive_dual_badge.setText(dual_text)
        self.adaptive_dual_badge.setProperty("state", dual_state)
        self._repolish(self.adaptive_dual_badge)

        episodic = data.get("episodic") if isinstance(data.get("episodic"), list) else []
        episodic_count = int(data.get("episodicCount") or len(episodic))
        self.adaptive_episodic_summary.setText(f"短期情景轨迹：{episodic_count} / 8 条")
        if episodic:
            latest = episodic[-1]
            self.adaptive_last_action_label.setText(
                f"最近：[{_one_line(latest.get('kind', ''), 16)}] {_one_line(latest.get('summary', ''), 40)}"
            )
        else:
            self.adaptive_last_action_label.setText("当前轨迹：暂无记录")

        decision = data.get("decision") if isinstance(data.get("decision"), dict) else None
        reason = data.get("decision_reason") or (decision or {}).get("decision_reason")
        if reason:
            self.daily_reason.setText(_REASONS.get(reason, "已评估当前事件。"))
        else:
            self.daily_reason.setText("等待下一次自动决策。可展开下方示例，比较反馈对同一事件的影响。")
        self.replay.set_available(bool(data.get("has_replay")))
        if self.replay_section.isExpanded() and not self.replay.source.currentData():
            self.replay.refresh()
        if decision is not None:
            total = float(decision.get("total") or 0.0)
            thresh = float(decision.get("threshold") or 0.0)
            action = str(decision.get("decision_action") or "quiet")
            action_text = _ACTIONS.get(action, action)
            self.adaptive_score_value.setText(f"{total:.2f} / {thresh:.2f}")
            self.adaptive_decision_tag.setText(action_text)
            self.adaptive_decision_tag.setProperty(
                "outcome", "propose" if action == "propose" else "speak" if action == "speak" else "quiet"
            )
            self._repolish(self.adaptive_decision_tag)
            self.adaptive_score_breakdown.setText(
                f"重要 {float(decision.get('importance_term') or 0):+.2f} · "
                f"置信 {float(decision.get('confidence_term') or 0):+.2f} · "
                f"可打扰 {float(decision.get('interruptibility_term') or 0):+.2f} · "
                f"偏好 {float(decision.get('preference_term') or 0):+.2f}"
            )
            eff_cd = float(decision.get("effective_cooldown_seconds") or 0.0)
            penalty = float(decision.get("cooldown_penalty") or 0.0)
            self.adaptive_cooldown_label.setText(
                f"有效冷却：{eff_cd:.0f} 秒" + (f"（近期惩罚 -{penalty:.2f}）" if penalty > 0.005 else "")
            )
        else:
            self.adaptive_score_value.setText("--")
            self.adaptive_decision_tag.setText("待评估")
            self.adaptive_decision_tag.setProperty("outcome", "quiet")
            self._repolish(self.adaptive_decision_tag)
            self.adaptive_score_breakdown.setText("重要 -- · 置信 -- · 可打扰 -- · 偏好 --")
            self.adaptive_cooldown_label.setText("有效冷却：按默认策略")

        if episodic:
            lines = []
            for item in reversed(episodic):
                dwell_item = int(round(float(item.get("dwell_seconds") or 0.0)))
                dwell_part = f"（停留 {dwell_item}s）" if dwell_item >= 10 else ""
                lines.append(
                    f"[{_one_line(item.get('app_category_label', ''), 16)} / "
                    f"{_one_line(item.get('process_name', ''), 28)}] "
                    f"({_one_line(item.get('kind', ''), 16)}) "
                    f"{_one_line(item.get('summary', ''), 120)}{dwell_part}"
                )
            self.adaptive_timeline_view.setPlainText("\n".join(lines))
        else:
            self.adaptive_timeline_view.setPlainText("暂无短期情景轨迹。")

        prefs = data.get("preferences") if isinstance(data.get("preferences"), list) else []
        table = self.adaptive_preferences_table
        table.setRowCount(len(prefs))
        for row_idx, item in enumerate(prefs):
            values = (
                str(item.get("app_category_label") or item.get("app_category") or ""),
                str(item.get("event_kind") or ""),
                str(int(item.get("trial_count") or 0)),
                f"{float(item.get('ema_reward') or 0.0):+.3f}",
                f"{float(item.get('importance_offset') or 0.0):+.3f}",
                f"{float(item.get('cooldown_multiplier') or 1.0):.2f}x",
            )
            for col_idx, val in enumerate(values):
                cell = QTableWidgetItem(val)
                if col_idx == 0:
                    cell.setData(Qt.ItemDataRole.UserRole, (item.get("app_category"), item.get("event_kind")))
                cell.setTextAlignment(Qt.AlignmentFlag.AlignCenter if col_idx >= 2 else (Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft))
                table.setItem(row_idx, col_idx, cell)
        self.reset_preferences_button.setEnabled(
            callable(getattr(self.controller, "reset_adaptive_preferences", None)) and bool(prefs)
        )

        funnel = data.get("funnel") if isinstance(data.get("funnel"), dict) else {}
        self.change_grid.set_scores(funnel.get("grid_scores", []))
        snoozes = data.get("snoozes", {})
        if getattr(self, "_shown_snoozes", None) != snoozes:
            self._shown_snoozes = snoozes
            self.snooze_list.clear()
            for app, until in sorted(snoozes.items()):
                expires = datetime.fromisoformat(until).astimezone().strftime("%H:%M")
                self.snooze_list.addItem(f"{app}  ·  {expires} 恢复", app)
            self.snooze_controls.setVisible(bool(snoozes))
        stats = funnel.get("stats") if isinstance(funnel.get("stats"), dict) else {}
        reason = str(funnel.get("last_reason") or "idle")
        layer = str(funnel.get("last_layer") or "idle")
        funnel_badge_map = {
            "localized_motion": ("4×4 网格拦截微动", "filtered"),
            "persistent_local_change": ("局部变化持续出现", "passed"),
            "perceptual_similar": ("dHash 感知哈希去重", "filtered"),
            "stable": ("L2 静止帧跳过", "filtered"),
            "title_changed": ("L1 语义标题变化 · 放行", "passed"),
            "application_changed": ("L1 切换应用 · 放行", "passed"),
            "geometry_changed": ("L1 窗口尺寸变化 · 放行", "passed"),
            "scene_changed": ("检测到全局变化", "passed"),
            "initial": ("首次观察 · 建立基准", "passed"),
        }
        badge_text, badge_state = funnel_badge_map.get(reason, (f"三层预筛选 · {layer}", "idle") if layer != "idle" else ("三层预筛选 · 待观测", "idle"))
        self.adaptive_funnel_badge.setText(badge_text)
        self.adaptive_funnel_badge.setProperty("state", badge_state)
        self._repolish(self.adaptive_funnel_badge)

        total_cells = int(funnel.get("total_cells") or 0)
        active_cells = int(funnel.get("active_cells") or 0)
        grid_part = f"{active_cells}/{total_cells} 活跃" if total_cells > 0 else "--"
        dhash_hex = str(funnel.get("dhash") or "")
        dhash_dist = funnel.get("dhash_distance")
        dhash_part = (dhash_hex[:8] + "…") if len(dhash_hex) > 8 else (dhash_hex or "--")
        if dhash_dist is not None:
            dhash_part += f" (距 {int(dhash_dist)})"
        self.adaptive_funnel_grid_label.setText(f"4×4 网格：{grid_part} · dHash：{dhash_part}")

        evaluated = int(stats.get("evaluated") or 0)
        filtered_total = int(funnel.get("filtered_total") or 0)
        saved_ratio = funnel.get("saved_ratio")
        if evaluated > 0 and isinstance(saved_ratio, (int, float)):
            pct = int(round(float(saved_ratio) * 100))
            self.adaptive_funnel_savings_label.setText(f"本地拦截 {filtered_total} / {evaluated} 次 ({pct}%)")
        else:
            self.adaptive_funnel_savings_label.setText("本地拦截 0 / 0 次")

    @staticmethod
    def _spin(name: str, minimum: int, maximum: int) -> QSpinBox:
        spin = QSpinBox()
        spin.setObjectName(name)
        spin.setRange(minimum, maximum)
        return spin

    def _load_settings(self, settings) -> None:
        if self._revoking_permissions:
            # The checkbox that initiated the revocation is already off.
            # Keep unrelated, unsaved form edits while synchronizing runtime
            # permission changes through the controller's normal signal.
            self._refresh_observe_button()
            return
        self._cancel_pending_observation()
        self.enabled_checkbox.blockSignals(True)
        self.enabled_checkbox.setChecked(settings.enabled)
        self.enabled_checkbox.blockSignals(False)
        self.remote_checkbox.blockSignals(True)
        self.remote_checkbox.setChecked(settings.allow_remote and getattr(self.controller, "remote_authorized", True))
        self.remote_checkbox.blockSignals(False)
        self.scope_checkbox.setChecked(settings.selected_window_only)
        self._approved_origin = settings.remote_origin
        self._approved_selected_only = settings.selected_window_only
        self._refresh_consent_hint()
        self.observation_interval_input.setValue(settings.observation_interval_seconds)
        self.analysis_interval_input.setValue(settings.analysis_interval_seconds)
        self.change_threshold_input.setValue(settings.change_threshold)
        self.speech_cooldown_input.setValue(settings.speech_cooldown_seconds)
        self.max_speeches_input.setValue(settings.max_speeches_per_hour)
        self.idle_pause_input.setValue(settings.idle_pause_seconds)
        index = self.commentary_mode_combo.findData(getattr(settings, "commentary_mode", "companion"))
        self.commentary_mode_combo.setCurrentIndex(max(0, index))
        self.privacy_keywords_input.setPlainText("\n".join(settings.privacy_keywords))
        self.excluded_apps_input.setPlainText("\n".join(settings.excluded_apps))
        self._refresh_observe_button()

    def _refresh_consent_hint(self):
        settings = self.controller.settings
        selected = getattr(getattr(self.controller, "observer", None), "selected_application", "")
        scope = (f"仅选定窗口（{selected or '尚未选择'}）" if settings.selected_window_only
                 else "符合隐私规则的前台窗口")
        origin = getattr(self.controller, "remote_origin", lambda: "")()
        allowed = getattr(self.controller, "remote_authorized", settings.allow_remote)
        grant = "已授权" if allowed else "未授权，不发送画面"
        self.consent_hint.setText(f"当前范围为{scope}。可在上方暂停感知，或从托盘开启演示模式。\n"
                                  f"接收服务为 {origin or '尚未配置'}（{grant}）。")

    def _service_changed(self):
        self._cancel_pending_observation()
        self._approved_origin = self.controller.settings.remote_origin
        self._approved_selected_only = self.controller.settings.selected_window_only
        self.remote_checkbox.blockSignals(True)
        self.remote_checkbox.setChecked(getattr(self.controller, "remote_authorized", self.controller.settings.allow_remote))
        self.remote_checkbox.blockSignals(False)
        self._refresh_consent_hint()
        self._refresh_observe_button()

    def _enabled_toggled(self, enabled: bool) -> None:
        if not enabled:
            self._cancel_pending_observation()
            self._revoke_permissions(local=True)
        self._refresh_observe_button()

    def _confirm_remote(self, enabled: bool) -> None:
        if not enabled:
            self._revoke_permissions(remote=True)
            self._refresh_comment_button()
            return
        origin_getter = getattr(self.controller, "remote_origin", None)
        origin = origin_getter() if callable(origin_getter) else ""
        if callable(origin_getter) and not origin:
            self.remote_checkbox.blockSignals(True)
            self.remote_checkbox.setChecked(False)
            self.remote_checkbox.blockSignals(False)
            self._feedback("请在 API 设置中填写接收服务地址，再授权发送。")
            return
        scope = "仅你倒计时选定的窗口" if self.scope_checkbox.isChecked() else "符合隐私规则的前台窗口"
        preview = "刚才的本地预览会随前台画面更新。" if not self._preview_image.isNull() else "可以先取消，保存本地观察，并通过倒计时预览窗口。"
        result = QMessageBox.warning(
            self, "允许发送前台画面？",
            f"接收服务  {origin or 'API 设置中的服务商'}\n观察范围  {scope}\n\n"
            f"保存后可发送低分辨率截图、窗口标题及近期情景摘要。隐私过滤无法保证识别所有敏感信息。{preview}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if result != QMessageBox.StandardButton.Yes or (callable(origin_getter) and origin != origin_getter()):
            self.remote_checkbox.blockSignals(True)
            self.remote_checkbox.setChecked(False)
            self.remote_checkbox.blockSignals(False)
        else:
            self._approved_origin = origin
            self._approved_selected_only = self.scope_checkbox.isChecked()
        self._refresh_comment_button()

    def _revoke_permissions(self, *, local=False, remote=False) -> None:
        self._cancel_pending_observation()
        self._revoking_permissions = True
        try:
            self.controller.revoke_permissions(local=local, remote=remote)
            self._feedback(self.controller.status)
        except Exception:
            # Avoid exposing transport/backend exception contents in the UI.
            # The real controller denies before attempting persistence.
            self._feedback("权限关闭状态未能保存，请检查当前感知状态；本次操作未开启任何权限。")
        finally:
            self._revoking_permissions = False

    def _feedback(self, text: str) -> None:
        self.feedback_label.setText(text)
        self.feedback_label.setVisible(bool(text))

    def _save(self) -> None:
        self._cancel_pending_observation()
        self._feedback("")
        if self.remote_checkbox.isChecked() and self._approved_selected_only and not self.scope_checkbox.isChecked():
            self._confirm_remote(True)
            if not self.remote_checkbox.isChecked():
                self._feedback("未扩大授权范围，已保存的设置保持不变。")
                self._service_changed()
                return
        try:
            settings = replace(
                self.controller.settings,
                enabled=self.enabled_checkbox.isChecked(),
                allow_remote=self.remote_checkbox.isChecked(),
                remote_origin=self._approved_origin if self.remote_checkbox.isChecked() else "",
                selected_window_only=self.scope_checkbox.isChecked(),
                commentary_mode=self.commentary_mode_combo.currentData(),
                observation_interval_seconds=self.observation_interval_input.value(),
                analysis_interval_seconds=self.analysis_interval_input.value(),
                change_threshold=self.change_threshold_input.value(),
                speech_cooldown_seconds=self.speech_cooldown_input.value(),
                max_speeches_per_hour=self.max_speeches_input.value(),
                idle_pause_seconds=self.idle_pause_input.value(),
                privacy_keywords=_terms(self.privacy_keywords_input.toPlainText()),
                excluded_apps=_terms(self.excluded_apps_input.toPlainText()),
            )
            if not self.controller.update_settings(settings):
                self._feedback("参数未保存，请检查状态提示和本地设置权限。")
            self._status_changed(self.controller.status)
        except Exception:
            self._feedback("参数未保存，请检查输入及本地设置权限后重试。")

    def _observe_now(self) -> None:
        if self._observation_timer.isActive():
            return
        if self.controller.busy:
            self._feedback("屏幕分析正在进行，请等待完成后再启动本地观察。")
            return
        if not self.controller.settings.enabled or not self.enabled_checkbox.isChecked():
            self._feedback("请先启用本地观察并保存参数。此按钮不会自动启用观察或远程发送。")
            return
        self._feedback("")
        if not self.controller.begin_local_observation():
            self._feedback(self.controller.status)
            return
        self._countdown_remaining = 3
        self._observation_timer.start()
        self._refresh_observe_button()

    def _advance_observation_countdown(self) -> None:
        if not self._observation_timer.isActive():
            return
        if not self.controller.settings.enabled or not self.enabled_checkbox.isChecked() or self.controller.busy:
            self._cancel_pending_observation()
            if self.controller.busy:
                self._feedback("屏幕分析正在进行，本地观察已取消；请稍后重试。")
            return
        self._countdown_remaining -= 1
        if self._countdown_remaining > 0:
            self._refresh_observe_button()
            return
        self._cancel_pending_observation()
        try:
            # This is deliberately the preview-only entry point, never poll().
            # The controller also rejects disabled/shutdown observations.
            self.controller.observe_now()
            self._status_changed(self.controller.status)
        except Exception:
            self._feedback("本地观察失败，请检查窗口访问权限后重试。")

    def _cancel_pending_observation(self) -> None:
        self._observation_timer.stop()
        self._countdown_remaining = 0
        self.controller.cancel_local_observation()
        if hasattr(self, "observe_button"):
            self._refresh_observe_button()

    def _refresh_observe_button(self) -> None:
        pending = self._observation_timer.isActive()
        self.observe_button.setText(
            f"{self._countdown_remaining} 秒后观察（请切换窗口）" if pending else
            "3 秒后选择窗口" if self.controller.settings.selected_window_only else "3 秒后本地观察"
        )
        paused = bool(getattr(self.controller, "paused", False))
        enabled = self.controller.settings.enabled and self.enabled_checkbox.isChecked() and not paused
        self.observe_button.setEnabled(enabled and not self.controller.busy and not pending)
        self.observe_button.setToolTip(
            "请先恢复本次运行的屏幕感知。" if paused else
            "请先启用本地观察并保存参数。" if not enabled else
            "屏幕分析正在进行，请等待完成后再启动本地观察。" if self.controller.busy else
            "只在倒计时结束后更新本地预览，不调用 API。请切换到目标应用。"
        )
        self._refresh_comment_button()

    def _paused_changed(self, paused):
        self.pause_notice.setVisible(paused)
        if paused:
            self._cancel_pending_observation()
        self._refresh_observe_button()

    def _refresh_comment_button(self) -> None:
        available = (
            bool(getattr(self.controller, "comment_available", False))
            and self.enabled_checkbox.isChecked() and self.remote_checkbox.isChecked()
            and not self.controller.busy
            and not bool(getattr(self.controller, "paused", False))
            and not self._observation_timer.isActive()
        )
        self.comment_button.setEnabled(available)
        self.comment_button.setToolTip(
            "调用已配置 API 评论最近一次安全预览，不重新截图。需要先启用并保存本地观察及远程发送，"
            "取得安全预览，并等待当前请求或本地观察倒计时结束。"
        )

    def _comment_current_preview(self) -> None:
        self._refresh_comment_button()
        if not self.comment_button.isEnabled():
            self._feedback("暂不能评论：请检查观察与远程发送权限、当前预览及请求状态。")
            return
        self._feedback("")
        try:
            if not self.controller.comment_current_preview():
                self._feedback(self.controller.status)
            self._status_changed(self.controller.status)
        except Exception:
            self._feedback("未能请求画面评论，请检查 API 配置和当前状态后重试。")
        self._refresh_comment_button()

    def _reset_session(self) -> None:
        answer = QMessageBox.question(
            self, "清空本次感知事件", "确定清空本次事件和内存中的观察预览吗？这不会清空聊天记录。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._cancel_pending_observation()
        self._feedback("")
        try:
            self.controller.reset_session()
            self._preview_changed(QImage())
            self._details_changed(self.controller.details)
            self._history_changed(self.controller.history)
            self._status_changed(self.controller.status)
        except Exception:
            self._feedback("未能清空本次事件，请稍后重试。")

    def _status_changed(self, status: str) -> None:
        self.status_label.setText(status)
        if self.controller.busy or not self.controller.settings.enabled:
            self._cancel_pending_observation()
        self._refresh_observe_button()

    def _details_changed(self, details: dict) -> None:
        self._preview_retained = isinstance(details, dict) and details.get("preview_retained") is True
        self._update_preview_status()
        labels = {
            "process_name": "前台进程", "process": "前台进程", "title": "窗口标题",
            "window_title": "窗口标题", "reason": "说明", "status": "状态",
            "change_score": "画面变化", "image_size": "预览尺寸", "bounds": "窗口区域",
            "observed_at": "采集时间",
        }
        if not isinstance(details, dict) or not details:
            self.details_view.setPlainText("暂无可显示的观察详情。")
            return
        self.details_view.setPlainText("\n".join(
            f"{labels.get(str(key), str(key))}：{_one_line(value)}"
            for key, value in list(details.items())[:20] if key != "preview_retained"
        ))

    def _history_changed(self, history: list) -> None:
        lines = []
        for event in list(history or [])[-30:]:
            if isinstance(event, dict):
                line = " | ".join(f"{_one_line(key, 60)}: {_event_value(key, value)}" for key, value in event.items())
            else:
                line = _one_line(event)
            lines.append(line[:1000])
        self.history_view.setPlainText("\n".join(lines))
        bar = self.history_view.verticalScrollBar()
        bar.setValue(bar.maximum())

    def _preview_changed(self, image: QImage) -> None:
        self._preview_image = QImage(image) if isinstance(image, QImage) else QImage()
        if self._preview_image.isNull():
            self._preview_retained = False
        self._update_preview()
        self._update_preview_status()
        self._refresh_comment_button()

    def _update_preview_status(self) -> None:
        if self._preview_image.isNull():
            text = "尚无本地预览。启用并保存后，点击倒计时按钮，切到目标窗口。"
        elif self._preview_retained:
            text = "显示上次本地预览。当前鲸伴自身窗口已跳过，预览不是面板的实时画面。"
        else:
            text = "显示最近一次通过隐私过滤的本地预览；返回面板查看时不会观察鲸伴自身。"
        if self.controller.settings.selected_window_only:
            target = getattr(getattr(self.controller, "observer", None), "selected_application", "")
            text += f" 已限定此窗口（{target}）。" if target else " 等待选定窗口，自动观察已阻止。"
        age = self._runtime_info.get("previewAgeSeconds")
        if not self._preview_image.isNull() and age is not None:
            text += f" 采集于 {self._runtime_info.get('previewObservedAt', '')}，距今 {age} 秒。"
            if age >= 60:
                text += " 这是旧预览；评论前可重新本地观察。"
        self.preview_status_label.setText(text)

    def _update_preview(self) -> None:
        if self._preview_image.isNull():
            self.preview_label.clear()
            self.preview_label.setText("尚无本地预览。敏感或排除窗口不会显示画面。")
            return
        self.preview_label.setPixmap(QPixmap.fromImage(self._preview_image).scaled(
            self.preview_label.size(), Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        ))

    def eventFilter(self, watched, event) -> bool:
        if watched is self.preview_label and event.type() == QEvent.Type.Resize:
            self._update_preview()
        elif watched is self.scroll.viewport() and event.type() == QEvent.Type.Resize:
            self._fit_evidence()
        return super().eventFilter(watched, event)
