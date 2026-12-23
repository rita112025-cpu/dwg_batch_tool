"""Pre-plot checks on synthetic drawings only: dimension text, written sizes, layer names, source safety."""
import csv
import sys
import threading
from pathlib import Path

import ezdxf
import pytest
from ezdxf.math import Vec2
from ezdxf.render import mleader

import layerstd
import preflight as pf

STD = layerstd.build_standard([dict(kind="wildcard", pattern="A-*"), dict(kind="forbidden", pattern="TEMP*")])


def _doc(units=4):
    doc = ezdxf.new("R2018", setup=True)
    doc.header["$INSUNITS"] = units
    return doc


def _dim(space, p1, p2, text="<>", angle=0, base=None, stored=None, **override):
    base = base or ((p1[0], p1[1] - 40) if angle == 0 else (p1[0] - 40, p1[1]))
    dim = space.add_linear_dim(base=base, p1=p1, p2=p2, angle=angle, text=text,
                               override={"dimlfac": 1, "dimtxt": 10, **override})
    dim.render()
    if stored is not None:
        dim.dimension.dxf.actual_measurement = stored
    return dim.dimension


def _reload(doc, tmp_path):
    path = tmp_path / "reload.dxf"
    doc.saveas(path)
    return ezdxf.readfile(path)


def _check(doc, tmp_path, std=STD, **options):
    return pf.check_doc(_reload(doc, tmp_path), std, pf.Options(**options))


def _rows(findings, check):
    return [(f["status"], f["reason"]) for f in findings if f["check"] == check]


# ---------- a: dimension text ----------
@pytest.mark.parametrize("length, text, status, reason", [
    (400, "450", "MISMATCH", "TEXT_DIFFERS"),
    (400, "400", "PASS", "MANUAL_MATCH"),
    (400.3, "400", "PASS", "MANUAL_MATCH"),
    (400.5, "400", "PASS", "MANUAL_MATCH"),
    (400.6, "400", "MISMATCH", "TEXT_DIFFERS"),
    (400, "40cm", "PASS", "MANUAL_MATCH"),
    (400, "0.45 m", "MISMATCH", "TEXT_DIFFERS"),
    (1200, "1,200", "PASS", "MANUAL_MATCH"),
    (400, "４００", "PASS", "MANUAL_MATCH"),
    (400, r"{\H0.7x;450} TYP", "MISMATCH", "TEXT_DIFFERS"),
    (400, "400 TYP", "PASS", "MANUAL_MATCH"),
    (400, "(400)", "PASS", "MANUAL_MATCH"),
    (400, "%%c400", "PASS", "MANUAL_MATCH"),
    (400, "<> TYP", "PASS", "ANNOTATED_AUTO"),
    (400, "4x<>", "PASS", "ANNOTATED_AUTO"),
    (400, "<> (450)", "UNKNOWN", "NOT_A_PLAIN_VALUE"),
    (400, " ", "UNKNOWN", "TEXT_HIDDEN"),
    (400, "詳圖", "UNKNOWN", "NO_NUMBER"),
    (400, "400 (450)", "UNKNOWN", "NOT_A_PLAIN_VALUE"),
    (400, "4@100=400", "UNKNOWN", "NOT_A_PLAIN_VALUE"),
    (450, "≥400", "UNKNOWN", "NOT_A_PLAIN_VALUE"),
    (450, "400 MIN", "UNKNOWN", "NOT_A_PLAIN_VALUE"),
    (450, "DN400", "UNKNOWN", "NOT_A_PLAIN_VALUE"),
    (450, "400A", "UNKNOWN", "NOT_A_PLAIN_VALUE"),
    (400, "R400", "UNKNOWN", "NOT_A_PLAIN_VALUE"),
])
def test_dimension_text(tmp_path, length, text, status, reason):
    doc = _doc()
    _dim(doc.modelspace(), (0, 0), (length, 0), text)
    summary, findings = _check(doc, tmp_path)
    assert _rows(findings, "dimension") == [(status, reason)]
    assert summary["dimension"] == summary["status"] == status
    assert (summary["dimensions_total"], summary["dimensions_manual"]) == (1, 1)


