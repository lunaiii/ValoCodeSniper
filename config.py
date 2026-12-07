from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List

CONFIG_PATH = Path(__file__).resolve().parent / "config.json"

DEFAULT_BLACKLIST: List[str] = [
    "CLOSED",
    "CUSTOM",
    "PUBLIC",
    "INVITE",
    "LOCKED",
    "PLAYER",
    "ONLINE",
    "CHANGE",
    "CREATE",
    "SUBMIT",
    "CANCEL",
    "SEARCH",
    "SELECT",
    "STREAM",
    "FOLLOW",
    "COPIED",
    "NORMAL",
    "RANKED",
    "LEADER",
    "VIEWER",
]

DEFAULT_HOTKEYS: Dict[str, str] = {
    "select_roi": "Alt+1",
    "pick_input": "Alt+2",
    "pick_join": "Alt+3",
    "toggle_listen": "F8",
    "toggle_mode": "F9",
}


@dataclass
class ROIRect:
    left: int = 0
    top: int = 0
    width: int = 0
    height: int = 0

    @property
    def is_valid(self) -> bool:
        return self.width >= 16 and self.height >= 12


@dataclass
class AppConfig:
    # 直播间房间码框选区域（虚拟桌面物理像素坐标）
    roi: ROIRect = field(default_factory=ROIRect)

    # 游戏内坐标（虚拟桌面物理像素坐标）
    input_x: int = 0
    input_y: int = 0
    input_pos_set: bool = False

    join_x: int = 0
    join_y: int = 0
    join_pos_set: bool = False

    # 执行模式与双屏优化参数
    auto_fill_enabled: bool = True          # True=双模式(剪贴板+自动点击加入), False=仅剪贴板响铃模式
    double_click_activate: bool = True      # 双屏跨窗唤醒：游戏未聚焦时自动双点唤醒输入框
    clear_before_paste: bool = True         # 粘贴前 Ctrl+A + Backspace 清空旧内容
    submit_action: str = "click_join"       # "click_join" | "press_enter" | "both"
    focus_delay_ms: int = 22                # 点击输入框到发送 Ctrl+V 的等待毫秒
    paste_to_join_delay_ms: int = 35        # Ctrl+V 到点击加入按钮的等待毫秒
    auto_stop_on_hit: bool = True           # 命中一次后自动停止监听（防进入房间后误触）
    cooldown_sec: int = 30                  # 同一房间码防重复触发冷却秒数
    sound_enabled: bool = True             # 命中清脆提示音
    always_on_top: bool = True              # 控制面板置顶显示

    # 识别与防误触规则参数
    code_min_len: int = 6                   # 无畏契约标准房间码为 6 位
    code_max_len: int = 6
    ignore_initial_text: bool = True        # 启动监听瞬间自动拉黑当前画面已有文字
    debounce_mode: str = "adaptive"         # "adaptive"(推荐) | "instant"(0等待) | "double"(双帧一致)
    high_conf_threshold: float = 0.88       # 自适应模式下首帧直发的置信度阈值
    min_conf_threshold: float = 0.70        # 最低可接受 OCR 置信度
    frame_diff_threshold: float = 2.0       # 帧差唤醒阈值（灰度像素均值变化）
    capture_fps: int = 60                   # 局部采样目标帧率
    fallback_ocr_interval_ms: int = 260     # 静态画面兜底巡检间隔（防渐变遮罩漏检）

    # 干扰词黑名单与自定义全局热键
    blacklist: List[str] = field(default_factory=lambda: list(DEFAULT_BLACKLIST))
    hotkeys: Dict[str, str] = field(default_factory=lambda: dict(DEFAULT_HOTKEYS))

    def save(self, path: Path = CONFIG_PATH) -> None:
        data = asdict(self)
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

    @classmethod
    def load(cls, path: Path = CONFIG_PATH) -> "AppConfig":
        if not path.exists():
            return cls()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            roi_raw = raw.pop("roi", {})
            roi = ROIRect(
                left=int(roi_raw.get("left", 0)),
                top=int(roi_raw.get("top", 0)),
                width=int(roi_raw.get("width", 0)),
                height=int(roi_raw.get("height", 0)),
            )
            hotkeys = dict(DEFAULT_HOTKEYS)
            if isinstance(raw.get("hotkeys"), dict):
                for k in DEFAULT_HOTKEYS:
                    if raw["hotkeys"].get(k):
                        hotkeys[k] = str(raw["hotkeys"][k])
            raw["hotkeys"] = hotkeys

            if not isinstance(raw.get("blacklist"), list):
                raw["blacklist"] = list(DEFAULT_BLACKLIST)

            valid_fields = {f.name for f in cls.__dataclass_fields__.values()}
            filtered = {k: v for k, v in raw.items() if k in valid_fields}
            return cls(roi=roi, **filtered)
        except Exception:
            return cls()
