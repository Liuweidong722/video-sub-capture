# -*- coding: utf-8 -*-
"""导出精校管线（只在导出时执行，不影响实时显示）

按模式分两档，兼顾准确率与速度：

  fast（快速，默认）——1 次 LLM 往返/千字，通常 2~5 秒
    1. 合并断句：把时间相邻的碎段合并为自然段落
    2. LLM 精校：修正同音字错别字、补标点、按语义断句（多批次并行）

  deep（深度）——额外把段内原始音频拼接后整段重转，更准但更慢
    1. 合并断句
    2. 整段精转：段内音频拼接 + 上下文 prompt 重转（3 路并行）
    3. LLM 精校（4 路并行）

最后按标点切句、按字数比例把合并段时间回分配到每句 → 句子级字幕。
任何一级失败自动降级，保证「不劣于原文本」。
"""
import re
import wave
import io
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import numpy as np
import requests

# ---------------------------------------------------------------- 基础工具

SENT_END = "。！？；!?;…"
# 句末标点后紧随的收尾引号/括号应归入前一句（避免 “别动！” 被切散）
CLOSERS = "”’\"'」』）》〉』\"'"


def _is_fragment(s: str) -> bool:
    """是否为无实际内容的碎片（如单独的 …、”、，）。"""
    if len(s) > 3:
        return False
    for c in s:
        if c.isalnum() or "一" <= c <= "鿿":
            return False
    return True


def split_sentences(text: str) -> list:
    """按句末标点切句（保留标点与收尾引号）。

    - 连续省略号 …… 整体处理，不在中间切
    - 句末标点后紧跟的 ” ’ ）等收尾符号归入前句
    - 切完后把纯标点碎片（≤3字）并入相邻句
    """
    text = (text or "").strip()
    if not text:
        return []
    parts, buf = [], []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        buf.append(ch)
        i += 1
        if ch in SENT_END:
            while i < n and text[i] == "…":      # …… 整体吞掉
                buf.append(text[i])
                i += 1
            while i < n and text[i] in CLOSERS:  # 收尾引号归前句
                buf.append(text[i])
                i += 1
            s = "".join(buf).strip()
            if s:
                parts.append(s)
            buf = []
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    if not parts:
        return [text]

    # 碎片合并：并入前一句（没有前一句则并入后一句）
    merged = []
    for p in parts:
        if merged and _is_fragment(p):
            merged[-1] += p
        else:
            merged.append(p)
    if len(merged) > 1 and _is_fragment(merged[0]):
        merged[1] = merged[0] + merged[1]
        merged.pop(0)
    return merged


def _read_wav_mono(path) -> np.ndarray:
    """读 wav → float32 单声道（16k）。"""
    with wave.open(str(path), "rb") as w:
        sr = w.getframerate()
        ch = w.getnchannels()
        sw = w.getsampwidth()
        raw = w.readframes(w.getnframes())
    if sw == 2:
        x = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    elif sw == 4:
        x = np.frombuffer(raw, dtype="<i4").astype(np.float32) / 2147483648.0
    elif sw == 1:
        x = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    else:
        return np.zeros(0, dtype=np.float32)
    if ch > 1:
        x = x.reshape(-1, ch).mean(axis=1)
    if sr != 16000 and len(x):
        n = int(round(len(x) * 16000 / sr))
        xp = np.arange(len(x), dtype=np.float64) / sr
        xn = np.arange(n, dtype=np.float64) / 16000.0
        x = np.interp(xn, xp, x).astype(np.float32)
    return x


def _wav_bytes(x: np.ndarray) -> bytes:
    x = np.clip(np.asarray(x, dtype=np.float32), -1.0, 1.0)
    pcm = (x * 32767.0).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


# ---------------------------------------------------------------- 级1：合并

def merge_groups(subs: list, max_gap: float = 2.5, max_dur: float = 30.0) -> list:
    """把时间相邻的字幕段合并为组（自然段落）。"""
    groups = []
    cur = None
    for s in subs:
        if not s.get("text"):
            continue
        if (cur is not None
                and s["start"] - cur["end"] <= max_gap
                and s["end"] - cur["start"] <= max_dur):
            cur["items"].append(s)
            cur["end"] = max(cur["end"], s["end"])
        else:
            if cur is not None:
                groups.append(cur)
            cur = {"start": float(s["start"]), "end": float(s["end"]),
                   "items": [s]}
    if cur is not None:
        groups.append(cur)
    return groups


# ---------------------------------------------------------------- 级2：整段精转

