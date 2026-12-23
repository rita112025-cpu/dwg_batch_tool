"""Pre-plot checks ("出圖前檢查") on DWG / DXF drawings. Read-only: only copies are opened.

Three checks, each finding is PASS, MISMATCH or UNKNOWN:

* ``dimension``: DIMENSION text typed over by hand that differs from the measured value.
* ``size_text``: a size written in text or a leader (``400mm*200mm*150mm``) that differs from the
  dimensions of the same object.
* ``layer``: layer names that are not in the allowed list (a ``layerstd`` standard file).

What cannot be read or paired is UNKNOWN and never counts as a pass. A drawing passes only when it
has no MISMATCH and no UNKNOWN.

Every source is copied to a work folder first and only the copy is converted or read;
``convert_batch`` opens the path it is given, so it must never be given an original.
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime
import functools
import html
import math
import re
import shutil
import sys
import time
import unicodedata
import uuid
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ezdxf  # noqa: E402
from ezdxf import bbox, path as ezpath  # noqa: E402
from ezdxf.disassemble import recursive_decompose  # noqa: E402
from ezdxf.entities import DXFTagStorage  # noqa: E402
from ezdxf.math import Vec2, Vec3  # noqa: E402
from ezdxf.tools.text import plain_mtext  # noqa: E402

import batch_common  # noqa: E402
import convert_batch  # noqa: E402
import layerstd  # noqa: E402
from analyze_dxf import canonical_text, decode_dxf_unicode, mtext_plain  # noqa: E402
from common import load_config, log_error  # noqa: E402
from convert_single import copy_hashed, sha256  # noqa: E402

PASS, MISMATCH, UNKNOWN, NO_ITEMS = "PASS", "MISMATCH", "UNKNOWN", "NO_ITEMS"
STATUS_TEXT = {PASS: "通過", MISMATCH: "不一致", UNKNOWN: "無法判定", NO_ITEMS: "無檢查對象"}
CHECKS = ("dimension", "size_text", "layer")
CHECK_TEXT = {"file": "檔案", "dimension": "標註文字", "size_text": "尺寸文字", "layer": "圖層名稱"}

REPORT_DIR = "preflight"
SUMMARY_NAME = "preflight_summary.csv"
DETAILS_NAME = "preflight_details.csv"
HTML_NAME = "preflight_report.html"
SUMMARY_FIELDS = ["file", "status", "dimension", "size_text", "layer", "mismatches", "unknowns",
                  "dimensions_total", "dimensions_manual", "size_texts", "layers_total",
                  "insunits", "sha256", "error"]
DETAIL_FIELDS = ["file", "check", "status", "reason", "message", "layout", "layer", "handle", "text",
                 "expected", "actual", "difference", "tolerance", "pairing", "related_handles", "position"]

REASON_TEXT = {
    "MANUAL_MATCH": "手動文字，目前數值相符；圖形改了不會跟著更新",
    "ANNOTATED_AUTO": "保留自動量測值，只加註記",
    "TEXT_DIFFERS": "手動文字與量測值不同",
    "TEXT_HIDDEN": "標註文字被隱藏",
    "NO_NUMBER": "手動文字沒有數字",
    "NOT_A_PLAIN_VALUE": "手動文字不是單一數值，無法比對",
    "NOT_MEASURABLE": "無法取得可信的量測值",
    "UNIT_UNKNOWN": "圖面單位不明，無法換算",
    "BLOCK_SCALED": "位於有縮放的圖塊內，實際尺寸不明",
    "ALL_MATCHED": "每個數字都有對應的標註",
    "SIZE_DIFFERS": "文字尺寸與物件標註不同",
    "SUSPECT_MISMATCH": "附近標註疑似不一致，但無法確認是同一物件",
    "VALUE_NOT_FOUND": "部分數字找不到對應的標註",
    "NO_DIMENSION": "附近沒有可用的標註",
    "AMBIGUOUS_PAIR": "有多個可能的物件或標註",
    "AMBIGUOUS_SIZE": "無法確認這段文字是不是外形尺寸",
    "DIM_UNRELIABLE": "對應的標註本身未通過或無法量測",
    "LEADER_NO_TEXT": "引線找不到對應的文字",
    "TABLE_TEXT": "表格內的尺寸文字，沒有可配對的物件",
    "NOT_LISTED": "不在允許清單內",
    "FORBIDDEN": "禁止使用的圖層",
    "NAME_RULE": "圖層名稱不符命名規則",
    "XREF_LAYER": "外部參考圖層，無法確認應套用的名稱",
    "LIST_UNREADABLE": "沒有可用的允許清單",
    "UNLISTED_CHECK_OFF": "標準檔關閉了清單外圖層的檢查",
    "UNREADABLE_ENTITY": "含有無法解析的物件",
    "XREF_NOT_READ": "外部參考的內容沒有檢查",
    "FILE_UNREADABLE": "檔案無法讀取或轉換",
    "SOURCE_CHANGED": "檢查期間原始檔被改變",
    "NOT_CHECKED": "已停止，尚未檢查",
}


@dataclass
class Options:
    length_tol_mm: float = 0.5
    angle_tol_deg: float = 0.1
    leader_factor: float = 1.0    # leader tip to object, in text heights
    search_factor: float = 20.0   # text to dimension without a leader, in text heights
    assume_unit: str = ""         # used only when the drawing has no $INSUNITS

    def validate(self):
        for name in ("length_tol_mm", "angle_tol_deg", "leader_factor", "search_factor"):
            value = getattr(self, name)
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"{name} 必須是 0 以上的數字")
        if self.assume_unit and self.assume_unit not in UNIT_MM:
            raise ValueError(f"不支援的單位：{self.assume_unit}")


# ---------- units ----------
UNIT_MM = {"mm": 1.0, "cm": 10.0, "m": 1000.0, "in": 25.4, "ft": 304.8}
INSUNITS_MM = {1: 25.4, 2: 304.8, 4: 1.0, 5: 10.0, 6: 1000.0}
EPS = 1e-6


def drawing_unit_mm(doc, opts):
    """mm per drawing unit, or None when the drawing does not say and nothing is assumed."""
    try:
        code = int(doc.header.get("$INSUNITS", 0))
    except (TypeError, ValueError):
        code = 0
    if code == 0:
        return UNIT_MM.get(opts.assume_unit)
    return INSUNITS_MM.get(code)


def display_units(unit_mm, factor):
    """Possible mm per displayed number. DIMLFAC can be a unit conversion (m drawn, mm shown) or a
    detail scale; when it could be either, both are returned and must agree on the verdict."""
    if unit_mm is None:
        return tuple(UNIT_MM.values())
    if unit_mm != 1.0 and math.isclose(factor, unit_mm, rel_tol=1e-9):
        return (unit_mm, 1.0)
    return (unit_mm,)


def same_length(value, unit, shown, units_mm, tol_mm):
    """True / False, or None when the answer depends on an unknown unit.

    ``unit`` is the unit written next to ``value`` ("" = same as the displayed dimension)."""
    verdicts = set()
    for per_unit in units_mm:
        written = value * (UNIT_MM[unit] if unit else per_unit)
        verdicts.add(abs(written - shown * per_unit) <= tol_mm + EPS)
    return verdicts.pop() if len(verdicts) == 1 else None


# ---------- drawing structure ----------
@dataclass
class Space:
    """A layout, or a block definition used by a layout."""
    name: str
    entities: list
    paper: bool = False
    scaled: bool = False


def collect_spaces(doc):
    """Layouts plus every block definition reachable from them. Returns ``(spaces, xref names)``."""
    spaces, scaled, xrefs, queue = [], {}, set(), []

    def visit(entities, parent_scaled):
        for insert in entities:
            if insert.dxftype() != "INSERT":
                continue
            scales = [abs(insert.dxf.get(k, 1.0)) for k in ("xscale", "yscale", "zscale")]
            is_scaled = parent_scaled or any(abs(s - 1.0) > EPS for s in scales)
            queue.append((insert.dxf.name, is_scaled))

    for layout in doc.layouts:
        entities = list(layout)
        spaces.append(Space(layout.name, entities, paper=not layout.is_modelspace))
        visit(entities, False)
    blocks = {}
    while queue:
        name, is_scaled = queue.pop()
        key = name.casefold()
        if key in scaled and (scaled[key] or not is_scaled):
            continue  # already visited with the same or a stricter flag
        block = doc.blocks.get(name)
        if block is None or block.block.is_xref or block.block.is_xref_overlay:
            xrefs.add(name)
            continue
        scaled[key] = is_scaled
        if key not in blocks:
            blocks[key] = Space(f"BLOCK:{canonical_text(name)}", list(block))
        blocks[key].scaled = is_scaled
        visit(blocks[key].entities, is_scaled)
    return spaces + [blocks[k] for k in sorted(blocks)], sorted(xrefs)


def entity_layer(entity):
    """Layer name; entity types ezdxf keeps as raw tags have no ``dxf.layer``."""
    if entity.dxf.is_supported("layer"):
        return entity.dxf.get("layer", "0")
    for tags in getattr(getattr(entity, "xtags", None), "subclasses", ()):
        name = tags.get_first_value(8, None)
        if name:
            return name
    return "0"


def _row(check, status, reason, space="", entity=None, **extra):
    row = dict.fromkeys(DETAIL_FIELDS, "")
    row.update(check=check, status=status, reason=reason, message=REASON_TEXT[reason], layout=space)
    if entity is not None:
        row.update(layer=canonical_text(entity_layer(entity)), handle=entity.dxf.get("handle") or "")
    row.update(extra)
    return row


def _num(value):
    return f"{value:.6g}"


def _pos(point):
    return f"{point[0]:.3f},{point[1]:.3f}"


# ---------- check a: dimensions ----------
DIM_TYPES = {"DIMENSION", "ARC_DIMENSION", "LARGE_RADIAL_DIMENSION"}
_NUMBER = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+"
_UNIT_ALIASES = {"mm": "mm", "cm": "cm", "m": "m", '"': "in", "in": "in", "'": "ft", "ft": "ft"}
_DIM_VALUE = re.compile(
    rf"(?P<before>.*?)(?P<pre>[A-Za-z]*)\s*(?P<num>{_NUMBER})(?:\s*(?P<unit>mm|cm|m|in|ft|\"|'|°)(?![A-Za-z0-9]))?(?P<after>.*)",
    re.I | re.S)
# Words and signs that make a number a limit, a range, a level or a ratio instead of the plain value.
_QUALIFIER = re.compile(
    r"[±+\-~≈≥≤<>=%@/*×^]|約|以上|以下|最大|最小|標高|\b(?:MIN|MAX|APPROX|ABT|EL|FL|FFL|SL)\b", re.I)


@dataclass
class Measure:
    """What a dimension should show. ``problem`` is a reason code when it cannot be trusted."""
    shown: float = 0.0
    units_mm: tuple = ()
    angular: bool = False
    problem: str = ""


def measure(dim, space, unit_mm):
    kind = dim.dxftype()
    dimtype = dim.dimtype if kind == "DIMENSION" else None
    if dimtype not in (0, 1, 2, 3, 4, 5):
        return Measure(problem="NOT_MEASURABLE")   # ordinate, arc length, jogged radius
    try:
        raw = float(dim.get_measurement())
        factor = float(dim.override().get("dimlfac", 1.0) or 1.0)
    except Exception:  # noqa: BLE001  (damaged dimension or missing style)
        return Measure(problem="NOT_MEASURABLE")
    if not math.isfinite(raw) or not math.isfinite(factor):
        return Measure(problem="NOT_MEASURABLE")
    stored = dim.dxf.get("actual_measurement")   # group code 42, written by AutoCAD
    if stored is not None and stored <= 0:
        stored = None
    if dimtype in (2, 5):
        if stored is None:
            return Measure(shown=raw, angular=True)
        for angle in (raw, 360.0 - raw):
            if abs(math.degrees(stored) - angle) <= 0.01:
                return Measure(shown=angle, angular=True)
        return Measure(problem="NOT_MEASURABLE", angular=True)
    if factor < 0:   # negative DIMLFAC only applies to dimensions in paper space
        factor = abs(factor) if space.paper else 1.0
    shown = raw * factor
    if space.paper and stored is None:
        return Measure(problem="NOT_MEASURABLE")   # may measure model objects through a viewport
    if stored is not None:
        slack = max(1e-3, abs(raw) * 1e-6)
        if min(abs(stored - raw), abs(stored - shown)) > max(slack, slack * factor):
            return Measure(problem="NOT_MEASURABLE")
    return Measure(shown=shown, units_mm=display_units(unit_mm, factor))


def dimension_text(raw):
    """Override text without formatting codes; ``<>`` and ``[]`` stay."""
    text = re.sub(r"\\X", "\n", raw or "")
    return unicodedata.normalize("NFKC", decode_dxf_unicode(plain_mtext(text)))


def parse_override(text):
    """``(value, unit, prefix, reason)``; ``reason`` is set when there is no single plain value."""
    numbers = re.findall(_NUMBER, text)
    if not numbers:
        return None, "", "", "NO_NUMBER"
    match = _DIM_VALUE.fullmatch(text.strip())
    if len(numbers) != 1 or match is None or _QUALIFIER.search(text):
        return None, "", "", "NOT_A_PLAIN_VALUE"
    prefix = match["pre"].upper()
    symbol = match["before"].strip()[-1:] if not prefix else ""
    if symbol in ("Ø", "ø", "φ", "Φ", "⌀", "∅"):
        prefix = "DIA"
    if prefix not in ("", "R", "DIA", "TYP"):
        return None, "", "", "NOT_A_PLAIN_VALUE"    # DN400, W12, EL400 ...
    unit = (match["unit"] or "").lower()
    if re.match(r"[A-Za-z0-9.,]", match["after"]):
        return None, "", "", "NOT_A_PLAIN_VALUE"    # 400A, 400mm2 ...
    unit = unit if unit == "°" else _UNIT_ALIASES.get(unit, "")
    return float(match["num"].replace(",", "")), unit, prefix, ""


def check_dimension(dim, space, measured, opts):
    """Finding for one dimension, or None when its text is the automatic one."""
    raw = dim.dxf.get("text", "") or ""
    if raw in ("", "<>"):
        return None
    text = dimension_text(raw)
    shared = dict(text=text.strip(), position=_pos(dim.dxf.get("text_midpoint") or Vec3()))
    if not measured.problem:
        shared["expected"] = _num(measured.shown)

    def finding(status, reason, **extra):
        return _row("dimension", status, reason, space.name, dim, **shared, **extra)

    if "<>" in text:
        rest = re.sub(r"^\s*\d+\s*[-xX*×]\s*(?=<>)", "", text).replace("<>", " ").replace("[]", " ")
        if re.search(r"\d", rest):
            return finding(UNKNOWN, "NOT_A_PLAIN_VALUE")
        return finding(PASS, "ANNOTATED_AUTO")
    if not text.strip() or text.strip() == ".":
        return finding(UNKNOWN, "TEXT_HIDDEN")
    value, unit, prefix, reason = parse_override(text)
    if reason:
        return finding(UNKNOWN, reason)
    if measured.problem:
        return finding(UNKNOWN, measured.problem, actual=_num(value))
    if space.scaled:
        return finding(UNKNOWN, "BLOCK_SCALED", actual=_num(value))
    if (prefix == "R" and dim.dimtype != 4) or (prefix == "DIA" and dim.dimtype in (2, 4, 5)):
        return finding(UNKNOWN, "NOT_A_PLAIN_VALUE", actual=_num(value))
    extra = dict(actual=f"{_num(value)}{unit}", difference=_num(value - measured.shown) if unit in ("", "°") else "")
    if measured.angular:
        extra["tolerance"] = f"{_num(opts.angle_tol_deg)}°"
        if unit not in ("", "°"):
            return finding(UNKNOWN, "NOT_A_PLAIN_VALUE", **extra)
        same = abs(value - measured.shown) <= opts.angle_tol_deg + EPS
        if not same and dim.dxf.get("actual_measurement") is None \
                and abs(value - (360.0 - measured.shown)) <= opts.angle_tol_deg + EPS:
            return finding(UNKNOWN, "NOT_MEASURABLE", **extra)   # which side was dimensioned is unknown
    else:
        extra["tolerance"] = f"{_num(opts.length_tol_mm)}mm"
        if unit == "°":
            return finding(UNKNOWN, "NOT_A_PLAIN_VALUE", **extra)
        same = same_length(value, unit, measured.shown, measured.units_mm, opts.length_tol_mm)
    if same is None:
        return finding(UNKNOWN, "UNIT_UNKNOWN", **extra)
    return finding(PASS, "MANUAL_MATCH", **extra) if same else finding(MISMATCH, "TEXT_DIFFERS", **extra)


# ---------- check b: sizes written in text ----------
_SEP = r"\s*[*xX×✕╳]\s*"
_END = r"(?![A-WYZ0-9^])"   # a unit or label ends here; an "x" may follow as the separator
_ITEM = (rf"(?:(?<![A-WYZ])[WHLDT]\s*[:=]?\s*)?(?:{_NUMBER})\s*(?:(?:mm|cm|m|in|\"){_END})?\s*"
         rf"(?:\([WHLDT]\)|[WHLDT]{_END})?")
_SIZE = re.compile(rf"(?P<pre>[A-Za-z]*)(?<![\d.,])(?P<body>{_ITEM}(?:{_SEP}{_ITEM})+)(?P<post>[^\s,;，；、)）]*)", re.I)
_ITEM_PARTS = re.compile(
    rf"(?P<l1>[WHLDT])?\s*[:=]?\s*(?P<num>{_NUMBER})\s*(?P<unit>mm|cm|m|in|\")?\s*\(?(?P<l2>[WHLDT])?\)?", re.I)
_AREA_OR_ELECTRIC = re.compile(r"(?:mm|cm|m)?\s*(?:\^2|sq|mm2)|(?:k?[VWA]|VA|kVA|Hz|HP|C|P)(?![A-Za-z])", re.I)


@dataclass
class Size:
    raw: str
    values: list = field(default_factory=list)   # [(number, unit or "")]
    ambiguous: bool = False


def parse_sizes(text):
    """Outline sizes in ``text``. Cable, electrical and bolt notations are not sizes."""
    text = (text or "").replace("²", "^2").replace("㎟", "mm^2")
    text = unicodedata.normalize("NFKC", text)
    sizes = []
    for match in _SIZE.finditer(text):
        pre, body, post = match["pre"].upper(), match["body"], match["post"]
        items = [_ITEM_PARTS.fullmatch(part.strip()) for part in re.split(r"[*xX×✕╳]", body)]
        raw = match.group(0).strip()
        if any(item is None for item in items):
            sizes.append(Size(raw, ambiguous=True))
            continue
        labels = [bool(item["l1"] or item["l2"]) for item in items]
        units = [_UNIT_ALIASES.get((item["unit"] or "").lower(), "") for item in items]
        if pre == "M" or _AREA_OR_ELECTRIC.match(post):
            continue
        if labels == [False] * (len(items) - 1) + [True] and (items[-1]["l2"] or "").upper() == "W":
            continue   # 2x40W is a lamp
        for index in range(len(units) - 2, -1, -1):   # 400*200*150mm: the unit belongs to all
            units[index] = units[index] or units[index + 1]
        labels[0] = labels[0] or pre in ("W", "H", "L", "D", "T")
        values = [(float(item["num"].replace(",", "")), unit) for item, unit in zip(items, units)]
        bare_pair = len(values) == 2 and not any(units) and not any(labels) and min(v for v, _u in values) < 10
        odd = (pre and pre not in ("W", "H", "L", "D", "T")) or post[:1].isalnum() or post[:1] in tuple("^*×")
        comma = "," in body   # 400x200,300x100 or 1,200x600
        ambiguous = bool(odd or comma or bare_pair or any(labels) != all(labels) or len(values) > 3 or min(v for v, _u in values) <= 0)
        sizes.append(Size(raw, values, ambiguous))
    return sizes


@dataclass
class Note:
    """A piece of text that may hold sizes, plus the tips of the leaders pointing from it."""
    entity: object
    text: str
    height: float
    insert: Vec2
    tips: list = field(default_factory=list)

    @functools.cached_property
    def box(self):
        """(min, max) of the text; measured on demand because drawings hold many plain texts."""
        return _text_box(self.entity, self.insert, self.height)


@dataclass
class DimInfo:
    entity: object
    measured: Measure
    finding: dict | None
    p1: Vec2 | None = None
    p2: Vec2 | None = None
    direction: Vec2 | None = None

    @property
    def reliable(self):
        return not self.measured.problem and (self.finding is None or self.finding["status"] == PASS)


def dim_info(dim, measured, finding):
    info = DimInfo(dim, measured, finding)
    if measured.angular or dim.dxftype() != "DIMENSION" or dim.dimtype not in (0, 1):
        return info
    try:
        ocs = dim.ocs()
        info.p1, info.p2 = Vec2(dim.dxf.defpoint2), Vec2(dim.dxf.defpoint3)
        if dim.dimtype == 0:
            angle = math.radians(dim.dxf.get("angle", 0))
            info.direction = Vec2(ocs.to_wcs(Vec3.from_angle(angle))).normalize()
        else:
            info.direction = (info.p2 - info.p1).normalize()
    except Exception:  # noqa: BLE001  (missing points / zero length)
        info.p1 = info.p2 = info.direction = None
    return info


def _point_box_distance(point, box):
    low, high = box
    return math.hypot(max(low.x - point.x, 0, point.x - high.x), max(low.y - point.y, 0, point.y - high.y))


def _segment_distance(point, start, end):
    line = end - start
    length2 = line.dot(line)
    t = 0.0 if length2 == 0 else min(1.0, max(0.0, (point - start).dot(line) / length2))
    return point.distance(start + line * t)


def _box_segment_distance(box, start, end):
    low, high = box
    corners = [low, Vec2(high.x, low.y), high, Vec2(low.x, high.y)]
    distances = [_segment_distance(c, start, end) for c in corners]
    distances += [_point_box_distance(p, box) for p in (start, end, start.lerp(end))]
    return min(distances)


def _text_box(entity, insert, height):
    try:
        extents = bbox.extents([entity]) if entity.dxftype() != "MULTILEADER" else None   # would add the leader
        if extents is not None and extents.has_data:
            return Vec2(extents.extmin), Vec2(extents.extmax)
    except Exception:  # noqa: BLE001  (fonts or damaged text: the insertion point still works)
        pass
    return insert, insert + Vec2(height, height)


def collect_notes(space, doc):
    """``(notes, findings)``: all text of a space with its leaders; findings are leaders without text."""
    notes, by_handle, plain_leaders, findings = [], {}, [], []

    def add(entity, text, height, insert):
        height = height if height and height > 0 else 1.0
        note = Note(entity, text, height, Vec2(insert))
        notes.append(note)
        by_handle[entity.dxf.get("handle")] = note
        return note

    for e in space.entities:
        kind = e.dxftype()
        if kind == "TEXT":
            add(e, canonical_text(e.dxf.text), e.dxf.get("height", 1), e.dxf.insert)
        elif kind == "MTEXT":
            add(e, mtext_plain(e), e.dxf.get("char_height", 1), e.dxf.insert)
        elif kind == "INSERT":
            for a in e.attribs:
                add(a, canonical_text(a.dxf.text), a.dxf.get("height", 1), a.dxf.insert)
        elif kind == "MULTILEADER":
            context = e.context
            if context.mtext is not None:
                text = decode_dxf_unicode(plain_mtext(e.get_mtext_content()))
                insert = context.mtext.insert
            else:
                text = "\n".join(canonical_text(a.text) for a in e.block_attribs)
                insert = context.base_point
            height = context.char_height or 1.0
            note = Note(e, text, height, Vec2(insert))
            note.tips = [Vec2(line.vertices[0]) for leader in context.leaders for line in leader.lines
                         if line.vertices]
            notes.append(note)
            if not text.strip() and context.mtext is not None:
                findings.append(_row("size_text", UNKNOWN, "LEADER_NO_TEXT", space.name, e))
        elif kind == "LEADER":
            plain_leaders.append(e)
        elif kind == "ACAD_TABLE":
            findings += _table_findings(e, space, doc)
    for leader in plain_leaders:
        if len(leader.vertices) < 2:
            findings.append(_row("size_text", UNKNOWN, "LEADER_NO_TEXT", space.name, leader))
            continue
        tip, end = Vec2(leader.vertices[0]), Vec2(leader.vertices[-1])
        handle = leader.dxf.get("annotation_handle")
        note = by_handle.get(handle)
        if note is None:
            target = doc.entitydb.get(handle) if handle else None
            if target is not None and target.is_alive and target.dxftype() in ("INSERT", "TOLERANCE"):
                continue   # points from a symbol, there is no size text to compare
            near = [n for n in notes if n.entity.dxftype() != "MULTILEADER"
                    and _point_box_distance(end, n.box) <= 2 * n.height]
            if len(near) != 1:
                findings.append(_row("size_text", UNKNOWN, "LEADER_NO_TEXT" if not near else "AMBIGUOUS_PAIR",
                                     space.name, leader, position=_pos(tip)))
                continue
            note = near[0]
        note.tips.append(tip)
    return notes, findings


def _table_findings(table, space, doc):
    block = doc.blocks.get(table.dxf.get("geometry") or "")
    if block is None:
        return [_row("size_text", UNKNOWN, "UNREADABLE_ENTITY", space.name, table, text="ACAD_TABLE")]
    found = []
    for e in block:
        if e.dxftype() in ("TEXT", "MTEXT"):
            text = canonical_text(e.dxf.text) if e.dxftype() == "TEXT" else mtext_plain(e)
            found += [size.raw for size in parse_sizes(text)]
    if not found:
        return []
    return [_row("size_text", UNKNOWN, "TABLE_TEXT", space.name, table, text="; ".join(found[:10]))]


class Objects:
    """Closed outlines and block references of one space, found by the point a leader touches."""
    _SKIP = {"TEXT", "MTEXT", "ATTRIB", "ATTDEF", "DIMENSION", "LEADER", "MULTILEADER", "HATCH", "POINT"}

    def __init__(self, space):
        self.items = []   # (points of each chain, box)
        for e in space.entities:
            kind = e.dxftype()
            closed = kind in ("CIRCLE", "ELLIPSE") or (kind in ("LWPOLYLINE", "POLYLINE") and self._closed(e))
            if closed:
                self._add([e])
            elif kind == "INSERT":
                try:
                    parts = [p for p in recursive_decompose([e]) if p.dxftype() not in self._SKIP]
                except Exception:  # noqa: BLE001  (a block that cannot be exploded is not a candidate)
                    continue
                self._add(parts)

    @staticmethod
    def _closed(e):
        if e.dxftype() == "POLYLINE" and not (e.is_2d_polyline or e.is_3d_polyline):
            return False
        if e.is_closed:
            return True
        points = [Vec2(p) for p in (e.vertices_in_wcs() if e.dxftype() == "LWPOLYLINE" else e.points())]
        return len(points) > 3 and points[0].isclose(points[-1])

    def _add(self, entities):
        chains = []
        for e in entities:
            try:
                shape = ezpath.make_path(e)
                size = max(abs(v) for v in (shape.end - shape.start).xyz) if len(shape) else 0
                chain = [Vec2(p) for p in shape.flattening(max(size, 1.0) * 1e-3)]
            except Exception:  # noqa: BLE001  (types without a path, e.g. SOLID)
                continue
            if len(chain) > 1:
                chains.append(chain)
        if not chains:
            return
        points = [p for chain in chains for p in chain]
        low = Vec2(min(p.x for p in points), min(p.y for p in points))
        high = Vec2(max(p.x for p in points), max(p.y for p in points))
        self.items.append((chains, (low, high)))

    @staticmethod
    def _edge_distance(point, chains):
        return min(_segment_distance(point, a, b) for chain in chains for a, b in zip(chain, chain[1:]))

    def at(self, point, tolerance):
        """``(item, ambiguous)``: the outline touched by ``point``, else the smallest one around it."""
        near = [i for i in self.items if _point_box_distance(point, i[1]) <= tolerance]
        touched = [i for i in near if self._edge_distance(point, i[0]) <= tolerance]
        if not touched:
            inside = [i for i in near if _point_box_distance(point, i[1]) == 0]
            if not inside:
                return None, False
            area = [(i[1][1].x - i[1][0].x) * (i[1][1].y - i[1][0].y) for i in inside]
            touched = [i for i, a in zip(inside, area) if a <= min(area) * (1 + 1e-6)]
        first = touched[0]
        same = all(first[1][0].isclose(i[1][0], abs_tol=1e-6) and first[1][1].isclose(i[1][1], abs_tol=1e-6)
                   for i in touched)
        return (first, False) if same else (None, True)


def full_dimensions(item, dims):
    """Linear dimensions that span the whole object, one group per direction."""
    points = [p for chain in item[0] for p in chain]
    groups = []
    for info in dims:
        if info.direction is None:
            continue
        along = [p.dot(info.direction) for p in points]
        low, high = min(along), max(along)
        slack = max((high - low) * 1e-3, EPS)
        ends = sorted((info.p1.dot(info.direction), info.p2.dot(info.direction)))
        if abs(ends[0] - low) > slack or abs(ends[1] - high) > slack:
            continue
        reach = max(item[1][0].distance(item[1][1]) * 1e-3, EPS)
        if any(_point_box_distance(p, item[1]) > reach for p in (info.p1, info.p2)):
            continue   # same extent, but it measures something else in line with this object
        for group in groups:
            if abs(group[0].direction.det(info.direction)) < 0.02:
                group.append(info)
                break
        else:
            groups.append([info])
    return groups


def _value_matches(value, info, opts):
    number, unit = value
    return same_length(number, unit, info.measured.shown, info.measured.units_mm, opts.length_tol_mm)


@dataclass
class Verdict:
    status: str
    reason: str
    pairing: str
    dims: list = field(default_factory=list)


def judge_nearby(values, note, dims, opts, pairing="nearby"):
    """Pair by distance only. Never MISMATCH: the dimension may belong to another object."""
    reach = opts.search_factor * note.height
    near = [d for d in dims if d.direction is not None and _box_segment_distance(note.box, d.p1, d.p2) <= reach]
    if not near:
        return Verdict(UNKNOWN, "NO_DIMENSION", pairing)
    used, unmatched, ambiguous = [], 0, False
    for value in dict.fromkeys(values):
        hits = [d for d in near if _value_matches(value, d, opts) is not False]
        if not hits:
            unmatched += 1
            continue
        # Values within the tolerance of each other share the same dimensions.
        wanted = sum(1 for v in values if any(_value_matches(v, d, opts) for d in hits))
        ambiguous = ambiguous or len(hits) != wanted
        used += [d for d in hits if d not in used]
    if any(not d.reliable for d in used):
        return Verdict(UNKNOWN, "DIM_UNRELIABLE", pairing, used)
    if unmatched:
        rest = [d for d in near if d not in used]
        reason = "SUSPECT_MISMATCH" if used and rest else "VALUE_NOT_FOUND"
        return Verdict(UNKNOWN, reason, pairing, used + rest)
    if ambiguous:
        return Verdict(UNKNOWN, "AMBIGUOUS_PAIR", pairing, used)
    return Verdict(PASS, "ALL_MATCHED", pairing, used)


def judge_tip(values, note, tip, objects, dims, opts):
    item, ambiguous = objects.at(tip, opts.leader_factor * note.height)
    if ambiguous:
        return Verdict(UNKNOWN, "AMBIGUOUS_PAIR", "leader")
    if item is None:
        return judge_nearby(values, note, dims, opts, "leader_nearby")
    groups = full_dimensions(item, dims)
    if not groups:
        return judge_nearby(values, note, dims, opts, "leader_nearby")
    all_dims = [d for group in groups for d in group]
    if any(not d.reliable for d in all_dims):
        return Verdict(UNKNOWN, "DIM_UNRELIABLE", "leader", all_dims)
    left, extra = list(values), []
    for group in groups:
        results = [(v, _value_matches(v, group[0], opts)) for v in left]
        if any(r is None for _v, r in results):
            return Verdict(UNKNOWN, "UNIT_UNKNOWN", "leader", all_dims)
        hit = next((v for v, r in results if r), None)
        if hit is None:
            extra.append(group[0])
        else:
            left.remove(hit)
    if not left:
        # Two values describe a cross-section; a third dimension is then simply the length.
        return Verdict(PASS, "ALL_MATCHED", "leader", all_dims)
    if extra:
        # W x H x D covers every side of the object, so a side that is none of them is wrong.
        # W x H does not cover the length: only two dimensioned sides that both differ are wrong.
        wrong = len(values) == 3 or (len(extra) == len(groups) and len(groups) >= 2)
        if wrong:
            return Verdict(MISMATCH, "SIZE_DIFFERS", "leader", all_dims)
        return Verdict(UNKNOWN, "SUSPECT_MISMATCH", "leader", all_dims)
    # The remaining side is not visible in this view: accept it only from one single nearby dimension.
    others = [d for d in dims if d not in all_dims]
    rest = judge_nearby(left, note, others, opts, "leader_nearby")
    if rest.status == PASS:
        return Verdict(PASS, "ALL_MATCHED", "leader_nearby", all_dims + rest.dims)
    reason = rest.reason if rest.reason in ("DIM_UNRELIABLE", "AMBIGUOUS_PAIR") else "VALUE_NOT_FOUND"
    return Verdict(UNKNOWN, reason, "leader_nearby", all_dims)


def check_sizes(space, notes, dims, unit_mm, opts):
    """Findings for every size written in the text of one space."""
    objects, judged = None, []
    for note in notes:
        sizes = parse_sizes(note.text)
        for size in sizes:
            if size.ambiguous:
                verdict = Verdict(UNKNOWN, "AMBIGUOUS_SIZE", "")
            elif space.scaled:
                verdict = Verdict(UNKNOWN, "BLOCK_SCALED", "")
            elif unit_mm is None:
                verdict = Verdict(UNKNOWN, "UNIT_UNKNOWN", "")
            elif note.tips:
                objects = objects or Objects(space)
                verdicts = [judge_tip(size.values, note, tip, objects, dims, opts) for tip in note.tips]
                verdict = verdicts[0]
                if any(v.status != verdict.status for v in verdicts):
                    # Leaders to several objects that disagree: report the first one that is not a pass.
                    verdict = next(v for v in verdicts if v.status != PASS)
                    verdict = Verdict(UNKNOWN, "SUSPECT_MISMATCH" if verdict.status == MISMATCH else verdict.reason,
                                      verdict.pairing, verdict.dims)
                if verdict.status == MISMATCH and len(sizes) > 1:
                    verdict = Verdict(UNKNOWN, "SUSPECT_MISMATCH", verdict.pairing, verdict.dims)
            else:
                verdict = judge_nearby(size.values, note, dims, opts)
            judged.append((note, size, verdict))
    # Paired by distance only: two texts claiming the same dimension cannot both be trusted.
    claims = Counter(id(d) for _n, _s, v in judged if v.status == PASS for d in v.dims)
    findings = []
    for note, size, verdict in judged:
        if verdict.status == PASS and verdict.pairing != "leader" and any(claims[id(d)] > 1 for d in verdict.dims):
            verdict = Verdict(UNKNOWN, "AMBIGUOUS_PAIR", verdict.pairing, verdict.dims)
        shown = [_num(d.measured.shown) if not d.measured.problem else "?" for d in verdict.dims[:10]]
        findings.append(_row(
            "size_text", verdict.status, verdict.reason, space.name, note.entity, text=size.raw,
            expected=" | ".join(shown), actual=" | ".join(f"{_num(v)}{u}" for v, u in size.values),
            tolerance=f"{_num(opts.length_tol_mm)}mm", pairing=verdict.pairing,
            related_handles=" ".join(d.entity.dxf.get("handle") or "" for d in verdict.dims[:10]),
            position=_pos(note.box[0])))
    return findings


# ---------- check c: layers ----------
def layer_names(doc):
    """Layer table plus layers only used by entities, ``{casefolded: name}``."""
    names = {layer.dxf.name.casefold(): layer.dxf.name for layer in doc.layers}
    for block in doc.blocks:
        for e in block:
            for item in (e, *getattr(e, "attribs", ())):
                name = entity_layer(item)
                names.setdefault(name.casefold(), name)
    return {key: canonical_text(name) for key, name in names.items()}


def check_layers(doc, std, std_error=""):
    """``(findings, layer count)``. ``std`` is a ``layerstd.Standard``, or None when it could not be read."""
    names = sorted(layer_names(doc).values())
    if std is None or not std.rules:
        return [_row("layer", UNKNOWN, "LIST_UNREADABLE", expected=std_error or "標準檔沒有任何圖層規則")], len(names)
    findings = []
    # Only names matter here; colours, empty layers etc. stay with the layer-standard check.
    names_only = dataclasses.replace(std, rules=[], settings=dict(
        std.settings, unlisted_layers="off", layer0_entities="off", empty_layers="off"))
    unlisted_off = std.settings["unlisted_layers"] == "off"
    for name in names:
        if "|" in name:
            findings.append(_row("layer", UNKNOWN, "XREF_LAYER", layer=name))
            continue
        info = dict(name=name, layout_count=1, block_count=0)
        bad = layerstd.check_layers([info], names_only)
        system = name.casefold() in layerstd.SYSTEM_LAYERS
        if bad:
            reason = "FORBIDDEN" if any(v["rule"] == "LAYER_FORBIDDEN" for v in bad) else "NAME_RULE"
            findings.append(_row("layer", MISMATCH, reason, layer=name, expected=bad[0]["expected"], actual=name))
        elif not system and not any(rule.matches(name) for rule in std.rules):
            status, reason = (UNKNOWN, "UNLISTED_CHECK_OFF") if unlisted_off else (MISMATCH, "NOT_LISTED")
            findings.append(_row("layer", status, reason, layer=name, actual=name))
    return findings, len(names)


# ---------- one drawing ----------
def worst(statuses, empty=PASS):
    statuses = set(statuses)
    return next((s for s in (MISMATCH, UNKNOWN, PASS) if s in statuses), empty)


def check_doc(doc, std, opts=None, std_error=""):
    """Run all checks on an ezdxf document. Returns ``(summary dict, findings)``."""
    opts = opts or Options()
    unit_mm = drawing_unit_mm(doc, opts)
    spaces, xrefs = collect_spaces(doc)
    findings = [_row("file", UNKNOWN, "XREF_NOT_READ", text=canonical_text(name)) for name in xrefs]
    total = manual = sizes = 0
    for space in spaces:
        unreadable = Counter(e.dxftype() for e in space.entities
                             if e.dxftype() != "ACAD_TABLE"
                             and (isinstance(e, DXFTagStorage) or e.dxftype() in ("ACAD_PROXY_ENTITY", "OLE2FRAME")))
        findings += [_row("file", UNKNOWN, "UNREADABLE_ENTITY", space.name, text=f"{kind} × {count}")
                     for kind, count in sorted(unreadable.items())]
        dims = []
        for dim in space.entities:
            if dim.dxftype() not in DIM_TYPES:
                continue
            total += 1
            measured = measure(dim, space, unit_mm)
            finding = check_dimension(dim, space, measured, opts)
            if finding is not None:
                manual += 1
                findings.append(finding)
            dims.append(dim_info(dim, measured, finding))
        notes, leader_findings = collect_notes(space, doc)
        size_findings = leader_findings + check_sizes(space, notes, dims, unit_mm, opts)
        sizes += len(size_findings)
        findings += size_findings
    layer_findings, layer_total = check_layers(doc, std, std_error)
    findings += layer_findings

    def status(check, count):
        return worst((f["status"] for f in findings if f["check"] == check), PASS if count else NO_ITEMS)

    counts = Counter(f["status"] for f in findings)
    summary = dict(
        dimension=status("dimension", total), size_text=status("size_text", sizes),
        layer=status("layer", layer_total), status=worst(counts),
        mismatches=counts[MISMATCH], unknowns=counts[UNKNOWN], dimensions_total=total,
        dimensions_manual=manual, size_texts=sizes, layers_total=layer_total,
        insunits=doc.header.get("$INSUNITS", 0), error="")
    order = {MISMATCH: 0, UNKNOWN: 1, PASS: 2}
    findings.sort(key=lambda f: (order[f["status"]], f["reason"] != "SUSPECT_MISMATCH"))
    return summary, findings


def _unread(reason, error):
    """Summary and finding of a drawing that could not be checked."""
    summary = dict.fromkeys(SUMMARY_FIELDS, "")
    summary.update(status=UNKNOWN, dimension=UNKNOWN, size_text=UNKNOWN, layer=UNKNOWN,
                   mismatches=0, unknowns=1, error=error)
    return summary, [_row("file", UNKNOWN, reason, text=error)]


# ---------- outputs ----------
def render_html(summaries, details, standard, opts, generated=None):
    esc = html.escape
    generated = generated or datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    css_class = {PASS: "ok", MISMATCH: "error", UNKNOWN: "warning", NO_ITEMS: "meta"}

    def cell(status):
        return f"<td class=\"{css_class[status]}\">{STATUS_TEXT[status]}</td>"

    counts = Counter(s["status"] for s in summaries)
    out = [
        "<!doctype html><html lang=\"zh-Hant\"><head><meta charset=\"utf-8\">",
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">",
        f"<title>出圖前檢查報告</title><style>{layerstd._CSS}</style></head><body><h1>出圖前檢查報告</h1>",
        f"<div class=\"meta\">產生時間：{esc(generated)}　允許圖層清單：{esc(str(standard or '未提供'))}<br>"
        f"容許誤差：長度 {_num(opts.length_tol_mm)} mm、角度 {_num(opts.angle_tol_deg)}°　"
        f"引線 {_num(opts.leader_factor)} 倍字高、搜尋 {_num(opts.search_factor)} 倍字高　"
        f"未設單位時：{esc(opts.assume_unit or '無法判定')}</div><div class=\"cards\">",
        f"<div class=\"card\"><b>{len(summaries)}</b>檔案</div>",
        *(f"<div class=\"card\"><b class=\"{css_class[s]}\">{counts[s]}</b>{STATUS_TEXT[s]}</div>"
          for s in (PASS, MISMATCH, UNKNOWN)),
        "</div><p>「無法判定」不算通過，需要人工確認。</p><h2>各檔摘要</h2><table><tr><th>檔案</th><th>結果</th>"
        "<th>標註文字</th><th>尺寸文字</th><th>圖層名稱</th><th>不一致</th><th>無法判定</th><th>說明</th></tr>",
    ]
    for s in summaries:
        out.append(f"<tr><td>{esc(s['file'])}</td>{cell(s['status'])}" + "".join(cell(s[c]) for c in CHECKS)
                   + f"<td>{s['mismatches']}</td><td>{s['unknowns']}</td><td>{esc(str(s['error']))}</td></tr>")
    out.append("</table><h2>明細</h2>")
    if not details:
        out.append("<p>沒有需要列出的項目。</p>")
    for name in dict.fromkeys(d["file"] for d in details):
        out.append(f"<h3>{esc(name)}</h3><table><tr><th>檢查</th><th>結果</th><th>說明</th><th>位置</th>"
                   "<th>圖層</th><th>Handle</th><th>圖面文字</th><th>量測／允許</th><th>文字數值</th></tr>")
        for d in (d for d in details if d["file"] == name):
            place = " ".join(x for x in (d["layout"], d["position"]) if x)
            cells = (place, d["layer"], d["handle"], d["text"], d["expected"], d["actual"])
            out.append(f"<tr><td>{CHECK_TEXT[d['check']]}</td>{cell(d['status'])}<td>{esc(d['message'])}</td>"
                       + "".join(f"<td>{esc(str(c))}</td>" for c in cells) + "</tr>")
        out.append("</table>")
    out.append("</body></html>")
    return "\n".join(out)


def write_reports(out_dir, summaries, details, standard, opts):
    """Write the three reports; the previous run's reports move to ``history`` first."""
    out_dir = Path(out_dir)
    batch_common.archive_previous(out_dir, REPORT_DIR, (SUMMARY_NAME, DETAILS_NAME, HTML_NAME))
    paths = dict(summary=layerstd.write_csv(out_dir / SUMMARY_NAME, SUMMARY_FIELDS, summaries),
                 details=layerstd.write_csv(out_dir / DETAILS_NAME, DETAIL_FIELDS, details),
                 html=out_dir / HTML_NAME)
    paths["html"].write_text(render_html(summaries, details, standard, opts), encoding="utf-8")
    return {key: str(value) for key, value in paths.items()}


