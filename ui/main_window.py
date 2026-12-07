from __future__ import annotations

import datetime
import threading
import time
import winsound
from typing import Dict, List, Optional

import numpy as np
import win32api
from PyQt6.QtCore import Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from config import DEFAULT_BLACKLIST, DEFAULT_HOTKEYS, AppConfig, ROIRect
from core.capture import FrameDiffGate, capture_region_bgr
from core.executor import (
    ExecutionReport,
    copy_to_clipboard_fast,
    execute_room_code,
    is_running_as_admin,
    relaunch_as_admin,
)
from core.hotkeys import GlobalHotkeyManager
from core.ocr_engine import RapidOCREngine, RoomCodeRuleEngine
from ui.hotkey_edit import HotkeyCaptureButton
from ui.roi_selector import PointPickerOverlay, ROISelectorOverlay, bgr_to_qpixmap


DARK_TACTICAL_QSS = """
QMainWindow, QWidget {
    background-color: #0F1923;
    color: #ECE8E1;
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    font-size: 13px;
}
QGroupBox {
    background-color: #16222E;
    border: 1px solid #263747;
    border-radius: 6px;
    margin-top: 10px;
    padding: 12px 10px 10px 10px;
    font-weight: bold;
    color: #FF4655;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 6px;
}
QTabWidget::pane {
    border: 1px solid #263747;
    background-color: #16222E;
    border-radius: 6px;
}
QTabBar::tab {
    background-color: #131E29;
    color: #9AA8B6;
    padding: 7px 16px;
    border: 1px solid #263747;
    border-bottom: none;
    border-top-left-radius: 5px;
    border-top-right-radius: 5px;
    margin-right: 4px;
    font-weight: bold;
}
QTabBar::tab:selected {
    background-color: #1F3041;
    color: #ECE8E1;
    border-top: 2px solid #FF4655;
}
QPushButton {
    background-color: #223344;
    color: #ECE8E1;
    border: 1px solid #354C63;
    border-radius: 5px;
    padding: 6px 12px;
    font-weight: bold;
}
QPushButton:hover {
    background-color: #2C4257;
    border-color: #FF4655;
}
QPushButton:pressed {
    background-color: #192633;
}
QPushButton[recording="true"] {
    background-color: #4A1C24;
    border: 1px solid #FF4655;
    color: #FFD7DB;
}
QPushButton#primaryStartBtn {
    background-color: #FF4655;
    color: #FFFFFF;
    border: none;
    font-size: 15px;
    padding: 11px 18px;
    border-radius: 6px;
}
QPushButton#primaryStartBtn:hover {
    background-color: #FF5E6B;
}
QPushButton#primaryStartBtn[active="true"] {
    background-color: #00C48C;
    color: #09131A;
}
QPushButton#warnElevateBtn {
    background-color: #D97706;
    color: #FFFFFF;
    border: none;
    padding: 4px 10px;
}
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox, QPlainTextEdit {
    background-color: #0D151D;
    color: #ECE8E1;
    border: 1px solid #2D4052;
    border-radius: 4px;
    padding: 4px 8px;
}
QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus, QPlainTextEdit:focus {
    border: 1px solid #FF4655;
}
QCheckBox, QRadioButton {
    spacing: 6px;
    background: transparent;
}
QLabel {
    background: transparent;
}
"""


class OCRWarmupWorker(QThread):
    finishedWarmup = pyqtSignal(bool, float, str)

    def __init__(self, engine: RapidOCREngine) -> None:
        super().__init__()
        self._engine = engine

    def run(self) -> None:
        self._engine.warmup()
        self.finishedWarmup.emit(
            self._engine.is_ready,
            self._engine.warmup_ms,
            self._engine.init_error or "",
        )


class SniperLoopWorker(QThread):
    """
    60 FPS 独立抢码线程：
    - 帧差门控唤醒 RapidOCR；
    - 一旦命中有效房间码，在当前工作线程立即写入剪贴板并发送 Win32 点击输入（零 UI 队列延迟）。
    """

    sessionStarted = pyqtSignal(list)
    previewFrame = pyqtSignal(object, float, float)  # bgr, capture_ms, diff_score
    ocrTelemetry = pyqtSignal(float, float, str, list, str)  # ocr_ms, diff, reason, texts, note
    codeHit = pyqtSignal(str, float, float, float, object)  # code, conf, cap_ms, ocr_ms, ExecutionReport
    stoppedSignal = pyqtSignal(str)

    def __init__(
        self,
        config: AppConfig,
        rule_engine: RoomCodeRuleEngine,
    ) -> None:
        super().__init__()
        self._config = config
        self._rule_engine = rule_engine
        self._running = True
        self._gate = FrameDiffGate()

    def stop(self) -> None:
        self._running = False

    def run(self) -> None:
        roi = self._config.roi
        if not roi.is_valid:
            self.stoppedSignal.emit("未设置有效的直播间框选区域")
            return

        init_bgr = capture_region_bgr(roi)
        ignored = self._rule_engine.reset_session(self._config, init_bgr)
        self.sessionStarted.emit(sorted(ignored))
        self._gate.reset()

        last_preview_ts = 0.0
        frame_interval = 1.0 / max(15, min(120, int(self._config.capture_fps)))

        while self._running:
            loop_t0 = time.perf_counter()
            tick = self._gate.evaluate(
                roi=self._config.roi,
                diff_threshold=self._config.frame_diff_threshold,
                fallback_interval_ms=self._config.fallback_ocr_interval_ms,
            )
            if tick is None:
                time.sleep(0.03)
                continue

            now = time.perf_counter()
            if (now - last_preview_ts) >= 0.11:
                last_preview_ts = now
                self.previewFrame.emit(
                    tick.frame_bgr, tick.capture_ms, tick.diff_score
                )

            if tick.should_run_ocr:
                match = self._rule_engine.process_frame(tick.frame_bgr, self._config)
                self.ocrTelemetry.emit(
                    match.ocr_ms,
                    tick.diff_score,
                    tick.reason,
                    match.raw_texts,
                    match.status_note,
                )
                if match.matched:
                    report = execute_room_code(match.code, self._config)
                    self.codeHit.emit(
                        match.code,
                        match.confidence,
                        tick.capture_ms,
                        match.ocr_ms,
                        report,
                    )
                    if self._config.auto_stop_on_hit:
                        self._running = False
                        self.stoppedSignal.emit(f"已命中房间码 [{match.code}] 并自动停表")
                        return

            spent = time.perf_counter() - loop_t0
            remain = frame_interval - spent
            if remain > 0.001:
                time.sleep(remain)

        self.stoppedSignal.emit("已手动停止抢码监听")


