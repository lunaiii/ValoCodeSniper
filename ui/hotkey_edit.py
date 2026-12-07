from __future__ import annotations

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QKeyEvent
from PyQt6.QtWidgets import QPushButton

QT_KEY_TO_NAME = {
    Qt.Key.Key_F1: "F1",
    Qt.Key.Key_F2: "F2",
    Qt.Key.Key_F3: "F3",
    Qt.Key.Key_F4: "F4",
    Qt.Key.Key_F5: "F5",
    Qt.Key.Key_F6: "F6",
    Qt.Key.Key_F7: "F7",
    Qt.Key.Key_F8: "F8",
    Qt.Key.Key_F9: "F9",
    Qt.Key.Key_F10: "F10",
    Qt.Key.Key_F11: "F11",
    Qt.Key.Key_F12: "F12",
    Qt.Key.Key_Space: "Space",
    Qt.Key.Key_Tab: "Tab",
    Qt.Key.Key_Insert: "Insert",
    Qt.Key.Key_Delete: "Delete",
    Qt.Key.Key_Home: "Home",
    Qt.Key.Key_End: "End",
    Qt.Key.Key_PageUp: "PageUp",
    Qt.Key.Key_PageDown: "PageDown",
    Qt.Key.Key_Up: "Up",
    Qt.Key.Key_Down: "Down",
    Qt.Key.Key_Left: "Left",
    Qt.Key.Key_Right: "Right",
    Qt.Key.Key_QuoteLeft: "`",
    Qt.Key.Key_AsciiTilde: "`",
    Qt.Key.Key_Minus: "-",
    Qt.Key.Key_Equal: "=",
    Qt.Key.Key_BracketLeft: "[",
    Qt.Key.Key_BracketRight: "]",
    Qt.Key.Key_Semicolon: ";",
    Qt.Key.Key_Apostrophe: "'",
    Qt.Key.Key_Comma: ",",
    Qt.Key.Key_Period: ".",
    Qt.Key.Key_Slash: "/",
    Qt.Key.Key_Backslash: "\\",
}

MODIFIER_ONLY_KEYS = {
    Qt.Key.Key_Control,
    Qt.Key.Key_Shift,
    Qt.Key.Key_Alt,
    Qt.Key.Key_Meta,
    Qt.Key.Key_AltGr,
}


class HotkeyCaptureButton(QPushButton):
    """
    可交互录制的快捷键按钮：点击后进入录制态，按下任意组合键自动格式化并触发 hotkeyChanged。
    """

    hotkeyChanged = pyqtSignal(str)

    def __init__(self, initial_hotkey: str = "", parent=None) -> None:
        super().__init__(parent)
        self._hotkey = initial_hotkey
        self._recording = False
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._refresh_display()
        self.clicked.connect(self._start_recording)

    @property
    def hotkey(self) -> str:
        return self._hotkey

    def set_hotkey(self, hk: str) -> None:
        self._hotkey = hk
        self._recording = False
        self._refresh_display()

    def _start_recording(self) -> None:
        self._recording = True
        self.setText("请按下快捷键... (ESC取消)")
        self.setProperty("recording", True)
        self.style().unpolish(self)
        self.style().polish(self)
        self.setFocus()

    def _cancel_recording(self) -> None:
        self._recording = False
        self.setProperty("recording", False)
        self._refresh_display()

    def _refresh_display(self) -> None:
        self.setProperty("recording", False)
        self.setText(self._hotkey if self._hotkey else "点击设置热键")
        self.style().unpolish(self)
        self.style().polish(self)

    def focusOutEvent(self, event) -> None:
        if self._recording:
            self._cancel_recording()
        super().focusOutEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if not self._recording:
            super().keyPressEvent(event)
            return

        key = Qt.Key(event.key())
        if key == Qt.Key.Key_Escape:
            self._cancel_recording()
            event.accept()
            return

        if key in MODIFIER_ONLY_KEYS:
            event.accept()
            return

        key_name = QT_KEY_TO_NAME.get(key)
        if key_name is None:
            if Qt.Key.Key_A <= key <= Qt.Key.Key_Z:
                key_name = chr(int(key))
            elif Qt.Key.Key_0 <= key <= Qt.Key.Key_9:
                key_name = chr(int(key))

        if not key_name:
            event.accept()
            return

        mods = event.modifiers()
        parts = []
        if mods & Qt.KeyboardModifier.ControlModifier:
            parts.append("Ctrl")
        if mods & Qt.KeyboardModifier.AltModifier:
            parts.append("Alt")
        if mods & Qt.KeyboardModifier.ShiftModifier:
            parts.append("Shift")
        if mods & Qt.KeyboardModifier.MetaModifier:
            parts.append("Win")
        parts.append(key_name)

        new_hk = "+".join(parts)
        self._hotkey = new_hk
        self._recording = False
        self._refresh_display()
        self.hotkeyChanged.emit(new_hk)
        event.accept()
