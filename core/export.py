# -*- coding: utf-8 -*-
"""字幕导出：TXT / DOCX / SRT

- TXT / DOCX：纯文字（不带时间轴），句子按停顿自动并成自然段落
- SRT：保留时间轴，供播放器挂载

版权：© 2026 BMB-LiuWD 版权所有
"""
from datetime import datetime

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn
from docx.shared import Pt, RGBColor

COPYRIGHT = "© 2026 BMB-LiuWD 版权所有"
AUTHOR = "BMB-LiuWD"


def fmt_ts(t: float, srt: bool = False) -> str:
    t = max(0.0, float(t))
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = int(t % 60)
    ms = int(round((t - int(t)) * 1000))
    if ms >= 1000:
        ms = 999
    if srt:
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"
    return f"{h:02d}:{m:02d}:{s:02d}"


def _join(a: str, b: str) -> str:
    """中文直接拼接；两端都是英文/数字时补一个空格。"""
    if not a:
        return b
    if not b:
        return a
    if a[-1].isascii() and a[-1].isalnum() and b[0].isascii() and b[0].isalnum():
        return a + " " + b
    return a + b


def merge_paragraphs(subs: list, max_gap: float = 1.2, max_chars: int = 240) -> list:
    """把句子按停顿并成自然段落（无时间轴导出时读起来更顺）。

    - 相邻句间隔 > max_gap 视为另起一段
    - 单段超过 max_chars 强制断开
    """
    paras, cur, last_end = [], "", None
    for s in subs:
        t = (s.get("text") or "").strip()
        if not t:
            continue
        if cur and (last_end is not None and s.get("start", 0) - last_end > max_gap
                    or len(cur) + len(t) > max_chars):
            paras.append(cur)
            cur = ""
        cur = _join(cur, t)
        last_end = s.get("end", s.get("start", 0))
    if cur:
        paras.append(cur)
    return paras


def _meta_line(meta: dict) -> str:
    subs = meta.get("subs") or []
    chars = sum(len((s.get("text") or "").strip()) for s in subs)
    parts = [f"识别模型：{meta.get('model') or '-'}"]
    if meta.get("source"):
        parts.append(f"音频来源：{meta['source']}")
    parts.append(f"字数：{chars}")
    parts.append(f"段落：{len(merge_paragraphs(subs))}" if subs else "")
    return "　　".join(p for p in parts if p)


def _head_lines(meta: dict) -> list:
    return [
        f"导出时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"采集设备：{meta.get('device') or '-'}",
        f"识别模型：{meta.get('model') or '-'}",
        f"有效时长：{fmt_ts(meta.get('elapsed', 0))}",
        f"字幕条数：{len(meta.get('subs') or [])}",
    ]


def export_txt(subs: list, meta: dict, path: str, with_ts: bool = False) -> str:
    """纯文字 TXT。with_ts=True 时退回旧版「带时间戳逐句」格式。"""
    if with_ts:
        lines = ["网页视频字幕", "=" * 46]
        lines += _head_lines(meta)
        lines += ["=" * 46, ""]
        for sub in subs:
            lines.append(f"[{fmt_ts(sub['start'])} - {fmt_ts(sub['end'])}] {sub['text']}")
            lines.append("")
    else:
        paras = merge_paragraphs(subs)
        lines = ["网页视频字幕", "=" * 46]
        lines.append(_meta_line(meta))
        lines.append(COPYRIGHT)
        lines += ["=" * 46, ""]
        for p in paras:
            lines.append(p)
            lines.append("")
        lines += ["—" * 23, COPYRIGHT]

    # utf-8-sig：让记事本正确识别中文
    with open(path, "w", encoding="utf-8-sig", newline="\r\n") as f:
        f.write("\n".join(lines))
    return path


def export_srt(subs: list, path: str) -> str:
    parts = []
    for i, sub in enumerate(subs, 1):
        parts.append(str(i))
        parts.append(f"{fmt_ts(sub['start'], True)} --> {fmt_ts(sub['end'], True)}")
        parts.append(sub["text"])
        parts.append("")
    with open(path, "w", encoding="utf-8-sig", newline="\r\n") as f:
        f.write("\n".join(parts))
    return path


def export_docx(subs: list, meta: dict, path: str, with_ts: bool = False) -> str:
    """Word 文档。默认纯文字段落，无逐句时间戳。"""
    doc = Document()

    def set_east_asia(style_or_run, name="微软雅黑"):
        try:
            rpr = style_or_run.font._element.get_or_add_rPr()
            rfonts = rpr.find(qn("w:rFonts"))
            if rfonts is None:
                from docx.oxml import OxmlElement
                rfonts = OxmlElement("w:rFonts")
                rpr.append(rfonts)
            rfonts.set(qn("w:eastAsia"), name)
        except Exception:
            pass

    normal = doc.styles["Normal"]
    normal.font.name = "微软雅黑"
    normal.font.size = Pt(11)
    set_east_asia(normal)

    # 文档属性
    try:
        cp = doc.core_properties
        cp.author = AUTHOR
        cp.last_modified_by = AUTHOR
        cp.comments = COPYRIGHT
        cp.title = meta.get("title") or "语音转文字"
    except Exception:
        pass

    # 标题
    h = doc.add_paragraph()
    h.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r = h.add_run(meta.get("title") or "语音转文字稿")
    r.font.size = Pt(20)
    r.font.bold = True
    r.font.name = "微软雅黑"
    set_east_asia(r)

    # 副信息（不含逐句时间）
    meta_line = _meta_line(meta) if not with_ts else "　".join(_head_lines(meta))
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.paragraph_format.space_after = Pt(2)
    rr = p.add_run(meta_line)
    rr.font.size = Pt(9)
    rr.font.color.rgb = RGBColor(0x66, 0x66, 0x66)
    set_east_asia(rr)

    pc = doc.add_paragraph()
    pc.alignment = WD_ALIGN_PARAGRAPH.CENTER
    pc.paragraph_format.space_after = Pt(14)
    rc = pc.add_run(COPYRIGHT)
    rc.font.size = Pt(9)
    rc.font.color.rgb = RGBColor(0x88, 0x88, 0x88)
    set_east_asia(rc)

    if with_ts:
        for sub in subs:
            p1 = doc.add_paragraph()
            p1.paragraph_format.space_after = Pt(1)
            p1.paragraph_format.space_before = Pt(8)
            r1 = p1.add_run(f"【{fmt_ts(sub['start'])} → {fmt_ts(sub['end'])}】")
            r1.font.size = Pt(9)
            r1.font.color.rgb = RGBColor(0x2F, 0x6F, 0xB0)
            r1.font.name = "Consolas"
            set_east_asia(r1)

            p2 = doc.add_paragraph()
            p2.paragraph_format.space_after = Pt(2)
            r2 = p2.add_run(sub["text"])
            r2.font.size = Pt(12)
            set_east_asia(r2)
    else:
        for para in merge_paragraphs(subs):
            pp = doc.add_paragraph()
            pp.paragraph_format.space_after = Pt(9)
            pp.paragraph_format.first_line_indent = Pt(0)
            pp.paragraph_format.line_spacing = 1.5
            rp = pp.add_run(para)
            rp.font.size = Pt(12)
            set_east_asia(rp)

    # 页脚署名
    doc.add_paragraph("")
    fp = doc.add_paragraph()
    fp.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    fr = fp.add_run(COPYRIGHT)
    fr.font.size = Pt(8)
    fr.font.color.rgb = RGBColor(0x99, 0x99, 0x99)
    set_east_asia(fr)

    doc.save(path)
    return path
