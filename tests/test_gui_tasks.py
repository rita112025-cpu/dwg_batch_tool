"""Version-table task logic (validate -> run -> render) without tkinter."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import dwg_version  # noqa: E402
import gui_tasks  # noqa: E402
from gui_model import TaskError  # noqa: E402


def test_prepare_versions_builds_params(tmp_path):
    p = gui_tasks.prepare_versions(f"  {tmp_path} ", " out ", True)
    assert p == dict(input_dir=str(tmp_path), output_dir="out", recursive=True)


@pytest.mark.parametrize("src_ok, dst, title", [
    (False, "out", "輸入資料夾不存在"),
    (True, "", "請指定輸出資料夾"),
    (True, "   ", "請指定輸出資料夾"),
])
def test_prepare_versions_rejects_bad_input(tmp_path, src_ok, dst, title):
    src = str(tmp_path) if src_ok else str(tmp_path / "missing")
    with pytest.raises(TaskError) as e:
        gui_tasks.prepare_versions(src, dst, True)
    assert e.value.title == title


def test_prepare_versions_empty_source_message():
    with pytest.raises(TaskError) as e:
        gui_tasks.prepare_versions("", "out", True)
    assert e.value.message == "請選擇輸入資料夾"


def test_run_versions_counts_rows(tmp_path, monkeypatch):
    seen = {}

    def fake(inputs, csv_path, recursive=True):
        seen.update(inputs=inputs, csv=csv_path, recursive=recursive)
        return [dict(status="OK", extension=".dwg"), dict(status="OK", extension=".dwt"),
                dict(status="UNKNOWN_CODE", extension=".dwg"), dict(status="INVALID", extension=".dwg")]

    monkeypatch.setattr(dwg_version, "write_version_csv", fake)
    r = gui_tasks.run_versions(dict(input_dir=str(tmp_path), output_dir=str(tmp_path / "o"), recursive=False))
    assert (r["total"], r["ok"], r["unknown"], r["invalid"], r["dwt"]) == (4, 2, 1, 1, 1)
    assert Path(r["csv"]) == tmp_path / "o" / "csv" / "dwg_versions.csv"
    assert seen["recursive"] is False and seen["inputs"] == [tmp_path]


def test_render_versions_success_and_warning():
    ok = dict(csv="c.csv", total=2, ok=2, unknown=0, invalid=0, dwt=1)
    out = gui_tasks.render_versions(ok)
    assert out.state == "success" and out.verdict == "版本表完成"
    assert "結果：c.csv" in out.body and "已辨識：2" in out.body
    assert out.status_line.startswith("版本表完成：2 檔（DWT 1）")
    assert out.log == ("OK", "DWG/DWT 版本表已輸出：c.csv")
    assert gui_tasks.render_versions(dict(ok, unknown=1)).state == "warning"
    assert gui_tasks.render_versions(dict(ok, invalid=1)).state == "warning"


def test_render_versions_fatal():
    out = gui_tasks.render_versions(dict(fatal="boom"))
    assert (out.state, out.verdict, out.body) == ("failed", "版本表失敗", "錯誤：boom")
    assert out.status_line == "" and out.log is None


# ---------- folder scan ----------
import pipeline  # noqa: E402


def test_prepare_scan_builds_params(tmp_path):
    assert gui_tasks.prepare_scan(f" {tmp_path} ", False) == dict(input_dir=str(tmp_path), recursive=False)


@pytest.mark.parametrize("src", ["", "   ", "missing"])
def test_prepare_scan_rejects_bad_input(tmp_path, src):
    with pytest.raises(TaskError) as e:
        gui_tasks.prepare_scan(str(tmp_path / src) if src == "missing" else src, True)
    assert e.value.title == "輸入資料夾不存在"
    if not src.strip():
        assert e.value.message == "請選擇輸入資料夾"


def test_run_scan_passes_params_to_pipeline(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(pipeline, "scan", lambda path, recursive=True: seen.append((path, recursive)) or dict(dwg=1))
    assert gui_tasks.run_scan(dict(input_dir=str(tmp_path), recursive=False)) == dict(dwg=1)
    assert seen == [(str(tmp_path), False)]


def test_render_scan_success():
    r = dict(dwg=3, dxf=1, size=1024, folders=2, chinese=1, spaces=0, duplicates=0)
    out = gui_tasks.render_scan(r)
    assert (out.state, out.verdict) == ("success", "掃描完成")
    assert out.body == "檔案：4　DWG：3　DXF：1　資料夾：2"
    assert out.status_line == ("找到 DWG：3｜DXF：1｜總容量：1.00 KB｜資料夾：2｜中文檔名：1｜空白路徑：0｜重複檔名：0")
    assert out.log == ("INFO", out.status_line)


def test_render_scan_fatal():
    out = gui_tasks.render_scan(dict(fatal="boom"))
    assert (out.state, out.verdict, out.body) == ("failed", "掃描失敗", "錯誤：boom")
    assert out.status_line == "" and out.log is None


# ---------- failed-files block (shared by every render) ----------
def test_failed_files_block_empty_and_truncated():
    assert gui_tasks.failed_files_block(None) == "" and gui_tasks.failed_files_block([]) == ""
    one = gui_tasks.failed_files_block(["C:/in/bad.dwg: DXF_INVALID timeout after 300s"])
    assert one.startswith("\n\n失敗檔案：\n  - bad.dwg — ")
    many = gui_tasks.failed_files_block([f"f{i}.dwg: FAILED" for i in range(10)])
    assert many.count("\n  - ") == 8 and many.endswith("\n  ... 另有 2 個（見 errors.log）")


# ---------- engineering-data analysis ----------
def test_prepare_analysis_defaults_to_input_dir(tmp_path):
    cfg = dict(input_dir=str(tmp_path), output_dir=str(tmp_path / "o"))
    p = gui_tasks.prepare_analysis(cfg, False, [])
    assert p["inputs"] == [str(tmp_path)] and p["cfg"]["recursive"] is False
    assert "recursive" not in cfg                      # the caller's cfg is not modified


def test_prepare_analysis_uses_chosen_files(tmp_path):
    f = tmp_path / "a.pdf"
    f.write_text("x")
    p = gui_tasks.prepare_analysis(dict(input_dir="nope", output_dir="o"), True, [str(f)])
    assert p["inputs"] == [str(f)]


@pytest.mark.parametrize("input_dir, output_dir, chosen", [
    ("missing-dir", "out", []),          # input folder does not exist
    ("", "out", []),                     # nothing chosen at all
    ("{tmp}", "", []),                   # no output folder
    ("{tmp}", "out", ["missing.pdf"]),   # a chosen file is gone
])
def test_prepare_analysis_rejects_bad_paths(tmp_path, input_dir, output_dir, chosen):
    cfg = dict(input_dir=input_dir.replace("{tmp}", str(tmp_path)), output_dir=output_dir)
    with pytest.raises(TaskError) as e:
        gui_tasks.prepare_analysis(cfg, True, chosen)
    assert e.value.title == "路徑錯誤"


def test_run_analysis_calls_pipeline(monkeypatch):
    seen = {}

    def fake(cfg, opts, log=None, progress=None, stop_event=None):
        seen.update(cfg=cfg, opts=opts, log=log, progress=progress, stop=stop_event)
        return dict(total=1)

    monkeypatch.setattr(pipeline, "run_pipeline", fake)
    log, prog, ev = object(), object(), object()
    assert gui_tasks.run_analysis(dict(cfg={"a": 1}, inputs=["x"]), log, prog, ev) == dict(total=1)
    assert seen == dict(cfg={"a": 1}, opts=dict(multiformat=True, inputs=["x"]), log=log, progress=prog, stop=ev)


def test_render_analysis_states():
    ok = gui_tasks.render_analysis(dict(total=3, ok=3, failed=0, skipped=0, warnings=0))
    assert (ok.state, ok.verdict) == ("success", "全部完成")
    assert ok.body == "檔案：3　成功：3　失敗：0　略過：0　警告：0"
    assert (ok.status_line, ok.log) == (None, None)    # analysis leaves the scan label alone
    part = gui_tasks.render_analysis(dict(total=2, ok=1, failed=1, failed_files=["a.dxf: FAILED"]))
    assert part.state == "warning" and "失敗檔案：" in part.body
    fatal = gui_tasks.render_analysis(dict(fatal="boom"))
    assert fatal.state == "failed" and "錯誤：boom" in fatal.body


# ---------- drawing diff ----------
import dwgdiff  # noqa: E402

_DIFF_OPTS = dict(accore="acc.exe", recursive=True, use_handles=False, include_paper=True, timeout=300)


def _dirs(tmp_path):
    old, new, out = tmp_path / "old", tmp_path / "new", tmp_path / "out"
    old.mkdir()
    new.mkdir()
    return str(old), str(new), str(out)


def test_prepare_diff_builds_params(tmp_path):
    old, new, out = _dirs(tmp_path)
    p = gui_tasks.prepare_diff(f" {old} ", f" {new} ", f" {out} ", " 0.5 ", **_DIFF_OPTS)
    assert p == dict(old=old, new=new, dst=out, tolerance=0.5, **_DIFF_OPTS)


def test_prepare_diff_accepts_files_and_zero_tolerance(tmp_path):
    a, b = tmp_path / "a.dxf", tmp_path / "b.dxf"
    a.write_text("x")
    b.write_text("x")
    assert gui_tasks.prepare_diff(str(a), str(b), str(tmp_path / "o"), "0", **_DIFF_OPTS)["tolerance"] == 0.0


@pytest.mark.parametrize("old, new, out", [("", "n", "o"), ("o", "", "o"), ("o", "n", "  ")])
def test_prepare_diff_requires_all_three_paths(old, new, out):
    with pytest.raises(TaskError) as e:
        gui_tasks.prepare_diff(old, new, out, "0.01", **_DIFF_OPTS)
    assert (e.value.title, e.value.message) == ("路徑錯誤", "請指定舊版、新版與輸出資料夾。")


def test_prepare_diff_rejects_missing_inputs(tmp_path):
    _, new, out = _dirs(tmp_path)
    with pytest.raises(TaskError) as e:
        gui_tasks.prepare_diff(str(tmp_path / "gone"), new, out, "0.01", **_DIFF_OPTS)
    assert e.value.message == "舊版或新版的檔案／資料夾不存在。"


def test_prepare_diff_rejects_output_inside_an_input_folder(tmp_path):
    old, new, _ = _dirs(tmp_path)
    with pytest.raises(TaskError) as e:
        gui_tasks.prepare_diff(old, new, str(Path(old) / "out"), "0.01", **_DIFF_OPTS)
    assert e.value.title == "路徑錯誤" and e.value.message.startswith("舊版：")
    with pytest.raises(TaskError) as e:
        gui_tasks.prepare_diff(old, new, str(Path(new) / "out"), "0.01", **_DIFF_OPTS)
    assert e.value.message.startswith("新版：")


@pytest.mark.parametrize("raw, message", [("abc", "座標容差必須是數字。"), ("", "座標容差必須是數字。"),
                                          ("-0.1", "座標容差不可為負數。")])
def test_prepare_diff_rejects_bad_tolerance(tmp_path, raw, message):
    old, new, out = _dirs(tmp_path)
    with pytest.raises(TaskError) as e:
        gui_tasks.prepare_diff(old, new, out, raw, **_DIFF_OPTS)
    assert (e.value.title, e.value.message) == ("座標容差錯誤", message)


def test_run_diff_forwards_every_parameter(monkeypatch):
    seen = {}
    monkeypatch.setattr(dwgdiff, "run", lambda *a, **k: seen.update(args=a, kwargs=k) or dict(pairs=1))
    params = dict(old="o", new="n", dst="d", tolerance=0.2, **_DIFF_OPTS)
    prog, log, ev = object(), object(), object()
    assert gui_tasks.run_diff(params, log, prog, ev) == dict(pairs=1)
    assert seen["args"] == ("o", "n", "d", "acc.exe")
    assert seen["kwargs"] == dict(tolerance=0.2, recursive=True, use_handles=False, include_paper=True,
                                  timeout=300, stop_event=ev, on_progress=prog, log=log)


def test_render_diff_states():
    done = dict(pairs=3, changed=1, identical=2, skipped=0, failed=0, added=4, removed=1, modified=2)
    ok = gui_tasks.render_diff(done)
    assert ok.state == "success"
    assert ok.body.splitlines()[:2] == ["配對：3　有差異：1　相同：2　只在一邊：0　失敗：0", "新增：4　刪除：1　修改：2"]
    assert ok.body.splitlines()[2] == "結果：dwgdiff/diff_summary.csv、dwgdiff/diff_details.csv"
    assert (ok.status_line, ok.log) == (None, None)
    empty = gui_tasks.render_diff(dict(pairs=0))
    assert (empty.state, empty.verdict) == ("warning", "沒有找到可比對的 DWG / DXF")
    assert gui_tasks.render_diff(dict(pairs=0, stopped=True)).state == "warning"      # stopped, not "empty"
    fatal = gui_tasks.render_diff(dict(pairs=0, fatal="boom"))
    assert fatal.state == "failed" and "錯誤：boom" in fatal.body
    bad = gui_tasks.render_diff(dict(done, failed=1, failed_files=["a.dwg: FAILED"]))
    assert "失敗檔案：" in bad.body


# ---------- shared folder check + layer-standard check ----------
import layerstd  # noqa: E402

SAMPLE_STANDARD = str(Path(__file__).resolve().parent.parent / "samples" / "layer_standard.csv")
_LS_OPTS = dict(accore="acc.exe", recursive=False, overwrite=True, timeout=120)


def test_check_folders_returns_stripped_paths(tmp_path):
    (tmp_path / "in").mkdir()
    assert gui_tasks.check_folders(f" {tmp_path / 'in'} ", f" {tmp_path / 'out'} ") == (
        str(tmp_path / "in"), str(tmp_path / "out"))


@pytest.mark.parametrize("src, dst, message", [
    ("", "o", "請選擇輸入資料夾"), ("x", "", "請指定輸出資料夾"), ("{missing}", "o", "輸入資料夾不存在"),
])
def test_check_folders_reports_the_problem(tmp_path, src, dst, message):
    with pytest.raises(TaskError) as e:
        gui_tasks.check_folders(src.replace("{missing}", str(tmp_path / "gone")), dst)
    assert (e.value.title, e.value.message) == ("路徑錯誤", message)


def test_check_folders_rejects_output_inside_input(tmp_path):
    with pytest.raises(TaskError) as e:
        gui_tasks.check_folders(str(tmp_path), str(tmp_path / "out"))
    assert e.value.title == "路徑錯誤"


def test_prepare_layerstd_builds_params(tmp_path):
    (tmp_path / "in").mkdir()
    p = gui_tasks.prepare_layerstd(str(tmp_path / "in"), str(tmp_path / "out"), f" {SAMPLE_STANDARD} ", **_LS_OPTS)
    assert p == dict(src=str(tmp_path / "in"), dst=str(tmp_path / "out"), standard=SAMPLE_STANDARD, **_LS_OPTS)


def test_prepare_layerstd_checks_folders_before_the_standard_file(tmp_path):
    with pytest.raises(TaskError) as e:                       # both are wrong: the folder error wins
        gui_tasks.prepare_layerstd(str(tmp_path / "gone"), str(tmp_path / "o"), str(tmp_path / "no.csv"), **_LS_OPTS)
    assert e.value.title == "路徑錯誤"


def test_prepare_layerstd_rejects_missing_or_bad_standard(tmp_path):
    (tmp_path / "in").mkdir()
    for bad in (tmp_path / "missing.csv", tmp_path / "bad.json"):
        if bad.suffix == ".json":
            bad.write_text("[1, 2]", encoding="utf-8")        # JSON, but not an object
        with pytest.raises(TaskError) as e:
            gui_tasks.prepare_layerstd(str(tmp_path / "in"), str(tmp_path / "out"), str(bad), **_LS_OPTS)
        assert e.value.title == "圖層標準檔" and e.value.message


def test_run_layerstd_forwards_every_parameter(monkeypatch):
    seen = {}
    monkeypatch.setattr(layerstd, "run", lambda *a, **k: seen.update(args=a, kwargs=k) or dict(dwg=1))
    params = dict(src="s", dst="d", standard="std.csv", **_LS_OPTS)
    prog, log, ev = object(), object(), object()
    assert gui_tasks.run_layerstd(params, log, prog, ev) == dict(dwg=1)
    assert seen["args"] == ("s", "d", "std.csv", "acc.exe")
    assert seen["kwargs"] == dict(recursive=False, overwrite=True, timeout=120, stop_event=ev,
                                  progress=prog, log=log)


def test_render_layerstd_states():
    clean = gui_tasks.render_layerstd(dict(dwg=2, ok=2, failed=0, violations=0, errors=0))
    assert (clean.state, clean.verdict) == ("success", "全部完成")
    assert clean.body.splitlines()[:2] == ["檔案：2　已檢查：2　失敗：0", "違規：0（錯誤 0）"]
    assert clean.body.splitlines()[2] == "報告：layer_check/layer_check_report.html"
    dirty = gui_tasks.render_layerstd(dict(dwg=2, ok=2, violations=3, errors=1))
    assert (dirty.state, dirty.verdict) == ("warning", "檢查完成，有圖層不符合標準")
    empty = gui_tasks.render_layerstd(dict(dwg=0))
    assert (empty.state, empty.verdict) == ("warning", "沒有找到 DWG / DXF")
    assert gui_tasks.render_layerstd(dict(dwg=0, stopped=True)).state == "warning"
    failed = gui_tasks.render_layerstd(dict(dwg=0, fatal="boom"))
    assert failed.state == "failed" and "錯誤：boom" in failed.body
    assert gui_tasks.render_layerstd(dict(dwg=1, ok=0, failed=1, failed_files=["a.dxf: FAILED"])).state == "failed"


# ---------- AutoCAD precondition + Revit proxy graphics ----------
import proxybatch  # noqa: E402

_PG_OPTS = dict(accore="acc.exe", recursive=True, overwrite=False, timeout=300)


def test_require_accore():
    gui_tasks.require_accore(True, "處理 DWG")                  # no error
    with pytest.raises(TaskError) as e:
        gui_tasks.require_accore(False, "處理 DWG")
    assert e.value.title == "無法處理 DWG"
    assert e.value.message == "找不到可用的 accoreconsole；請先完成環境設定並重新檢查。"


def test_prepare_proxygraphics_builds_params(tmp_path):
    (tmp_path / "in").mkdir()
    p = gui_tasks.prepare_proxygraphics(True, str(tmp_path / "in"), str(tmp_path / "out"), **_PG_OPTS)
    assert p == dict(src=str(tmp_path / "in"), dst=str(tmp_path / "out"), **_PG_OPTS)


def test_prepare_proxygraphics_checks_autocad_before_folders(tmp_path):
    with pytest.raises(TaskError) as e:                         # both wrong: the AutoCAD error wins
        gui_tasks.prepare_proxygraphics(False, str(tmp_path / "gone"), "o", **_PG_OPTS)
    assert e.value.title == "無法設定代理圖形"
    with pytest.raises(TaskError) as e:
        gui_tasks.prepare_proxygraphics(True, str(tmp_path / "gone"), "o", **_PG_OPTS)
    assert e.value.title == "路徑錯誤"


def test_run_proxygraphics_forwards_every_parameter(monkeypatch):
    seen = {}
    monkeypatch.setattr(proxybatch, "run", lambda *a, **k: seen.update(args=a, kwargs=k) or dict(dwg=1))
    params = dict(src="s", dst="d", **_PG_OPTS)
    prog, log, ev = object(), object(), object()
    assert gui_tasks.run_proxygraphics(params, log, prog, ev) == dict(dwg=1)
    assert seen["args"] == ("s", "d", "acc.exe")
    assert seen["kwargs"] == dict(recursive=True, overwrite=False, timeout=300, stop_event=ev, progress=prog, log=log)


def test_render_proxygraphics_states():
    ok = gui_tasks.render_proxygraphics(dict(dwg=2, ok=2, failed=0, skipped=0))
    assert (ok.state, ok.verdict) == ("success", "全部完成")
    assert ok.body == "DWG：2　成功：2　失敗：0　略過：0\n結果：logs/proxygraphics_results.csv"
    assert (ok.status_line, ok.log) == (None, None)
    empty = gui_tasks.render_proxygraphics(dict(dwg=0))
    assert (empty.state, empty.verdict) == ("warning", "沒有找到 DWG")
    assert gui_tasks.render_proxygraphics(dict(dwg=0, stopped=True)).state == "warning"
    fatal = gui_tasks.render_proxygraphics(dict(dwg=0, fatal="boom"))
    assert fatal.state == "failed" and "錯誤：boom" in fatal.body
    bad = gui_tasks.render_proxygraphics(dict(dwg=1, ok=0, failed=1, failed_files=["a.dwg: FAILED"]))
    assert bad.state == "failed" and "失敗檔案：" in bad.body