def retranscribe_group(group: dict, asr, cache_dir, prompt: str = "") -> str | None:
    """拼接组内原始音频，带上下文整段重转。失败返回 None（调用方降级用原文）。"""
    xs = []
    gap = np.zeros(int(0.15 * 16000), dtype=np.float32)  # 段间补 150ms 静音
    for i, it in enumerate(group["items"]):
        af = it.get("af")
        if not af:
            return None
        from pathlib import Path
        p = Path(af)
        if not p.is_absolute():
            p = cache_dir / af
        if not p.exists():
            return None
        x = _read_wav_mono(p)
        if len(x) == 0:
            return None
        if i:
            xs.append(gap)
        xs.append(x)
    if not xs:
        return None
    from core.asr import MiMoASR  # noqa: F401  (类型提示用)
    wav = _wav_bytes(np.concatenate(xs))
    return asr.transcribe(wav, prompt=prompt) or None


# ---------------------------------------------------------------- 级3：LLM 精校

POLISH_SYSTEM = (
    "你是专业的中文语音转写校对员。下面每一行是一段独立的语音识别结果。"
    "请逐行校对：\n"
    "1. 修正同音字/错别字（如「的/地/得」「做/作」「象/像」「在/再」误用）\n"
    "2. 补全标点符号，按语义在行内合理断句\n"
    "3. 严禁增删词语、改变原意、合并或拆分行，保持口语风格\n"
    "4. 输出行数必须与输入完全一致，每行对应一段\n"
    "5. 只输出校对后的各行文本，用换行分隔，不要序号、不要引号、不要解释"
)


def _chat(cfg: dict, prompt: str, timeout=75) -> str:
    url = (cfg.get("base_url") or "").rstrip("/") + "/chat/completions"
    payload = {
        "model": cfg.get("polish_model") or "mimo-v2.6-pro",
        "messages": [{"role": "user", "content": POLISH_SYSTEM + "\n\n待校对：\n" + prompt}],
        "temperature": 0,
        # 校对不需要「思考」：实测同一批 13s → 2s，输出质量一致
        "thinking": {"type": "disabled"},
    }
    headers = {"Authorization": "Bearer " + (cfg.get("api_key") or ""),
               "Content-Type": "application/json"}

    def post(p):
        return requests.post(url, headers=headers, json=p, timeout=timeout)

    r = post(payload)
    if r.status_code in (400, 415, 422):
        # 网关不认 thinking 字段 → 去掉重试一次
        payload.pop("thinking", None)
        r = post(payload)
    if r.status_code >= 400:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
    return (r.json()["choices"][0]["message"].get("content") or "")


def _polish_batch(lines: list, cfg: dict) -> list | None:
    """校对一批行；行数不符或字数漂移过大 → 返回 None（回退原文）。"""
    try:
        out = _chat(cfg, "\n".join(lines))
    except Exception:
        return None
    got = [l.strip() for l in out.split("\n") if l.strip()]
    if len(got) != len(lines):
        return None
    n_in = sum(len(l) for l in lines) or 1
    n_out = sum(len(l) for l in got)
    if abs(n_out - n_in) / n_in > 0.30:   # 字数漂移 >30% 视为改写，回退
        return None
    return got


def _make_batches(texts: list, limit: int = 900) -> list:
    """按累计字数攒批，返回 [(行号列表, 行文本列表), ...]"""
    batches, idx, lines, size = [], [], [], 0
    for i, t in enumerate(texts):
        if not t or not t.strip():
            continue
        t = t.strip()
        if idx and size + len(t) > limit:
            batches.append((idx, lines))
            idx, lines, size = [], [], 0
        idx.append(i)
        lines.append(t)
        size += len(t)
    if idx:
        batches.append((idx, lines))
    return batches


def polish_texts(texts: list, cfg: dict, progress=None,
                 workers: int = 4, limit: int = 900) -> list:
    """批量校对（多批次并行 HTTP）。

    progress: callable(done_lines, total_lines) —— 每完成一批回调一次
    返回同长度列表，失败处保留原文。
    """
    out = list(texts)
    batches = _make_batches(texts, limit)
    if not batches:
        if progress:
            try:
                progress(1, 1)
            except Exception:
                pass
        return out

    total = sum(len(lines) for _, lines in batches)
    done = 0
    n_workers = max(1, min(workers, len(batches)))
    with ThreadPoolExecutor(max_workers=n_workers) as ex:
        futs = {}
        for idxs, lines in batches:
            futs[ex.submit(_polish_batch, lines, cfg)] = (idxs, lines)
        for fut in as_completed(futs):
            idxs, lines = futs[fut]
            try:
                res = fut.result()
            except Exception:
                res = None
            if res:
                for k, v in zip(idxs, res):
                    out[k] = v
            done += len(lines)
            if progress:
                try:
                    progress(done, total)
                except Exception:
                    pass
    return out


