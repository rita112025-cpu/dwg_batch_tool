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


def archive_previous(logs, stem, extra=()):
    """Move the previous run's records to ``logs/history/<stem>_<time it ended>/``.

    Call it before opening ``<stem>.log``, ``<stem>_results.csv`` and ``<stem>_results.jsonl``
    for writing; ``extra`` names further files or folders of the same task. The fixed names
    then always hold the latest run and nothing is overwritten or deleted. When one record
    cannot be moved (open in Excel), those already moved are put back and OSError is raised,
    so the caller stops before touching any of them. Returns the folder, or None on a first run.
    """
    logs = Path(logs)
    names = [f"{stem}.log", f"{stem}_results.csv", f"{stem}_results.jsonl", *extra]
    present = [name for name in names if (logs / name).exists()]
    if not present:
        return None
    ended = datetime.datetime.fromtimestamp((logs / present[0]).stat().st_mtime)
    base = logs / "history" / f"{stem}_{ended:%Y%m%d_%H%M%S}"
    base.parent.mkdir(parents=True, exist_ok=True)
    folder, number = base, 1
    while True:
        try:
            folder.mkdir()
            break
        except FileExistsError:
            number += 1
            folder = base.with_name(f"{base.name}_{number}")
    moved = []
    try:
        for name in present:
            os.rename(logs / name, folder / name)
            moved.append(name)
    except OSError:
        for name in reversed(moved):
            os.rename(folder / name, logs / name)
        folder.rmdir()
        raise
    return folder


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
