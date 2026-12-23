"""Convert many DWGs with few accoreconsole processes (one console window per COPY_BATCH_FILES drawings).

Original DWGs are never opened by AutoCAD: each one is copied to the temp folder first (hashed in the
same read, before accoreconsole starts), only the copy is opened, and the original is hashed again
afterwards. ``/readonly`` is not used: it belongs to ``/i <dwg>``, while a batch opens its files by script.
To bound disk use, only the drawings of the next launch are copied, and their copies are deleted when
that launch ends. Relative xrefs may not resolve from a copy.

Mechanism (markers, restart and SAVEAS verified on AutoCAD 2027 accoreconsole, before every DWG was copied):
  * one generated script: for each DWG -> _OPEN "<copy>" -> marker -> _SAVEAS DXF <Enter> "<tmp.dxf>" -> marker
  * script is read with the ANSI code page; copies and output targets are ASCII temp files, and
    Python validates each DXF and moves it to the final name
  * stdout (UTF-16) is streamed; markers give per-file progress
  * a corrupt DWG makes AutoCAD show a MessageBox and stall -> detected from stdout, that file is
    failed, the process is killed (only our own PID) and restarted for the remaining files
  * a wrong document being saved (OPEN failed silently) is caught by comparing DWGNAME
  * ``workers`` > 1 splits the files over that many accoreconsole processes running at once
"""
import codecs
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import parallel
from common import resolve, log_error, decode_console
from convert_single import (copy_hashed, sha256, safe_tmpdir, _terminate, install_dxf, mtime_or_none,
                            note_retained)

# Most drawings / bytes copied ahead for one accoreconsole launch (per worker). A drawing larger than
# the byte limit is still converted, in a launch of its own.
COPY_BATCH_FILES = 50
COPY_BATCH_BYTES = 1 << 30

OPEN_RE = re.compile(r"DWGBATCH_OPEN_(\d+)\|([^|\r\n]*)\|")
DONE_RE = re.compile(r"DWGBATCH_DONE_(\d+)_")


def _new_rec(dwg, dxf):
    return dict(source=str(dwg), output=str(dxf), status="", return_code=None,
                file_size=0, elapsed_seconds=0.0, error="")


class _Locked(Exception):
    pass


def _rm(p, tries=20):
    """Delete a temp file that AutoCAD may still hold open for a moment."""
    for _ in range(tries):
        try:
            Path(p).unlink(missing_ok=True)
            return
        except PermissionError:
            time.sleep(0.25)


_MSGBOX = re.compile(r"\*{10,}MessageBox\*{10,}(.*?)\*{20,}", re.S)
_BENIGN = re.compile(r"唯讀|read[- ]only|使用中", re.I)


def _has_blocking_messagebox(text):
    """A MessageBox means a stalled/corrupt DWG, except AutoCAD's own "file is read-only, open read-only?" prompt,
    which accoreconsole answers itself ("Responding: Yes") and then continues normally."""
    for m in _MSGBOX.finditer(text):
        if not _BENIGN.search(m.group(1)):
            return True
    return "MessageBox" in _MSGBOX.sub("", text)


def blocking_message_text(text):
    """Return AutoCAD's own wording of the first blocking MessageBox in ``text`` ("" when there is none)."""
    for m in _MSGBOX.finditer(text):
        if _BENIGN.search(m.group(1)):
            continue
        lines = [ln.strip() for ln in m.group(1).splitlines() if ln.strip()]
        lines = [ln for ln in lines if not ln.startswith(">>>") and ln not in {"AutoCAD 訊息", "AutoCAD Message"}]
        if lines:
            return " ".join(lines)
    return ""


def blocking_failure_message(text):
    """Failure text for a stalled launch, quoting AutoCAD's dialog when it can be read."""
    detail = blocking_message_text(text)
    quoted = f"：「{detail}」" if detail else ""
    return f"AutoCAD 顯示錯誤對話框後停止{quoted}（圖檔可能損壞或無法開啟；請在 AutoCAD 用 RECOVER 試修，或重新取得原檔）"