def test_automatic_text_is_not_a_manual_change(tmp_path):
    doc = _doc()
    _dim(doc.modelspace(), (0, 0), (400, 0))
    _dim(doc.modelspace(), (0, 0), (400, 0), "")
    summary, findings = _check(doc, tmp_path)
    assert not findings and summary["dimension"] == "PASS"
    assert (summary["dimensions_total"], summary["dimensions_manual"]) == (2, 0)


def test_dimlfac_and_stored_measurement(tmp_path):
    doc = _doc()
    msp = doc.modelspace()
    for text, stored in (("400", None), ("450", None), ("400", 40), ("400", 400), ("400", 77)):
        _dim(msp, (0, 0), (40, 0), text, stored=stored, dimlfac=10)
    _summary, findings = _check(doc, tmp_path)
    assert sorted(_rows(findings, "dimension")) == sorted(
        [("PASS", "MANUAL_MATCH")] * 3 + [("MISMATCH", "TEXT_DIFFERS"), ("UNKNOWN", "NOT_MEASURABLE")])


def test_drawing_unit_decides_the_tolerance(tmp_path):
    """0.401 is 1 mm off in metres but nothing in millimetres, so without a unit it is undecided."""
    for units, options, expected in ((6, {}, ("MISMATCH", "TEXT_DIFFERS")), (4, {}, ("PASS", "MANUAL_MATCH")), (0, {}, ("UNKNOWN", "UNIT_UNKNOWN")),
                                     (0, dict(assume_unit="m"), ("MISMATCH", "TEXT_DIFFERS")),
                                     (99, dict(assume_unit="m"), ("UNKNOWN", "UNIT_UNKNOWN"))):
        doc = _doc(units)
        _dim(doc.modelspace(), (0, 0), (0.401, 0), "0.4")
        assert _rows(_check(doc, tmp_path, **options)[1], "dimension") == [expected]
    doc = _doc(0)   # equal or clearly different numbers do not need the unit
    _dim(doc.modelspace(), (0, 0), (400, 0), "400")
    _dim(doc.modelspace(), (0, 0), (400, 0), "450")
    assert sorted(_rows(_check(doc, tmp_path)[1], "dimension")) == [("MISMATCH", "TEXT_DIFFERS"), ("PASS", "MANUAL_MATCH")]


def test_radius_angle_and_ordinate(tmp_path):
    doc = _doc()
    msp = doc.modelspace()
    for text in ("R25", "30", "%%c50"):
        msp.add_radius_dim(center=(0, 0), radius=25, angle=45, text=text, override=dict(dimlfac=1)).render()
    for text in ("90%%d", "80", "270"):
        msp.add_angular_dim_2l(base=(0, 5), line1=((0, 0), (5, 0)), line2=((0, 0), (0, 5)), text=text).render()
    msp.add_ordinate_x_dim(feature_location=(3, 4), offset=(0, 2), text="3").render()
    result = {f["text"]: (f["status"], f["reason"]) for f in _check(doc, tmp_path)[1]}
    assert result["R25"][0] == result["90°"][0] == "PASS"
    assert result["30"][0] == result["80"][0] == "MISMATCH"
    assert result["Ø50"][0] == result["270"][0] == result["3"][0] == "UNKNOWN"


def test_paper_space_and_scaled_block(tmp_path):
    doc = _doc()
    paper = doc.layout("Layout1")
    _dim(paper, (0, 0), (40, 0), "45")               # no stored value: may measure through a viewport
    _dim(paper, (0, 0), (40, 0), "45", stored=40)
    block = doc.blocks.new("PART")
    _dim(block, (0, 0), (100, 0), "999")
    unused = doc.blocks.new("UNUSED")
    _dim(unused, (0, 0), (100, 0), "999")
    outer = doc.blocks.new("OUTER")
    outer.add_blockref("PART", (0, 0))
    doc.modelspace().add_blockref("OUTER", (0, 0), dxfattribs=dict(xscale=2, yscale=2))
    summary, findings = _check(doc, tmp_path)
    rows = {(f["layout"], f["status"], f["reason"]) for f in findings if f["check"] == "dimension"}
    assert rows == {("Layout1", "UNKNOWN", "NOT_MEASURABLE"), ("Layout1", "MISMATCH", "TEXT_DIFFERS"),
                    ("BLOCK:PART", "UNKNOWN", "BLOCK_SCALED")}
    assert summary["dimensions_total"] == 3


