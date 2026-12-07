from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

import cv2
import numpy as np

from config import AppConfig

# 匹配连续的英文字母或数字片段
ALNUM_TOKEN_RE = re.compile(r"[A-Za-z0-9]+")
# 去除常见前缀词（如主播贴片写了 "CODE: XEQ210" 或 "ROOM XEQ210"）
PREFIX_LABEL_RE = re.compile(
    r"^(?:ROOM\s*CODE|PARTY\s*CODE|JOIN\s*CODE|CODE|ROOM|PARTY|ID)\s*[:：\-]?\s*",
    re.IGNORECASE,
)


@dataclass
class OCRSpan:
    text: str
    score: float


@dataclass
class CodeMatchResult:
    matched: bool
    code: str = ""
    confidence: float = 0.0
    ocr_ms: float = 0.0
    raw_texts: List[str] = field(default_factory=list)
    status_note: str = ""  # "hit_instant" | "hit_confirmed" | "pending_confirm" | "ignored" | "no_match"


def preprocess_roi_for_ocr(bgr: np.ndarray) -> np.ndarray:
    """
    针对直播流压缩画面及《无畏契约》大厅暗底亮字特征进行轻量级增强：
    1. 小尺寸画面自动放大至合适字高（提升单帧识别置信度）；
    2. LAB 亮度通道 CLAHE 局部对比度增强；
    3. 四周复制边缘填充，防止紧贴选框边缘的字母被检测器截断。
    """
    h, w = bgr.shape[:2]
    img = bgr
    if h < 56:
        scale = min(2.2, max(1.5, 64.0 / max(h, 1)))
        img = cv2.resize(
            img,
            (int(w * scale), int(h * scale)),
            interpolation=cv2.INTER_CUBIC,
        )

    lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB)
    l_chan, a_chan, b_chan = cv2.split(lab)
    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(4, 4))
    l_enhanced = clahe.apply(l_chan)
    enhanced = cv2.cvtColor(cv2.merge((l_enhanced, a_chan, b_chan)), cv2.COLOR_LAB2BGR)

    padded = cv2.copyMakeBorder(
        enhanced, 8, 8, 10, 10, borderType=cv2.BORDER_REPLICATE
    )
    return padded


def _parse_rapidocr_result(raw_result: object) -> List[OCRSpan]:
    """统一解析 RapidOCR 在 use_det=True 与 use_det=False 两种模式下的返回结构。"""
    if not raw_result or not isinstance(raw_result, (list, tuple)):
        return []
    spans: List[OCRSpan] = []
    for item in raw_result:
        if not isinstance(item, (list, tuple)):
            continue
        if len(item) >= 3 and isinstance(item[1], str):
            # [box, text, score]
            text = item[1].strip()
            try:
                score = float(item[2])
            except (TypeError, ValueError):
                score = 0.0
            if text:
                spans.append(OCRSpan(text=text, score=score))
        elif len(item) == 2 and isinstance(item[0], str):
            # [text, score] (use_det=False)
            text = item[0].strip()
            try:
                score = float(item[1])
            except (TypeError, ValueError):
                score = 0.0
            if text:
                spans.append(OCRSpan(text=text, score=score))
    return spans


def extract_candidate_codes(
    raw_text: str,
    min_len: int,
    max_len: int,
) -> List[str]:
    """
    从单条 OCR 文本中提取符合位数规则的候选房间码：
    - 支持从混合中英文如 "房间码: XEQ210" 中提取 "XEQ210"；
    - 支持合并《无畏契约》宽字距被拆开的单行字符如 "XEQ 210" -> "XEQ210"。
    """
    if not raw_text:
        return []

    cleaned = PREFIX_LABEL_RE.sub("", raw_text.strip())
    # 移除中文字符后再提取英数，避免中文粘连干扰，同时保留空格用于分段判断
    ascii_only = re.sub(r"[\u4e00-\u9fff]+", " ", cleaned).strip()
    if not ascii_only:
        return []

    candidates: List[str] = []
    seen: Set[str] = set()

    # 策略 1：先把整行中仅由空格或连字符分隔的纯大写/数字短块尝试拼接（兼容 "XEQ 210" 或 "X E Q 2 1 0"）
    tokens = ALNUM_TOKEN_RE.findall(ascii_only)
    if len(tokens) >= 2:
        joined = "".join(tokens).upper()
        if min_len <= len(joined) <= max_len:
            candidates.append(joined)
            seen.add(joined)

    # 策略 2：逐个独立英数 Token 匹配（兼容 "CODE IS XEQ210 NOW" -> 提取 "XEQ210"）
    for tok in tokens:
        up = tok.upper()
        if min_len <= len(up) <= max_len and up not in seen:
            candidates.append(up)
            seen.add(up)

    return candidates