# ---------- batch entry ----------
def _inside(child, parent):
    return child == parent or parent in child.parents


def path_problem(source, output_dir):
    """Reason the input / output pair is refused, or "". Neither may contain the other."""
    if not str(source or "").strip() or not str(output_dir or "").strip():
        return "請指定輸入與輸出資料夾"
    source, output = Path(source), Path(output_dir)
    if not source.exists():
        return f"輸入不存在：{source}"
    if output.exists() and not output.is_dir():
        return f"輸出不是資料夾：{output}"
    src, out = source.resolve(), output.resolve()
    if _inside(src, out) or (source.is_dir() and _inside(out, src)):
        return "輸入與輸出不可相同，也不可互相包含"
    return ""


def _prepare_copies(files, work, stop_event, log):
    """Copy every source into ``work``. Returns ``{source: dict(copy, dxf, sha, error)}``."""
    jobs = {}
    for index, source in enumerate(files):
        job = jobs[source] = dict(copy=work / f"{index:05d}{source.suffix.lower()}", sha="", error="")
        job["dxf"] = job["copy"].with_suffix(".dxf")
        if stop_event is not None and stop_event.is_set():
            job["error"] = "STOPPED"
            continue
        try:
            job["sha"] = copy_hashed(source, job["copy"])
            if sha256(job["copy"]) != job["sha"]:
                job["error"] = "副本與原始檔的 SHA-256 不同"
        except OSError as exc:
            job["error"] = f"無法複製：{exc}"
        if job["error"]:
            log("ERROR", f"{source.name}：{job['error']}")
    return jobs


