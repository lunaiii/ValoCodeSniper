from __future__ import annotations

from typing import Optional

import cv2
import numpy as np
import win32api
from PyQt6.QtCore import QPoint, QRect, Qt, pyqtSignal
from PyQt6.QtGui import (
    QColor,
    QCursor,
    QFont,
    QGuiApplication,
    QImage,
    QPainter,
    QPen,
    QPixmap,
)
from PyQt6.QtWidgets import QWidget

from config import ROIRect
from core.capture import capture_virtual_desktop_bgr, get_virtual_screen_rect


def bgr_to_qpixmap(bgr: np.ndarray) -> QPixmap:
    rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
    h, w, ch = rgb.shape
    qimg = QImage(rgb.data, w, h, ch * w, QImage.Format.Format_RGB888).copy()
    return QPixmap.fromImage(qimg)


def _compute_qt_virtual_geometry() -> QRect:
    """合并 Qt 所有显示器的逻辑几何矩形，确保覆盖主屏+副屏完整桌面。"""
    screens = QGuiApplication.screens()
    if not screens:
        return QRect(0, 0, 1920, 1080)
    rect = screens[0].geometry()
    for s in screens[1:]:
        rect = rect.united(s.geometry())
    return rect


class ROISelectorOverlay(QWidget):
    """
    跨双屏/多屏全桌面半透明框选遮罩：
    - 界面绘制采用 Qt 本地坐标，视觉丝滑；
    - 实际裁剪坐标直接读取 Win32 物理像素坐标 (win32api.GetCursorPos)，彻底杜绝双屏不同 DPI 缩放导致的偏移；
    - 自带 3 倍像素放大镜预览，方便精准贴合直播间房间码边缘。
    """

    roiSelected = pyqtSignal(object)  # emits ROIRect
    cancelled = pyqtSignal()

    def __init__(self) -> None:
        super().__init__(None)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setMouseTracking(True)

        self._desktop_bgr, self._phys_vrect = capture_virtual_desktop_bgr()
        self._bg_pixmap: Optional[QPixmap] = (
            bgr_to_qpixmap(self._desktop_bgr)
            if self._desktop_bgr is not None
            else None
        )

        self._dragging = False
        self._start_qt = QPoint()
        self._curr_qt = QPoint()
        self._start_phys = (0, 0)
        self._curr_phys = (0, 0)

    def launch(self) -> None:
        geom = _compute_qt_virtual_geometry()
        self.setGeometry(geom)
        self.show()
        self.raise_()
        self.activateWindow()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._dragging = True
            self._start_qt = self.mapFromGlobal(QCursor.pos())
            self._curr_qt = self._start_qt
            self._start_phys = win32api.GetCursorPos()
            self._curr_phys = self._start_phys
            self.update()
        elif event.button() == Qt.MouseButton.RightButton:
            self._dragging = False
            self.close()
            self.cancelled.emit()

    def mouseMoveEvent(self, event) -> None:
        self._curr_qt = self.mapFromGlobal(QCursor.pos())
        self._curr_phys = win32api.GetCursorPos()
        self.update()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._dragging:
            self._dragging = False
            end_phys = win32api.GetCursorPos()
            x1, y1 = self._start_phys
            x2, y2 = end_phys
            left = min(x1, x2)
            top = min(y1, y2)
            width = abs(x2 - x1)
            height = abs(y2 - y1)
            roi = ROIRect(left=left, top=top, width=width, height=height)
            self.close()
            if roi.is_valid:
                self.roiSelected.emit(roi)
            else:
                self.cancelled.emit()

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self._dragging = False
            self.close()
            self.cancelled.emit()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        # 1. 绘制冻结桌面底图 + 深色战术暗化遮罩
        if self._bg_pixmap is not None:
            painter.drawPixmap(self.rect(), self._bg_pixmap)
        else:
            painter.fillRect(self.rect(), QColor(15, 25, 35))

        painter.fillRect(self.rect(), QColor(10, 16, 24, 145))

        # 2. 绘制顶部操作提示横幅
        cursor_qt = self._curr_qt
        banner_rect = QRect(cursor_qt.x() + 22, max(16, cursor_qt.y() - 56), 410, 36)
        if banner_rect.right() > self.width() - 20:
            banner_rect.moveLeft(cursor_qt.x() - 432)
        painter.fillRect(banner_rect, QColor(15, 25, 35, 230))
        painter.setPen(QPen(QColor(255, 70, 85), 1.5))
        painter.drawRect(banner_rect)
        painter.setPen(QColor(240, 244, 248))
        painter.setFont(QFont("Microsoft YaHei UI", 9, QFont.Weight.Bold))
        px, py = self._curr_phys
        if self._dragging:
            pw = abs(px - self._start_phys[0])
            ph = abs(py - self._start_phys[1])
            tip = f"正在框选房间码区域: {pw} × {ph} px  (松开确认 / 右键或ESC取消)"
        else:
            tip = f"按住左键拖拽框选副屏【房间码区域】 | 物理坐标 ({px}, {py}) | ESC取消"
        painter.drawText(banner_rect.adjusted(10, 0, -10, 0), Qt.AlignmentFlag.AlignVCenter, tip)

        # 3. 绘制高亮框选镂空区
        if self._dragging:
            sel_rect = QRect(self._start_qt, self._curr_qt).normalized()
            if sel_rect.width() > 2 and sel_rect.height() > 2:
                if self._bg_pixmap is not None:
                    # 按比例映射回原底图矩形
                    sx = self._bg_pixmap.width() / max(1, self.width())
                    sy = self._bg_pixmap.height() / max(1, self.height())
                    src_rect = QRect(
                        int(sel_rect.x() * sx),
                        int(sel_rect.y() * sy),
                        int(sel_rect.width() * sx),
                        int(sel_rect.height() * sy),
                    )
                    painter.drawPixmap(sel_rect, self._bg_pixmap, src_rect)
                painter.setPen(QPen(QColor(255, 70, 85), 2))
                painter.drawRect(sel_rect)

        # 4. 绘制鼠标旁 3x 像素放大镜（辅助精准贴边）
        if self._desktop_bgr is not None:
            rel_x = px - self._phys_vrect.left
            rel_y = py - self._phys_vrect.top
            half = 26
            dh, dw = self._desktop_bgr.shape[:2]
            x0 = max(0, min(dw - 1, rel_x - half))
            y0 = max(0, min(dh - 1, rel_y - half))
            x1 = max(x0 + 1, min(dw, rel_x + half))
            y1 = max(y0 + 1, min(dh, rel_y + half))
            patch = self._desktop_bgr[y0:y1, x0:x1]
            if patch.size > 0:
                zoom_pix = bgr_to_qpixmap(patch)
                loupe_size = 136
                lx = cursor_qt.x() + 24
                ly = cursor_qt.y() + 24
                if lx + loupe_size > self.width() - 16:
                    lx = cursor_qt.x() - loupe_size - 24
                if ly + loupe_size > self.height() - 16:
                    ly = cursor_qt.y() - loupe_size - 24
                loupe_rect = QRect(lx, ly, loupe_size, loupe_size)
                painter.drawPixmap(loupe_rect, zoom_pix)
                painter.setPen(QPen(QColor(0, 245, 160), 2))
                painter.drawRect(loupe_rect)
                cx = lx + loupe_size // 2
                cy = ly + loupe_size // 2
                painter.setPen(QPen(QColor(255, 70, 85, 210), 1))
                painter.drawLine(cx - 14, cy, cx + 14, cy)
                painter.drawLine(cx, cy - 14, cx, cy + 14)


