from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import sys
import threading
import time
import winsound
from dataclasses import dataclass

import pyperclip
import win32api
import win32clipboard
import win32con
import win32gui

from config import AppConfig
from core.capture import get_virtual_screen_rect

# ============================================================================
# Win64 标准用户态 SendInput 结构体定义（严格对齐 40 字节 sizeof(INPUT)）
# ============================================================================
ULONG_PTR = wintypes.WPARAM

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

KEYEVENTF_KEYUP = 0x0002

VK_BACK = 0x08
VK_RETURN = 0x0D
VK_CONTROL = 0x11
VK_A = 0x41
VK_V = 0x56


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.DWORD),
        ("union", _INPUT_UNION),
    ]


_SendInput = ctypes.windll.user32.SendInput
_SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
_SendInput.restype = wintypes.UINT


def is_running_as_admin() -> bool:
    """检查当前进程是否具有管理员权限（决定 SendInput 能否穿透 UIPI 发往无畏契约窗口）。"""
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def relaunch_as_admin(script_path: str) -> bool:
    """调用 UAC 提权以管理员身份重新启动程序（优先使用 pythonw.exe 避免黑框，并附带防重入标记）。"""
    try:
        exe_dir = os.path.dirname(sys.executable)
        pyw_candidate = os.path.join(exe_dir, "pythonw.exe")
        target_exe = pyw_candidate if os.path.exists(pyw_candidate) else sys.executable
        params = f'"{os.path.abspath(script_path)}" --relaunch --elevated-attempt'
        rc = ctypes.windll.shell32.ShellExecuteW(
            None,
            "runas",
            target_exe,
            params,
            os.path.dirname(os.path.abspath(script_path)),
            1,
        )
        return int(rc) > 32
    except Exception:
        return False


def copy_to_clipboard_fast(text: str) -> bool:
    """
    毫秒级写入 Windows 系统剪贴板（含锁冲突重试与 pyperclip 兜底）。
    """
    for _ in range(4):
        opened = False
        try:
            win32clipboard.OpenClipboard()
            opened = True
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardText(text, win32con.CF_UNICODETEXT)
            return True
        except Exception:
            time.sleep(0.002)
        finally:
            if opened:
                try:
                    win32clipboard.CloseClipboard()
                except Exception:
                    pass
    try:
        pyperclip.copy(text)
        return True
    except Exception:
        return False


def play_hit_sound_async() -> None:
    """异步播放清脆的高频双连提示音，不阻塞主抢码线程。"""

    def _beep() -> None:
        try:
            winsound.Beep(1320, 65)
            winsound.Beep(1760, 85)
        except Exception:
            try:
                winsound.MessageBeep(winsound.MB_OK)
            except Exception:
                pass

    threading.Thread(target=_beep, daemon=True).start()


def _send_inputs(*items: INPUT) -> int:
    arr = (INPUT * len(items))(*items)
    return int(_SendInput(len(items), arr, ctypes.sizeof(INPUT)))


def _make_key(vk: int, up: bool = False) -> INPUT:
    scan = int(win32api.MapVirtualKey(vk, 0))
    flags = KEYEVENTF_KEYUP if up else 0
    return INPUT(
        type=INPUT_KEYBOARD,
        union=_INPUT_UNION(
            ki=KEYBDINPUT(
                wVk=vk,
                wScan=scan,
                dwFlags=flags,
                time=0,
                dwExtraInfo=0,
            )
        ),
    )


def _virtual_screen_abs_coords(x: int, y: int) -> tuple[int, int]:
    """将双屏/多屏物理像素坐标映射为VIRTUALDESK绝对归一化坐标 [0, 65535]。"""
    vrect = get_virtual_screen_rect()
    vw = max(1, vrect.width - 1)
    vh = max(1, vrect.height - 1)
    nx = int(round(((x - vrect.left) * 65535.0) / vw))
    ny = int(round(((y - vrect.top) * 65535.0) / vh))
    nx = max(0, min(65535, nx))
    ny = max(0, min(65535, ny))
    return nx, ny


def click_physical_point(x: int, y: int) -> int:
    """精准移动鼠标到双屏任意物理像素坐标并执行左键单击。"""
    ctypes.windll.user32.SetCursorPos(int(x), int(y))
    nx, ny = _virtual_screen_abs_coords(int(x), int(y))
    base_flags = MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK
    move_evt = INPUT(
        type=INPUT_MOUSE,
        union=_INPUT_UNION(
            mi=MOUSEINPUT(nx, ny, 0, base_flags | MOUSEEVENTF_MOVE, 0, 0)
        ),
    )
    down_evt = INPUT(
        type=INPUT_MOUSE,
        union=_INPUT_UNION(
            mi=MOUSEINPUT(nx, ny, 0, base_flags | MOUSEEVENTF_LEFTDOWN, 0, 0)
        ),
    )
    up_evt = INPUT(
        type=INPUT_MOUSE,
        union=_INPUT_UNION(
            mi=MOUSEINPUT(nx, ny, 0, base_flags | MOUSEEVENTF_LEFTUP, 0, 0)
        ),
    )
    _send_inputs(move_evt, down_evt)
    time.sleep(0.008)
    return _send_inputs(up_evt)