class ConsoleText:
    """accoreconsole stdout (UTF-16-LE) decoded incrementally.

    ``feed()`` decodes only the bytes added since the previous call, so polling a long
    batch costs time proportional to the new output instead of the whole buffer. An
    incremental decoder keeps an odd trailing byte or half a surrogate pair for the next
    call instead of turning it into U+FFFD.
    """

    def __init__(self):
        self.text = ""
        self.byte_count = 0
        self._decoder = codecs.getincrementaldecoder("utf-16-le")(errors="replace")

    def feed(self, buf):
        """Decode new bytes of ``buf`` (the whole reader buffer). Returns True if any arrived."""
        end = len(buf)
        if end == self.byte_count:
            return False
        chunk = bytes(buf[self.byte_count:end])
        self.byte_count = end
        self.text += self._decoder.decode(chunk)
        return True


def marker_scan_start(text, previous_start):
    """Where the next marker scan may begin without missing a marker cut by a read.

    OPEN/DONE markers never contain a line break, so a marker that was still incomplete
    can only start after the last line break. Markers found again are ignored by the
    callers (already opened / already consumed).
    """
    newline = text.rfind("\n", previous_start)
    return previous_start if newline < 0 else newline + 1


class _Reader(threading.Thread):
    def __init__(self, stream):
        super().__init__(daemon=True)
        self.stream, self.buf = stream, bytearray()

    def run(self):
        try:
            while True:
                b = self.stream.read1(65536)
                if not b:
                    break
                self.buf.extend(b)
        except Exception:  # noqa: BLE001
            pass


def _run_launch(jobs, accore, cfg, timeout, stop_event, on_start, finalize, tmpdir, logs, base):
    """Run one accoreconsole for `jobs`. Returns (consumed, stopped)."""
    tag = uuid.uuid4().hex[:8]
    lines = ["FILEDIA", "0"]
    for i, j in enumerate(jobs):
        lines += ["_OPEN", f'"{j["spath"]}"',
                  f'(princ (strcat "DWGB" "ATCH_OPEN_{i}|" (getvar "DWGNAME") "|"))',
                  "_SAVEAS", "DXF", "", f'"{j["tmp"]}"',
                  f'(princ (strcat "DWGB" "ATCH_DONE_{i}_"))']
    lines.append("_QUIT")
    scr = tmpdir / f"batch_{tag}.scr"
    scr.write_bytes(("\n".join(lines) + "\n").encode("mbcs"))
    proc = subprocess.Popen([str(accore), "/s", str(scr), "/l", "en-US"], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, shell=False)
    rd, re_ = _Reader(proc.stdout), _Reader(proc.stderr)
    rd.start()
    re_.start()
    consumed, opened, opened_at = 0, {}, {}
    last_progress = time.time()
    fail_msg, stopped = "", False
    scan_from = 0
    marker_from = 0
    console = ConsoleText()

    try:
        while consumed < len(jobs):
            time.sleep(0.2)
            console.feed(rd.buf)
            text = console.text
            for m in OPEN_RE.finditer(text, marker_from):
                i = int(m.group(1))
                if i not in opened:
                    opened[i] = m.group(2)
                    opened_at[i] = time.time()
                    last_progress = time.time()
            for m in DONE_RE.finditer(text, max(marker_from, scan_from)):
                i = int(m.group(1))
                if i == consumed:
                    finalize(jobs[i], opened.get(i, ""), time.time() - opened_at.get(i, last_progress))
                    consumed += 1
                    last_progress = time.time()
                    scan_from = m.end()
                    if consumed < len(jobs):
                        on_start(jobs[consumed])
            marker_from = marker_scan_start(text, marker_from)
            if consumed >= len(jobs):
                break
            if stop_event is not None and stop_event.is_set():
                stopped = True
                break
            if _has_blocking_messagebox(text[scan_from:]):
                fail_msg = "AutoCAD reported an error opening this DWG (invalid/corrupt file?)"
                break
            if proc.poll() is not None:
                time.sleep(0.3)
                if len(rd.buf) == console.byte_count:
                    fail_msg = f"accoreconsole exited early (rc={proc.returncode})"
                    break
            elif time.time() - last_progress > timeout:
                fail_msg = f"timeout after {timeout}s"
                break

        if consumed >= len(jobs) and not stopped:
            try:
                proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                _terminate(proc)
        else:
            _terminate(proc)
        rd.join(timeout=5)
        re_.join(timeout=5)
        (logs / f"batch_{tag}.stdout.log").write_text(decode_console(bytes(rd.buf)), encoding="utf-8")
        (logs / f"batch_{tag}.stderr.log").write_text(decode_console(bytes(re_.buf)), encoding="utf-8")
        scr.unlink(missing_ok=True)
        return consumed, stopped, fail_msg, proc.returncode
    finally:
        if proc.poll() is None:
            _terminate(proc)


