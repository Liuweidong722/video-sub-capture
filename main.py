# -*- coding: utf-8 -*-
"""网页视频字幕采集器 —— 主程序

采集系统扬声器回环音频（浏览器里播放的抖音/B站声音），
经能量 VAD 分段后送 MiMo ASR（mimo-v2.5-asr）实时转写为中文字幕，
支持导出 TXT / DOCX / SRT。

命令行：
    python main.py                # 启动图形界面
    python main.py --test-pipeline  # 无界面端到端自测
    python main.py --selftest     # 图形界面 + 端到端自测 + 截图
"""
import argparse
import json
import os
import queue
import re
import sys
import threading
import time
import traceback
import winsound
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if getattr(sys, "frozen", False):
    # PyInstaller：数据文件（ui/）位于 _MEIPASS 下
    ROOT = Path(getattr(sys, "_MEIPASS", ROOT))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 控制台输出统一 UTF-8（打包后默认 GBK，打印 © 等字符会崩）
try:
    if sys.stdout is not None:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if sys.stderr is not None:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from core import config as cfgmod
from core import export as exp
from core import polish as pol
from core import audiofile as afmod
from core.asr import MiMoASR, float_to_wav, resample
from core.capture import SR, AudioCapture, list_loopback_devices
from core.segmenter import Segmenter
from concurrent.futures import ThreadPoolExecutor, as_completed


# 精校/导入各阶段的总体进度权重（占整条流程的百分比）
PHASE_WEIGHT = {
    "fast": {"merge": (0, 5), "polish": (5, 96), "split": (96, 100)},
    "deep": {"merge": (0, 3), "retranscribe": (3, 55),
             "polish": (55, 96), "split": (96, 100)},
    "import": {"decode": (0, 4), "asr": (4, 62), "polish": (62, 94),
               "export": (94, 100)},
}
PHASE_LABEL = {
    "merge": "合并断句", "retranscribe": "整段精转", "polish": "AI 校对",
    "split": "整理时间轴", "decode": "解码音频", "asr": "语音识别",
    "export": "生成文档",
}


def hms(sec: float) -> str:
    """秒 → HH:MM:SS"""
    s = max(0, int(float(sec or 0)))
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def _norm_file_types(types) -> list:
    """把文件过滤串归一化成 pywebview 6 能接受的格式。

    pywebview 6 的校验正则为 ``^([\\w ]+)\\(\\*(...)\\)$`` —— 描述部分只允许
    字母/汉字/空格；出现 “/”、“、” 等字符会直接抛
    ``ValueError: ... is not a valid file filter``，整个对话框就打不开了。
    """
    out = []
    for t in types:
        s = str(t)
        m = re.match(r"^\s*(.*?)\s*\((.*)\)\s*$", s)
        if not m:
            out.append(s)
            continue
        desc = re.sub(r"[^\w ]", " ", m.group(1))
        desc = re.sub(r"\s+", " ", desc).strip() or "文件"
        out.append(f"{desc} ({m.group(2)})")
    return out


