from __future__ import annotations

import ctypes
import time
from dataclasses import dataclass
from typing import Optional, Tuple

import cv2
import numpy as np
import win32api
import win32con
import win32gui
import win32ui

from config import ROIRect

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79


def enable_per_monitor_dpi_awareness() -> None:
    """启用 Windows Per-Monitor DPI V2 物理像素感知，确保双屏不同缩放比下零偏移。"""
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        return
    except Exception:
        pass
    try:
        # PROCESS_PER_MONITOR_DPI_AWARE = 2
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def get_virtual_screen_rect() -> ROIRect:
    """获取跨所有物理/虚拟显示器的完整虚拟桌面物理像素矩形（支持负坐标副屏）。"""
    left = int(win32api.GetSystemMetrics(SM_XVIRTUALSCREEN))
    top = int(win32api.GetSystemMetrics(SM_YVIRTUALSCREEN))
    width = int(win32api.GetSystemMetrics(SM_CXVIRTUALSCREEN))
    height = int(win32api.GetSystemMetrics(SM_CYVIRTUALSCREEN))
    return ROIRect(left=left, top=top, width=width, height=height)


def capture_region_bgr(roi: ROIRect) -> Optional[np.ndarray]:
    """
    使用原生 Win32 GDI BitBlt 截取任意屏幕（含双屏负坐标区域）的局部 BGR 图像。
    300x100 区域单次耗时通常 < 1ms，且严格释放 GDI 句柄防止内存泄漏。
    """
    if not roi.is_valid:
        return None

    w, h = int(roi.width), int(roi.height)
    left, top = int(roi.left), int(roi.top)

    hwnd = 0
    hwnd_dc = None
    mfc_dc = None
    save_dc = None
    save_bitmap = None

    try:
        hwnd_dc = win32gui.GetDC(hwnd)
        mfc_dc = win32ui.CreateDCFromHandle(hwnd_dc)
        save_dc = mfc_dc.CreateCompatibleDC()
        save_bitmap = win32ui.CreateBitmap()
        save_bitmap.CreateCompatibleBitmap(mfc_dc, w, h)
        save_dc.SelectObject(save_bitmap)

        save_dc.BitBlt((0, 0), (w, h), mfc_dc, (left, top), win32con.SRCCOPY)
        bmp_bytes = save_bitmap.GetBitmapBits(True)
        img = np.frombuffer(bmp_bytes, dtype=np.uint8)
        if img.size != w * h * 4:
            return None
        bgra = img.reshape((h, w, 4))
        return np.ascontiguousarray(bgra[:, :, :3])
    except Exception:
        # 兜底回退：支持多显示器的 PIL ImageGrab (all_screens=True)
        try:
            from PIL import ImageGrab

            pil_img = ImageGrab.grab(
                bbox=(left, top, left + w, top + h), all_screens=True
            )
            rgb = np.asarray(pil_img)
            if rgb.ndim == 3 and rgb.shape[2] >= 3:
                return cv2.cvtColor(rgb[:, :, :3], cv2.COLOR_RGB2BGR)
        except Exception:
            pass
        return None
    finally:
        if save_bitmap is not None:
            try:
                win32gui.DeleteObject(save_bitmap.GetHandle())
            except Exception:
                pass
        if save_dc is not None:
            try:
                save_dc.DeleteDC()
            except Exception:
                pass
        if mfc_dc is not None:
            try:
                mfc_dc.DeleteDC()
            except Exception:
                pass
        if hwnd_dc is not None:
            try:
                win32gui.ReleaseDC(hwnd, hwnd_dc)
            except Exception:
                pass


def capture_virtual_desktop_bgr() -> Tuple[Optional[np.ndarray], ROIRect]:
    """截取整个双屏/多屏虚拟桌面快照，用于精准框选遮罩与放大镜预览。"""
    vrect = get_virtual_screen_rect()
    img = capture_region_bgr(vrect)
    return img, vrect


@dataclass
class CaptureTickResult:
    frame_bgr: np.ndarray
    capture_ms: float
    diff_score: float
    should_run_ocr: bool
    reason: str  # "init" | "motion" | "periodic" | "idle"


class FrameDiffGate:
    """
    帧差唤醒门控器：
    - 画面静止时跳过 OCR（CPU 占用 < 1%）；
    - 主播撤下遮挡或生成代码的第 1 帧（diff >= threshold）立即触发 OCR；
    - 定期执行低频兜底巡检，防止慢速渐变透明遮罩漏触发。
    """

    def __init__(self) -> None:
        self._prev_gray: Optional[np.ndarray] = None
        self._last_ocr_ts: float = 0.0

    def reset(self) -> None:
        self._prev_gray = None
        self._last_ocr_ts = 0.0

    def evaluate(
        self,
        roi: ROIRect,
        diff_threshold: float = 2.0,
        fallback_interval_ms: int = 260,
        injected_frame_bgr: Optional[np.ndarray] = None,
    ) -> Optional[CaptureTickResult]:
        t0 = time.perf_counter()
        frame = (
            injected_frame_bgr
            if injected_frame_bgr is not None
            else capture_region_bgr(roi)
        )
        capture_ms = (time.perf_counter() - t0) * 1000.0
        if frame is None:
            return None

        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        if gray.shape[1] > 320:
            scale = 320.0 / gray.shape[1]
            gray = cv2.resize(
                gray,
                (320, max(12, int(gray.shape[0] * scale))),
                interpolation=cv2.INTER_AREA,
            )

        now = time.perf_counter()
        if self._prev_gray is None or self._prev_gray.shape != gray.shape:
            self._prev_gray = gray
            self._last_ocr_ts = now
            return CaptureTickResult(
                frame_bgr=frame,
                capture_ms=capture_ms,
                diff_score=99.0,
                should_run_ocr=True,
                reason="init",
            )

        diff_score = float(np.mean(cv2.absdiff(gray, self._prev_gray)))
        self._prev_gray = gray

        elapsed_ms = (now - self._last_ocr_ts) * 1000.0
        if diff_score >= diff_threshold:
            self._last_ocr_ts = now
            return CaptureTickResult(
                frame_bgr=frame,
                capture_ms=capture_ms,
                diff_score=diff_score,
                should_run_ocr=True,
                reason="motion",
            )

        if elapsed_ms >= fallback_interval_ms:
            self._last_ocr_ts = now
            return CaptureTickResult(
                frame_bgr=frame,
                capture_ms=capture_ms,
                diff_score=diff_score,
                should_run_ocr=True,
                reason="periodic",
            )

        return CaptureTickResult(
            frame_bgr=frame,
            capture_ms=capture_ms,
            diff_score=diff_score,
            should_run_ocr=False,
            reason="idle",
        )