class RapidOCREngine:
    """
    本地极速 OCR 引擎封装（支持后台异步预热 + 紧凑选区单行直识加速 + 常规检测回退）。
    """

    def __init__(self) -> None:
        self._ocr = None
        self._lock = threading.Lock()
        self._ready = False
        self._init_error: Optional[str] = None
        self.warmup_ms: float = 0.0

    @property
    def is_ready(self) -> bool:
        return self._ready

    @property
    def init_error(self) -> Optional[str]:
        return self._init_error

    def warmup(self) -> None:
        """加载 ONNX 模型并注入低延迟线程配置（消除混合核心自旋锁争用与过度放大开销）。"""
        with self._lock:
            if self._ready:
                return
            try:
                t0 = time.perf_counter()
                import onnxruntime as ort
                import rapidocr_onnxruntime.ch_ppocr_v2_cls.text_cls as tcls
                import rapidocr_onnxruntime.ch_ppocr_v3_det.text_detect as tdet
                import rapidocr_onnxruntime.ch_ppocr_v3_rec.text_recognize as trec
                import rapidocr_onnxruntime.utils as rutils

                class _FastOrtInferSession(rutils.OrtInferSession):
                    def __init__(self, cfg):
                        so = ort.SessionOptions()
                        so.log_severity_level = 4
                        so.enable_cpu_mem_arena = True
                        so.intra_op_num_threads = 2
                        so.inter_op_num_threads = 1
                        so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
                        try:
                            so.add_session_config_entry(
                                "session.intra_op.allow_spinning", "0"
                            )
                        except Exception:
                            pass
                        so.graph_optimization_level = (
                            ort.GraphOptimizationLevel.ORT_ENABLE_ALL
                        )
                        self._verify_model(cfg["model_path"])
                        self.session = ort.InferenceSession(
                            cfg["model_path"],
                            sess_options=so,
                            providers=["CPUExecutionProvider"],
                        )

                rutils.OrtInferSession = _FastOrtInferSession
                tdet.OrtInferSession = _FastOrtInferSession
                trec.OrtInferSession = _FastOrtInferSession
                tcls.OrtInferSession = _FastOrtInferSession

                from rapidocr_onnxruntime import RapidOCR

                self._ocr = RapidOCR()
                # 关闭方向分类（直播间房间码均为水平正向），并将检测器长边限制由 min=736 改为 max=384
                self._ocr.use_angle_cls = False
                for op in getattr(self._ocr.text_detector, "preprocess_op", []):
                    if hasattr(op, "limit_type"):
                        op.limit_type = "max"
                        op.limit_side_len = 384

                dummy = np.full((64, 200, 3), 24, dtype=np.uint8)
                cv2.putText(
                    dummy,
                    "WARM88",
                    (20, 45),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    1.1,
                    (235, 235, 235),
                    2,
                )
                self._ocr.use_text_det = False
                self._ocr(dummy)
                self._ocr.use_text_det = True
                self._ocr(dummy)
                self.warmup_ms = (time.perf_counter() - t0) * 1000.0
                self._ready = True
                self._init_error = None
            except Exception as exc:
                self._init_error = str(exc)
                self._ready = False

    def recognize(
        self,
        bgr: np.ndarray,
        try_fast_rec_first: bool = True,
        min_len: int = 6,
        max_len: int = 6,
        min_conf: float = 0.70,
    ) -> Tuple[List[OCRSpan], float]:
        """
        对局部图像执行极速 OCR：
        - 若选区为紧凑单行比例，优先走无检测框直识路径（use_text_det=False，实测 ~18ms）；
        - 若直识未命中有效候选，自动回退 det+rec 完整检测识别（实测 ~34ms）。
        """
        if not self._ready:
            self.warmup()
        if self._ocr is None:
            return [], 0.0

        t0 = time.perf_counter()
        pre = preprocess_roi_for_ocr(bgr)
        h, w = bgr.shape[:2]
        aspect = w / max(h, 1)

        with self._lock:
            if try_fast_rec_first and h <= 115 and 1.3 <= aspect <= 8.5:
                self._ocr.use_text_det = False
                raw_fast, _ = self._ocr(pre)
                fast_spans = _parse_rapidocr_result(raw_fast)
                for sp in fast_spans:
                    if sp.score >= min_conf and extract_candidate_codes(
                        sp.text, min_len, max_len
                    ):
                        elapsed = (time.perf_counter() - t0) * 1000.0
                        return fast_spans, elapsed

            self._ocr.use_text_det = True
            raw_full, _ = self._ocr(pre)
            full_spans = _parse_rapidocr_result(raw_full)

        elapsed = (time.perf_counter() - t0) * 1000.0
        return full_spans, elapsed


