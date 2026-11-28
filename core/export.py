# -*- coding: utf-8 -*-
"""字幕导出：TXT / DOCX / SRT"""
from datetime import datetime

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn
from docx.shared import Pt, RGBColor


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


def _meta_lines(meta: dict) -> list:
    lines = [
        f"导出时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"采集设备：{meta.get('device') or '-'}",
        f"识别模型：{meta.get('model') or '-'}",
        f"有效时长：{fmt_ts(meta.get('elapsed', 0))}",
        f"字幕条数：{len(meta.get('subs') or [])}",
    ]
    return lines


def export_txt(subs: list, meta: dict, path: str) -> str:
    lines = ["网页视频字幕", "=" * 46]
    lines += _meta_lines(meta)
    lines += ["=" * 46, ""]
    for i, sub in enumerate(subs, 1):
        lines.append(f"[{fmt_ts(sub['start'])} - {fmt_ts(sub['end'])}] {sub['text']}")
        lines.append("")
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


def export_docx(subs: list, meta: dict, path: str) -> str:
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

    # 标题
    h = doc.add_paragraph()
    h.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r = h.add_run("网页视频字幕")
    r.font.size = Pt(20)
    r.font.bold = True
    r.font.name = "微软雅黑"
    set_east_asia(r)

    # 元信息
    for line in _meta_lines(meta):
        p = doc.add_paragraph()
        p.paragraph_format.space_after = Pt(2)
        rr = p.add_run(line)
        rr.font.size = Pt(9)
        rr.font.color.rgb = RGBColor(0x66, 0x66, 0x66)
        set_east_asia(rr)

    doc.add_paragraph("")

    # 字幕正文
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

    doc.save(path)
    return path