# ---------- b: size parsing ----------
@pytest.mark.parametrize("text, values", [
    ("400mm*200mm*150mm", [(400, "mm"), (200, "mm"), (150, "mm")]),
    ("DUCT 400mmx200mm", [(400, "mm"), (200, "mm")]),
    ("400×200×150mm", [(400, "mm"), (200, "mm"), (150, "mm")]),
    ("４００＊２００", [(400, ""), (200, "")]),
    ("40cm X 20cm", [(40, "cm"), (20, "cm")]),
    ("W400xH200", [(400, ""), (200, "")]),
    ("400Wx200H", [(400, ""), (200, "")]),
    ("400(W)x200(H)", [(400, ""), (200, "")]),
    ("盤體 600x800x2100(TYP)", [(600, ""), (800, ""), (2100, "")]),
])
def test_parse_sizes(text, values):
    (size,) = pf.parse_sizes(text)
    assert size.values == values and not size.ambiguous


@pytest.mark.parametrize("text", ["", "3C x 2.5mm²", "3x2.5mm²", "3 x 2.5 mm2", "M12x50", "2x40W", "4x100A",
                                  "3x380V", "TRAY 400", "2026-12-23", "1/100"])
def test_not_a_size(text):
    assert pf.parse_sizes(text) == []


@pytest.mark.parametrize("text", ["3x5", "H300x150x6.5x9", "TRAY400x200", "400x200t", "400x200,300x100", "0x200x100"])
def test_ambiguous_size(text):
    sizes = pf.parse_sizes(text)
    assert sizes and all(s.ambiguous for s in sizes)


# ---------- b: pairing ----------
def _box(msp, width=400, height=200, x=0, y=0, dims=True, **texts):
    msp.add_lwpolyline([(x, y), (x + width, y), (x + width, y + height), (x, y + height)], close=True)
    if dims:
        _dim(msp, (x, y), (x + width, y), texts.get("w", "<>"))
        _dim(msp, (x, y), (x, y + height), texts.get("h", "<>"), angle=90)


def _leader(msp, text, tip=(400, 200), at=(500, 300), linked=True):
    note = msp.add_mtext(text, dxfattribs=dict(insert=at, char_height=10))
    leader = msp.add_leader([tip, (at[0] - 5, at[1] - 5)])
    if linked:
        leader.dxf.annotation_handle = note.dxf.handle
        leader.dxf.annotation_type = 0
    return note


@pytest.mark.parametrize("text, height, side, expected", [
    ("400mm*200mm*150mm", 200, 150, ("PASS", "ALL_MATCHED")),
    ("40cm×20cm×15cm", 200, 150, ("PASS", "ALL_MATCHED")),
    ("200x400x150", 200, 150, ("PASS", "ALL_MATCHED")),
    ("400mm*200mm*150mm", 250, 150, ("MISMATCH", "SIZE_DIFFERS")),
    ("400mm*200mm*150mm", 200, None, ("UNKNOWN", "VALUE_NOT_FOUND")),
    ("400x200", 200, None, ("PASS", "ALL_MATCHED")),
    ("400x200", 3000, None, ("UNKNOWN", "SUSPECT_MISMATCH")),   # the other side may be the length
    ("450x250", 200, None, ("MISMATCH", "SIZE_DIFFERS")),
    ("400x200 / 300x100", 250, None, ("UNKNOWN", "SUSPECT_MISMATCH")),
])
def test_leader_to_an_object(tmp_path, text, height, side, expected):
    doc = _doc()
    msp = doc.modelspace()
    _box(msp, 400, height)
    if side:   # third side, dimensioned in another view next to it
        _dim(msp, (500, 200), (500 + side, 200))
    _leader(msp, text, tip=(400, height))
    summary, findings = _check(doc, tmp_path, search_factor=30)
    assert set(_rows(findings, "size_text")) == {expected}
    assert summary["size_text"] == expected[0]


