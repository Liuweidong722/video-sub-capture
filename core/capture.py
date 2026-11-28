# -*- coding: utf-8 -*-
"""WASAPI loopback 音频采集：捕获系统扬声器（浏览器里的抖音/B站声音）"""
import queue
import threading
import time

import numpy as np
import soundcard as sc

SR = 48000        # 采集采样率
BLOCK = 4800      # 100ms 一块


def list_loopback_devices() -> list:
    """返回所有回环（loopback）采集设备名，标记默认输出设备。"""
    try:
        with_all = {m.id: m.name for m in sc.all_microphones(include_loopback=True)}
        real_only = {m.id for m in sc.all_microphones(include_loopback=False)}
        loops = [(uid, name) for uid, name in with_all.items() if uid not in real_only]
    except Exception:
        loops = []
    if not loops:  # 兜底：全部返回
        loops = [(m.id, m.name) for m in sc.all_microphones(include_loopback=True)]

    default_id = ""
    try:
        default_id = sc.default_speaker().id
    except Exception:
        pass

    out = []
    for uid, name in loops:
        out.append({"id": uid, "name": name, "is_default": uid == default_id})
    # 默认设备排第一
    out.sort(key=lambda d: (not d["is_default"], d["name"]))
    return out


class AudioCapture(threading.Thread):
    """采集线程：持续从 loopback 设备读取 PCM，推入 queue。

    - 暂停时丢弃数据但保持设备流打开（避免重新打开的延迟）
    - sample_pos 只在未暂停时推进，字幕时间轴 = 有效采集时间
    """

    def __init__(self, out_queue: "queue.Queue", device_id: str,
                 pause_event: threading.Event, stop_event: threading.Event,
                 on_error=None, on_level=None):
        super().__init__(daemon=True, name="audio-capture")
        self.out_queue = out_queue
        self.device_id = device_id
        self.pause_event = pause_event
        self.stop_event = stop_event
        self.on_error = on_error
        self.on_level = on_level
        self.sample_pos = 0

    def run(self):
        try:
            mic = sc.get_microphone(self.device_id, include_loopback=True)
        except Exception as e:
            if self.on_error:
                self.on_error(f"打开采集设备失败：{e}")
            return
        try:
            with mic.recorder(samplerate=SR, channels=1, blocksize=BLOCK) as rec:
                while not self.stop_event.is_set():
                    data = rec.record(numframes=BLOCK)
                    if data is None or len(data) == 0:
                        continue
                    x = np.asarray(data, dtype=np.float32).reshape(-1)
                    if x.ndim > 1:
                        x = x.mean(axis=1)
                    if self.on_level:
                        try:
                            self.on_level(float(np.sqrt(np.mean(np.square(x)))))
                        except Exception:
                            pass
                    if self.pause_event.is_set():
                        continue  # 暂停：读走但丢弃，保持流活跃
                    t0 = self.sample_pos / SR
                    self.sample_pos += len(x)
                    try:
                        self.out_queue.put((x, t0), timeout=1.0)
                    except queue.Full:
                        pass  # 极端情况下丢块，避免死锁
        except Exception as e:
            if not self.stop_event.is_set() and self.on_error:
                self.on_error(f"采集出错：{e}")
