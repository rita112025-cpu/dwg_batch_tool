"""GUI task flows without tkinter: validate inputs -> run -> render a result.

Each flow is plain functions so it can be tested anywhere. app.py keeps the widgets: it reads
the current values, calls these, then shows ``Rendered`` (banner, status line, log entry).
"""
import re
from collections import namedtuple
from pathlib import Path

import dwg_version
import dwgdiff
import fontfix
import layerstd
import pipeline
import proxybatch
from gui_model import TaskError, classify_outcome, friendly_failure

# state/verdict/body feed the result banner; status_line is the scan-label text ("" = clear it,
# None = leave it alone); log is (level, message) or None.
Rendered = namedtuple("Rendered", "state verdict body status_line log")


def failed_files_block(items):
    """The "失敗檔案" section appended to a result body (first 8, friendly text), or ""."""
    items = list(items or [])
    if not items:
        return ""
    shown = "\n".join(f"  - {friendly_failure(item)}" for item in items[:8])
    if len(items) > 8:
        shown += f"\n  ... 另有 {len(items) - 8} 個（見 errors.log）"
    return f"\n\n失敗檔案：\n{shown}"


def _require_input_dir(src):
    """Strip and check the input folder. Path("").is_dir() is True (it means "."), so test empty first."""
    src = (src or "").strip()
    if not src or not Path(src).is_dir():
        raise TaskError("輸入資料夾不存在", src or "請選擇輸入資料夾")
    return src


# ---------- folder scan ----------
def prepare_scan(src, recursive):
    return dict(input_dir=_require_input_dir(src), recursive=recursive)


def run_scan(params):
    return pipeline.scan(params["input_dir"], params["recursive"])


def render_scan(result):
    if result.get("fatal"):
        return Rendered("failed", "掃描失敗", f"錯誤：{result['fatal']}", "", None)
    status_line = (
        f"找到 DWG：{result['dwg']}｜DXF：{result['dxf']}｜總容量：{pipeline.fmt_size(result['size'])}｜"
        f"資料夾：{result['folders']}｜中文檔名：{result['chinese']}｜空白路徑：{result['spaces']}｜"
        f"重複檔名：{result['duplicates']}")
    total = result["dwg"] + result["dxf"]
    body = f"檔案：{total}　DWG：{result['dwg']}　DXF：{result['dxf']}　資料夾：{result['folders']}"
    return Rendered("success", "掃描完成", body, status_line, ("INFO", status_line))


# ---------- DWG / DWT version table ----------
def prepare_versions(src, dst, recursive):
    """Validate the version-table inputs and build the run parameters, or raise TaskError."""
    src, dst = _require_input_dir(src), (dst or "").strip()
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


# ---------- engineering-data analysis ----------
def prepare_analysis(cfg, recursive, chosen_inputs):
    """``cfg`` is the GUI's current config; ``chosen_inputs`` the files picked by hand (may be empty,
    then the input folder is used). Returns run parameters or raises TaskError."""
    cfg = dict(cfg, recursive=recursive)
    inputs = list(chosen_inputs) or [cfg["input_dir"]]
    if not cfg["output_dir"] or any(not p or not Path(p).exists() for p in inputs):
        raise TaskError("路徑錯誤", "請選擇存在的輸入檔案／資料夾，並指定輸出資料夾。")
    return dict(cfg=cfg, inputs=inputs)


def run_analysis(params, log, progress, stop_event):
    return pipeline.run_pipeline(params["cfg"], dict(multiformat=True, inputs=params["inputs"]),
                                 log=log, progress=progress, stop_event=stop_event)


def render_analysis(result):
    state, verdict = classify_outcome(result)
    lines = [
        f"檔案：{result.get('total', 0)}　成功：{result.get('ok', 0)}　"
        f"失敗：{result.get('failed', 0)}　略過：{result.get('skipped', 0)}　"
        f"警告：{result.get('warnings', 0)}",
    ]
    if result.get("partial_dir"):
        lines.append(f"先前的報表與 project.db 未變更；這次的部分結果：{result['partial_dir']}")
    if result.get("fatal"):
        lines.append(f"錯誤：{result['fatal']}")
    return Rendered(state, verdict, "\n".join(lines) + failed_files_block(result.get("failed_files")), None, None)


# ---------- drawing diff ----------
def prepare_diff(old, new, dst, tolerance_text, *, accore, recursive, use_handles, include_paper, timeout):
    """Validate the diff inputs (all raw widget text) and build the run parameters, or raise TaskError."""
    old, new, dst = (old or "").strip(), (new or "").strip(), (dst or "").strip()
    if not old or not new or not dst:
        raise TaskError("路徑錯誤", "請指定舊版、新版與輸出資料夾。")
    if not Path(old).exists() or not Path(new).exists():
        raise TaskError("路徑錯誤", "舊版或新版的檔案／資料夾不存在。")
    # dwgdiff writes converted DXFs under the output folder; inside an input tree a later
    # run would scan them as inputs.
    for label, path in (("舊版", old), ("新版", new)):
        if Path(path).is_dir():
            problem = fontfix.directory_problem(path, dst)
            if problem:
                raise TaskError("路徑錯誤", f"{label}：{problem}")
    try:
        tolerance = float((tolerance_text or "").strip())
    except ValueError:
        raise TaskError("座標容差錯誤", "座標容差必須是數字。") from None
    if tolerance < 0:
        raise TaskError("座標容差錯誤", "座標容差不可為負數。")
    return dict(old=old, new=new, dst=dst, accore=accore, tolerance=tolerance, recursive=recursive,
                use_handles=use_handles, include_paper=include_paper, timeout=timeout)