class PointPickerOverlay(QWidget):
    """
    十字准星单点拾取遮罩（用于可视化点击标定【输入框坐标】或【加入按钮坐标】）。
    同时用户也可以无需打开此遮罩，直接在游戏内悬停按 Alt+2 / Alt+3 秒记物理坐标。
    """

    pointPicked = pyqtSignal(int, int)
    cancelled = pyqtSignal()

    def __init__(self, target_label: str = "游戏房间码输入框") -> None:
        super().__init__(None)
        self._target_label = target_label
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setMouseTracking(True)

        self._desktop_bgr, self._phys_vrect = capture_virtual_desktop_bgr()
        self._bg_pixmap: Optional[QPixmap] = (
            bgr_to_qpixmap(self._desktop_bgr)
            if self._desktop_bgr is not None
            else None
        )
        self._curr_qt = QPoint()
        self._curr_phys = get_virtual_screen_rect()
        self._phys_pt = (0, 0)

    def launch(self) -> None:
        self.setGeometry(_compute_qt_virtual_geometry())
        self.show()
        self.raise_()
        self.activateWindow()

    def mouseMoveEvent(self, event) -> None:
        self._curr_qt = self.mapFromGlobal(QCursor.pos())
        self._phys_pt = win32api.GetCursorPos()
        self.update()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            px, py = win32api.GetCursorPos()
            self.close()
            self.pointPicked.emit(int(px), int(py))
        elif event.button() == Qt.MouseButton.RightButton:
            self.close()
            self.cancelled.emit()

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.close()
            self.cancelled.emit()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        if self._bg_pixmap is not None:
            painter.drawPixmap(self.rect(), self._bg_pixmap)
        painter.fillRect(self.rect(), QColor(10, 16, 24, 95))

        c = self._curr_qt
        painter.setPen(QPen(QColor(0, 245, 160, 190), 1, Qt.PenStyle.DashLine))
        painter.drawLine(0, c.y(), self.width(), c.y())
        painter.drawLine(c.x(), 0, c.x(), self.height())

        px, py = self._phys_pt
        box = QRect(c.x() + 20, max(16, c.y() - 50), 390, 36)
        if box.right() > self.width() - 20:
            box.moveLeft(c.x() - 410)
        painter.fillRect(box, QColor(15, 25, 35, 235))
        painter.setPen(QPen(QColor(0, 245, 160), 1.5))
        painter.drawRect(box)
        painter.setPen(QColor(245, 248, 250))
        painter.setFont(QFont("Microsoft YaHei UI", 9, QFont.Weight.Bold))
        painter.drawText(
            box.adjusted(10, 0, -10, 0),
            Qt.AlignmentFlag.AlignVCenter,
            f"左键点击标定【{self._target_label}】 ({px}, {py}) | ESC取消",
        )
