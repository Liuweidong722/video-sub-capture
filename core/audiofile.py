# -*- coding: utf-8 -*-
"""本地音频文件解码 + 分段（「音频转文字」用）

解码：优先 miniaudio（纯 Python 包，内含 dr_wav/dr_mp3/dr_flac/stb_vorbis，
      支持 wav / mp3 / flac / ogg，无需外部 ffmpeg）。
      遇到 m4a / aac / wma 等不支持的容器时，若系统装有 ffmpeg 则自动兜底转码。

分段：复用能量 VAD（Segmenter），按静音切句；
      离线转写可把单段上限放宽到 20 秒（请求数更少、上下文更长、更准也更快）。
"""
import io
import shutil
import subprocess
import wave
from pathlib import Path

import numpy as np

from core.segmenter import Segmenter

SR = 16000
AUDIO_EXT = (".mp3", ".wav", ".flac", ".ogg", ".m4a", ".aac", ".wma", ".opus",
             ".amr", ".aiff", ".aif", ".wv")
VIDEO_EXT = (".mp4", ".mkv", ".mov", ".avi", ".flv", ".wmv", ".ts", ".webm", ".m4v")

# 打开文件对话框用的过滤串（Windows 格式，分号分隔）
# 注意：pywebview 6 的过滤串校验正则为 ^([\w ]+)\(...\)$，
# 描述部分只允许字母/汉字/空格，不能出现 “/” 等符号，否则整个过滤串被判非法。
DIALOG_TYPES = ("音频及视频文件 (*.mp3;*.wav;*.m4a;*.aac;*.flac;*.ogg;*.wma;*.opus;*.mp4;*.mkv;*.mov;*.avi;*.wmv)",
                "音频文件 (*.mp3;*.wav;*.m4a;*.aac;*.flac;*.ogg;*.wma)",
                "所有文件 (*.*)")


def _find_ffmpeg() -> str:
    """按优先级找一个可用的 ffmpeg：PATH → imageio-ffmpeg 自带 → 程序目录 _ffmpeg/。"""
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        p = imageio_ffmpeg.get_ffmpeg_exe()
        if p and Path(p).exists():
            return p
    except Exception:
        pass
    import sys
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    for cand in (base / "_ffmpeg" / "ffmpeg.exe", base / "ffmpeg.exe"):
        if cand.exists():
            return str(cand)
    return ""


def _decode_with_ffmpeg(path: str) -> np.ndarray:
    """ffmpeg 兜底：转成 16k 单声道 16bit wav 读入内存。"""
    exe = _find_ffmpeg()
    if not exe:
        raise RuntimeError("该格式需要 ffmpeg 解码，但系统未安装 ffmpeg")
    p = subprocess.run(
        [exe, "-v", "error", "-nostdin", "-i", str(path), "-f", "wav",
         "-ac", "1", "-ar", str(SR), "-"],
        capture_output=True, timeout=900,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if p.returncode != 0 or not p.stdout:
        msg = (p.stderr or b"").decode("utf-8", "replace")[:200]
        raise RuntimeError(f"ffmpeg 解码失败：{msg}")
    with wave.open(io.BytesIO(p.stdout), "rb") as w:
        raw = w.readframes(w.getnframes())
    return np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0


def decode_audio(path: str) -> tuple:
    """解码任意支持格式 → (float32 单声道 16k 数组, 采样率)。"""
    p = Path(path)
    if not p.exists():
        raise RuntimeError(f"文件不存在：{path}")
    if p.stat().st_size == 0:
        raise RuntimeError("文件为空")

    try:
        import miniaudio
        d = miniaudio.decode_file(
            str(p), output_format=miniaudio.SampleFormat.SIGNED16,
            nchannels=1, sample_rate=SR)
        x = np.asarray(d.samples, dtype=np.int16).astype(np.float32) / 32768.0
        if len(x) == 0:
            raise RuntimeError("解码结果为空")
        return x, d.sample_rate
    except RuntimeError:
        raise
    except Exception as e1:
        try:
            return _decode_with_ffmpeg(str(p)), SR
        except Exception as e2:
            raise RuntimeError(
                f"无法解码该音频（{p.suffix}）：{e1}；兜底也失败：{e2}\n"
                f"建议先转成 MP3 / WAV 再导入") from e2


def split_file(x: np.ndarray, sr: int = SR, max_sec: float = 20.0,
               tail_sec: float = 0.5, sensitivity: float = 1.0,
               min_sec: float = 0.5) -> list:
    """把整段音频按静音切成语音段（离线版，单段上限较宽）。"""
    if x is None or len(x) == 0:
        return []
    seg = Segmenter(sr=sr, sensitivity=sensitivity, max_sec=max_sec,
                    tail_sec=tail_sec, min_sec=min_sec)
    out = []
    block = max(1, int(sr * 0.1))       # 100ms 一块
    for i in range(0, len(x), block):
        chunk = x[i:i + block]
        t0 = i / sr
        seg.note_time(t0 + len(chunk) / sr)
        s = seg.feed(chunk, t0)
        if s:
            out.append(s)
    s = seg.finalize()
    if s:
        out.append(s)
    return out


def wav_bytes(x: np.ndarray, sr: int = SR) -> bytes:
    """float32 → 16bit 单声道 wav 字节（供 ASR 上传）。"""
    x = np.clip(np.asarray(x, dtype=np.float32), -1.0, 1.0)
    pcm = (x * 32767.0).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())
    return buf.getvalue()
