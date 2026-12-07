from __future__ import annotations

import ctypes
from ctypes import wintypes
import threading
from typing import Callable, Dict, List, Optional, Tuple

import win32con

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
WM_USER_RELOAD = 0x0401

SPECIAL_VK_MAP: Dict[str, int] = {
    "F1": win32con.VK_F1,
    "F2": win32con.VK_F2,
    "F3": win32con.VK_F3,
    "F4": win32con.VK_F4,
    "F5": win32con.VK_F5,
    "F6": win32con.VK_F6,
    "F7": win32con.VK_F7,
    "F8": win32con.VK_F8,
    "F9": win32con.VK_F9,
    "F10": win32con.VK_F10,
    "F11": win32con.VK_F11,
    "F12": win32con.VK_F12,
    "SPACE": win32con.VK_SPACE,
    "TAB": win32con.VK_TAB,
    "INS": win32con.VK_INSERT,
    "INSERT": win32con.VK_INSERT,
    "DEL": win32con.VK_DELETE,
    "DELETE": win32con.VK_DELETE,
    "HOME": win32con.VK_HOME,
    "END": win32con.VK_END,
    "PGUP": win32con.VK_PRIOR,
    "PAGEUP": win32con.VK_PRIOR,
    "PGDN": win32con.VK_NEXT,
    "PAGEDOWN": win32con.VK_NEXT,
    "UP": win32con.VK_UP,
    "DOWN": win32con.VK_DOWN,
    "LEFT": win32con.VK_LEFT,
    "RIGHT": win32con.VK_RIGHT,
    "`": 0xC0,
    "~": 0xC0,
    "-": 0xBD,
    "=": 0xBB,
    "[": 0xDB,
    "]": 0xDD,
    ";": 0xBA,
    "'": 0xDE,
    ",": 0xBC,
    ".": 0xBE,
    "/": 0xBF,
    "\\": 0xDC,
}


def parse_hotkey_string(hotkey_str: str) -> Optional[Tuple[int, int]]:
    """
    将用户可读热键字符串（如 "Alt+1", "Ctrl+Shift+F8", "F8"）解析为 (win32_modifiers, vk_code)。
    """
    if not hotkey_str or not hotkey_str.strip():
        return None

    parts = [p.strip() for p in hotkey_str.replace(" ", "").split("+") if p.strip()]
    if not parts:
        return None

    mods = MOD_NOREPEAT
    vk: Optional[int] = None

    for part in parts:
        up = part.upper()
        if up in ("CTRL", "CONTROL"):
            mods |= MOD_CONTROL
        elif up == "ALT":
            mods |= MOD_ALT
        elif up == "SHIFT":
            mods |= MOD_SHIFT
        elif up in ("WIN", "META", "SUPER"):
            mods |= MOD_WIN
        elif up in SPECIAL_VK_MAP:
            vk = SPECIAL_VK_MAP[up]
        elif len(up) == 1 and ("A" <= up <= "Z" or "0" <= up <= "9"):
            vk = ord(up)
        elif up.startswith("NUM") and len(up) == 4 and up[3].isdigit():
            vk = win32con.VK_NUMPAD0 + int(up[3])
        else:
            return None

    if vk is None:
        return None
    return mods, vk


class GlobalHotkeyManager:
    """
    基于 Windows 原生 RegisterHotKey API 的全局热键管理器：
    - 无需安装低级键盘钩子 (WH_KEYBOARD_LL)，不触碰反作弊敏感钩子；
    - 支持用户在界面实时自定义任意热键并热重载生效。
    """

    def __init__(self, on_hotkey: Callable[[str], None]) -> None:
        self._on_hotkey = on_hotkey
        self._bindings: Dict[str, str] = {}
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._thread_id: Optional[int] = None
        self._ready_evt = threading.Event()
        self._registration_errors: Dict[str, str] = {}

    @property
    def registration_errors(self) -> Dict[str, str]:
        with self._lock:
            return dict(self._registration_errors)

    def start(self, bindings: Dict[str, str]) -> Dict[str, str]:
        with self._lock:
            self._bindings = dict(bindings)
        self._ready_evt.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        self._ready_evt.wait(timeout=2.0)
        return self.registration_errors

    def update_bindings(self, bindings: Dict[str, str]) -> Dict[str, str]:
        with self._lock:
            self._bindings = dict(bindings)
            tid = self._thread_id
        if tid is not None:
            self._ready_evt.clear()
            ctypes.windll.user32.PostThreadMessageW(tid, WM_USER_RELOAD, 0, 0)
            self._ready_evt.wait(timeout=1.5)
        return self.registration_errors

    def stop(self) -> None:
        with self._lock:
            tid = self._thread_id
        if tid is not None:
            ctypes.windll.user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None

    def _loop(self) -> None:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        with self._lock:
            self._thread_id = int(kernel32.GetCurrentThreadId())

        id_to_action: Dict[int, str] = {}

        def _unregister_all() -> None:
            for hk_id in list(id_to_action.keys()):
                user32.UnregisterHotKey(None, hk_id)
            id_to_action.clear()

        def _register_current() -> None:
            _unregister_all()
            errors: Dict[str, str] = {}
            with self._lock:
                items: List[Tuple[str, str]] = list(self._bindings.items())

            next_id = 101
            for action, hk_str in items:
                parsed = parse_hotkey_string(hk_str)
                if parsed is None:
                    errors[action] = f"热键格式无效: {hk_str}"
                    continue
                mods, vk = parsed
                ok = user32.RegisterHotKey(None, next_id, mods, vk)
                if not ok:
                    errors[action] = f"热键 [{hk_str}] 被其他软件占用"
                else:
                    id_to_action[next_id] = action
                next_id += 1

            with self._lock:
                self._registration_errors = errors
            self._ready_evt.set()

        _register_current()

        msg = wintypes.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
                if msg.message == WM_HOTKEY:
                    hk_id = int(msg.wParam)
                    action = id_to_action.get(hk_id)
                    if action:
                        try:
                            self._on_hotkey(action)
                        except Exception:
                            pass
                elif msg.message == WM_USER_RELOAD:
                    _register_current()
        finally:
            _unregister_all()
            with self._lock:
                self._thread_id = None
            self._ready_evt.set()