def _convert_copies(jobs, accore, output_dir, timeout, stop_event):
    """Convert the DWG copies; failures are recorded in each job's ``error``."""
    todo = {str(j["copy"]): j for j in jobs.values() if not j["error"] and j["copy"].suffix == ".dwg"}
    if not todo:
        return
    if not str(accore or "").strip() or not Path(accore).is_file():
        for job in todo.values():
            job["error"] = "找不到 accoreconsole.exe，無法轉換 DWG"
        return
    for job in todo.values():
        job["error"] = "STOPPED"
    records = convert_batch.convert_many(
        [(j["copy"], j["dxf"]) for j in todo.values()], accore, {"output_dir": str(output_dir)},
        timeout=timeout, overwrite=False, stop_event=stop_event)
    for rec in records:
        job = todo.get(rec["source"])
        if job is not None and rec["status"] != "STOPPED":
            job["error"] = "" if rec["status"] == "DXF_VALID" else f"{rec['status']} {rec.get('error', '')}".strip()


def run(source, output_dir, standard="", accore="", *, options=None, recursive=True, timeout=300,
        stop_event=None, progress=None, log=None):
    """Check a drawing or a folder and write the reports to ``output_dir/preflight``."""
    log = log or (lambda level, message: None)
    progress = progress or (lambda index, total, path: None)
    started = time.time()
    result = dict(total=0, passed=0, mismatch=0, unknown=0, stopped=False, fatal="", results=[],
                  details=[], reports={}, elapsed=0.0)
    opts = options or Options()
    try:
        opts.validate()
    except ValueError as exc:
        result["fatal"] = str(exc)
        return result
    result["fatal"] = path_problem(source, output_dir)
    if result["fatal"]:
        return result
    source, output_dir = Path(source), Path(output_dir)
    if source.is_dir():
        files = layerstd.scan_inputs(source, recursive)
    else:
        files = [source] if source.suffix.casefold() in (".dwg", ".dxf") else []
    if not files:
        result["fatal"] = "沒有找到 DWG / DXF"
        return result
    std, std_error = None, "未指定允許圖層清單"
    if str(standard or "").strip():
        try:
            std, std_error = layerstd.load_standard(standard), ""
        except (OSError, ValueError, re.error) as exc:
            std_error = f"允許圖層清單讀取失敗：{exc}"
    if std_error:
        log("WARN", std_error)
    result["total"] = len(files)
    out_dir = output_dir / REPORT_DIR
    work = out_dir / "work" / uuid.uuid4().hex[:12]
    try:
        work.mkdir(parents=True)
    except OSError as exc:
        result["fatal"] = f"輸出資料夾無法寫入：{exc}"
        return result
    try:
        jobs = _prepare_copies(files, work, stop_event, log)
        _convert_copies(jobs, accore, output_dir, timeout, stop_event)
        for index, path in enumerate(files, 1):
            job = jobs[path]
            name = path.relative_to(source).as_posix() if source.is_dir() else path.name
            progress(index, len(files), str(path))
            if job["error"] == "STOPPED" or (stop_event is not None and stop_event.is_set()):
                result["stopped"] = True
                summary, findings = _unread("NOT_CHECKED", "已停止")
            elif job["error"]:
                summary, findings = _unread("FILE_UNREADABLE", job["error"])
            else:
                try:
                    summary, findings = check_doc(ezdxf.readfile(str(job["dxf"])), std, opts, std_error)
                except Exception as exc:  # noqa: BLE001  (one bad drawing must not stop the batch)
                    summary, findings = _unread("FILE_UNREADABLE", f"{type(exc).__name__}: {exc}")
            if job["sha"]:
                try:
                    changed = sha256(path) != job["sha"]
                except OSError:
                    changed = True
                if changed:
                    summary, findings = _unread("SOURCE_CHANGED", "檢查期間原始檔被改變或無法讀取，結果不採用")
            summary.update(file=name, sha256=job["sha"])
            for finding in findings:
                finding["file"] = name
            result["results"].append(summary)
            result["details"] += findings
            result[{PASS: "passed", MISMATCH: "mismatch", UNKNOWN: "unknown"}[summary["status"]]] += 1
            if summary["error"]:
                log_error(output_dir / "logs", f"preflight {path}: {summary['error']}")
            log("OK" if summary["status"] == PASS else "WARN",
                f"{name}：{STATUS_TEXT[summary['status']]}（不一致 {summary['mismatches']}、"
                f"無法判定 {summary['unknowns']}）{summary['error']}")
        result["reports"] = write_reports(out_dir, result["results"], result["details"], standard, opts)
    except OSError as exc:
        result["fatal"] = f"無法寫入檢查結果：{exc}"
    finally:
        shutil.rmtree(work, ignore_errors=True)   # only this run's own copies
        try:
            work.parent.rmdir()   # fails, harmlessly, while another run still uses it
        except OSError:
            pass
    result["elapsed"] = round(time.time() - started, 2)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description="出圖前檢查：標註文字、尺寸文字、圖層名稱（唯讀，只開副本）")
    parser.add_argument("source", help="DWG / DXF 檔案或資料夾")
    parser.add_argument("output_dir")
    parser.add_argument("--standard", default="", help="允許圖層清單（CSV / JSON，格式同圖層標準檔）")
    parser.add_argument("--accore", default="", help="accoreconsole.exe；省略時用 config.json")
    parser.add_argument("--length-tol", type=float, default=Options.length_tol_mm, help="長度容許誤差 mm")
    parser.add_argument("--angle-tol", type=float, default=Options.angle_tol_deg, help="角度容許誤差（度）")
    parser.add_argument("--leader-factor", type=float, default=Options.leader_factor, help="引線箭頭到物件，字高倍數")
    parser.add_argument("--search-factor", type=float, default=Options.search_factor, help="文字到標註，字高倍數")
    parser.add_argument("--assume-unit", default="", choices=sorted(UNIT_MM), help="圖面沒有設定單位時採用")
    parser.add_argument("--no-recursive", action="store_true")
    args = parser.parse_args(argv)
    cfg = load_config()
    result = run(
        args.source, args.output_dir, args.standard, args.accore or cfg.get("accoreconsole", ""),
        options=Options(args.length_tol, args.angle_tol, args.leader_factor, args.search_factor, args.assume_unit),
        recursive=not args.no_recursive, timeout=cfg.get("timeout_seconds", 300),
        log=lambda level, message: print(f"[{level}] {message}"))
    if result["fatal"]:
        print(f"錯誤：{result['fatal']}", file=sys.stderr)
        return 2
    print(f"檔案 {result['total']}　通過 {result['passed']}　不一致 {result['mismatch']}　無法判定 {result['unknown']}")
    print(f"報告：{result['reports']['html']}")
    return 0 if result["passed"] == result["total"] else 1


if __name__ == "__main__":
    sys.exit(main())