class RoomCodeRuleEngine:
    """
    房间码提取、初始遮罩快照排除、黑名单过滤、自适应防抖与冷却去重状态机。
    """

    def __init__(self, ocr_engine: RapidOCREngine) -> None:
        self.ocr = ocr_engine
        self._session_ignored: Set[str] = set()
        self._triggered_history: Dict[str, float] = {}
        self._pending_code: Optional[str] = None
        self._pending_score: float = 0.0

    @property
    def session_ignored(self) -> Set[str]:
        return set(self._session_ignored)

    def reset_session(
        self,
        config: AppConfig,
        initial_frame_bgr: Optional[np.ndarray] = None,
    ) -> Set[str]:
        """
        开启新一轮抢码监听时重置防抖状态，并可选对当前遮罩画面做一次快照拉黑，
        确保主播遮挡图上原有的英文/数字不会误触发。
        """
        self._session_ignored.clear()
        self._pending_code = None
        self._pending_score = 0.0

        if config.ignore_initial_text and initial_frame_bgr is not None:
            spans, _ = self.ocr.recognize(
                initial_frame_bgr,
                try_fast_rec_first=False,
                min_len=config.code_min_len,
                max_len=config.code_max_len,
                min_conf=0.50,
            )
            for sp in spans:
                for cand in extract_candidate_codes(
                    sp.text, config.code_min_len, config.code_max_len
                ):
                    self._session_ignored.add(cand.upper())

        return set(self._session_ignored)

    def clear_cooldowns(self) -> None:
        self._triggered_history.clear()

    def process_frame(
        self, frame_bgr: np.ndarray, config: AppConfig
    ) -> CodeMatchResult:
        spans, ocr_ms = self.ocr.recognize(
            frame_bgr,
            try_fast_rec_first=True,
            min_len=config.code_min_len,
            max_len=config.code_max_len,
            min_conf=config.min_conf_threshold,
        )
        raw_texts = [f"{s.text} ({s.score:.2f})" for s in spans]
        if not spans:
            self._pending_code = None
            return CodeMatchResult(
                matched=False,
                ocr_ms=ocr_ms,
                raw_texts=raw_texts,
                status_note="no_match",
            )

        blacklist_upper = {w.strip().upper() for w in config.blacklist if w.strip()}
        now = time.time()

        # 清理已过冷却期的历史记录
        expired = [
            code
            for code, ts in self._triggered_history.items()
            if (now - ts) >= config.cooldown_sec
        ]
        for code in expired:
            del self._triggered_history[code]

        best_code: Optional[str] = None
        best_score: float = 0.0
        ignored_hit: Optional[str] = None

        for sp in spans:
            if sp.score < config.min_conf_threshold:
                continue
            cands = extract_candidate_codes(
                sp.text, config.code_min_len, config.code_max_len
            )
            for cand in cands:
                if (
                    cand in blacklist_upper
                    or cand in self._session_ignored
                    or cand in self._triggered_history
                ):
                    ignored_hit = cand
                    continue
                if sp.score > best_score:
                    best_code = cand
                    best_score = sp.score

        if best_code is None:
            self._pending_code = None
            return CodeMatchResult(
                matched=False,
                ocr_ms=ocr_ms,
                raw_texts=raw_texts,
                status_note=f"ignored:{ignored_hit}" if ignored_hit else "no_match",
            )

        # 防抖策略决策
        mode = config.debounce_mode
        if mode == "instant":
            self._triggered_history[best_code] = now
            self._pending_code = None
            return CodeMatchResult(
                matched=True,
                code=best_code,
                confidence=best_score,
                ocr_ms=ocr_ms,
                raw_texts=raw_texts,
                status_note="hit_instant",
            )

        if mode == "adaptive" and best_score >= config.high_conf_threshold:
            self._triggered_history[best_code] = now
            self._pending_code = None
            return CodeMatchResult(
                matched=True,
                code=best_code,
                confidence=best_score,
                ocr_ms=ocr_ms,
                raw_texts=raw_texts,
                status_note="hit_instant",
            )

        # 双帧确认路径（double 模式，或 adaptive 模式下中等置信度帧）
        if self._pending_code == best_code:
            final_conf = max(best_score, self._pending_score)
            self._triggered_history[best_code] = now
            self._pending_code = None
            return CodeMatchResult(
                matched=True,
                code=best_code,
                confidence=final_conf,
                ocr_ms=ocr_ms,
                raw_texts=raw_texts,
                status_note="hit_confirmed",
            )

        self._pending_code = best_code
        self._pending_score = best_score
        return CodeMatchResult(
            matched=False,
            code=best_code,
            confidence=best_score,
            ocr_ms=ocr_ms,
            raw_texts=raw_texts,
            status_note="pending_confirm",
        )
