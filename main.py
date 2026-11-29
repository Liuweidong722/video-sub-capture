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

from core import config as cfgmod
from core import export as exp
from core import polish as pol
from core.asr import MiMoASR, float_to_wav, resample
from core.capture import SR, AudioCapture, list_loopback_devices
from core.segmenter import Segmenter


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
        self.polish_progress: dict | None = None  # 精校进度 {phase, cur, total}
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
        with self.lock:
            for k, v in d.items():
                if k in allowed:
                    try:
                        if k in ("sensitivity", "max_segment_sec", "tail_silence_sec"):
                            v = float(v)
                    except Exception:
                        continue
                    self.cfg[k] = v
            cfgmod.save(self.cfg)
            self.segmenter.configure(
                sensitivity=self.cfg.get("sensitivity", 1.0),
                max_sec=self.cfg.get("max_segment_sec", 8.0),
                tail_sec=self.cfg.get("tail_silence_sec", 0.6),
            )
            self._asr = MiMoASR(self.cfg)
        self._push_event("ok", "设置已保存")
        return {"ok": True, "msg": "设置已保存", "settings": dict(self.cfg)}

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
                "polish_progress": self.polish_progress,
                "polish_on": bool(self.cfg.get("polish_on_export", True)),
            }
            self.events = []
            if changed:
                st["subs"] = self.subs
            return st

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
            out_dir = self.cfg.get("output_dir") or str(Path.home() / "Documents")

        name = f"字幕_{datetime.now().strftime('%Y%m%d_%H%M%S')}.{fmt}"
        path = None
        dialog_used = True
        try:
            import webview
            types = {"txt": ("文本文件 (*.txt)",),
                     "docx": ("Word 文档 (*.docx)",),
                     "srt": ("字幕文件 (*.srt)",)}[fmt]
            res = webview.create_file_dialog(
                webview.SAVE_DIALOG, directory=out_dir,
                save_filename=name, file_types=types)
            if res:
                path = str(res[0] if isinstance(res, (list, tuple)) else res)
        except Exception:
            dialog_used = False
            path = str(Path(out_dir) / name)

        if not path:
            return {"ok": False, "msg": "已取消导出"}

        # —— 精校管线：合并断句 → 整段精转 → LLM 校对 ——
        polished_used = False
        if polish:
            try:
                self.polish_progress = {"phase": "merge", "cur": 0, "total": 1}

                def _prog(phase, cur, total):
                    self.polish_progress = {"phase": phase,
                                             "cur": int(cur), "total": int(total)}

                asr = self._asr or MiMoASR(self.cfg)
                subs2 = pol.polish_pipeline(subs, self.cfg, self.audio_cache,
                                            asr=asr, progress=_prog)
                if subs2 and len(subs2) >= max(1, len(subs) // 3):
                    subs = subs2
                    polished_used = True
                    meta["subs"] = subs
                    meta["polished"] = True
            except Exception as e:
                self._push_event("warn", f"精校未生效，已按原文导出：{e}")
            finally:
                self.polish_progress = None

        try:
            if fmt == "txt":
                exp.export_txt(subs, meta, path)
            elif fmt == "docx":
                exp.export_docx(subs, meta, path)
            else:
                exp.export_srt(subs, path)
        except Exception as e:
            return {"ok": False, "msg": f"导出失败：{e}"}

        with self.lock:
            self.cfg["output_dir"] = str(Path(path).parent)
            cfgmod.save(self.cfg)
        tag = "（已精校）" if polished_used else ""
        msg = f"已导出{tag}：{path}" if dialog_used else f"已导出{tag}（保存对话框不可用，已存到默认目录）：{path}"
        self._push_event("ok", msg)
        return {"ok": True, "msg": msg, "path": path, "polished": polished_used}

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


def run_gui(backend: Backend, selftest: bool = False) -> int:
    import webview

    ui = ROOT / "ui" / "index.html"
    window = webview.create_window(
        cfgmod.APP_TITLE, url=str(ui), js_api=backend,
        width=1180, height=760, min_size=(900, 600),
        background_color="#0d1117",
    )
    window.events.closed += backend.save_session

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
            try:
                from PIL import ImageGrab
                img = ImageGrab.grab(all_screens=True)
                shot = ROOT / "selftest_shot.png"
                img.save(shot)
                res["shot"] = str(shot)
            except Exception as e:
                res["shot_err"] = repr(e)
            backend.stop()
            ok = (res.get("start", {}).get("ok") and
                  (res.get("diag2") or {}).get("loaded") and
                  len(res["subs"]) > 0)
            res["ok"] = bool(ok)
            exit_code["v"] = 0 if ok else 1
            print("SELFTEST_RESULT=" + json.dumps(res, ensure_ascii=False, default=str),
                  flush=True)
        except Exception:
            exit_code["v"] = 1
            print("SELFTEST_EXC=" + traceback.format_exc(), flush=True)
        finally:
            try:
                win.destroy()
            except Exception:
                pass

    webview.start(func=after_load, args=(window,))
    backend.save_session()
    return exit_code["v"]


def main() -> int:
    ap = argparse.ArgumentParser(description="网页视频字幕采集器")
    ap.add_argument("--test-pipeline", action="store_true", help="无界面端到端自测")
    ap.add_argument("--selftest", action="store_true", help="图形界面端到端自测")
    args = ap.parse_args()

    if args.test_pipeline:
        return test_pipeline()
    backend = Backend(restore=True)
    return run_gui(backend, selftest=args.selftest)


if __name__ == "__main__":
    sys.exit(main())