def test_multileader_text_is_read_and_paired(tmp_path):
    for text, expected in (("400mm*200mm", "PASS"), ("450mm*250mm", "MISMATCH")):
        doc = _doc()
        msp = doc.modelspace()
        _box(msp)
        builder = msp.add_multileader_mtext("Standard")
        builder.set_content(text, char_height=10)
        builder.add_leader_line(mleader.ConnectionSide.left, [Vec2(400, 200)])
        builder.build(insert=Vec2(500, 300))
        (row,) = [f for f in _check(doc, tmp_path)[1] if f["check"] == "size_text"]
        assert (row["status"], row["pairing"], row["text"]) == (expected, "leader", text)


def test_leader_on_a_block_reference(tmp_path):
    doc = _doc()
    msp = doc.modelspace()
    block = doc.blocks.new("PANEL")
    for a, b in (((0, 0), (400, 0)), ((400, 0), (400, 200)), ((400, 200), (0, 200)), ((0, 200), (0, 0))):
        block.add_line(a, b)
    msp.add_blockref("PANEL", (1000, 1000))
    _dim(msp, (1000, 1000), (1400, 1000))
    _dim(msp, (1000, 1000), (1000, 1200), angle=90)
    _leader(msp, "450x250", tip=(1400, 1200), at=(1500, 1300))
    assert _rows(_check(doc, tmp_path)[1], "size_text") == [("MISMATCH", "SIZE_DIFFERS")]


def test_leader_ambiguity_and_missing_text(tmp_path):
    doc = _doc()
    msp = doc.modelspace()
    _box(msp)
    _box(msp, x=400)                                   # shares an edge with the first box
    _leader(msp, "400x200", tip=(400, 100))
    msp.add_leader([(0, 0), (-3000, -3000)])           # nothing written at its end
    assert sorted(_rows(_check(doc, tmp_path)[1], "size_text")) == [
        ("UNKNOWN", "AMBIGUOUS_PAIR"), ("UNKNOWN", "LEADER_NO_TEXT")]


def test_unlinked_leader_uses_the_text_at_its_end(tmp_path):
    doc = _doc()
    _box(doc.modelspace())
    _leader(doc.modelspace(), "450x250", linked=False)
    assert _rows(_check(doc, tmp_path)[1], "size_text") == [("MISMATCH", "SIZE_DIFFERS")]


def test_dimension_that_failed_check_a_is_not_used(tmp_path):
    doc = _doc()
    _box(doc.modelspace(), w="450")
    _leader(doc.modelspace(), "450x200")
    summary, findings = _check(doc, tmp_path)
    assert _rows(findings, "size_text") == [("UNKNOWN", "DIM_UNRELIABLE")]
    assert summary["status"] == "MISMATCH"             # from the dimension itself


@pytest.mark.parametrize("text, extra, expected", [
    ("400x200", False, ("PASS", "ALL_MATCHED")),
    ("400x250", False, ("UNKNOWN", "SUSPECT_MISMATCH")),   # distance alone never proves a mismatch
    ("900x700", False, ("UNKNOWN", "VALUE_NOT_FOUND")),
    ("400x200", True, ("UNKNOWN", "AMBIGUOUS_PAIR")),
])
def test_text_without_leader(tmp_path, text, extra, expected):
    doc = _doc()
    msp = doc.modelspace()
    _box(msp)
    if extra:
        _dim(msp, (0, 300), (400, 300))
    msp.add_text(text, height=10).set_placement((100, 100))
    assert _rows(_check(doc, tmp_path)[1], "size_text") == [expected]


def test_far_text_shared_dimension_and_missing_unit(tmp_path):
    doc = _doc()
    msp = doc.modelspace()
    _box(msp)
    msp.add_text("400x200", height=10).set_placement((5000, 5000))
    assert _rows(_check(doc, tmp_path)[1], "size_text") == [("UNKNOWN", "NO_DIMENSION")]
    msp.add_text("400x200", height=10).set_placement((100, 100))
    msp.add_text("400x200", height=10).set_placement((100, 50))
    assert _rows(_check(doc, tmp_path)[1], "size_text").count(("UNKNOWN", "AMBIGUOUS_PAIR")) == 2
    doc.header["$INSUNITS"] = 0
    assert set(_rows(_check(doc, tmp_path)[1], "size_text")) == {("UNKNOWN", "UNIT_UNKNOWN")}


