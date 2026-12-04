# -*- coding: utf-8 -*-
"""Tô đỏ toàn bộ phần trả lời trong file .docx do pandoc sinh ra.

Pandoc chỉ gán kiểu TraLoiDo (chữ đỏ) cho đoạn văn thường trong khối ::: {custom-style="TraLoiDo"}; gạch đầu dòng
và bảng bên trong khối vẫn giữ kiểu riêng nên ra chữ đen. Hàm này coi mọi thứ từ đoạn TraLoiDo đầu tiên tới tiêu đề
kế tiếp là phần trả lời, rồi gắn màu đỏ cho từng đoạn chữ ở đó, kể cả khối mã.
"""
import shutil
import sys
import tempfile
import zipfile

from lxml import etree

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
NS = {"w": W}
RED = "FF0000"
_AFTER_COLOR = {"spacing", "w", "kern", "position", "sz", "szCs", "highlight", "u", "effect", "bdr", "shd",
                "fitText", "vertAlign", "rtl", "cs", "em", "lang", "eastAsianLayout", "specVanish", "oMath"}


def _style(p):
    s = p.find("w:pPr/w:pStyle", NS)
    return s.get(f"{{{W}}}val") if s is not None else ""


def _paint(el):
    for r in el.iter(f"{{{W}}}r"):
        rpr = r.find("w:rPr", NS)
        if rpr is None:
            rpr = etree.SubElement(r, f"{{{W}}}rPr")
            r.remove(rpr)
            r.insert(0, rpr)
        c = rpr.find("w:color", NS)
        if c is None:   # Word đòi đúng thứ tự con của rPr: color phải đứng trước sz, u, vertAlign...
            c = etree.Element(f"{{{W}}}color")
            after = next((i for i, ch in enumerate(rpr) if etree.QName(ch).localname in _AFTER_COLOR), len(rpr))
            rpr.insert(after, c)
        c.set(f"{{{W}}}val", RED)


def redden(path):
    with zipfile.ZipFile(path) as z:
        root = etree.fromstring(z.read("word/document.xml"))
    body = root.find("w:body", NS)
    inside, n = False, 0
    for el in body:
        tag = etree.QName(el).localname
        st = _style(el) if tag == "p" else ""
        if st.startswith("Heading") or st in ("Title", "Subtitle", "TOCHeading"):
            inside = False
            continue
        if st == "TraLoiDo":
            inside = True
        if inside and tag in ("p", "tbl"):
            _paint(el)
            n += 1
    data = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".docx").name
    with zipfile.ZipFile(path) as zin, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zout:
        for it in zin.infolist():
            zout.writestr(it, data if it.filename == "word/document.xml" else zin.read(it.filename))
    shutil.move(tmp, path)
    return n


if __name__ == "__main__":
    for f in sys.argv[1:]:
        print(f, redden(f), "khối tô đỏ")
