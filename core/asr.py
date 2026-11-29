# -*- coding: utf-8 -*-
"""MiMo ASR 客户端（mimo-v2.5-asr）

网关为 OpenAI 兼容风格，但语音识别走 chat/completions + input_audio 消息：
    POST {base_url}/chat/completions
    {"model":"mimo-v2.5-asr","messages":[{"role":"user","content":[
        {"type":"input_audio","input_audio":{"data":"data:audio/wav;base64,..."}}]}],
     "asr_options":{"language":"zh"},"stream":true}
支持流式 SSE（delta.content 增量），用于「边说边出字」。
"""
import base64
import io
import json
import time
import wave

import numpy as np
import requests

TIMEOUT = (10, 90)


def resample(x: np.ndarray, sr: int, target: int = 16000) -> np.ndarray:
    if sr == target or len(x) == 0:
        return x
    n = int(round(len(x) * target / sr))
    xp = np.arange(len(x), dtype=np.float64) / sr
    xn = np.arange(n, dtype=np.float64) / target
    return np.interp(xn, xp, x).astype(np.float32)


def float_to_wav(x: np.ndarray, sr: int) -> bytes:
    x = np.clip(np.asarray(x, dtype=np.float32), -1.0, 1.0)
    pcm = (x * 32767.0).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


class MiMoASR:
    def __init__(self, cfg: dict):
        self.base_url = (cfg.get("base_url") or "").rstrip("/")
        self.api_key = cfg.get("api_key") or ""
        self.model = cfg.get("model") or "mimo-v2.5-asr"
        self.language = cfg.get("language") or "zh"

    @property
    def endpoint(self) -> str:
        return self.base_url + "/chat/completions"

    def _headers(self):
        return {"Authorization": "Bearer " + self.api_key,
                "Content-Type": "application/json"}

    def _payload(self, wav_bytes: bytes, stream: bool, prompt: str = ""):
        b64 = base64.b64encode(wav_bytes).decode("ascii")
        opts = {"language": self.language}
        if prompt:
            # 上下文偏置：用前文提示专有名词/惯用表达，提升整段精转准确率
            opts["prompt"] = prompt[-200:]
        return {
            "model": self.model,
            "messages": [{
                "role": "user",
                "content": [{
                    "type": "input_audio",
                    "input_audio": {"data": f"data:audio/wav;base64,{b64}"}
                }]
            }],
            "asr_options": opts,
            "stream": stream,
        }

    def transcribe(self, wav_bytes: bytes, prompt: str = "") -> str:
        """非流式转写（带一次重试）。prompt 为可选上下文偏置文本。"""
        last = None
        for attempt in range(2):
            try:
                r = requests.post(self.endpoint, headers=self._headers(),
                                  json=self._payload(wav_bytes, False, prompt),
                                  timeout=TIMEOUT)
                if r.status_code >= 400:
                    raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
                j = r.json()
                return (j["choices"][0]["message"].get("content") or "").strip()
            except Exception as e:
                last = e
                if attempt == 0:
                    time.sleep(1.0)
        raise last

    def transcribe_stream(self, wav_bytes: bytes, on_delta=None) -> str:
        """流式转写：每收到增量调用 on_delta(已累计文本)；失败自动降级非流式。"""
        try:
            parts = []
            with requests.post(self.endpoint, headers=self._headers(),
                               json=self._payload(wav_bytes, True),
                               stream=True, timeout=TIMEOUT) as r:
                if r.status_code >= 400:
                    raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
                for raw in r.iter_lines():
                    if not raw:
                        continue
                    if isinstance(raw, bytes):
                        line = raw.decode("utf-8", errors="replace")
                    else:
                        line = raw
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        j = json.loads(data)
                        delta = j["choices"][0].get("delta") or {}
                        c = delta.get("content") or ""
                    except Exception:
                        continue
                    if c:
                        parts.append(c)
                        if on_delta:
                            try:
                                on_delta("".join(parts))
                            except Exception:
                                pass
            text = "".join(parts).strip()
            if text:
                return text
            # 流式返回空 → 可能网关不支持，降级非流式
            return self.transcribe(wav_bytes)
        except Exception:
            return self.transcribe(wav_bytes)
