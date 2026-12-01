"""Run one accoreconsole process over a chunk of batch jobs and follow its console markers.

Shared by fontfix_batch, layerbatch and textbatch. The script prints
``OPEN_<i>|<name>|`` when file ``i`` opens and ``DONE_<i>_`` when it is saved; the
launcher matches those markers in stdout, in order, and stops on a blocking
MessageBox, an early exit, a stall longer than ``timeout`` or ``stop_event``.
"""
from __future__ import annotations

import codecs
import subprocess
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fontfix  # noqa: E402
import parallel  # noqa: E402
from common import decode_console  # noqa: E402
from convert_batch import (  # noqa: E402
    DONE_RE,
    OPEN_RE,
    _Reader,
    _has_blocking_messagebox,
    blocking_failure_message,
)
from convert_single import _terminate  # noqa: E402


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


def run_launch(jobs, accore, lisp_path, script_text, timeout, stop_event, on_file_start, logs, prefix):
    """Run one accoreconsole for ``jobs``. Returns ``(consumed, stopped, fail_msg, stdout)``.

    ``prefix`` names the temp script (``<prefix>_<tag>.scr`` next to ``lisp_path``) and the
    console logs (``<prefix>_batch_<tag>.stdout.log`` / ``.stderr.log`` in ``logs``).
    """
    tag = uuid.uuid4().hex[:8]
    scr = lisp_path.parent / f"{prefix}_{tag}.scr"
    scr.write_bytes(fontfix.script_bytes(script_text))
    # A .py path is the unit-test stand-in (tests/fake_accoreconsole.py). The real
    # tool always points this at accoreconsole.exe.
    command = [str(accore), "/s", str(scr), "/l", "en-US"]
    if str(accore).lower().endswith(".py"):
        command.insert(0, sys.executable)
    proc = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        shell=False,
    )
    reader, err_reader = _Reader(proc.stdout), _Reader(proc.stderr)
    reader.start()
    err_reader.start()
    consumed, opened, opened_at = 0, {}, {}
    last_progress = time.time()
    fail_msg, stopped = "", False
    scan_from = 0
    marker_from = 0
    console = ConsoleText()
    try:
        while consumed < len(jobs):
            time.sleep(0.2)
            if console.feed(reader.buf):
                # A large DWG keeps printing (block-index updates, enablers) for the
                # whole QSAVE, and only then prints DONE. Silence is a stall.
                last_progress = time.time()
            text = console.text
            for match in OPEN_RE.finditer(text, marker_from):
                index = int(match.group(1))
                if index not in opened and index < len(jobs):
                    opened[index] = match.group(2)
                    opened_at[index] = time.time()
                    last_progress = time.time()
                    on_file_start(jobs[index])
            for match in DONE_RE.finditer(text, max(marker_from, scan_from)):
                index = int(match.group(1))
                if index == consumed and index < len(jobs):
                    jobs[index]["opened_name"] = opened.get(index, "")
                    jobs[index]["console"] = text[scan_from:match.end()]
                    jobs[index]["elapsed"] = time.time() - opened_at.get(index, last_progress)
                    consumed += 1
                    last_progress = time.time()
                    scan_from = match.end()
            marker_from = marker_scan_start(text, marker_from)
            if consumed >= len(jobs):
                break
            if stop_event is not None and stop_event.is_set():
                stopped = True
                break
            if _has_blocking_messagebox(text[scan_from:]):
                fail_msg = blocking_failure_message(text[scan_from:])
                break
            if proc.poll() is not None:
                time.sleep(0.3)
                if len(reader.buf) == console.byte_count:
                    fail_msg = f"accoreconsole 提前結束（rc={proc.returncode}）"
                    break
            elif time.time() - last_progress > timeout:
                fail_msg = f"超過 {timeout} 秒沒有進度"
                break
        if consumed >= len(jobs) and not stopped:
            try:
                proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                _terminate(proc)
        else:
            _terminate(proc)
        reader.join(timeout=5)
        err_reader.join(timeout=5)
        stdout = decode_console(bytes(reader.buf))
        (logs / f"{prefix}_batch_{tag}.stdout.log").write_text(stdout, encoding="utf-8")
        (logs / f"{prefix}_batch_{tag}.stderr.log").write_text(
            decode_console(bytes(err_reader.buf)), encoding="utf-8"
        )
        scr.unlink(missing_ok=True)
        return consumed, stopped, fail_msg, stdout
    finally:
        if proc.poll() is None:
            _terminate(proc)


def launch_all(jobs, accore, lisp_path, script_of, timeout, stop_event, logs, prefix, on_file_start,
               workers=1):
    """Run ``jobs``, restarting after a stalled file. Returns True when stopped.

    ``script_of(chunk)`` builds the script text for the jobs still to run, ``prefix``
    names the script and log files (see ``run_launch``). ``workers`` > 1 splits the
    jobs over that many accoreconsole processes.
    """
    groups = parallel.split(jobs, workers)
    if len(groups) > 1:
        return any(parallel.run_groups(groups, lambda group: launch_all(
            group, accore, lisp_path, script_of, timeout, stop_event, logs, prefix, on_file_start,
        )))
    pos = 0
    stopped = False
    while pos < len(jobs):
        if stop_event is not None and stop_event.is_set():
            stopped = True
            if pos < len(jobs):
                jobs[pos]["stopped_here"] = True
            break
        chunk = jobs[pos:]
        for offset, job in enumerate(chunk):
            job["chunk_index"] = offset
        consumed, halt, fail_msg, stdout = run_launch(
            chunk, accore, lisp_path, script_of(chunk), timeout, stop_event, on_file_start, logs, prefix
        )
        for job in chunk[:consumed]:
            job["stdout_ready"] = stdout
        pos += consumed
        if halt:
            stopped = True
            if pos < len(jobs):
                jobs[pos]["stopped_here"] = True
            break
        if consumed < len(chunk) and fail_msg:
            chunk[consumed]["launch_error"] = fail_msg
            pos += 1
    return stopped