# ---------- c: layers ----------
def test_layer_names(tmp_path):
    doc = _doc()
    for name in ("A-WALL", "a-door", "B-OTHER", "TEMP1", "XREF1|A-WALL"):
        doc.layers.add(name)
    doc.modelspace().add_line((0, 0), (1, 0), dxfattribs=dict(layer="GHOST"))   # not in the layer table
    summary, findings = _check(doc, tmp_path)
    assert {f["layer"]: (f["status"], f["reason"]) for f in findings} == {
        "B-OTHER": ("MISMATCH", "NOT_LISTED"), "GHOST": ("MISMATCH", "NOT_LISTED"),
        "TEMP1": ("MISMATCH", "FORBIDDEN"), "XREF1|A-WALL": ("UNKNOWN", "XREF_LAYER")}
    assert summary["layer"] == "MISMATCH"


def test_layer_list_settings(tmp_path):
    doc = _doc()
    doc.layers.add("B-OTHER")
    off = layerstd.build_standard([dict(kind="exact", pattern="A")], dict(unlisted_layers="off"))
    assert _rows(_check(doc, tmp_path, off)[1], "layer") == [("UNKNOWN", "UNLISTED_CHECK_OFF")]
    named = layerstd.build_standard([dict(kind="wildcard", pattern="*")], dict(name_regex="A.*"))
    assert _rows(_check(doc, tmp_path, named)[1], "layer") == [("MISMATCH", "NAME_RULE")]
    for std in (None, layerstd.Standard()):
        summary, findings = _check(doc, tmp_path, std)
        assert _rows(findings, "layer") == [("UNKNOWN", "LIST_UNREADABLE")] and summary["status"] == "UNKNOWN"


# ---------- unreadable content ----------
def test_unreadable_content_is_unknown(tmp_path):
    doc = _doc()
    doc.add_xref_def("other.dwg", "OTHER")
    doc.modelspace().add_blockref("OTHER", (0, 0))
    doc.saveas(tmp_path / "x.dxf")
    text = (tmp_path / "x.dxf").read_text(encoding="utf-8")
    proxy = "  0\nAEC_WALL\n  5\nFFF1\n330\n%s\n100\nAcDbEntity\n  8\nB-AEC\n" % doc.modelspace().layout_key
    head, tail = text.split("ENTITIES\n", 1)
    (tmp_path / "x.dxf").write_text(head + "ENTITIES\n" + proxy + tail, encoding="utf-8")
    summary, findings = pf.check_doc(ezdxf.readfile(tmp_path / "x.dxf"), STD)
    assert set(_rows(findings, "file")) == {("UNKNOWN", "XREF_NOT_READ"), ("UNKNOWN", "UNREADABLE_ENTITY")}
    assert summary["status"] == "MISMATCH"
    assert summary["dimension"] == summary["size_text"] == "NO_ITEMS"
    assert "B-AEC" in {f["layer"] for f in findings if f["reason"] == "NOT_LISTED"}


# ---------- run(): sources, copies and reports ----------
def _standard(tmp_path):
    path = tmp_path / "layers.csv"
    path.write_text("kind,pattern\nwildcard,A-*\n", encoding="utf-8")
    return path


