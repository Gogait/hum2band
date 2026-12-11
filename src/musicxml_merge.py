"""把多页识别出的 MusicXML 拼成一份（纯标准库，自包含于 hum2band）。"""

from __future__ import annotations

import copy
import os
from xml.etree import ElementTree as ET

_TIME_TAGS = {"duration", "backup", "forward"}


def _first_divisions(part) -> int | None:
    for m in part.findall("measure"):
        d = m.find("attributes/divisions")
        if d is not None and d.text:
            try:
                return int(d.text)
            except ValueError:
                return None
    return None


def _scale_durations(measure, num: int, den: int) -> None:
    if num == den:
        return
    for tag in _TIME_TAGS:
        for el in measure.iter(tag):
            if el.text is None:
                continue
            try:
                v = int(el.text)
            except ValueError:
                continue
            el.text = str(max(1, round(v * num / den)))


def _drop_divisions(measure) -> None:
    for attrs in measure.findall("attributes"):
        for d in attrs.findall("divisions"):
            attrs.remove(d)


def _find_part(root, part_id: str | None, index: int):
    parts = root.findall("part")
    if part_id:
        for p in parts:
            if p.get("id") == part_id:
                return p
    return parts[index] if index < len(parts) else None


def merge(paths: list[str], out_path: str) -> dict:
    """合并若干 MusicXML，写 out_path，返回统计信息。"""
    paths = [p for p in paths if p and os.path.exists(p)]
    if not paths:
        raise ValueError("没有可合并的 MusicXML")
    if len(paths) == 1:
        if os.path.abspath(paths[0]) != os.path.abspath(out_path):
            with open(paths[0], "rb") as src, open(out_path, "wb") as dst:
                dst.write(src.read())
        return {"pages": 1, "measures": len(ET.parse(out_path).getroot().findall(".//measure"))}

    base = copy.deepcopy(ET.parse(paths[0]).getroot())
    base_parts = base.findall("part")
    if not base_parts:
        raise ValueError("第一页 MusicXML 里没有 part")
    base_div = _first_divisions(base_parts[0]) or 1

    def _pad_rest_measures(part_el, count: int, div_val: int) -> None:
        for _ in range(count):
            rm = ET.Element("measure", {"number": "1"})
            n = ET.SubElement(rm, "note")
            ET.SubElement(n, "rest", {"measure": "yes"})
            ET.SubElement(n, "duration").text = str(div_val * 4)
            ET.SubElement(n, "voice").text = "1"
            ET.SubElement(n, "staff").text = "1"
            part_el.append(rm)

    for path in paths[1:]:
        root = ET.parse(path).getroot()
        src_parts = root.findall("part")
        prev_bars = len(base_parts[0].findall("measure"))
        page_bars = len(src_parts[0].findall("measure")) if src_parts else 0

        while len(base.findall("part")) < len(src_parts):
            new_pi = len(base.findall("part"))
            new_id = src_parts[new_pi].get("id") or f"P{new_pi + 1}"
            new_p = ET.Element("part", {"id": new_id})
            _pad_rest_measures(new_p, prev_bars, base_div)
            first_m = new_p.find("measure")
            if first_m is not None:
                a = ET.Element("attributes")
                ET.SubElement(a, "divisions").text = str(base_div)
                first_m.insert(0, a)
            base.append(new_p)

        for pi, src_part in enumerate(src_parts):
            dst_part = _find_part(base, src_part.get("id"), pi)
            if dst_part is None:
                continue
            had_measures = dst_part.find("measure") is not None
            div = _first_divisions(src_part)
            for mi, m in enumerate(src_part.findall("measure")):
                m = copy.deepcopy(m)
                if base_div and div and div != base_div:
                    _scale_durations(m, base_div, div)
                    if mi == 0:
                        if had_measures:
                            _drop_divisions(m)
                        else:
                            for attrs in m.findall("attributes"):
                                d_el = attrs.find("divisions")
                                if d_el is not None:
                                    d_el.text = str(base_div)
                dst_part.append(m)

        for dst_part in base.findall("part")[len(src_parts):]:
            _pad_rest_measures(dst_part, page_bars, base_div)

    for part in base.findall("part"):
        for n, m in enumerate(part.findall("measure"), start=1):
            m.set("number", str(n))

    ET.ElementTree(base).write(out_path, encoding="utf-8", xml_declaration=True)
    return {"pages": len(paths), "measures": len(base_parts[0].findall("measure"))}