class MainWindow(QMainWindow):
    hotkeyTriggered = pyqtSignal(str)

    def __init__(self, script_entry_path: str) -> None:
        super().__init__()
        self._script_entry_path = script_entry_path
        self.config = AppConfig.load()
        self.ocr_engine = RapidOCREngine()
        self.rule_engine = RoomCodeRuleEngine(self.ocr_engine)
        self.sniper_worker: Optional[SniperLoopWorker] = None
        self._active_overlay: Optional[QWidget] = None

        self._hotkey_buttons: Dict[str, HotkeyCaptureButton] = {}
        self.hotkey_mgr = GlobalHotkeyManager(
            on_hotkey=lambda action: self.hotkeyTriggered.emit(action)
        )
        self.hotkeyTriggered.connect(self._on_global_hotkey)

        self.setWindowTitle("ValoCodeSniper — 《无畏契约》双屏直播房间码极速抢码器")
        self.setMinimumSize(760, 700)
        self.setStyleSheet(DARK_TACTICAL_QSS)
        self._apply_always_on_top(self.config.always_on_top, show_now=False)

        self._build_ui()
        self._refresh_coord_labels()
        self._start_hotkeys()
        self._start_ocr_warmup()

        # 待机时低频刷新副屏 ROI 实时预览（约 5 FPS），方便确认框选有没有歪
        self._idle_preview_timer = QTimer(self)
        self._idle_preview_timer.setInterval(200)
        self._idle_preview_timer.timeout.connect(self._refresh_idle_preview)
        self._idle_preview_timer.start()

    def _apply_always_on_top(self, on_top: bool, show_now: bool = True) -> None:
        flags = self.windowFlags()
        if on_top:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        else:
            flags &= ~Qt.WindowType.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        if show_now:
            self.show()

    def _build_ui(self) -> None:
        central = QWidget(self)
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(8)

        # 1. 顶部状态栏（OCR 就绪指示 + 管理员权限自检 + 窗口置顶开关）
        top_bar = QFrame()
        top_bar.setStyleSheet(
            "QFrame { background-color: #16222E; border: 1px solid #263747; border-radius: 6px; }"
        )
        top_layout = QHBoxLayout(top_bar)
        top_layout.setContentsMargins(10, 6, 10, 6)

        self.lbl_ocr_status = QLabel("⏳ 正在后台预热本地 OCR 引擎...")
        self.lbl_ocr_status.setStyleSheet("color: #FBBF24; font-weight: bold; border: none;")
        top_layout.addWidget(self.lbl_ocr_status)

        top_layout.addStretch()

        if is_running_as_admin():
            lbl_admin = QLabel("🛡️ 已获管理员权限（自动点击可穿透游戏窗口）")
            lbl_admin.setStyleSheet("color: #00F5A0; font-weight: bold; border: none;")
            top_layout.addWidget(lbl_admin)
        else:
            lbl_admin = QLabel("⚠️ 当前非管理员权限（游戏内自动点击可能被系统拦截）")
            lbl_admin.setStyleSheet("color: #F59E0B; font-weight: bold; border: none;")
            top_layout.addWidget(lbl_admin)
            btn_elevate = QPushButton("一键以管理员重启")
            btn_elevate.setObjectName("warnElevateBtn")
            btn_elevate.clicked.connect(self._handle_elevate_restart)
            top_layout.addWidget(btn_elevate)

        self.chk_on_top = QCheckBox("窗口置顶")
        self.chk_on_top.setChecked(self.config.always_on_top)
        self.chk_on_top.toggled.connect(self._on_toggle_on_top)
        top_layout.addWidget(self.chk_on_top)
        root.addWidget(top_bar)

        # 2. 副屏直播画面 ROI 实时监控卡片 + 最新捕获房间码大字展示
        preview_group = QGroupBox("① 副屏直播间【房间码区域】实时监控")
        pg_layout = QHBoxLayout(preview_group)

        self.lbl_roi_preview = QLabel("尚未框选直播间房间码区域\n点击右侧按钮或按快捷键框选")
        self.lbl_roi_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_roi_preview.setFixedSize(330, 106)
        self.lbl_roi_preview.setStyleSheet(
            "background-color: #0A1017; border: 1px dashed #3B5268; border-radius: 5px; color: #7F91A4;"
        )
        pg_layout.addWidget(self.lbl_roi_preview)

        right_info = QVBoxLayout()
        roi_btn_row = QHBoxLayout()
        self.btn_select_roi = QPushButton()
        self.btn_select_roi.clicked.connect(self.trigger_roi_selection)
        roi_btn_row.addWidget(self.btn_select_roi)

        self.lbl_roi_rect = QLabel()
        self.lbl_roi_rect.setStyleSheet("color: #9AA8B6;")
        roi_btn_row.addWidget(self.lbl_roi_rect, 1)
        right_info.addLayout(roi_btn_row)

        self.lbl_telemetry = QLabel("采样: 待机中 | 帧差: -- | OCR耗时: -- | 最近文本: --")
        self.lbl_telemetry.setStyleSheet("color: #8CA0B3; font-size: 12px;")
        right_info.addWidget(self.lbl_telemetry)

        hit_row = QHBoxLayout()
        lbl_last_title = QLabel("最近命中房间码:")
        lbl_last_title.setStyleSheet("color: #9AA8B6;")
        hit_row.addWidget(lbl_last_title)

        self.lbl_last_code = QLabel("------")
        self.lbl_last_code.setFont(QFont("Consolas", 18, QFont.Weight.Bold))
        self.lbl_last_code.setStyleSheet(
            "color: #00F5A0; background-color: #0B131B; border: 1px solid #1F3A4D; border-radius: 4px; padding: 2px 12px;"
        )
        hit_row.addWidget(self.lbl_last_code)

        btn_copy_last = QPushButton("复制")
        btn_copy_last.clicked.connect(self._copy_last_code)
        hit_row.addWidget(btn_copy_last)
        hit_row.addStretch()
        right_info.addLayout(hit_row)

        pg_layout.addLayout(right_info, 1)
        root.addWidget(preview_group)

        # 3. 多标签配置面板（抢码与双屏设置 / 自定义快捷键 / 识别规则与微调）
        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_tab_execution(), "⚡ 抢码与双屏坐标")
        self.tabs.addTab(self._build_tab_hotkeys(), "⌨️ 自定义快捷键")
        self.tabs.addTab(self._build_tab_rules(), "🎯 识别规则与防误触")
        root.addWidget(self.tabs)

        # 4. 主控大按钮 + 模拟演练栏
        action_bar = QHBoxLayout()
        self.btn_start_stop = QPushButton()
        self.btn_start_stop.setObjectName("primaryStartBtn")
        self.btn_start_stop.setProperty("active", False)
        self.btn_start_stop.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_start_stop.clicked.connect(self.toggle_listening)
        action_bar.addWidget(self.btn_start_stop, 3)

        self.chk_drill_no_join = QCheckBox("演练不点加入")
        self.chk_drill_no_join.setChecked(True)
        self.chk_drill_no_join.setToolTip("勾选后点击“演练测试”只自动把 TEST88 粘贴进游戏输入框，不触发最后一步加入按钮")
        action_bar.addWidget(self.chk_drill_no_join)

        self.btn_drill = QPushButton("🧪 演练测试填入 (TEST88)")
        self.btn_drill.clicked.connect(self._run_drill_test)
        action_bar.addWidget(self.btn_drill, 1)
        root.addLayout(action_bar)

        # 5. 毫秒级事件日志流
        self.log_box = QPlainTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setMaximumBlockCount(300)
        self.log_box.setFixedHeight(135)
        self.log_box.setFont(QFont("Consolas", 10))
        root.addWidget(self.log_box)

        self._refresh_hotkey_texts_on_buttons()
        self._log("系统初始化完成。建议《无畏契约》画面设为【无边框窗口】，副屏打开主播直播间。")

    def _build_tab_execution(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(10)

        # 双模式切换单选
        mode_box = QFrame()
        mode_box.setStyleSheet(
            "QFrame { background-color: #111B25; border: 1px solid #243546; border-radius: 5px; }"
        )
        mode_layout = QVBoxLayout(mode_box)
        mode_layout.setContentsMargins(10, 8, 10, 8)
        self.rb_dual_mode = QRadioButton(
            "⚡ 双模式（推荐）：第0ms写入剪贴板+提示音保底，并自动点击主屏游戏输入框粘贴加入"
        )
        self.rb_clip_only = QRadioButton(
            "🛡️ 纯剪贴板安全模式：仅毫秒级自动写入剪贴板+提示音（手动在游戏内按 Ctrl+V 加入，100% 零拦截）"
        )
        self.rb_dual_mode.setChecked(self.config.auto_fill_enabled)
        self.rb_clip_only.setChecked(not self.config.auto_fill_enabled)
        self.rb_dual_mode.toggled.connect(self._on_exec_settings_changed)
        mode_layout.addWidget(self.rb_dual_mode)
        mode_layout.addWidget(self.rb_clip_only)
        layout.addWidget(mode_box)

        # 主屏游戏坐标标定网格
        coord_grid = QGridLayout()
        coord_grid.setHorizontalSpacing(10)
        coord_grid.setVerticalSpacing(8)

        coord_grid.addWidget(QLabel("主屏【房间码输入框】坐标:"), 0, 0)
        self.lbl_input_pos = QLabel()
        self.lbl_input_pos.setStyleSheet("color: #00F5A0; font-weight: bold;")
        coord_grid.addWidget(self.lbl_input_pos, 0, 1)
        btn_pick_input = QPushButton("十字准星拾取")
        btn_pick_input.clicked.connect(self.trigger_pick_input_overlay)
        coord_grid.addWidget(btn_pick_input, 0, 2)
        self.lbl_input_hk_tip = QLabel()
        self.lbl_input_hk_tip.setStyleSheet("color: #8CA0B3; font-size: 12px;")
        coord_grid.addWidget(self.lbl_input_hk_tip, 0, 3)

        coord_grid.addWidget(QLabel("主屏【加入房间按钮】坐标:"), 1, 0)
        self.lbl_join_pos = QLabel()
        self.lbl_join_pos.setStyleSheet("color: #00F5A0; font-weight: bold;")
        coord_grid.addWidget(self.lbl_join_pos, 1, 1)
        btn_pick_join = QPushButton("十字准星拾取")
        btn_pick_join.clicked.connect(self.trigger_pick_join_overlay)
        coord_grid.addWidget(btn_pick_join, 1, 2)
        self.lbl_join_hk_tip = QLabel()
        self.lbl_join_hk_tip.setStyleSheet("color: #8CA0B3; font-size: 12px;")
        coord_grid.addWidget(self.lbl_join_hk_tip, 1, 3)
        coord_grid.setColumnStretch(3, 1)
        layout.addLayout(coord_grid)

        # 双屏专项细节选项
        opts_grid = QGridLayout()
        self.chk_double_activate = QCheckBox("双屏跨窗自动双点唤醒（焦点在副屏浏览器时确保激活游戏输入框）")
        self.chk_double_activate.setChecked(self.config.double_click_activate)
        self.chk_double_activate.toggled.connect(self._on_exec_settings_changed)
        opts_grid.addWidget(self.chk_double_activate, 0, 0, 1, 2)

        self.chk_clear_first = QCheckBox("粘贴前清空旧字符 (Ctrl+A + Backspace)")
        self.chk_clear_first.setChecked(self.config.clear_before_paste)
        self.chk_clear_first.toggled.connect(self._on_exec_settings_changed)
        opts_grid.addWidget(self.chk_clear_first, 1, 0)

        self.chk_auto_stop = QCheckBox("命中一次后自动停表（防进房后重复点击）")
        self.chk_auto_stop.setChecked(self.config.auto_stop_on_hit)
        self.chk_auto_stop.toggled.connect(self._on_exec_settings_changed)
        opts_grid.addWidget(self.chk_auto_stop, 1, 1)

        self.chk_sound = QCheckBox("命中播放高频提示音")
        self.chk_sound.setChecked(self.config.sound_enabled)
        self.chk_sound.toggled.connect(self._on_exec_settings_changed)
        opts_grid.addWidget(self.chk_sound, 2, 0)

        submit_row = QHBoxLayout()
        submit_row.addWidget(QLabel("粘贴后提交动作:"))
        self.cmb_submit = QComboBox()
        self.cmb_submit.addItem("点击【加入按钮】坐标", "click_join")
        self.cmb_submit.addItem("直接按回车键 (Enter)", "press_enter")
        self.cmb_submit.addItem("回车 + 点击加入双保险", "both")
        idx = self.cmb_submit.findData(self.config.submit_action)
        if idx >= 0:
            self.cmb_submit.setCurrentIndex(idx)
        self.cmb_submit.currentIndexChanged.connect(self._on_exec_settings_changed)
        submit_row.addWidget(self.cmb_submit)
        submit_row.addStretch()
        opts_grid.addLayout(submit_row, 2, 1)

        layout.addLayout(opts_grid)
        layout.addStretch()
        return page

    def _build_tab_hotkeys(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)

        tip = QLabel(
            "点击任意快捷键按钮后直接按下新组合键即可实时生效并自动保存（游戏内全局可用，采用原生 RegisterHotKey 零钩子风控）："
        )
        tip.setStyleSheet("color: #9AA8B6;")
        tip.setWordWrap(True)
        layout.addWidget(tip)

        form = QGridLayout()
        form.setHorizontalSpacing(14)
        form.setVerticalSpacing(8)

        hk_specs = [
            ("select_roi", "框选副屏直播间房间码区域:"),
            ("pick_input", "游戏内鼠标悬停直接记录【输入框】坐标:"),
            ("pick_join", "游戏内鼠标悬停直接记录【加入按钮】坐标:"),
            ("toggle_listen", "开启 / 停止极速抢码监听:"),
            ("toggle_mode", "一键切换「双模式 / 纯剪贴板模式」:"),
        ]

        for row, (action_key, label_text) in enumerate(hk_specs):
            form.addWidget(QLabel(label_text), row, 0)
            btn = HotkeyCaptureButton(self.config.hotkeys.get(action_key, DEFAULT_HOTKEYS[action_key]))
            btn.setFixedWidth(210)
            btn.hotkeyChanged.connect(
                lambda new_hk, ak=action_key: self._on_hotkey_customized(ak, new_hk)
            )
            self._hotkey_buttons[action_key] = btn
            form.addWidget(btn, row, 1)

        form.setColumnStretch(2, 1)
        layout.addLayout(form)

        bottom_row = QHBoxLayout()
        self.lbl_hotkey_status = QLabel("✅ 全局热键状态正常")
        self.lbl_hotkey_status.setStyleSheet("color: #00F5A0;")
        bottom_row.addWidget(self.lbl_hotkey_status)
        bottom_row.addStretch()

        btn_reset_hk = QPushButton("恢复推荐默认热键")
        btn_reset_hk.clicked.connect(self._reset_default_hotkeys)
        bottom_row.addWidget(btn_reset_hk)
        layout.addLayout(bottom_row)
        layout.addStretch()
        return page

    def _build_tab_rules(self) -> QWidget:
        page = QWidget()
        form = QFormLayout(page)
        form.setContentsMargins(14, 10, 14, 10)
        form.setSpacing(8)

        len_row = QHBoxLayout()
        self.spn_min_len = QSpinBox()
        self.spn_min_len.setRange(4, 14)
        self.spn_min_len.setValue(self.config.code_min_len)
        self.spn_max_len = QSpinBox()
        self.spn_max_len.setRange(4, 14)
        self.spn_max_len.setValue(self.config.code_max_len)
        self.spn_min_len.valueChanged.connect(self._on_rule_settings_changed)
        self.spn_max_len.valueChanged.connect(self._on_rule_settings_changed)
        len_row.addWidget(self.spn_min_len)
        len_row.addWidget(QLabel("至"))
        len_row.addWidget(self.spn_max_len)
        len_row.addWidget(QLabel("位大写字母/数字（《无畏契约》标准队伍代码为 6 位）"))
        len_row.addStretch()
        form.addRow("目标房间码位数:", len_row)

        deb_row = QHBoxLayout()
        self.cmb_debounce = QComboBox()
        self.cmb_debounce.addItem("自适应（推荐：置信度>=0.88首帧0等待，中等置信度双帧确认）", "adaptive")
        self.cmb_debounce.addItem("极限冲刺（单帧命中立即发送，0额外等待）", "instant")
        self.cmb_debounce.addItem("稳健防残影（强制连续 2 帧一致才触发，+18ms）", "double")
        d_idx = self.cmb_debounce.findData(self.config.debounce_mode)
        if d_idx >= 0:
            self.cmb_debounce.setCurrentIndex(d_idx)
        self.cmb_debounce.currentIndexChanged.connect(self._on_rule_settings_changed)
        deb_row.addWidget(self.cmb_debounce, 1)

        self.chk_ignore_init = QCheckBox("开启监听瞬间自动排除当前遮罩已有文字")
        self.chk_ignore_init.setChecked(self.config.ignore_initial_text)
        self.chk_ignore_init.toggled.connect(self._on_rule_settings_changed)
        deb_row.addWidget(self.chk_ignore_init)
        form.addRow("防抖与遮罩过滤:", deb_row)

        delay_row = QHBoxLayout()
        self.spn_focus_ms = QSpinBox()
        self.spn_focus_ms.setRange(5, 300)
        self.spn_focus_ms.setSuffix(" ms")
        self.spn_focus_ms.setValue(self.config.focus_delay_ms)
        self.spn_focus_ms.valueChanged.connect(self._on_rule_settings_changed)

        self.spn_join_ms = QSpinBox()
        self.spn_join_ms.setRange(10, 400)
        self.spn_join_ms.setSuffix(" ms")
        self.spn_join_ms.setValue(self.config.paste_to_join_delay_ms)
        self.spn_join_ms.valueChanged.connect(self._on_rule_settings_changed)

        self.spn_diff = QDoubleSpinBox()
        self.spn_diff.setRange(0.5, 25.0)
        self.spn_diff.setSingleStep(0.5)
        self.spn_diff.setValue(self.config.frame_diff_threshold)
        self.spn_diff.valueChanged.connect(self._on_rule_settings_changed)

        delay_row.addWidget(QLabel("聚焦缓冲:"))
        delay_row.addWidget(self.spn_focus_ms)
        delay_row.addWidget(QLabel("粘贴后点加入缓冲:"))
        delay_row.addWidget(self.spn_join_ms)
        delay_row.addWidget(QLabel("帧差唤醒阈值:"))
        delay_row.addWidget(self.spn_diff)
        delay_row.addStretch()
        form.addRow("时序与灵敏度:", delay_row)

        self.edt_blacklist = QLineEdit(", ".join(self.config.blacklist))
        self.edt_blacklist.editingFinished.connect(self._on_rule_settings_changed)
        form.addRow("干扰词黑名单:", self.edt_blacklist)

        return page

    # ========================================================================
    # 状态刷新、热键、OCR 预热与事件处理
    # ========================================================================
    def _log(self, text: str) -> None:
        ts = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
        self.log_box.appendPlainText(f"[{ts}] {text}")

    def _start_ocr_warmup(self) -> None:
        self._warmup_thread = OCRWarmupWorker(self.ocr_engine)
        self._warmup_thread.finishedWarmup.connect(self._on_ocr_warmup_done)
        self._warmup_thread.start()

    def _on_ocr_warmup_done(self, ok: bool, ms: float, err: str) -> None:
        if ok:
            self.lbl_ocr_status.setText(f"✅ 本地 OCR 引擎已就绪 (预热 {ms:.0f}ms | 单帧 ~18-34ms)")
            self.lbl_ocr_status.setStyleSheet("color: #00F5A0; font-weight: bold; border: none;")
            self._log(f"OCR 引擎预热完成（耗时 {ms:.0f}ms），随时可开启毫秒级抢码。")
        else:
            self.lbl_ocr_status.setText(f"❌ OCR 初始化异常: {err}")
            self.lbl_ocr_status.setStyleSheet("color: #FF4655; font-weight: bold; border: none;")
            self._log(f"OCR 引擎初始化失败: {err}")

    def _start_hotkeys(self) -> None:
        errs = self.hotkey_mgr.start(self.config.hotkeys)
        self._update_hotkey_error_banner(errs)

    def _update_hotkey_error_banner(self, errs: Dict[str, str]) -> None:
        if not errs:
            self.lbl_hotkey_status.setText("✅ 所有全局热键已注册生效（游戏内可直接触发）")
            self.lbl_hotkey_status.setStyleSheet("color: #00F5A0;")
        else:
            msg = "；".join(errs.values())
            self.lbl_hotkey_status.setText(f"⚠️ {msg}")
            self.lbl_hotkey_status.setStyleSheet("color: #F59E0B;")
            self._log(f"热键提示: {msg}")

    def _refresh_hotkey_texts_on_buttons(self) -> None:
        hk = self.config.hotkeys
        self.btn_select_roi.setText(f"框选直播码区 ({hk.get('select_roi', 'Alt+1')})")
        self.lbl_input_hk_tip.setText(
            f"或鼠标在游戏内指着输入框按 [{hk.get('pick_input', 'Alt+2')}]"
        )
        self.lbl_join_hk_tip.setText(
            f"或鼠标在游戏内指着加入键按 [{hk.get('pick_join', 'Alt+3')}]"
        )
        active = self.sniper_worker is not None and self.sniper_worker.isRunning()
        toggle_hk = hk.get("toggle_listen", "F8")
        if active:
            self.btn_start_stop.setText(f"⚡ 正在高频监听副屏房间码... 按 [{toggle_hk}] 停止")
        else:
            self.btn_start_stop.setText(f"🚀 开始极速抢码监听 ({toggle_hk})")

    def _refresh_coord_labels(self) -> None:
        r = self.config.roi
        if r.is_valid:
            self.lbl_roi_rect.setText(
                f"物理区域: ({r.left}, {r.top})  尺寸: {r.width} × {r.height} px"
            )
        else:
            self.lbl_roi_rect.setText("尚未框选区域")

        if self.config.input_pos_set:
            self.lbl_input_pos.setText(f"({self.config.input_x}, {self.config.input_y})")
        else:
            self.lbl_input_pos.setText("未标定")

        if self.config.join_pos_set:
            self.lbl_join_pos.setText(f"({self.config.join_x}, {self.config.join_y})")
        else:
            self.lbl_join_pos.setText("未标定（未标定时默认按回车）")

    def _on_toggle_on_top(self, checked: bool) -> None:
        self.config.always_on_top = checked
        self.config.save()
        self._apply_always_on_top(checked, show_now=True)

    def _on_exec_settings_changed(self) -> None:
        self.config.auto_fill_enabled = self.rb_dual_mode.isChecked()
        self.config.double_click_activate = self.chk_double_activate.isChecked()
        self.config.clear_before_paste = self.chk_clear_first.isChecked()
        self.config.auto_stop_on_hit = self.chk_auto_stop.isChecked()
        self.config.sound_enabled = self.chk_sound.isChecked()
        self.config.submit_action = str(self.cmb_submit.currentData())
        self.config.save()

    def _on_rule_settings_changed(self) -> None:
        min_v = self.spn_min_len.value()
        max_v = self.spn_max_len.value()
        if max_v < min_v:
            max_v = min_v
            self.spn_max_len.setValue(max_v)
        self.config.code_min_len = min_v
        self.config.code_max_len = max_v
        self.config.debounce_mode = str(self.cmb_debounce.currentData())
        self.config.ignore_initial_text = self.chk_ignore_init.isChecked()
        self.config.focus_delay_ms = self.spn_focus_ms.value()
        self.config.paste_to_join_delay_ms = self.spn_join_ms.value()
        self.config.frame_diff_threshold = float(self.spn_diff.value())
        words = [
            w.strip().upper()
            for w in self.edt_blacklist.text().replace("，", ",").split(",")
            if w.strip()
        ]
        self.config.blacklist = words if words else list(DEFAULT_BLACKLIST)
        self.config.save()

    def _on_hotkey_customized(self, action_key: str, new_hk: str) -> None:
        # 检查是否与本软件其他动作重复
        for k, existing in self.config.hotkeys.items():
            if k != action_key and existing.upper() == new_hk.upper():
                QMessageBox.warning(
                    self,
                    "快捷键冲突",
                    f"快捷键 [{new_hk}] 已分配给其他功能，请换一个按键。",
                )
                self._hotkey_buttons[action_key].set_hotkey(self.config.hotkeys[action_key])
                return

        self.config.hotkeys[action_key] = new_hk
        self.config.save()
        errs = self.hotkey_mgr.update_bindings(self.config.hotkeys)
        self._update_hotkey_error_banner(errs)
        self._refresh_hotkey_texts_on_buttons()
        self._log(f"已更新自定义全局热键: {action_key} -> [{new_hk}]")

    def _reset_default_hotkeys(self) -> None:
        self.config.hotkeys = dict(DEFAULT_HOTKEYS)
        for k, btn in self._hotkey_buttons.items():
            btn.set_hotkey(self.config.hotkeys[k])
        self.config.save()
        errs = self.hotkey_mgr.update_bindings(self.config.hotkeys)
        self._update_hotkey_error_banner(errs)
        self._refresh_hotkey_texts_on_buttons()
        self._log("已恢复推荐默认全局热键。")

    def _on_global_hotkey(self, action: str) -> None:
        if action == "select_roi":
            self.trigger_roi_selection()
        elif action == "pick_input":
            px, py = win32api.GetCursorPos()
            self._set_input_point(int(px), int(py), source="热键悬停拾取")
        elif action == "pick_join":
            px, py = win32api.GetCursorPos()
            self._set_join_point(int(px), int(py), source="热键悬停拾取")
        elif action == "toggle_listen":
            self.toggle_listening()
        elif action == "toggle_mode":
            new_mode = not self.config.auto_fill_enabled
            self.rb_dual_mode.setChecked(new_mode)
            self.rb_clip_only.setChecked(not new_mode)
            self._on_exec_settings_changed()
            mode_name = "双模式(剪贴板+自动点击加入)" if new_mode else "纯安全剪贴板模式"
            self._beep_short(1150 if new_mode else 760)
            self._log(f"已通过热键切换执行策略 -> 【{mode_name}】")

    def _beep_short(self, freq: int) -> None:
        if not self.config.sound_enabled:
            return
        threading.Thread(
            target=lambda: winsound.Beep(freq, 45), daemon=True
        ).start()

    # ========================================================================
    # 框选 ROI 与游戏坐标拾取
    # ========================================================================
    def trigger_roi_selection(self) -> None:
        if self._active_overlay is not None:
            return
        if self.sniper_worker is not None and self.sniper_worker.isRunning():
            self._stop_listening()

        overlay = ROISelectorOverlay()
        self._active_overlay = overlay
        overlay.roiSelected.connect(self._on_roi_selected)
        overlay.cancelled.connect(self._on_overlay_closed)
        overlay.launch()

    def _on_roi_selected(self, roi: ROIRect) -> None:
        self._active_overlay = None
        self.config.roi = roi
        self.config.save()
        self._refresh_coord_labels()
        self._refresh_idle_preview()
        self._beep_short(1080)
        self._log(
            f"已锁定副屏直播房间码区域: ({roi.left}, {roi.top}), 大小 {roi.width}×{roi.height} px"
        )

    def trigger_pick_input_overlay(self) -> None:
        if self._active_overlay is not None:
            return
        overlay = PointPickerOverlay("游戏房间码输入框")
        self._active_overlay = overlay
        overlay.pointPicked.connect(
            lambda x, y: self._set_input_point(x, y, source="十字准星点击")
        )
        overlay.cancelled.connect(self._on_overlay_closed)
        overlay.launch()

    def trigger_pick_join_overlay(self) -> None:
        if self._active_overlay is not None:
            return
        overlay = PointPickerOverlay("加入房间按钮")
        self._active_overlay = overlay
        overlay.pointPicked.connect(
            lambda x, y: self._set_join_point(x, y, source="十字准星点击")
        )
        overlay.cancelled.connect(self._on_overlay_closed)
        overlay.launch()

    def _on_overlay_closed(self) -> None:
        self._active_overlay = None

    def _set_input_point(self, x: int, y: int, source: str) -> None:
        self._active_overlay = None
        self.config.input_x = x
        self.config.input_y = y
        self.config.input_pos_set = True
        self.config.save()
        self._refresh_coord_labels()
        self._beep_short(980)
        self._log(f"已通过{source}记录【游戏输入框坐标】: ({x}, {y})")

    def _set_join_point(self, x: int, y: int, source: str) -> None:
        self._active_overlay = None
        self.config.join_x = x
        self.config.join_y = y
        self.config.join_pos_set = True
        self.config.save()
        self._refresh_coord_labels()
        self._beep_short(1220)
        self._log(f"已通过{source}记录【加入房间按钮坐标】: ({x}, {y})")

    # ========================================================================
    # 实时预览、启停抢码与演练测试
    # ========================================================================
    def _update_preview_pixmap(self, bgr: np.ndarray) -> None:
        pix = bgr_to_qpixmap(bgr)
        scaled = pix.scaled(
            self.lbl_roi_preview.size(),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        self.lbl_roi_preview.setPixmap(scaled)

    def _refresh_idle_preview(self) -> None:
        if self.sniper_worker is not None and self.sniper_worker.isRunning():
            return
        if not self.config.roi.is_valid:
            return
        bgr = capture_region_bgr(self.config.roi)
        if bgr is not None:
            self._update_preview_pixmap(bgr)

    def toggle_listening(self) -> None:
        if self.sniper_worker is not None and self.sniper_worker.isRunning():
            self._stop_listening()
        else:
            self._start_listening()

    def _start_listening(self) -> None:
        if not self.config.roi.is_valid:
            QMessageBox.warning(
                self,
                "请先框选直播间区域",
                f"请先点击「框选直播码区」或按 {self.config.hotkeys.get('select_roi', 'Alt+1')} 框选副屏主播放出房间码的区域！",
            )
            return

        if self.config.auto_fill_enabled and not self.config.input_pos_set:
            self._log(
                "提示：当前尚未标定游戏【输入框坐标】，命中时将自动保底写入剪贴板并响铃（建议悬停游戏输入框按 Alt+2 标定）。"
            )

        self.rule_engine.clear_cooldowns()
        self.sniper_worker = SniperLoopWorker(self.config, self.rule_engine)
        self.sniper_worker.sessionStarted.connect(self._on_worker_started)
        self.sniper_worker.previewFrame.connect(self._on_worker_preview)
        self.sniper_worker.ocrTelemetry.connect(self._on_worker_ocr_telemetry)
        self.sniper_worker.codeHit.connect(self._on_worker_code_hit)
        self.sniper_worker.stoppedSignal.connect(self._on_worker_stopped)
        self.sniper_worker.start()

        self.btn_start_stop.setProperty("active", True)
        self.btn_start_stop.style().unpolish(self.btn_start_stop)
        self.btn_start_stop.style().polish(self.btn_start_stop)
        self._refresh_hotkey_texts_on_buttons()
        self._beep_short(1280)

    def _stop_listening(self) -> None:
        if self.sniper_worker is not None:
            self.sniper_worker.stop()
            self.sniper_worker.wait(1200)

    def _on_worker_started(self, ignored_words: List[str]) -> None:
        if ignored_words:
            self._log(
                f"🚀 60FPS 抢码监听已启动！已自动快照排除当前遮罩已有词: {ignored_words}"
            )
        else:
            self._log("🚀 60FPS 抢码监听已启动！正在紧盯副屏画面突变...")

    def _on_worker_preview(
        self, bgr: np.ndarray, cap_ms: float, diff_score: float
    ) -> None:
        self._update_preview_pixmap(bgr)

    def _on_worker_ocr_telemetry(
        self,
        ocr_ms: float,
        diff_score: float,
        reason: str,
        raw_texts: List[str],
        note: str,
    ) -> None:
        txt_preview = " / ".join(raw_texts)[:38] if raw_texts else "无文本"
        self.lbl_telemetry.setText(
            f"触发: {reason} | 帧差: {diff_score:.1f} | OCR: {ocr_ms:.1f}ms | 识别: {txt_preview}"
        )

    def _on_worker_code_hit(
        self,
        code: str,
        conf: float,
        cap_ms: float,
        ocr_ms: float,
        report: ExecutionReport,
    ) -> None:
        self.lbl_last_code.setText(code)
        total_ms = cap_ms + ocr_ms + report.exec_ms
        self._log(
            f"🎯 命中 [{code}] (置信度 {conf:.2f} | 截屏 {cap_ms:.1f}ms + OCR {ocr_ms:.1f}ms + 执行 {report.exec_ms:.1f}ms = 总计 {total_ms:.1f}ms) -> {report.message}"
        )

    def _on_worker_stopped(self, reason: str) -> None:
        self.btn_start_stop.setProperty("active", False)
        self.btn_start_stop.style().unpolish(self.btn_start_stop)
        self.btn_start_stop.style().polish(self.btn_start_stop)
        self._refresh_hotkey_texts_on_buttons()
        self.lbl_telemetry.setText("采样: 待机中 | 帧差: -- | OCR耗时: --")
        self._log(f"⏹️ {reason}")

    def _run_drill_test(self) -> None:
        skip_join = self.chk_drill_no_join.isChecked()
        report = execute_room_code("TEST88", self.config, skip_join_submit=skip_join)
        self.lbl_last_code.setText("TEST88")
        self._log(f"🧪 模拟演练 ({report.exec_ms:.1f}ms): {report.message}")

    def _copy_last_code(self) -> None:
        code = self.lbl_last_code.text().strip()
        if code and code != "------":
            copy_to_clipboard_fast(code)
            self._log(f"已手动复制 [{code}] 到系统剪贴板。")

    def _handle_elevate_restart(self) -> None:
        if relaunch_as_admin(self._script_entry_path):
            self.close()
        else:
            QMessageBox.information(
                self,
                "提权取消",
                "未完成管理员授权，你仍可使用纯剪贴板模式正常抢码。",
            )

    def closeEvent(self, event) -> None:
        self._idle_preview_timer.stop()
        if self.sniper_worker is not None and self.sniper_worker.isRunning():
            self.sniper_worker.stop()
            self.sniper_worker.wait(1000)
        self.hotkey_mgr.stop()
        self.config.save()
        super().closeEvent(event)
