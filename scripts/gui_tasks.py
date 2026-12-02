"""GUI task flows without tkinter: validate inputs -> run -> render a result.

Each flow is plain functions so it can be tested anywhere. app.py keeps the widgets: it reads
the current values, calls these, then shows ``Rendered`` (banner, status line, log entry).
"""
from collections import namedtuple
from pathlib import Path

import dwg_version
from gui_model import TaskError

# state/verdict/body feed the result banner; status_line is the scan-label text ("" = clear it);
# log is (level, message) or None.
Rendered = namedtuple("Rendered", "state verdict body status_line log")


# ---------- DWG / DWT version table ----------
def prepare_versions(src, dst, recursive):
    """Validate the version-table inputs and build the run parameters, or raise TaskError."""
    src, dst = (src or "").strip(), (dst or "").strip()
    if not src or not Path(src).is_dir():  # Path("").is_dir() is True (it means "."), so test empty first
        raise TaskError("輸入資料夾不存在", src or "請選擇輸入資料夾")
    if not dst:
        raise TaskError("請指定輸出資料夾", "")
    return dict(input_dir=src, output_dir=dst, recursive=recursive)


def run_versions(params):
    """Write csv/dwg_versions.csv and count the outcomes. Runs on the worker thread."""
    csv_path = Path(params["output_dir"]) / "csv" / "dwg_versions.csv"
    rows = dwg_version.write_version_csv(
        [Path(params["input_dir"])], csv_path, recursive=params["recursive"])
    ok = sum(row["status"] == "OK" for row in rows)
    unknown = sum(row["status"] == "UNKNOWN_CODE" for row in rows)
    return dict(csv=str(csv_path), total=len(rows), ok=ok, unknown=unknown,
                invalid=len(rows) - ok - unknown,
                dwt=sum(row["extension"] == ".dwt" for row in rows))


def render_versions(result):
    if result.get("fatal"):
        return Rendered("failed", "版本表失敗", f"錯誤：{result['fatal']}", "", None)
    status_line = (
        f"版本表完成：{result['total']} 檔（DWT {result['dwt']}）｜已辨識：{result['ok']}｜"
        f"未知代碼：{result['unknown']}｜異常：{result['invalid']}")
    state = "warning" if result["unknown"] or result["invalid"] else "success"
    body = (f"檔案：{result['total']}　已辨識：{result['ok']}　未知代碼：{result['unknown']}　"
            f"異常：{result['invalid']}　DWT：{result['dwt']}\n結果：{result['csv']}")
    return Rendered(state, "版本表完成", body, status_line,
                    ("OK", f"DWG/DWT 版本表已輸出：{result['csv']}"))
