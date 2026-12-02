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