def retranscribe_groups(groups: list, asr, cache_dir, workers: int = 3,
                        report=None) -> list:
    """整段精转（多路并行）。上下文 prompt 取自上一组的原始文本，无顺序依赖。

    返回与 groups 等长的文本列表；单组失败时该位置为空串（由调用方回退原文）。
    """
    n = len(groups)
    texts = [""] * n
    if not n:
        return texts
    origs = ["".join(it.get("text") or "" for it in g["items"]).strip()
             for g in groups]

    def job(i):
        prompt = origs[i - 1][-60:] if i > 0 else ""
        try:
            return i, retranscribe_group(groups[i], asr, cache_dir, prompt=prompt)
        except Exception:
            return i, None

    done = 0
    n_workers = max(1, min(workers, n))
    with ThreadPoolExecutor(max_workers=n_workers) as ex:
        futs = [ex.submit(job, i) for i in range(n)]
        for fut in as_completed(futs):
            try:
                i, new = fut.result()
            except Exception:
                i, new = -1, None
            if 0 <= i < n:
                texts[i] = new or ""
            done += 1
            if report:
                report(done, n)
    return texts


# ---------------------------------------------------------------- 主管线

def _similarity(a: str, b: str) -> float:
    """轻量字符级相似度（2-gram 重合率），用于判断精转是否跑偏。"""
    def grams(s):
        s = re.sub(r"\s+", "", s)
        return {s[i:i + 2] for i in range(len(s) - 1)} if len(s) > 1 else {s}
    ga, gb = grams(a), grams(b)
    if not ga or not gb:
        return 1.0 if a.strip() == b.strip() else 0.0
    return len(ga & gb) / len(ga | gb)


def polish_pipeline(subs: list, cfg: dict, cache_dir, asr=None, progress=None,
                    mode: str = "fast", workers: int = 4) -> list:
    """完整精校管线。任何失败自动降级，绝不劣于输入。

    mode: "fast" 只做 合并 + LLM 校对（默认，秒级）
          "deep" 额外做整段重转（更准，耗时约 2~3 倍）
    progress: callable(phase:str, cur:int, total:int)
    """
    def report(phase, cur, total):
        if progress:
            try:
                progress(phase, cur, total)
            except Exception:
                pass

    if not subs:
        return []

    deep = str(mode).lower() == "deep"

    # 级1 合并
    report("merge", 0, 1)
    groups = merge_groups(subs)
    report("merge", 1, 1)
    if not groups:
        return list(subs)

    texts = ["".join(it.get("text") or "" for it in g["items"]).strip()
             for g in groups]

    # 级2 整段精转（仅深度模式）
    if deep and asr is not None and cache_dir:
        usable = sum(1 for g in groups if all(it.get("af") for it in g["items"]))
        if usable:
            new_texts = retranscribe_groups(
                groups, asr, cache_dir, workers=3,
                report=lambda d, t: report("retranscribe", d, t))
            for i, (new, orig) in enumerate(zip(new_texts, texts)):
                # 保护：精转结果与原文差异过大（相似度过低）→ 视为跑偏，用原文
                if new and orig and _similarity(new, orig) < 0.45:
                    continue
                if new:
                    texts[i] = new.strip()

    # 级3 LLM 精校
    report("polish", 0, len(texts))
    try:
        texts = polish_texts(texts, cfg,
                             progress=lambda d, t: report("polish", d, t),
                             workers=workers)
    except Exception:
        pass  # 保留重转文本
    report("polish", len(texts), len(texts))

    # 切句 + 时间回分配
    report("split", 0, 1)
    new_subs = []
    for g, txt in zip(groups, texts):
        if not txt:
            continue
        sents = split_sentences(txt)
        total_chars = sum(len(s) for s in sents) or 1
        dur = max(0.0, g["end"] - g["start"])
        t = g["start"]
        for j, s in enumerate(sents):
            d = dur * len(s) / total_chars
            end = g["end"] if j == len(sents) - 1 else t + d
            new_subs.append({"start": round(t, 3), "end": round(end, 3),
                             "text": s})
            t = end
    report("split", 1, 1)

    # 兜底：精校结果异常（条数腰斩）→ 回退原文
    if len(new_subs) < max(1, len(subs) // 3):
        return list(subs)
    return new_subs