def run_diff(params, log, progress, stop_event):
    return dwgdiff.run(
        params["old"], params["new"], params["dst"], params["accore"], tolerance=params["tolerance"],
        recursive=params["recursive"], use_handles=params["use_handles"],
        include_paper=params["include_paper"], timeout=params["timeout"],
        stop_event=stop_event, on_progress=progress, log=log,
    )


def render_diff(result):
    if result.get("pairs", 0) == 0 and not result.get("fatal") and not result.get("stopped"):
        state, verdict = "warning", "沒有找到可比對的 DWG / DXF"
    else:
        state, verdict = classify_outcome(result)
    lines = [
        f"配對：{result.get('pairs', 0)}　有差異：{result.get('changed', 0)}　"
        f"相同：{result.get('identical', 0)}　只在一邊：{result.get('skipped', 0)}　"
        f"失敗：{result.get('failed', 0)}",
        f"新增：{result.get('added', 0)}　刪除：{result.get('removed', 0)}　修改：{result.get('modified', 0)}",
        "結果：dwgdiff/diff_summary.csv、dwgdiff/diff_details.csv",
    ]
    if result.get("fatal"):
        lines.append(f"錯誤：{result['fatal']}")
    return Rendered(state, verdict, "\n".join(lines) + failed_files_block(result.get("failed_files")), None, None)


# ---------- shared folder check (tasks that read a folder and write a copy elsewhere) ----------
def check_folders(src, dst):
    """Strip and validate an input/output folder pair, or raise TaskError."""
    src, dst = (src or "").strip(), (dst or "").strip()
    problem = fontfix.directory_problem(src, dst)
    if problem:
        raise TaskError("路徑錯誤", problem)
    return src, dst


# ---------- layer-standard check ----------
def prepare_layerstd(src, dst, standard, *, accore, recursive, overwrite, timeout):
    """Folders are checked first, then the standard file is loaded once to validate it."""
    src, dst = check_folders(src, dst)
    standard = (standard or "").strip()
    try:
        layerstd.load_standard(standard)
    except (OSError, ValueError, re.error) as exc:
        raise TaskError("圖層標準檔", str(exc)) from None
    return dict(src=src, dst=dst, standard=standard, accore=accore, recursive=recursive,
                overwrite=overwrite, timeout=timeout)


def run_layerstd(params, log, progress, stop_event):
    return layerstd.run(
        params["src"], params["dst"], params["standard"], params["accore"],
        recursive=params["recursive"], overwrite=params["overwrite"], timeout=params["timeout"],
        stop_event=stop_event, progress=progress, log=log,
    )


def render_layerstd(result):
    if result.get("dwg", 0) == 0 and not result.get("fatal") and not result.get("stopped"):
        state, verdict = "warning", "沒有找到 DWG / DXF"
    else:
        state, verdict = classify_outcome(result)
        if state == "success" and result.get("violations"):
            state, verdict = "warning", "檢查完成，有圖層不符合標準"
    lines = [
        f"檔案：{result.get('dwg', 0)}　已檢查：{result.get('ok', 0)}　失敗：{result.get('failed', 0)}",
        f"違規：{result.get('violations', 0)}（錯誤 {result.get('errors', 0)}）",
        "報告：layer_check/layer_check_report.html",
    ]
    if result.get("fatal"):
        lines.append(f"錯誤：{result['fatal']}")
    return Rendered(state, verdict, "\n".join(lines) + failed_files_block(result.get("failed_files")), None, None)


# ---------- AutoCAD precondition (tasks that drive accoreconsole) ----------
def require_accore(env_ok, action):
    if not env_ok:
        raise TaskError(f"無法{action}", "找不到可用的 accoreconsole；請先完成環境設定並重新檢查。")


# ---------- Revit proxy graphics ----------
def prepare_proxygraphics(env_ok, src, dst, *, accore, recursive, overwrite, timeout):
    """AutoCAD must be available first; then the folders are checked."""
    require_accore(env_ok, "設定代理圖形")
    src, dst = check_folders(src, dst)
    return dict(src=src, dst=dst, accore=accore, recursive=recursive, overwrite=overwrite, timeout=timeout)


def run_proxygraphics(params, log, progress, stop_event):
    return proxybatch.run(
        params["src"], params["dst"], params["accore"], recursive=params["recursive"],
        overwrite=params["overwrite"], timeout=params["timeout"],
        stop_event=stop_event, progress=progress, log=log,
    )


def render_proxygraphics(result):
    if result.get("dwg", 0) == 0 and not result.get("fatal") and not result.get("stopped"):
        state, verdict = "warning", "沒有找到 DWG"
    else:
        state, verdict = classify_outcome(result)
    lines = [
        f"DWG：{result.get('dwg', 0)}　成功：{result.get('ok', 0)}　"
        f"失敗：{result.get('failed', 0)}　略過：{result.get('skipped', 0)}",
        "結果：logs/proxygraphics_results.csv",
    ]
    if result.get("fatal"):
        lines.append(f"錯誤：{result['fatal']}")
    return Rendered(state, verdict, "\n".join(lines) + failed_files_block(result.get("failed_files")), None, None)
