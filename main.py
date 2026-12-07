from __future__ import annotations

import ctypes
import sys
import time
import traceback
from pathlib import Path

from core.executor import is_running_as_admin, relaunch_as_admin


def _run() -> int:
    from core.capture import enable_per_monitor_dpi_awareness

    # 必须在 QApplication 初始化前启用 Per-Monitor DPI V2 物理像素感知
    enable_per_monitor_dpi_awareness()

    from PyQt6.QtCore import Qt, QTimer
    from PyQt6.QtWidgets import QApplication

    from ui.main_window import MainWindow

    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QApplication(sys.argv)
    app.setApplicationName("ValoCodeSniper")

    entry_script = str(Path(__file__).resolve())
    win = MainWindow(script_entry_path=entry_script)
    win.show()

    if "--smoke-test" in sys.argv:
        def _check_ready() -> None:
            if win.ocr_engine.is_ready or win.ocr_engine.init_error:
                err = win.ocr_engine.init_error
                win.close()
                app.exit(1 if err else 0)

        poll = QTimer(win)
        poll.setInterval(150)
        poll.timeout.connect(_check_ready)
        poll.start()
        QTimer.singleShot(8000, lambda: (win.close(), app.exit(2)))

    return app.exec()


def main() -> int:
    entry_script = str(Path(__file__).resolve())

    # 若通过 start_as_admin.bat 启动且当前非管理员，直接由 Python 调用单次 UAC 提权（防循环保护）
    if (
        "--require-admin" in sys.argv
        and "--elevated-attempt" not in sys.argv
        and "--smoke-test" not in sys.argv
        and not is_running_as_admin()
    ):
        if relaunch_as_admin(entry_script):
            return 0
        # 若用户在 UAC 弹窗点了“否”，不退出也不弹窗循环，直接降级以普通权限打开主界面

    # 若从界面内点击“一键以管理员重启”，等待旧进程释放互斥锁与全局热键
    is_relaunch = "--relaunch" in sys.argv
    mutex = None
    already_exists = False
    attempts = 12 if is_relaunch else 1
    for _ in range(attempts):
        mutex = ctypes.windll.kernel32.CreateMutexW(
            None, False, "Local\\ValoCodeSniper_Instance_Mutex"
        )
        already_exists = ctypes.windll.kernel32.GetLastError() == 183
        if not already_exists:
            break
        ctypes.windll.kernel32.CloseHandle(mutex)
        mutex = None
        if is_relaunch:
            time.sleep(0.2)

    if already_exists and "--smoke-test" not in sys.argv:
        ctypes.windll.user32.MessageBoxW(
            None,
            "ValoCodeSniper 已经在运行中了！",
            "ValoCodeSniper",
            0x00000040,
        )
        return 0

    try:
        rc = _run()
    except Exception:
        err_text = traceback.format_exc()
        log_path = Path(__file__).resolve().parent / "startup_error.log"
        try:
            log_path.write_text(err_text, encoding="utf-8")
        except Exception:
            pass
        ctypes.windll.user32.MessageBoxW(
            None,
            f"启动发生异常，详情已写入 startup_error.log:\n\n{err_text[:600]}",
            "ValoCodeSniper 启动错误",
            0x00000010,
        )
        return 1
    finally:
        if mutex:
            ctypes.windll.kernel32.CloseHandle(mutex)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