def _snapshot(folder):
    return {p.relative_to(folder): (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.rglob("*") if p.is_file()}


def _inputs(tmp_path):
    src = tmp_path / "in"
    (src / "子 資料夾").mkdir(parents=True)
    good, bad = _doc(), _doc()
    good.saveas(src / "good.dxf")
    _dim(bad.modelspace(), (0, 0), (400, 0), "450 &b")
    bad.saveas(src / "子 資料夾" / "bad.dxf")
    (src / "broken.dxf").write_text("not a dxf", encoding="utf-8")
    return src


def test_run_reads_copies_and_writes_reports(tmp_path, monkeypatch):
    src, out = _inputs(tmp_path), tmp_path / "out"
    (src / "plan.dwg").write_bytes(b"AC1032 synthetic")
    before, given = _snapshot(src), []

    def fake_convert(items, accore, cfg, **kw):
        records = []
        for dwg, dxf in items:
            given.append(Path(dwg))
            assert Path(dwg).read_bytes() == b"AC1032 synthetic"
            _doc().saveas(dxf)
            records.append(dict(source=str(dwg), output=str(dxf), status="DXF_VALID", error=""))
        return records

    monkeypatch.setattr(pf.convert_batch, "convert_many", fake_convert)
    result = pf.run(src, out, _standard(tmp_path), sys.executable)
    assert not result["fatal"]
    assert {s["file"]: s["status"] for s in result["results"]} == {
        "good.dxf": "PASS", "plan.dwg": "PASS", "子 資料夾/bad.dxf": "MISMATCH", "broken.dxf": "UNKNOWN"}
    assert (result["passed"], result["mismatch"], result["unknown"]) == (2, 1, 1)
    assert given and all(src not in p.parents for p in given)      # only copies reach the converter
    assert _snapshot(src) == before
    assert not (out / "preflight" / "work").exists()
    with open(result["reports"]["summary"], encoding="utf-8-sig", newline="") as f:
        assert len(list(csv.DictReader(f))) == 4
    page = Path(result["reports"]["html"]).read_text(encoding="utf-8")
    assert "450 &amp;b" in page and "無法判定" in page

    pf.run(src, out, _standard(tmp_path), sys.executable)          # the first reports are kept
    assert len(list((out / "preflight" / "history").glob("*/" + pf.SUMMARY_NAME))) == 1


def test_run_conversion_problems_are_unknown(tmp_path, monkeypatch):
    src = tmp_path / "in"
    src.mkdir()
    (src / "a.dwg").write_bytes(b"AC1032")
    result = pf.run(src, tmp_path / "o1", _standard(tmp_path), "")
    assert result["unknown"] == 1 and "accoreconsole" in result["results"][0]["error"]
    for records in ([], [dict(status="DXF_INVALID", error="corrupt")]):
        monkeypatch.setattr(pf.convert_batch, "convert_many", lambda items, *a, **k: [
            dict(r, source=str(items[0][0])) for r in records])
        result = pf.run(src, tmp_path / "o2", _standard(tmp_path), sys.executable)
        assert (result["passed"], result["unknown"]) == (0, 1)


def test_run_source_changed_during_the_check(tmp_path, monkeypatch):
    src = tmp_path / "in"
    src.mkdir()
    _doc().saveas(src / "a.dxf")
    real = pf.check_doc

    def edit_meanwhile(*args):
        with open(src / "a.dxf", "a", encoding="utf-8") as f:
            f.write("\n")
        return real(*args)

    monkeypatch.setattr(pf, "check_doc", edit_meanwhile)
    result = pf.run(src, tmp_path / "out", _standard(tmp_path))
    assert [d["reason"] for d in result["details"]] == ["SOURCE_CHANGED"] and result["unknown"] == 1


def test_run_refuses_overlapping_folders(tmp_path):
    src = _inputs(tmp_path)
    before = _snapshot(tmp_path)
    for source, output in ((src, src), (src, src / "out"), (src, tmp_path), (src / "good.dxf", src)):
        assert "互相包含" in pf.run(source, output, "")["fatal"]
    assert pf.run(tmp_path / "missing", tmp_path / "o")["fatal"]
    assert pf.run(src, "")["fatal"]
    assert pf.run(src, tmp_path / "o", options=pf.Options(length_tol_mm=-1))["fatal"]
    assert _snapshot(tmp_path) == before


def test_run_without_layer_list_and_stopped(tmp_path):
    src = tmp_path / "in"
    src.mkdir()
    _doc().saveas(src / "a.dxf")
    for standard in ("", tmp_path / "missing.csv"):
        assert pf.run(src, tmp_path / "o", standard)["unknown"] == 1
    stop = threading.Event()
    stop.set()
    result = pf.run(src, tmp_path / "o", _standard(tmp_path), stop_event=stop)
    assert result["stopped"] and result["passed"] == 0 and result["unknown"] == 1


def test_command_line(tmp_path, capsys):
    src = _inputs(tmp_path)
    std = str(_standard(tmp_path))
    assert pf.main([str(src / "good.dxf"), str(tmp_path / "o"), "--standard", std]) == 0
    assert pf.main([str(src), str(tmp_path / "o"), "--standard", std]) == 1
    assert pf.main([str(src), str(src), "--standard", std]) == 2
    assert "不一致 1" in capsys.readouterr().out