def send_ctrl_combo(vk_char: int) -> int:
    """发送标准 Ctrl + 按键 组合键（如 Ctrl+V / Ctrl+A）。"""
    sent1 = _send_inputs(_make_key(VK_CONTROL, up=False), _make_key(vk_char, up=False))
    time.sleep(0.006)
    sent2 = _send_inputs(_make_key(vk_char, up=True), _make_key(VK_CONTROL, up=True))
    return sent1 + sent2


def send_single_key(vk: int) -> int:
    sent1 = _send_inputs(_make_key(vk, up=False))
    time.sleep(0.006)
    sent2 = _send_inputs(_make_key(vk, up=True))
    return sent1 + sent2


def _is_valorant_foreground() -> bool:
    try:
        hwnd = win32gui.GetForegroundWindow()
        if not hwnd:
            return False
        title = (win32gui.GetWindowText(hwnd) or "").upper()
        return ("VALORANT" in title) or ("无畏契约" in title)
    except Exception:
        return False


@dataclass
class ExecutionReport:
    code: str
    clipboard_ok: bool
    auto_fill_attempted: bool
    auto_fill_ok: bool
    exec_ms: float
    message: str


def execute_room_code(
    code: str,
    config: AppConfig,
    skip_join_submit: bool = False,
) -> ExecutionReport:
    """
    双模式房间码执行入口：
    1. 第 0 毫秒：永远先把房间码写入系统剪贴板并触发提示音（零风控保底）；
    2. 若开启自动填入模式：执行双屏焦点唤醒 -> 点击输入框 -> (可选清空) -> Ctrl+V -> 提交加入。
    """
    t0 = time.perf_counter()
    clip_ok = copy_to_clipboard_fast(code)
    if config.sound_enabled:
        play_hit_sound_async()

    if not config.auto_fill_enabled:
        elapsed = (time.perf_counter() - t0) * 1000.0
        return ExecutionReport(
            code=code,
            clipboard_ok=clip_ok,
            auto_fill_attempted=False,
            auto_fill_ok=False,
            exec_ms=elapsed,
            message=f"已秒写剪贴板 [{code}]（纯剪贴板安全模式，请在游戏内 Ctrl+V）",
        )

    if not config.input_pos_set:
        elapsed = (time.perf_counter() - t0) * 1000.0
        return ExecutionReport(
            code=code,
            clipboard_ok=clip_ok,
            auto_fill_attempted=True,
            auto_fill_ok=False,
            exec_ms=elapsed,
            message=f"已写入剪贴板 [{code}]，但尚未标定【输入框坐标】，跳过自动点击",
        )

    try:
        # 双屏优化：若焦点原先在副屏浏览器或本工具上，先点击一次唤醒游戏窗口，再点一次精准聚焦输入框
        need_wakeup = config.double_click_activate and (not _is_valorant_foreground())
        if need_wakeup:
            click_physical_point(config.input_x, config.input_y)
            time.sleep(0.018)

        sent = click_physical_point(config.input_x, config.input_y)
        time.sleep(max(0.005, config.focus_delay_ms / 1000.0))

        if config.clear_before_paste:
            send_ctrl_combo(VK_A)
            time.sleep(0.005)
            send_single_key(VK_BACK)
            time.sleep(0.005)

        paste_sent = send_ctrl_combo(VK_V)

        if not skip_join_submit:
            time.sleep(max(0.008, config.paste_to_join_delay_ms / 1000.0))
            action = config.submit_action
            if action == "press_enter":
                send_single_key(VK_RETURN)
            elif action == "both":
                send_single_key(VK_RETURN)
                if config.join_pos_set:
                    time.sleep(0.010)
                    click_physical_point(config.join_x, config.join_y)
            else:
                # 默认 click_join
                if config.join_pos_set:
                    click_physical_point(config.join_x, config.join_y)
                else:
                    send_single_key(VK_RETURN)

        elapsed = (time.perf_counter() - t0) * 1000.0
        if sent == 0 or paste_sent == 0:
            return ExecutionReport(
                code=code,
                clipboard_ok=clip_ok,
                auto_fill_attempted=True,
                auto_fill_ok=False,
                exec_ms=elapsed,
                message=(
                    f"剪贴板已就绪 [{code}]，但模拟输入被系统拦截（请点击顶部“以管理员权限重启”，或直接按 Ctrl+V）"
                ),
            )

        suffix = "（演练模式未点加入）" if skip_join_submit else "并触发加入"
        return ExecutionReport(
            code=code,
            clipboard_ok=clip_ok,
            auto_fill_attempted=True,
            auto_fill_ok=True,
            exec_ms=elapsed,
            message=f"已完成剪贴板写入 + 自动填入 [{code}] {suffix}",
        )
    except Exception as exc:
        elapsed = (time.perf_counter() - t0) * 1000.0
        return ExecutionReport(
            code=code,
            clipboard_ok=clip_ok,
            auto_fill_attempted=True,
            auto_fill_ok=False,
            exec_ms=elapsed,
            message=f"剪贴板已写入 [{code}]，自动点击异常: {exc}",
        )