# ---------------------------------------------------------------- 后端
class Backend:
    def __init__(self, restore: bool = True):
        self.cfg = cfgmod.load()
        self.lock = threading.RLock()

        self.audio_q = queue.Queue(maxsize=600)
        self.asr_q = queue.Queue()
        self.pause_ev = threading.Event()
        self.stop_ev = threading.Event()

        self.status = "idle"          # idle / running / paused / error
        self.err = ""
        self.device_id = ""
        self.device_name = ""
        self.subs: list = []
        self.version = 0
        self.partial = None           # {start, end, text} 转写中的临时行
        self.level = 0.0
        self.started_at = ""
        self.meta: dict = {}
        self.events: list = []
        self.last_latency = 0.0
        self.base_elapsed = 0.0

        self.capture: AudioCapture | None = None
        self._seg_thread: threading.Thread | None = None
        self._asr_thread: threading.Thread | None = None
        self._running = False
        self._asr = None
        self._af_seq = 0                     # 音频缓存文件序号
        # 统一任务进度：{kind, phase, cur, total, pct, label, text}
        self.progress: dict | None = None
        self._importing = False              # 音频文件转写中
        self.import_path = ""

        # 悬浮控制小窗（最小化后浮出）
        self._main_win = None
        self._mini_win = None
        self._mini_auto = False              # 是否由主窗口最小化自动弹出
        self._mini_visible = False           # 小窗当前是否可见
        self._exiting = False                # 应用退出中（放行 mini 关闭）
        self.audio_cache = cfgmod.config_dir() / "audio_cache"
        try:
            self.audio_cache.mkdir(parents=True, exist_ok=True)
        except Exception:
            self.audio_cache = Path(os.environ.get("TEMP", ".")) / "vsc_audio_cache"
            self.audio_cache.mkdir(parents=True, exist_ok=True)
        # 序号接着已有缓存文件往下编（恢复会话后继续采集不覆盖旧音频）
        try:
            self._af_seq = max(
                [int(f.stem.split("_")[1]) for f in self.audio_cache.glob("seg_*.wav")
                 if f.stem.split("_")[1].isdigit()] or [0])
        except Exception:
            self._af_seq = 0

        self.segmenter = Segmenter(
            sr=SR,
            sensitivity=self.cfg.get("sensitivity", 1.0),
            max_sec=self.cfg.get("max_segment_sec", 8.0),
            tail_sec=self.cfg.get("tail_silence_sec", 0.6),
        )

        if restore:
            subs, meta = cfgmod.load_session()
            if subs:
                self.subs = subs
                self.meta = meta or {}
                self.version += 1
                self._push_event("info", f"已恢复上次会话：{len(subs)} 条字幕")

    # ---------- 工具 ----------
    def _push_event(self, typ: str, msg: str):
        with self.lock:
            self.events.append({"type": typ, "msg": str(msg)})
            if len(self.events) > 30:
                del self.events[:10]

    def _on_error(self, msg: str):
        with self.lock:
            if self._running:
                self.status = "error"
                self.err = msg
        self._push_event("error", msg)

    def _on_level(self, v: float):
        self.level = v

    # ---------- 进度 ----------
    def _set_progress(self, kind: str, phase: str, cur: int = 0, total: int = 1):
        """把「阶段 + 阶段内进度」换算成整体百分比。"""
        w = PHASE_WEIGHT.get(kind) or PHASE_WEIGHT["fast"]
        lo, hi = w.get(phase, (0, 100))
        total = max(1, int(total))
        cur = max(0, min(int(cur), total))
        pct = lo + (hi - lo) * cur / total
        label = PHASE_LABEL.get(phase, str(phase))
        text = label if total <= 1 else f"{label} {cur}/{total}"
        self.progress = {"kind": kind, "phase": phase, "cur": cur,
                         "total": total, "pct": round(pct, 1),
                         "label": label, "text": text,
                         "started": (self.progress or {}).get("started")
                         or time.time()}

    def _clear_progress(self):
        self.progress = None

    def _elapsed(self) -> float:
        pos = self.capture.sample_pos if self.capture is not None else 0
        return max(0.0, self.base_elapsed + pos / SR)

    def _reset_clock(self):
        if self.capture is not None:
            self.base_elapsed = -self.capture.sample_pos / SR
        else:
            self.base_elapsed = 0.0

    # ---------- 控制 ----------
    def list_devices(self):
        return list_loopback_devices()

    def start(self, device_id=None):
        with self.lock:
            if self._running:
                return {"ok": True, "msg": "正在采集中"}
            if not (self.cfg.get("api_key") or "").strip():
                return {"ok": False, "msg": "请先在「设置」中填写 API Key"}

            devs = list_loopback_devices()
            if not devs:
                return {"ok": False, "msg": "未找到系统回环采集设备"}
            sel = None
            if device_id:
                sel = next((d for d in devs if d["id"] == device_id), None)
            if sel is None:
                sel = next((d for d in devs if d["is_default"]), devs[0])
            self.device_id, self.device_name = sel["id"], sel["name"]

            self.stop_ev.clear()
            self.pause_ev.clear()
            self.status = "running"
            self.err = ""
            if not self.started_at:
                self.started_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            self.meta = {"started_at": self.started_at,
                         "device": self.device_name,
                         "model": self.cfg.get("model", "")}
            self._running = True

        self._asr = MiMoASR(self.cfg)
        self.segmenter = Segmenter(
            sr=SR,
            sensitivity=self.cfg.get("sensitivity", 1.0),
            max_sec=self.cfg.get("max_segment_sec", 8.0),
            tail_sec=self.cfg.get("tail_silence_sec", 0.6),
        )
        self.capture = AudioCapture(self.audio_q, self.device_id,
                                    self.pause_ev, self.stop_ev,
                                    self._on_error, self._on_level)
        self.capture.start()
        self._seg_thread = threading.Thread(target=self._segment_loop,
                                            daemon=True, name="segmenter")
        self._asr_thread = threading.Thread(target=self._asr_loop,
                                            daemon=True, name="asr-worker")
        self._seg_thread.start()
        self._asr_thread.start()
        self._push_event("ok", f"开始采集：{self.device_name}")
        return {"ok": True, "msg": f"开始采集：{self.device_name}"}

    def pause(self):
        with self.lock:
            if not self._running or self.status not in ("running", "error"):
                return {"ok": False, "msg": "当前未在采集"}
            self.pause_ev.set()
            self.status = "paused"
        return {"ok": True, "msg": "已暂停"}

    def resume(self):
        with self.lock:
            if not self._running or self.status != "paused":
                return {"ok": False, "msg": "当前未暂停"}
            self.pause_ev.clear()
            self.status = "running"
        return {"ok": True, "msg": "继续采集"}

    def stop(self):
        with self.lock:
            if not self._running:
                return {"ok": True, "msg": "未在运行"}
            self._running = False
            self.pause_ev.clear()
            self.stop_ev.set()
        if self.capture is not None:
            self.capture.join(timeout=3)
        if self._seg_thread is not None:
            self._seg_thread.join(timeout=5)
        if self._asr_thread is not None:
            self._asr_thread.join(timeout=60)
        with self.lock:
            if self.status != "error":
                self.status = "idle"
            self.partial = None
        cfgmod.save_session(self.subs, self.meta)
        self._push_event("ok", "已停止采集，字幕已保存")
        return {"ok": True, "msg": "已停止采集"}

    def clear(self):
        with self.lock:
            if self._running:
                return {"ok": False, "msg": "采集中不能清空，请先停止"}
            self.subs = []
            self.partial = None
            self.version += 1
            self.started_at = ""
            self.meta = {}
            self._reset_clock()
            cfgmod.save_session([], {})
            # 清理音频缓存
            try:
                for f in self.audio_cache.glob("seg_*.wav"):
                    f.unlink()
                self._af_seq = 0
            except Exception:
                pass
        self._push_event("info", "已清空字幕")
        return {"ok": True, "msg": "已清空"}

    def edit_sub(self, index: int, text: str):
        with self.lock:
            if 0 <= int(index) < len(self.subs):
                self.subs[int(index)]["text"] = str(text)
                self.version += 1
                return {"ok": True}
        return {"ok": False}

    # ---------- 线程体 ----------
    def _segment_loop(self):
        was_paused = False
        try:
            while True:
                if self.stop_ev.is_set() and self.audio_q.empty():
                    break
                if self.pause_ev.is_set():
                    if not was_paused:
                        seg = self.segmenter.finalize()
                        if seg:
                            self.asr_q.put(seg)
                        was_paused = True
                    try:
                        while True:
                            self.audio_q.get_nowait()
                    except queue.Empty:
                        pass
                    time.sleep(0.05)
                    continue
                was_paused = False
                try:
                    x, t0 = self.audio_q.get(timeout=0.2)
                except queue.Empty:
                    continue
                seg = self.segmenter.feed(x, t0)
                if seg:
                    self.asr_q.put(seg)
        except Exception:
            self._push_event("error", "分段线程异常：" + traceback.format_exc(limit=2))
        finally:
            try:
                seg = self.segmenter.finalize()
                if seg:
                    self.asr_q.put(seg)
            except Exception:
                pass

    def _asr_loop(self):
        while True:
            if self.stop_ev.is_set() and self.asr_q.empty():
                break
            try:
                seg = self.asr_q.get(timeout=0.2)
            except queue.Empty:
                continue
            t0 = time.time()
            try:
                wav = float_to_wav(resample(seg["audio"], SR, 16000), 16000)
                # 缓存原始音频（供导出时整段精转）
                af_name = ""
                try:
                    self._af_seq += 1
                    af_name = f"seg_{self._af_seq:05d}.wav"
                    (self.audio_cache / af_name).write_bytes(wav)
                except Exception:
                    af_name = ""

                def on_delta(s, _seg=seg):
                    with self.lock:
                        self.partial = {"start": _seg["start"],
                                        "end": _seg["end"], "text": s}

                text = self._asr.transcribe_stream(wav, on_delta)
                with self.lock:
                    self.partial = None
                    if text:
                        item = {"start": seg["start"],
                                "end": seg["end"], "text": text}
                        if af_name:
                            item["af"] = af_name
                        self.subs.append(item)
                        self.version += 1
                    dt = time.time() - t0
                    self.last_latency = (self.last_latency * 0.7 + dt * 0.3
                                         if self.last_latency else dt)
            except Exception as e:
                with self.lock:
                    self.partial = None
                self._push_event("error", f"转写失败：{e}")

    # ---------- 设置 ----------
    def get_settings(self):
        return dict(self.cfg)

    def update_settings(self, d: dict):
        if not isinstance(d, dict):
            return {"ok": False, "msg": "参数错误"}
        allowed = set(cfgmod.DEFAULTS.keys())
        ui_keys = {"ui_theme", "ui_font_size"}
        changed_non_ui = False
        with self.lock:
            for k, v in d.items():
                if k in allowed:
                    try:
                        if k in ("sensitivity", "max_segment_sec", "tail_silence_sec"):
                            v = float(v)
                        elif k == "ui_font_size":
                            v = max(11, min(40, int(v)))
                        elif k == "ui_theme":
                            v = "light" if str(v) == "light" else "dark"
                        elif k == "polish_mode":
                            v = "deep" if str(v) == "deep" else "fast"
                    except Exception:
                        continue
                    if k not in ui_keys and self.cfg.get(k) != v:
                        changed_non_ui = True
                    self.cfg[k] = v
            cfgmod.save(self.cfg)
            if changed_non_ui:
                self.segmenter.configure(
                    sensitivity=self.cfg.get("sensitivity", 1.0),
                    max_sec=self.cfg.get("max_segment_sec", 8.0),
                    tail_sec=self.cfg.get("tail_silence_sec", 0.6),
                )
                self._asr = MiMoASR(self.cfg)
                self._push_event("ok", "设置已保存")
        msg = "设置已保存" if changed_non_ui else "已保存"
        return {"ok": True, "msg": msg, "settings": dict(self.cfg)}

    # ---------- 状态（供 UI 轮询） ----------
    def get_state(self, sub_version=0):
        with self.lock:
            changed = int(sub_version or 0) != self.version
            st = {
                "status": self.status,
                "err": self.err,
                "device": self.device_name,
                "elapsed": round(self._elapsed(), 1),
                "level": round(self.level, 4),
                "partial": self.partial,
                "version": self.version,
                "count": len(self.subs),
                "latency": round(self.last_latency, 2),
                "model": self.cfg.get("model", ""),
                "events": self.events,
                "has_key": bool((self.cfg.get("api_key") or "").strip()),
                "progress": self.progress,
                "importing": self._importing,
                "polish_on": bool(self.cfg.get("polish_on_export", True)),
                "polish_mode": self.cfg.get("polish_mode", "fast"),
                "copyright": cfgmod.APP_COPYRIGHT,
                "app_version": cfgmod.APP_VERSION,
            }
            self.events = []
            if changed:
                st["subs"] = self.subs
            return st

    # ---------- 悬浮控制小窗 ----------
    def mini_state(self):
        """小窗专用状态：不消费 events，避免与主窗口轮询互相抢事件。"""
        with self.lock:
            last = self.subs[-1]["text"] if self.subs else ""
            return {
                "status": self.status,
                "err": self.err,
                "elapsed": round(self._elapsed(), 1),
                "count": len(self.subs),
                "level": round(self.level, 4),
                "last": last,
                "running": self._running,
                "visible": self._mini_visible,
                "theme": self.cfg.get("ui_theme", "dark"),
            }

    def _move_mini_bottom_right(self):
        """把小窗摆到屏幕右下角（任务栏上方）。

        注意：进程已 SetProcessDPIAware，GetSystemMetrics 返回物理像素，
        而 pywebview 的 move() 会再乘一次缩放，因此这里要先换算回逻辑像素。
        """
        if self._mini_win is None:
            return
        try:
            import ctypes
            u = ctypes.windll.user32
            sw_phys = u.GetSystemMetrics(0)
            sh_phys = u.GetSystemMetrics(1)
            try:
                scale = u.GetDpiForSystem() / 96.0
            except Exception:
                scale = 1.0
            if scale <= 0:
                scale = 1.0
            sw, sh = sw_phys / scale, sh_phys / scale   # 逻辑像素
            w, h = 340, 204
            self._mini_win.move(max(0, int(sw - w - 18)),
                                max(0, int(sh - h - 70)))
        except Exception:
            pass

    def show_mini(self, auto: bool = False):
        if self._mini_win is None:
            return {"ok": False, "msg": "小窗未创建"}
        if auto and not self._mini_visible:
            self._mini_auto = True   # 仅自动弹出的，主窗恢复时才自动收起
        try:
            self._move_mini_bottom_right()
            self._mini_win.show()
            self._mini_visible = True
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def hide_mini(self, manual: bool = False):
        self._mini_auto = False
        if self._mini_win is None:
            return {"ok": False, "msg": "小窗未创建"}
        try:
            self._mini_win.hide()
            self._mini_visible = False
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def toggle_mini(self):
        if self._mini_win is None:
            return {"ok": False, "msg": "小窗未创建"}
        if self._mini_visible:
            r = self.hide_mini(manual=True)
        else:
            r = self.show_mini(auto=False)
        r["visible"] = self._mini_visible
        return r

    def restore_main(self):
        """小窗上点「返回主界面」：还原并聚焦主窗口。"""
        if self._main_win is None:
            return {"ok": False, "msg": "主窗口未创建"}
        try:
            self._main_win.restore()
            self._main_win.show()
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    # ---------- 原生文件对话框 ----------
    def _file_dialog(self, kind: str, directory: str = "",
                     save_filename: str = "", file_types=()) -> str | None:
        """弹原生文件对话框，返回选中路径（取消则 None）。

        pywebview 6 起模块级 webview.create_file_dialog 已被移除，
        必须调用窗口对象的 window.create_file_dialog()。
        kind: open / save / folder
        """
        import webview

        win = self._main_win
        if win is None:
            try:
                win = webview.active_window()
            except Exception:
                win = None
        if win is None:
            raise RuntimeError("主窗口尚未就绪")

        fd = getattr(webview, "FileDialog", None)
        if fd is not None:
            dtype = {"open": fd.OPEN, "save": fd.SAVE, "folder": fd.FOLDER}[kind]
        else:                                   # 老版本兜底
            dtype = {"open": webview.OPEN_DIALOG, "save": webview.SAVE_DIALOG,
                     "folder": webview.FOLDER_DIALOG}[kind]

        kwargs = {"directory": str(directory or "")}
        # 目录不存在时 pywebview 会退回 HOMEPATH（无盘符，对话框会跑到奇怪位置）
        if not os.path.isdir(kwargs["directory"]):
            for cand in (Path.home() / "Documents", Path.home()):
                if os.path.isdir(cand):
                    kwargs["directory"] = str(cand)
                    break
            else:
                kwargs["directory"] = ""
        if kind == "save" and save_filename:
            kwargs["save_filename"] = save_filename
        if kind in ("open", "save") and file_types:
            kwargs["file_types"] = tuple(_norm_file_types(file_types))

        res = win.create_file_dialog(dtype, **kwargs)
        if not res:
            return None
        return str(res[0] if isinstance(res, (list, tuple)) else res)

    # ---------- 导出 ----------
    def export(self, fmt: str = "txt", polish: bool | None = None):
        fmt = str(fmt).lower()
        if fmt not in ("txt", "docx", "srt"):
            return {"ok": False, "msg": "格式不支持"}
        if polish is None:
            polish = bool(self.cfg.get("polish_on_export", True))
        with self.lock:
            subs = list(self.subs)
            if not subs:
                return {"ok": False, "msg": "暂无字幕可导出"}
            meta = dict(self.meta)
            meta["elapsed"] = self._elapsed()
            meta["model"] = self.cfg.get("model", "")
            meta["subs"] = subs
            meta["title"] = "网页视频字幕"
            out_dir = self.cfg.get("output_dir") or str(Path.home() / "Documents")

        name = f"字幕_{datetime.now().strftime('%Y%m%d_%H%M%S')}.{fmt}"
        path = None
        dialog_used = True
        types = {"txt": ("文本文件 (*.txt)",),
                 "docx": ("Word 文档 (*.docx)",),
                 "srt": ("字幕文件 (*.srt)",)}[fmt]
        try:
            path = self._file_dialog("save", directory=out_dir,
                                     save_filename=name, file_types=types)
        except Exception as e:
            dialog_used = False
            path = str(Path(out_dir) / name)
            self._push_event("warn", f"保存对话框不可用，改存默认目录：{e}")

        if not path:
            return {"ok": False, "cancel": True, "msg": "已取消导出"}

        # —— 精校管线：合并断句 →（深度：整段精转）→ LLM 校对 ——
        polished_used = False
        mode = str(self.cfg.get("polish_mode") or "fast").lower()
        if mode not in ("fast", "deep"):
            mode = "fast"
        if polish:
            try:
                self._set_progress(mode, "merge", 0, 1)

                def _prog(phase, cur, total):
                    self._set_progress(mode, phase, cur, total)

                asr = self._asr or MiMoASR(self.cfg)
                workers = 6 if mode == "fast" else 3
                subs2 = pol.polish_pipeline(subs, self.cfg, self.audio_cache,
                                            asr=asr, progress=_prog,
                                            mode=mode, workers=workers)
                if subs2 and len(subs2) >= max(1, len(subs) // 3):
                    subs = subs2
                    polished_used = True
                    meta["subs"] = subs
                    meta["polished"] = True
            except Exception as e:
                self._push_event("warn", f"精校未生效，已按原文导出：{e}")
            finally:
                self._clear_progress()

        try:
            self._set_progress("import", "export", 0, 1)
            if fmt == "txt":
                exp.export_txt(subs, meta, path)      # 纯文字，无时间戳
            elif fmt == "docx":
                exp.export_docx(subs, meta, path)     # 纯文字，无时间戳
            else:
                exp.export_srt(subs, path)            # SRT 保留时间轴
        except Exception as e:
            return {"ok": False, "msg": f"导出失败：{e}"}
        finally:
            self._clear_progress()

        with self.lock:
            self.cfg["output_dir"] = str(Path(path).parent)
            cfgmod.save(self.cfg)
        tag = "（已精校）" if polished_used else ""
        msg = f"已导出{tag}：{path}" if dialog_used else f"已导出{tag}（保存对话框不可用，已存到默认目录）：{path}"
        self._push_event("ok", msg)
        return {"ok": True, "msg": msg, "path": path, "polished": polished_used}

    # ---------- 音频文件转文字 ----------
    def import_audio(self):
        """选择音频文件 → 后台转写 → 自动生成 DOCX。"""
        if self._running:
            return {"ok": False, "msg": "采集进行中，请先停止采集"}
        if self._importing:
            return {"ok": False, "msg": "已有音频正在转写，请稍候"}
        if not (self.cfg.get("api_key") or "").strip():
            return {"ok": False, "msg": "请先在「设置」中填写 API Key"}

        out_dir = self.cfg.get("output_dir") or str(Path.home() / "Documents")
        try:
            path = self._file_dialog("open", directory=out_dir,
                                     file_types=afmod.DIALOG_TYPES)
        except Exception as e:
            return {"ok": False, "msg": f"打开文件对话框失败：{e}"}
        if not path:
            return {"ok": False, "cancel": True, "msg": "已取消"}
        return self.start_import(path)

    def start_import(self, path: str):
        """后台开始转写指定音频文件（不弹对话框，供自测/命令行复用）。"""
        if self._importing:
            return {"ok": False, "msg": "已有音频正在转写，请稍候"}
        if not Path(path).exists():
            return {"ok": False, "msg": f"文件不存在：{path}"}
        self._importing = True
        self.import_path = path
        threading.Thread(target=self._import_worker, args=(path,),
                         daemon=True, name="audio-import").start()
        return {"ok": True, "msg": f"开始转写：{Path(path).name}",
                "path": path}

    def _import_worker(self, path: str):
        t_start = time.time()
        good = False
        try:
            with self.lock:
                self.subs = []
                self.partial = None
                self.version += 1
                self.started_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                self.meta = {"started_at": self.started_at,
                             "device": "音频文件",
                             "source": Path(path).name,
                             "model": self.cfg.get("model", "")}

            # 1) 解码
            self._set_progress("import", "decode", 0, 1)
            x, sr = afmod.decode_audio(path)
            dur = len(x) / float(sr or 1)
            self._push_event("info", f"已读入音频 {hms(dur)}，开始分段转写…")

            # 2) 分段（离线：单段最长 20 秒，请求更少更准）
            segs = afmod.split_file(
                x, sr, max_sec=20.0, tail_sec=0.5,
                sensitivity=float(self.cfg.get("sensitivity", 1.0) or 1.0))
            if not segs:
                self._push_event("warn", "未检测到人声，已按整段兜底转写")
                segs = [{"start": 0.0, "end": round(dur, 3), "audio": x}]

            asr = MiMoASR(self.cfg)
            total = len(segs)
            self._set_progress("import", "asr", 0, total)

            # 3) 并行转写（3 路），按原顺序落表，边转边显示
            results = {}
            next_show = 0
            done = 0

            def job(k):
                try:
                    return k, asr.transcribe(afmod.wav_bytes(segs[k]["audio"]),
                                             prompt="")
                except Exception:
                    return k, ""

            with ThreadPoolExecutor(max_workers=3) as ex:
                futs = [ex.submit(job, k) for k in range(total)]
                for fut in as_completed(futs):
                    try:
                        k, txt = fut.result()
                    except Exception:
                        k, txt = -1, ""
                    done += 1
                    if 0 <= k < total:
                        results[k] = (txt or "").strip()
                    # 按序追加（保证列表顺序与音频一致）
                    while next_show in results:
                        t = results[next_show]
                        if t:
                            with self.lock:
                                self.subs.append(
                                    {"start": round(segs[next_show]["start"], 3),
                                     "end": round(segs[next_show]["end"], 3),
                                     "text": t})
                                self.version += 1
                        next_show += 1
                    self._set_progress("import", "asr", done, total)

            with self.lock:
                subs = list(self.subs)
            if not subs:
                self._push_event("error", "没有识别到任何文字，请确认音频中有清晰人声")
                return

            # 4) 精校
            if bool(self.cfg.get("polish_on_export", True)):
                mode = str(self.cfg.get("polish_mode") or "fast").lower()
                if mode not in ("fast", "deep"):
                    mode = "fast"
                self._set_progress("import", "polish", 0, 1)
                try:
                    subs2 = pol.polish_pipeline(
                        subs, self.cfg, self.audio_cache, asr=asr, mode=mode,
                        workers=4,
                        progress=lambda p, c, t: self._set_progress("import", p, c, t))
                    if subs2 and len(subs2) >= max(1, len(subs) // 3):
                        subs = subs2
                        with self.lock:
                            self.subs = subs
                            self.version += 1
                except Exception as e:
                    self._push_event("warn", f"精校跳过：{e}")

            # 5) 导出 DOCX（自动存到输出目录，无需二次确认）
            self._set_progress("import", "export", 0, 1)
            out_dir = Path(self.cfg.get("output_dir")
                           or (Path.home() / "Documents"))
            try:
                out_dir.mkdir(parents=True, exist_ok=True)
            except Exception:
                pass
            stem = Path(path).stem[:40]
            out = out_dir / f"音频转文字_{stem}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.docx"
            meta = {"device": "音频文件", "source": Path(path).name,
                    "model": self.cfg.get("model", ""),
                    "elapsed": dur, "subs": subs,
                    "title": f"音频转文字稿 · {stem}"}
            exp.export_docx(subs, meta, str(out))

            with self.lock:
                self.meta.update({"elapsed": dur, "subs": subs})
                self.cfg["output_dir"] = str(out_dir)
                cfgmod.save(self.cfg)
            cfgmod.save_session(self.subs, self.meta)
            good = True
            self._push_event(
                "ok", f"已生成 Word（{hms(time.time() - t_start)}）：{out}")
        except Exception as e:
            self._push_event("error", f"音频转写失败：{e}")
        finally:
            self._importing = False
            self._clear_progress()
            if not good:
                self._push_event("info", "音频转写未完成")

    def open_folder(self, path: str):
        try:
            d = str(Path(path).parent) if path else ""
            if d and Path(d).exists():
                os.startfile(d)  # noqa: S606
                return {"ok": True}
        except Exception as e:
            return {"ok": False, "msg": str(e)}
        return {"ok": False, "msg": "目录不存在"}

    def save_session(self):
        cfgmod.save_session(self.subs, self.meta)


# ---------------------------------------------------------------- 测试工具
def make_test_wav() -> str:
    """用 Windows SAPI 合成一段中文语音作为测试音频。"""
    p = Path(os.environ.get("TEMP", ".")) / "vsc_asr_test.wav"
    if p.exists() and p.stat().st_size > 1000:
        return str(p)
    import win32com.client
    sp = win32com.client.Dispatch("SAPI.SpVoice")
    st = win32com.client.Dispatch("SAPI.SpFileStream")
    st.Format.Type = 22  # 22kHz 16bit mono
    st.Open(str(p), 3, False)
    sp.AudioOutputStream = st
    sp.Speak("今天天气很好，我们去公园散步吧。人工智能让生活更便捷。")
    st.Close()
    return str(p)


def test_pipeline() -> int:
    print("[1/3] 启动采集（默认回环设备）...")
    b = Backend(restore=False)
    r = b.start(None)
    print("      ", r)
    if not r["ok"]:
        print(json.dumps({"ok": False, "reason": r}, ensure_ascii=False))
        return 1
    time.sleep(0.5)
    print("[2/3] 播放测试语音并采集 11 秒...")
    wav = make_test_wav()
    winsound.PlaySound(wav, winsound.SND_FILENAME | winsound.SND_ASYNC)
    time.sleep(11)
    print("[3/3] 停止并结算...")
    b.stop()
    subs = b.subs
    joined = "".join(s["text"] for s in subs)
    ok = len(subs) > 0 and ("天气" in joined or "公园" in joined or "人工智能" in joined)
    print(json.dumps({"ok": ok, "device": b.device_name, "subs": subs},
                     ensure_ascii=False, indent=2))
    return 0 if ok else 1


def test_audio(path: str = "") -> int:
    """音频文件转文字端到端测试（无界面）。"""
    b = Backend(restore=False)
    path = path or make_test_wav()
    print("[1/3] 导入音频：" + path, flush=True)
    r = b.start_import(path)
    print("      ", r, flush=True)
    if not r.get("ok"):
        print(json.dumps({"ok": False, "reason": r}, ensure_ascii=False), flush=True)
        return 1
    t_end = time.time() + 300
    while b._importing and time.time() < t_end:
        time.sleep(0.3)
    out = {"ok": False, "subs": b.subs[:5], "count": len(b.subs)}
    out_dir = Path(b.cfg.get("output_dir") or (Path.home() / "Documents"))
    docs = sorted(out_dir.glob("音频转文字_*.docx"), key=lambda p: p.stat().st_mtime)
    if docs:
        out["docx"] = str(docs[-1])
        from docx import Document
        txt = "\n".join(p.text for p in Document(str(docs[-1])).paragraphs)
        out["head"] = txt[:300]
        out["no_ts"] = "→" not in txt
        out["copyright"] = "BMB-LiuWD" in txt
    out["ok"] = bool(b.subs) and out.get("no_ts") and out.get("copyright")
    print("[2/3] 转写完成：" + json.dumps(out, ensure_ascii=False, indent=2)[:1600],
          flush=True)
    return 0 if out["ok"] else 1


def run_gui(backend: Backend, selftest: bool = False) -> int:
    import webview

    ui = ROOT / "ui" / "index.html"
    mini_ui = ROOT / "ui" / "mini.html"
    theme = "light" if backend.cfg.get("ui_theme") == "light" else "dark"
    bg = "#f5f6f8" if theme == "light" else "#0d1117"
    window = webview.create_window(
        cfgmod.APP_TITLE, url=str(ui), js_api=backend,
        width=1180, height=760, min_size=(900, 600),
        background_color=bg,
    )
    backend._main_win = window

    # —— 悬浮控制小窗：无边框、置顶、初始隐藏 ——
    mini = webview.create_window(
        "字幕采集 · 悬浮控制", url=str(mini_ui), js_api=backend,
        width=340, height=204, min_size=(320, 190),
        frameless=True, easy_drag=False, on_top=True, hidden=True,
        resizable=False, background_color=bg, shadow=True,
    )
    backend._mini_win = mini

    def on_main_closed(*_):
        backend._exiting = True
        backend.save_session()
        try:
            if mini is not None:
                mini.destroy()
        except Exception:
            pass

    def on_mini_closing(*_):
        # 小窗点关闭 = 隐藏而不是销毁；仅退出时放行
        if backend._exiting:
            return None
        try:
            backend.hide_mini(manual=True)
        except Exception:
            pass
        return False  # 取消关闭

    def on_minimized(*_):
        backend.show_mini(auto=True)

    def on_restored(*_):
        if backend._mini_auto:
            backend.hide_mini()

    window.events.closed += on_main_closed
    window.events.minimized += on_minimized
    window.events.restored += on_restored
    mini.events.closing += on_mini_closing

    exit_code = {"v": 0}

    def after_load(win):
        if not selftest:
            return
        try:
            time.sleep(2.0)
            res = {"diag1": win.evaluate_js("window.__diag ? window.__diag() : null")}
            res["start"] = backend.start(None)
            wav = make_test_wav()
            time.sleep(0.3)
            winsound.PlaySound(wav, winsound.SND_FILENAME | winsound.SND_ASYNC)
            time.sleep(12)
            res["diag2"] = win.evaluate_js("window.__diag ? window.__diag() : null")
            res["subs"] = backend.subs
            # 悬浮小窗自测：显示 -> JS 可用 -> 截图 -> 隐藏
            try:
                backend.show_mini(auto=False)
                time.sleep(1.0)
                res["mini"] = mini.evaluate_js(
                    "window.__miniDiag ? window.__miniDiag() : null")
                from PIL import ImageGrab
                img = ImageGrab.grab(all_screens=True)
                shot = ROOT / "selftest_shot.png"
                img.save(shot)
                res["shot"] = str(shot)
                # 裁出右下角小窗区域单独存一张，便于目检
                try:
                    w, h = img.size
                    img.crop((max(0, w - 440), max(0, h - 330), w, h)).save(
                        ROOT / "selftest_mini.png")
                    res["mini_shot"] = str(ROOT / "selftest_mini.png")
                except Exception:
                    pass
                backend.hide_mini(manual=True)
            except Exception as e:
                res["mini_err"] = repr(e)
            backend.stop()
            want_theme = "light" if backend.cfg.get("ui_theme") == "light" else "dark"

            # —— 音频文件转写自测：WAV/MP3 → 文字 → DOCX（无时间戳 + 版权）——
            try:
                # 进度条渲染探针（直接驱动前端进度组件，验证 DOM 与百分比）
                try:
                    res["ui_probe"] = win.evaluate_js(
                        "(function(){"
                        "var hasBtns = !!document.getElementById('btnImport')"
                        " && !!document.getElementById('polishMode');"
                        "renderProg({kind:'polish', text:'AI 校对 3/6', pct:52});"
                        "var box=document.getElementById('taskProg');"
                        "var r={btns:hasBtns,"
                        " hidden: box.classList.contains('hidden'),"
                        " width: document.getElementById('taskProgFill').style.width,"
                        " pct: document.getElementById('taskProgPct').textContent,"
                        " text: document.getElementById('taskProgText').textContent,"
                        " copy: (document.querySelector('.copyright')||{}).textContent};"
                        "renderProg(null);"
                        "return r;})()")
                except Exception as e:
                    res["ui_probe_err"] = repr(e)

                res["import_start"] = backend.start_import(make_test_wav())
                best_prog, shot_done = None, False
                t_end = time.time() + 180
                while backend._importing and time.time() < t_end:
                    try:
                        d = win.evaluate_js("window.__diag ? window.__diag() : null") or {}
                        pg = d.get("prog")
                        if pg:
                            best_prog = pg
                            if not shot_done:
                                from PIL import ImageGrab
                                ImageGrab.grab(all_screens=True).save(
                                    ROOT / "selftest_prog.png")
                                shot_done = True
                    except Exception:
                        pass
                    time.sleep(0.3)
                res["import_prog"] = best_prog
                res["import_subs"] = [s["text"] for s in backend.subs][:3]
                out_dir = Path(backend.cfg.get("output_dir")
                               or (Path.home() / "Documents"))
                docs = sorted(out_dir.glob("音频转文字_*.docx"),
                              key=lambda p: p.stat().st_mtime)
                if docs:
                    res["import_docx"] = str(docs[-1])
                    from docx import Document
                    txt = "\n".join(p.text for p in Document(str(docs[-1])).paragraphs)
                    res["import_docx_head"] = txt[:200]
                    res["docx_no_ts"] = "→" not in txt
                    res["docx_copy"] = "BMB-LiuWD" in txt
            except Exception as e:
                res["import_err"] = repr(e)

            ok = (res.get("start", {}).get("ok") and
                  (res.get("diag2") or {}).get("loaded") and
                  len(res["subs"]) > 0 and
                  (res.get("mini") or {}).get("loaded") and
                  (res.get("mini") or {}).get("theme") == want_theme and
                  len(res.get("import_subs") or []) > 0 and
                  res.get("docx_no_ts") and res.get("docx_copy") and
                  (res.get("ui_probe") or {}).get("btns") and
                  (res.get("ui_probe") or {}).get("width") == "52%")
            res["ok"] = bool(ok)
            exit_code["v"] = 0 if ok else 1
            print("SELFTEST_RESULT=" + json.dumps(res, ensure_ascii=False, default=str),
                  flush=True)
        except Exception:
            exit_code["v"] = 1
            print("SELFTEST_EXC=" + traceback.format_exc(), flush=True)
        finally:
            try:
                backend._exiting = True
                win.destroy()
            except Exception:
                pass
            try:
                if mini is not None:
                    mini.destroy()
            except Exception:
                pass

    webview.start(func=after_load, args=(window,))
    backend.save_session()
    return exit_code["v"]


def main() -> int:
    ap = argparse.ArgumentParser(description="网页视频字幕采集器")
    ap.add_argument("--test-pipeline", action="store_true", help="无界面端到端自测")
    ap.add_argument("--test-audio", nargs="?", const="", default=None,
                    help="音频文件转文字测试（可给音频路径，默认用合成语音）")
    ap.add_argument("--selftest", action="store_true", help="图形界面端到端自测")
    args = ap.parse_args()

    if args.test_pipeline:
        return test_pipeline()
    if args.test_audio is not None:
        return test_audio(args.test_audio)
    backend = Backend(restore=True)
    return run_gui(backend, selftest=args.selftest)


if __name__ == "__main__":
    sys.exit(main())
