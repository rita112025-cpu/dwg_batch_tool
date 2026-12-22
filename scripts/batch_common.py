"""Per-file helpers shared by the accoreconsole batch runners (layerbatch, textbatch, fontfix_batch)."""
from __future__ import annotations

import datetime
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fontfix  # noqa: E402
from convert_single import publish_dxf  # noqa: E402


def log_line(handle, message):
    """Write one time-stamped line to a batch text log and flush it."""
    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    handle.write(f"{stamp}  {message}\n")
    handle.flush()


def move_to_history(folder, names, history, label):
    """Move the existing ``names`` in ``folder`` to a new ``history/<label>_<time last written>/``.

    All or nothing: when one cannot be moved, those already moved are put back and OSError is
    raised. Returns the new folder, or None when none of ``names`` exists.
    """
    folder, history = Path(folder), Path(history)
    present = [name for name in names if (folder / name).exists()]
    if not present:
        return None
    written = datetime.datetime.fromtimestamp((folder / present[0]).stat().st_mtime)
    base = history / f"{label}_{written:%Y%m%d_%H%M%S}"
    history.mkdir(parents=True, exist_ok=True)
    target, number = base, 1
    while True:
        try:
            target.mkdir()
            break
        except FileExistsError:
            number += 1
            target = base.with_name(f"{base.name}_{number}")
    moved = []
    try:
        for name in present:
            os.rename(folder / name, target / name)
            moved.append(name)
    except OSError:
        for name in reversed(moved):
            os.rename(target / name, folder / name)
        target.rmdir()
        raise
    return target


def archive_previous(logs, stem, extra=()):
    """Move the previous run's records to ``logs/history/<stem>_<time it ended>/``.

    Call it before opening ``<stem>.log``, ``<stem>_results.csv`` and ``<stem>_results.jsonl``
    for writing; ``extra`` names further files or folders of the same task. The fixed names
    then always hold the latest run and nothing is overwritten or deleted. A record that is
    open in Excel raises OSError, so the caller stops before touching any of them.
    Returns the folder, or None on a first run.
    """
    logs = Path(logs)
    names = [f"{stem}.log", f"{stem}_results.csv", f"{stem}_results.jsonl", *extra]
    return move_to_history(logs, names, logs / "history", stem)


def publish_dwg(job):
    """Move ``job["produced"]`` to ``job["dest"]``. Returns ``(ok, error)``."""
    produced = job["produced"]
    if not produced.exists() or produced.stat().st_size < 6 or not fontfix.is_dwg_file(produced):
        time.sleep(0.3)
    if not produced.exists() or produced.stat().st_size < 6:
        return False, "沒有產生 DWG"
    if not fontfix.is_dwg_file(produced):
        return False, "輸出不是 DWG（檔頭不是 ACxxxx）"
    job["dest"].parent.mkdir(parents=True, exist_ok=True)
    last = "輸出檔案仍被 AutoCAD 鎖定"
    for _ in range(40):
        try:
            publish_dxf(produced, job["dest"])
            break
        except PermissionError:
            time.sleep(0.25)
    else:
        return False, last
    if not fontfix.is_dwg_file(job["dest"]):
        return False, "搬移後的檔案不是 DWG"
    return True, ""
