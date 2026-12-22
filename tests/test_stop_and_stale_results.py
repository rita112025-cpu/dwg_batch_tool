"""Stopped runs keep their records and earlier results; checks never use a DXF of an older DWG."""
import csv
import json
import os
import sqlite3
import sys
import threading
from pathlib import Path

import ezdxf
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import analyze_excel  # noqa: E402
import convert_batch  # noqa: E402
import convert_single  # noqa: E402
import fontfix_batch  # noqa: E402
import gui_tasks  # noqa: E402
import layerstd  # noqa: E402
import pipeline  # noqa: E402

FAKE = ROOT / "tests" / "fake_accoreconsole.py"
STANDARD = ROOT / "samples" / "layer_standard.csv"
HEADER = b"AC1032" + b"\x00" * 32


def _dwg(path, extra=b""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(HEADER + extra)
    return path


# ---------- layer check: DXF reuse ----------
@pytest.fixture
def layer_check(tmp_path, monkeypatch):
    """Run the check on one DWG; the fake conversion names a layer after the DWG content."""
    dwg = _dwg(tmp_path / "in" / "圖 a.dwg", b"BAD_ONE")
    converted = []
    status = {"value": "DXF_VALID"}

    def fake_convert(items, accore, cfg, overwrite=False, **kwargs):
        records = []
        for source, dxf in items:
            converted.append(source.name)
            if status["value"] == "DXF_VALID":
                assert overwrite or not dxf.exists()
                dxf.parent.mkdir(parents=True, exist_ok=True)
                doc = ezdxf.new()
                doc.layers.add(source.read_bytes()[len(HEADER):].decode())
                doc.saveas(dxf)
            records.append(dict(source=str(source), status=status["value"], error=""))
        return records

    monkeypatch.setattr(convert_batch, "convert_many", fake_convert)

    def run(**kwargs):
        converted.clear()
        result = layerstd.run(dwg.parent, tmp_path / "out", STANDARD, sys.executable, **kwargs)
        details = (tmp_path / "out" / "layer_check" / "layer_check_details.csv").read_text(encoding="utf-8-sig")
        return result, list(converted), details

    run.dwg, run.status, run.out = dwg, status, tmp_path / "out" / "layer_check"
    return run


def test_layer_check_reuses_the_dxf_of_an_unchanged_dwg(layer_check):
    assert layer_check()[1] == ["圖 a.dwg"]
    result, converted, details = layer_check()
    assert converted == [] and result["ok"] == 1 and "BAD_ONE" in details
    assert layer_check(overwrite=True)[1] == ["圖 a.dwg"]


def test_layer_check_reconverts_a_changed_dwg_even_with_an_older_timestamp(layer_check):
    layer_check()
    _dwg(layer_check.dwg, b"BAD_TWO")
    os.utime(layer_check.dwg, (1_000_000_000, 1_000_000_000))    # e.g. restored from a backup
    _result, converted, details = layer_check()
    assert converted == ["圖 a.dwg"]
    assert "BAD_TWO" in details and "BAD_ONE" not in details


def test_layer_check_does_not_trust_a_dxf_of_unknown_origin(layer_check):
    layer_check()
    (layer_check.out / layerstd.SOURCES_FILE).write_text("{broken", encoding="utf-8")
    assert layer_check()[1] == ["圖 a.dwg"]


def test_layer_check_failed_reconvert_is_reported_and_retried(layer_check):
    layer_check()
    _dwg(layer_check.dwg, b"BAD_TWO")
    layer_check.status["value"] = "DXF_INVALID"
    result, _converted, details = layer_check()
    assert result["failed"] == 1 and "BAD_ONE" not in details
    _dwg(layer_check.dwg, b"BAD_ONE")                            # back to the first content
    layer_check.status["value"] = "DXF_VALID"
    assert layer_check()[1] == ["圖 a.dwg"]


# ---------- BOQ comparison ----------
def _boq(path, rows, header="項次,品名,規格,單位,數量,單價"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join([header, *rows]) + "\n", encoding="utf-8")
    return path


@pytest.mark.parametrize("old, new, expected", [
    ("1,電纜,A,m,100,5", "1,電纜,A,km,100,5", "UNIT_CHANGED"),
    ("1,電纜,A,m,100,5", "1,電纜,B,m,100,5", "SPECIFICATION_CHANGED"),
    ("1,安裝,,式,1式,5", "1,安裝,,式,3式,5", "QUANTITY_CHANGED"),
    ("1,安裝,,式,1,5元", "1,安裝,,式,1,6元", "PRICE_CHANGED"),
    ("1,安裝,,式,2,5", "1,安裝,,式,2組,5", "QUANTITY_CHANGED"),
    ('1,電纜,A,m,"1,200",5', "1,電纜,A, m ,1200.0,5", "UNCHANGED"),
])
def test_boq_compare_sees_unit_spec_and_text_quantities(tmp_path, engineering_cfg, old, new, expected):
    out = tmp_path / "out"
    a, b = _boq(tmp_path / "old.csv", [old]), _boq(tmp_path / "new.csv", [new])
    pipeline.run_multiformat(dict(engineering_cfg, output_dir=str(out)), [b], compare=a)
    with (out / "excel" / "boq_compare.csv").open(encoding="utf-8-sig") as handle:
        assert [row["result"] for row in csv.DictReader(handle)] == [expected]


def test_boq_keeps_the_text_of_a_non_numeric_quantity(tmp_path, data_store, engineering_cfg):
    path = _boq(tmp_path / "boq.csv", ["1,安裝,,式,1式,5", "2,電纜,,m,7,5"])
    analyze_excel.parse(path, data_store, engineering_cfg)
    text, plain = data_store.rows("boq_items")
    assert (text["quantity"], text["quantity_text"]) == ("", "1式")
    assert "1式" in json.loads(text["parse_warnings_json"])[0]
    assert (plain["quantity"], plain["quantity_text"], json.loads(plain["parse_warnings_json"])) == (7, "7", [])


# ---------- stop keeps the records of skipped / unreadable files ----------
def test_convert_many_stop_keeps_precheck_records_and_removes_the_partial_dxf(tmp_path, monkeypatch):
    src, out = tmp_path / "in", tmp_path / "out"
    busy, done = _dwg(src / "a.dwg"), _dwg(src / "c.dwg")
    (out / "dxf").mkdir(parents=True)
    (out / "dxf" / "c.dxf").write_text("existing")
    partial = []

    def stopped_launch(jobs, *args):
        jobs[0]["tmp_path"].write_text("partial")
        partial.append(jobs[0]["tmp_path"])
        return 0, True, "", None

    monkeypatch.setattr(convert_batch, "_run_launch", stopped_launch)
    seen = []
    results = convert_batch.convert_many(
        [(busy, out / "dxf" / "a.dxf"), (src / "missing.dwg", out / "dxf" / "m.dxf"), (done, out / "dxf" / "c.dxf")],
        FAKE, {"output_dir": str(out)}, on_result=lambda rec: seen.append(rec["status"]))
    assert [(Path(r["source"]).name, r["status"]) for r in results] == [
        ("missing.dwg", "ERROR"), ("c.dwg", "SKIPPED_EXISTS"), ("a.dwg", "STOPPED")]
    assert seen == ["ERROR", "SKIPPED_EXISTS"]
    assert "missing.dwg" in (out / "logs" / "errors.log").read_text(encoding="utf-8")
    assert partial and not partial[0].exists()


def test_fontfix_stop_keeps_skipped_and_unreadable_files(tmp_path, monkeypatch):
    src, out = tmp_path / "in", tmp_path / "out"
    for name in ("a.dwg", "b.dwg", "locked.dwg"):
        _dwg(src / name)
    _dwg(out / "b.dwg")
    copy = fontfix_batch._copy_bytes

    def copy_or_fail(source, dest):
        if Path(source).name == "locked.dwg":
            raise PermissionError("locked")
        return copy(source, dest)

    monkeypatch.setattr(fontfix_batch, "_copy_bytes", copy_or_fail)
    monkeypatch.setattr(fontfix_batch.accore_launch, "run_launch", lambda *args: (0, True, "", ""))
    summary = fontfix_batch.run(src, out, FAKE)
    assert {Path(r["file"]).name: r["status"] for r in summary["results"]} == {
        "a.dwg": "STOPPED", "b.dwg": "SKIPPED", "locked.dwg": "FAILED"}
    assert summary["stopped"] and summary["failed"] == 1 and summary["skipped"] == 1
    with (out / "logs" / "fontfix_results.csv").open(encoding="utf-8-sig") as handle:
        assert len(list(csv.DictReader(handle))) == 3


# ---------- a stopped analysis keeps the earlier reports ----------
def _parsed(db):
    with sqlite3.connect(db) as con:
        return con.execute("SELECT status, count(*) FROM project_files GROUP BY status ORDER BY status").fetchall()


def _reports(out):
    return {p.relative_to(out): p.read_bytes() for p in out.rglob("*")
            if p.is_file() and not p.relative_to(out).parts[0].startswith(("stopped_", "logs"))}


def test_stopped_analysis_leaves_the_previous_result_alone(tmp_path, engineering_cfg):
    out = tmp_path / "out"
    for index in range(3):
        _boq(tmp_path / "in" / f"{index}.csv", ["1,電纜,A,m,1,5"])
    cfg = dict(engineering_cfg, output_dir=str(out))
    pipeline.run_multiformat(cfg, [tmp_path / "in"])
    before = _reports(out)
    for _ in range(2):                                           # same second: folders must not collide
        stop = threading.Event()
        summary = pipeline.run_multiformat(cfg, [tmp_path / "in"], stop_event=stop,
                                           progress=lambda *args: stop.set())
        assert summary["stopped"] and summary["exit_code"] == 1
        partial = Path(summary["partial_dir"])
        assert _parsed(partial / "database" / "project.db") == [("OK", 1)]
        assert (partial / "excel" / "boq_items.csv").is_file()
        assert summary["partial_dir"] in gui_tasks.render_analysis(summary).body
    assert _reports(out) == before
    assert len(list(out.glob("stopped_*"))) == 2
    assert not list(out.glob(".publish_*"))


def test_first_analysis_stopped_still_writes_to_the_output_folder(tmp_path, engineering_cfg):
    out = tmp_path / "out"
    for index in range(2):
        _boq(tmp_path / "in" / f"{index}.csv", ["1,電纜,A,m,1,5"])
    stop = threading.Event()
    summary = pipeline.run_multiformat(dict(engineering_cfg, output_dir=str(out)), [tmp_path / "in"],
                                       stop_event=stop, progress=lambda *args: stop.set())
    assert summary["stopped"] and "partial_dir" not in summary
    assert _parsed(out / "database" / "project.db") == [("OK", 1)]


def test_stop_during_the_last_dwg_conversion_is_not_a_failure(tmp_path, engineering_cfg, monkeypatch):
    out = tmp_path / "out"
    source = _boq(tmp_path / "in" / "a.csv", ["1,電纜,A,m,1,5"])
    cfg = dict(engineering_cfg, output_dir=str(out), accoreconsole="x")
    pipeline.run_multiformat(cfg, [source])
    before = _reports(out)
    _dwg(tmp_path / "in" / "b.dwg")
    monkeypatch.setattr(convert_single, "convert", lambda *args, **kwargs: dict(status="STOPPED", error="stopped by user"))
    summary = pipeline.run_multiformat(cfg, [tmp_path / "in"], stop_event=threading.Event())
    assert summary["stopped"] and summary["failed"] == 0 and summary["failed_files"] == []
    assert _parsed(Path(summary["partial_dir"]) / "database" / "project.db") == [("OK", 1), ("STOPPED", 1)]
    assert _reports(out) == before
