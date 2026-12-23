"""Entity types ezdxf keeps as raw tags (e.g. AEC_WALL) must be counted on their real layer.

All drawings are synthetic DXF files written to tmp_path; no DWG is read or changed.
"""
import csv
import sys
from pathlib import Path

import ezdxf
import pytest
from ezdxf.entities import DXFTagStorage

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import analyze_dxf  # noqa: E402
import dwgdiff  # noqa: E402
import dxfcheck  # noqa: E402
import find_scada  # noqa: E402
import layerstd  # noqa: E402
from dxf_entity import entity_layer  # noqa: E402


def _wall(owner, handle, layer="A-WALL", x=1.0, color=3):
    """AEC_WALL tags. The code 8 in AecDbWall is a decoy: only AcDbEntity holds the layer."""
    tags = [(0, "AEC_WALL"), (5, handle), (330, owner), (100, "AcDbEntity")]
    if layer is not None:
        tags.append((8, layer))
    tags += [(62, color), (100, "AecDbWall"), (8, "DECOY"), (10, x), (20, 0.0), (30, 0.0), (40, 2.5)]
    return "".join(f"{code:>3}\n{value}\n" for code, value in tags)


def _drawing(path, in_block=False, **wall):
    """One LINE on layer 0 plus one AEC_WALL in modelspace (or in block B1)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = ezdxf.new("R2018")
    doc.layers.add("A-WALL")
    doc.modelspace().add_line((0, 0), (1, 1), dxfattribs={"layer": "0"})
    block = doc.blocks.new("B1")
    block.add_line((0, 0), (1, 1), dxfattribs={"layer": "0"})
    owner = block.block_record_handle if in_block else doc.modelspace().layout_key
    doc.saveas(path)
    text = path.read_text(encoding="utf-8")
    if in_block:
        at = text.index("  0\nENDBLK", text.index("  2\nB1\n", text.index("  2\nBLOCKS\n")))
    else:
        at = text.index("  0\nENDSEC", text.index("  2\nENTITIES\n"))
    path.write_text(text[:at] + _wall(owner, "ABCD", **wall) + text[at:], encoding="utf-8")
    return path


def _read_wall(path):
    doc = ezdxf.readfile(path)
    wall = next(e for e in doc.modelspace() if e.dxftype() == "AEC_WALL")
    assert isinstance(wall, DXFTagStorage)  # the case under test
    return doc, wall


def _counts(layers):
    return {i["name"]: (i["layout_count"], i["block_count"]) for i in layers}


@pytest.mark.parametrize("layer, expected", [("A-WALL", "A-WALL"), (None, "0")])
def test_entity_layer(tmp_path, layer, expected):
    doc, wall = _read_wall(_drawing(tmp_path / "a.dxf", layer=layer))
    assert entity_layer(wall) == expected
    line = doc.modelspace().add_line((0, 0), (1, 1), dxfattribs={"layer": "A-WALL"})
    assert entity_layer(line) == "A-WALL"


@pytest.mark.parametrize("in_block, wall_counts", [(False, (1, 0)), (True, (0, 1))])
def test_layerstd_counts_raw_entity(tmp_path, in_block, wall_counts):
    path = _drawing(tmp_path / "a.dxf", in_block=in_block)
    counts = _counts(layerstd.read_layers(ezdxf.readfile(path)))
    assert counts["A-WALL"] == wall_counts and counts["0"] == (1, 1)
    row, details = layerstd.check_file(path, layerstd.Standard())
    assert row["status"] == "OK" and row["entities"] == 3
    assert ("A-WALL", "EMPTY_LAYER") not in {(d["layer"], d["rule"]) for d in details}


def test_layerstd_run_with_raw_entity(tmp_path):
    _drawing(tmp_path / "in" / "a.dxf")
    std = layerstd.write_sample(tmp_path / "std.csv")
    summary = layerstd.run(tmp_path / "in", tmp_path / "out", std)
    assert (summary["ok"], summary["failed"], summary["fatal"]) == (1, 0, "")


def test_layerstd_run_continues_after_a_drawing_that_cannot_be_checked(tmp_path, monkeypatch):
    for name in ("a.dxf", "b.dxf"):
        _drawing(tmp_path / "in" / name)
    std = layerstd.write_sample(tmp_path / "std.csv")
    real, calls = layerstd.check_doc, []

    def fail_first(doc, standard):
        calls.append(doc)
        if len(calls) == 1:
            raise ezdxf.DXFAttributeError("boom")
        return real(doc, standard)

    monkeypatch.setattr(layerstd, "check_doc", fail_first)
    summary = layerstd.run(tmp_path / "in", tmp_path / "out", std)
    assert (summary["ok"], summary["failed"], summary["fatal"]) == (1, 1, "")
    assert "boom" in summary["failed_files"][0]
    with open(summary["reports"]["summary"], encoding="utf-8-sig", newline="") as fh:
        assert [r["status"] for r in csv.DictReader(fh)] == ["FAILED", "OK"]


@pytest.mark.parametrize("in_block", [False, True])
def test_analyze_counts_raw_entity(tmp_path, in_block):
    res, info = analyze_dxf.analyze(_drawing(tmp_path / "a.dxf", in_block=in_block), "a.dxf")
    counts = {row["layer"]: row["entity_count"] for row in res["layers"]}
    assert counts["A-WALL"] == 1 and counts["0"] == 2
    assert res["entity_types"]["AEC_WALL"] == 1 and info["entity_count"] == 3


def test_dxfcheck_counts_raw_entity(tmp_path):
    doc, _wall_entity = _read_wall(_drawing(tmp_path / "a.dxf"))
    assert dxfcheck.count_entities(doc) == {"0": {"LINE": 1}, "A-WALL": {"AEC_WALL": 1}}
    assert dxfcheck.layer_extents(doc, "0") == ((0, 0, 0), (1, 1, 0))
    assert dxfcheck.layer_extents(doc, "A-WALL") is None  # no geometry ezdxf can measure


def test_find_scada_reads_drawing_with_raw_entity(tmp_path):
    doc, _wall_entity = _read_wall(_drawing(tmp_path / "a.dxf"))
    doc.modelspace().add_text("SCADA", dxfattribs={"layer": "A-WALL"})
    hits, _excluded = find_scada.search_doc(doc, "a.dxf", ["SCADA"])
    assert [(h["source_type"], h["layer"]) for h in hits] == [("TEXT", "A-WALL")]


@pytest.mark.parametrize("change, fields", [
    ({}, []),
    ({"x": 1.0004}, []),  # within tolerance
    ({"x": 99.0}, ["geometry"]),
    ({"layer": "0"}, ["layer"]),
    ({"color": 5}, ["properties"]),
])
def test_dwgdiff_compares_raw_entity(tmp_path, change, fields):
    old, new = _drawing(tmp_path / "old.dxf"), _drawing(tmp_path / "new.dxf", **change)
    summary = dwgdiff.run(old, new, tmp_path / "out")
    assert summary["failed"] == 0 and summary["identical"] == (0 if fields else 1)
    changes = dwgdiff.diff_documents(ezdxf.readfile(old), ezdxf.readfile(new))
    assert [c["field"] for c in changes] == fields
    assert all(c["entity_type"] == "AEC_WALL" for c in changes)
