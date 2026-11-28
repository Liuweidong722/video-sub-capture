# -*- coding: utf-8 -*-
"""能量 VAD 分段器：把连续采集流切成「一句话」级别的音频段。

自适应噪声底 + 尾部静音判定 + 最大段长强制切分。
对带 BGM 的视频：语音抬高能量 → 正常分段；纯 BGM 持续高于阈值 → 按最大段长切块。
"""
from collections import deque

import numpy as np


class Segmenter:
    def __init__(self, sr: int = 48000, sensitivity: float = 1.0,
                 max_sec: float = 8.0, tail_sec: float = 0.6,
                 min_sec: float = 0.35, preroll_sec: float = 0.2):
        self.sr = sr
        self.sensitivity = max(0.2, min(5.0, sensitivity))
        self.max_sec = max_sec
        self.tail_sec = tail_sec
        self.min_sec = min_sec
        self.preroll_sec = preroll_sec

        self.noise = 0.004          # 自适应噪声底（RMS）
        self.speaking = False
        self.seg_blocks = []
        self.seg_start_t = 0.0
        self.silence_t = 0.0
        self.preroll = deque()
        self.preroll_t = deque()
        self._last_end = 0.0

    def configure(self, **kw):
        if "sensitivity" in kw:
            self.sensitivity = max(0.2, min(5.0, float(kw["sensitivity"])))
        if "max_sec" in kw:
            self.max_sec = max(2.0, float(kw["max_sec"]))
        if "tail_sec" in kw:
            self.tail_sec = max(0.2, min(3.0, float(kw["tail_sec"])))

    @property
    def threshold(self) -> float:
        return max(self.noise * 3.0, 0.008) / self.sensitivity

    def feed(self, samples: np.ndarray, t0: float):
        """输入一块 PCM（100ms），返回完成的段 dict 或 None。"""
        if samples is None or len(samples) == 0:
            return None
        dur = len(samples) / self.sr
        self._last_end = t0 + dur
        try:
            rms = float(np.sqrt(np.mean(np.square(samples))))
        except Exception:
            rms = 0.0
        if not np.isfinite(rms):
            rms = 0.0

        thr = self.threshold
        voiced = rms > thr
        if not voiced:
            self.noise = self.noise * 0.97 + rms * 0.03  # 只在安静时更新噪声底

        if not self.speaking:
            self.preroll.append(samples)
            self.preroll_t.append(t0)
            # 保留 preroll_sec 的前置音频
            while self.preroll and (t0 + dur - self.preroll_t[0]) > self.preroll_sec:
                self.preroll.popleft()
                self.preroll_t.popleft()
            if voiced:
                # preroll 中已包含当前块（上面刚 append），直接整体转正
                self.speaking = True
                self.seg_blocks = list(self.preroll)
                self.seg_start_t = self.preroll_t[0] if self.preroll_t else t0
                self.silence_t = 0.0
                self.preroll.clear()
                self.preroll_t.clear()
            return None

        # —— 说话中 ——
        self.seg_blocks.append(samples)
        seg_end = t0 + dur
        if voiced:
            self.silence_t = 0.0
        else:
            self.silence_t += dur

        if self.silence_t >= self.tail_sec:
            end = seg_end - self.silence_t
            seg = self._finish(end)
            self.speaking = False
            self.preroll.clear()
            self.preroll_t.clear()
            return seg

        if seg_end - self.seg_start_t >= self.max_sec:
            seg = self._finish(seg_end)
            # 仍在发声：立即开始新段（避免丢当前块之后的内容）
            self.speaking = True
            self.seg_blocks = []
            self.seg_start_t = seg_end
            self.silence_t = 0.0 if voiced else self.silence_t
            return seg
        return None

    def finalize(self):
        """停止/暂停时调用：把正在进行的段收尾（若够长）。"""
        if not self.speaking:
            return None
        end = self._last_end
        seg = self._finish(end)
        self.speaking = False
        self.preroll.clear()
        self.preroll_t.clear()
        return seg

    def _finish(self, end_t: float):
        if not self.seg_blocks:
            self.speaking = False
            return None
        audio = np.concatenate(self.seg_blocks) if len(self.seg_blocks) > 1 else self.seg_blocks[0]
        target = int(round((end_t - self.seg_start_t) * self.sr))
        if target > 0:
            audio = audio[:target]
        start, end = self.seg_start_t, self.seg_start_t + len(audio) / self.sr
        self.seg_blocks = []
        if end - start < self.min_sec or len(audio) == 0:
            return None
        return {"start": float(start), "end": float(end), "audio": audio}

    def note_time(self, t: float):
        """记录最近时间戳（供 finalize 用）。"""
        self._last_end = t