def convert_many(items, accore, cfg, timeout=300, overwrite=False, stop_event=None,
                 on_start=None, on_result=None, workers=1):
    """items: list of (dwg, dxf). on_start(index, total, dwg_path); on_result(rec).
    Returns list of records; the last one has status STOPPED if the user stopped.
    With ``workers`` > 1, on_start / on_result are still called one at a time."""
    on_start = on_start or (lambda i, n, p: None)
    on_result = on_result or (lambda r: None)
    logs = resolve(cfg, "output_dir") / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    results = []
    total = len(items)
    jobs = []
    tmpdir = safe_tmpdir(logs)
    copies = []  # every temp DWG this run created; nothing else is ever deleted
    previous = {}  # output path -> mtime of the DXF that was there before this run
    emit_lock = threading.Lock()

    def emit(rec):
        with emit_lock:
            _emit(rec)

    def _emit(rec):
        note_retained(rec, previous.get(rec["output"]))
        if rec["status"] not in ("DXF_VALID", "SKIPPED_EXISTS", "STOPPED"):
            log_error(cfg, f"{rec['source']} -> {rec['status']} rc={rec['return_code']} {rec['error']}")
        results.append(rec)
        on_result(rec)

    # ---- pre-checks (per file, no AutoCAD) ----
    for idx, (dwg, dxf) in enumerate(items):
        dwg, dxf = Path(dwg), Path(dxf)
        rec = _new_rec(dwg, dxf)
        previous[rec["output"]] = mtime_or_none(dxf)
        try:
            if not dwg.is_file():
                raise FileNotFoundError(f"DWG not found: {dwg}")
            if not os.access(dwg, os.R_OK):
                raise PermissionError(f"DWG not readable: {dwg}")
            if dxf.exists() and not overwrite:
                rec["status"] = "SKIPPED_EXISTS"
                jobs.append(dict(rec=rec, skip=True, index=idx))
                continue
            dxf.parent.mkdir(parents=True, exist_ok=True)
            if not os.access(dxf.parent, os.W_OK):
                raise PermissionError(f"no write permission: {dxf.parent}")
            copy = tmpdir / f"in_{uuid.uuid4().hex}.dwg"
            tmp = tmpdir / f"{uuid.uuid4().hex[:10]}.dxf"
            jobs.append(dict(rec=rec, skip=False, dwg=dwg, dxf=dxf, copy=copy,
                             spath=str(copy).replace("\\", "/"),
                             tmp=str(tmp).replace("\\", "/"), tmp_path=tmp, index=idx))
        except Exception as e:  # noqa: BLE001
            rec["status"], rec["error"] = "ERROR", f"{type(e).__name__}: {e}"
            jobs.append(dict(rec=rec, skip=True, index=idx))

    def finalize(job, opened_name, elapsed, deferred, retries=2):
        try:
            _finalize(job, opened_name, elapsed, retries)
        except _Locked:
            if retries < 40:
                deferred.append((job, opened_name, elapsed))
            else:
                job["rec"].update(status="ERROR", error="cannot move temp DXF (file locked)")
                emit(job["rec"])
        except Exception as e:  # noqa: BLE001  (never let one file crash the batch)
            rec = job["rec"]
            rec.update(status="ERROR", error=f"{type(e).__name__}: {e}")
            emit(rec)

    def _finalize(job, opened_name, elapsed, retries):
        rec = job["rec"]
        rec["elapsed_seconds"] = round(elapsed, 2)
        rec["return_code"] = 0
        tmp = job["tmp_path"]
        if opened_name and opened_name.casefold() != Path(job["spath"]).name.casefold():
            rec["status"], rec["error"] = "DXF_INVALID", f"wrong drawing opened ({opened_name})"
            _rm(tmp)
        elif not tmp.exists() or tmp.stat().st_size == 0:
            rec["status"], rec["error"] = "DXF_INVALID", "DXF not produced or 0 bytes"
            _rm(tmp)
        else:
            for _ in range(retries):
                try:
                    rec["status"], rec["error"], rec["file_size"], _doc = install_dxf(tmp, job["dxf"])
                    break
                except PermissionError:
                    time.sleep(0.25)
            else:
                # AutoCAD keeps the last saved DXF open until the next document/exit
                raise _Locked()
        check_source(job)
        emit(rec)

    def check_source(job):
        """Compare the original with the hash taken before AutoCAD started."""
        rec = job["rec"]
        try:
            if sha256(job["dwg"]) != job["sha_before"]:
                rec["status"], rec["error"] = "SOURCE_MODIFIED", rec["error"] + " source DWG hash changed!"
        except OSError as e:
            rec["status"] = "ERROR"
            rec["error"] += f" cannot re-check source DWG: {type(e).__name__}: {e}"

    def stopping():
        return stop_event is not None and stop_event.is_set()

    def stage(job):
        """Copy and hash the original once; a relaunch after a stall reuses the copy."""
        if "sha_before" not in job:
            copies.append(job["copy"])
            job["sha_before"] = copy_hashed(job["dwg"], job["copy"])

    def stage_more(pending):
        """The next launch: pending[0] (already staged) plus following drawings within the copy limits.
        A drawing that cannot be copied (locked, disk full) ends the launch here; it is tried again
        as the first one of the next launch, when the copies of this one are gone."""
        chunk, size = [pending[0]], pending[0]["copy"].stat().st_size
        for job in pending[1:COPY_BATCH_FILES]:
            if stopping():
                break
            try:
                size += job["dwg"].stat().st_size
                if size > COPY_BATCH_BYTES:
                    break
                stage(job)
            except OSError:
                break
            chunk.append(job)
        return chunk

    def _run_group(group):
        """Convert ``group`` with one accoreconsole at a time (a new one per copy window, and after
        a stall). Returns the job the user stopped at, or None."""
        def _on_start(job):
            on_start(job["index"] + 1, total, str(job["dwg"]))

        deferred = []
        pending = list(group)
        while pending:
            if stopping():
                return pending[0]
            _on_start(pending[0])
            try:
                stage(pending[0])
            except OSError as e:
                rec = pending.pop(0)["rec"]
                rec.update(status="ERROR", error=f"cannot copy source DWG: {type(e).__name__}: {e}")
                emit(rec)
                continue
            chunk = stage_more(pending)
            if stopping():
                return pending[0]
            consumed, stopped, fail_msg, rc = _run_launch(
                chunk, accore, cfg, timeout, stop_event, _on_start,
                lambda job, name, elapsed: finalize(job, name, elapsed, deferred),
                tmpdir, logs, None)
            finished = chunk[:consumed]
            pending_moves = list(deferred)  # process is gone now, temp files are released
            deferred.clear()
            for d in pending_moves:
                finalize(*d, deferred, retries=40)
            if not stopped and consumed < len(chunk) and fail_msg:
                bad = chunk[consumed]
                bad["rec"].update(status="DXF_INVALID", return_code=rc, error=fail_msg)
                _rm(bad["tmp_path"])
                check_source(bad)
                emit(bad["rec"])
                finished.append(bad)
            for job in finished:
                _rm(job["copy"])
            del pending[:len(finished)]
            if stopped:
                if not pending:
                    return None
                _rm(pending[0]["tmp_path"])  # the half-written DXF of the interrupted drawing
                return pending[0]
        return None

    try:
        todo = [j for j in jobs if not j["skip"]]
        stopped_at = [job for job in parallel.run_groups(parallel.split(todo, workers), _run_group) if job]
        # Before the stop check: missing / skipped files must be reported for a stopped run too.
        for j in jobs:
            if j["skip"]:
                emit(j["rec"])
        if stopped_at:
            first = min(stopped_at, key=lambda job: job["index"])
            results.append(dict(_new_rec(first["dwg"], first["dxf"]), status="STOPPED",
                                error="stopped by user"))
    finally:
        for copy in copies:
            _rm(copy)
            if copy.exists():
                log_error(cfg, f"temporary DWG copy could not be deleted: {copy}")
    return results
