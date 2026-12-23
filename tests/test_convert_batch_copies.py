"""convert_many opens only temporary copies: originals are hashed first, never opened, never changed.

Driven by tests/fake_accoreconsole.py; the "DWGs" are synthetic files holding DXF text."""
import codecs
import hashlib
import io
import re
import subprocess
import sys
import threading
from pathlib import Path

import ezdxf
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import convert_batch  # noqa: E402

FAKE = ROOT / "tests" / "fake_accoreconsole.py"
CRASH = b"999\nFONTFIX_TEST_CRASH\n"  # a DXF comment the fake answers with a blocking MessageBox


def _dxf_bytes():
    text = io.StringIO()
    ezdxf.new().write(text)
    return text.getvalue().encode("utf-8")


class Batch:
    """Runs convert_many in tmp_path and records every launch."""

    def __init__(self, tmp_path):
        self.src, self.out, self.work = tmp_path / "in", tmp_path / "out", tmp_path / "work"
        self.src.mkdir()
        self.work.mkdir()
        self.launches = []       # paths passed to _OPEN, per launch
        self.copies_on_disk = []  # number of temp DWGs when each launch starts
        self.before_launch = lambda: None
        self.data = _dxf_bytes()

    def dwg(self, name, prefix=b""):
        path = self.src / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(prefix + self.data)
        return path

    def popen(self, command, **kwargs):
        script = Path(command[command.index("/s") + 1]).read_text(encoding="ascii")
        self.launches.append([Path(p) for p in re.findall(r'_OPEN\n"([^"]+)"', script)])
        self.copies_on_disk.append(len(self.copies()))
        self.before_launch()
        return REAL_POPEN([sys.executable, *command], **kwargs)

    def copies(self):
        return sorted(self.work.glob("in_*.dwg"))

    def run(self, dwgs, **kwargs):
        items = [(dwg, self.out / dwg.relative_to(self.src).with_suffix(".dxf")) for dwg in dwgs]
        return convert_batch.convert_many(items, FAKE, {"output_dir": str(self.out)}, timeout=30, **kwargs)


REAL_POPEN = subprocess.Popen


@pytest.fixture
def batch(tmp_path, monkeypatch):
    runner = Batch(tmp_path)
    monkeypatch.setattr(convert_batch.subprocess, "Popen", runner.popen)
    monkeypatch.setattr(convert_batch, "safe_tmpdir", lambda logs: runner.work)
    lookup = None
    try:
        codecs.lookup("mbcs")
    except LookupError:  # the Windows ANSI codec; the generated script is plain ASCII here
        def lookup(name):
            return codecs.lookup("ascii") if name == "mbcs" else None
        codecs.register(lookup)
    yield runner
    if lookup:
        codecs.unregister(lookup)


def _statuses(records):
    return {Path(r["source"]).name: r["status"] for r in records}


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_only_copies_are_opened_and_only_own_copies_are_removed(batch):
    dwgs = [batch.dwg("a.dwg"), batch.dwg("圖面 B.dwg"), batch.dwg("sub/a.dwg")]
    state = [(_digest(p), p.stat().st_mtime_ns) for p in dwgs]
    foreign = batch.work / "in_someone_else.dwg"
    foreign.write_bytes(b"not ours")

    records = batch.run(dwgs)

    assert [r["status"] for r in records] == ["DXF_VALID"] * 3, records
    assert len(batch.launches) == 1
    opened = batch.launches[0]
    assert len(set(opened)) == 3 and all(p.parent == batch.work for p in opened)
    assert [(_digest(p), p.stat().st_mtime_ns) for p in dwgs] == state
    assert sorted(p for p in batch.src.rglob("*") if p.is_file()) == sorted(dwgs)
    assert batch.copies() == [foreign] and foreign.read_bytes() == b"not ours"


@pytest.mark.parametrize("prefix", [b"", CRASH])
def test_source_changed_once_autocad_starts_is_reported(batch, prefix):
    """The reference hash is older than the launch, for a converted and for a failed drawing."""
    dwg = batch.dwg("a.dwg", prefix)
    batch.before_launch = lambda: dwg.write_bytes(b"saved by another program")
    [rec] = batch.run([dwg])
    assert rec["status"] == "SOURCE_MODIFIED" and "hash changed" in rec["error"]
    assert batch.copies() == []


def test_source_removed_during_a_failed_conversion_does_not_stop_the_batch(batch):
    bad, good = batch.dwg("a.dwg", CRASH), batch.dwg("b.dwg")
    batch.before_launch = lambda: bad.unlink(missing_ok=True)
    records = batch.run([bad, good])
    assert _statuses(records) == {"a.dwg": "ERROR", "b.dwg": "DXF_VALID"}
    assert "cannot re-check source DWG" in records[0]["error"]


def test_copies_are_limited_per_launch_by_count(batch, monkeypatch):
    monkeypatch.setattr(convert_batch, "COPY_BATCH_FILES", 2)
    started = []
    records = batch.run([batch.dwg(f"{i}.dwg") for i in range(5)], on_start=lambda i, n, p: started.append(i))
    assert [r["status"] for r in records] == ["DXF_VALID"] * 5
    assert [len(launch) for launch in batch.launches] == [2, 2, 1]
    assert batch.copies_on_disk == [2, 2, 1]
    assert started == [1, 2, 3, 4, 5]
    assert batch.copies() == []


def test_copies_are_limited_per_launch_by_size_and_a_huge_drawing_still_runs(batch, monkeypatch):
    monkeypatch.setattr(convert_batch, "COPY_BATCH_BYTES", int(len(batch.data) * 2.5))
    dwgs = [batch.dwg("0.dwg"), batch.dwg("1.dwg"), batch.dwg("2.dwg"),
            batch.dwg("huge.dwg", b"999\npadding\n" * (len(batch.data) // 4))]
    assert dwgs[3].stat().st_size > convert_batch.COPY_BATCH_BYTES
    assert [r["status"] for r in batch.run(dwgs)] == ["DXF_VALID"] * 4
    assert [len(launch) for launch in batch.launches] == [2, 1, 1]


def test_restart_after_a_corrupt_drawing_reuses_the_remaining_copies(batch, monkeypatch):
    copied = []
    real = convert_batch.copy_hashed
    monkeypatch.setattr(convert_batch, "copy_hashed", lambda s, d: copied.append(Path(s).name) or real(s, d))
    records = batch.run([batch.dwg("a.dwg"), batch.dwg("b.dwg", CRASH), batch.dwg("c.dwg")])
    assert _statuses(records) == {"a.dwg": "DXF_VALID", "b.dwg": "DXF_INVALID", "c.dwg": "DXF_VALID"}
    assert [len(launch) for launch in batch.launches] == [3, 1]
    assert batch.launches[1] == batch.launches[0][2:]
    assert copied == ["a.dwg", "b.dwg", "c.dwg"]
    assert batch.copies_on_disk == [3, 1] and batch.copies() == []


def test_a_drawing_that_cannot_be_copied_fails_alone(batch, monkeypatch):
    real = convert_batch.copy_hashed

    def copy(source, dest):
        if Path(source).name == "locked.dwg":
            raise PermissionError("locked")
        return real(source, dest)

    monkeypatch.setattr(convert_batch, "copy_hashed", copy)
    records = batch.run([batch.dwg("a.dwg"), batch.dwg("locked.dwg"), batch.dwg("z.dwg")])
    assert _statuses(records) == {"a.dwg": "DXF_VALID", "locked.dwg": "ERROR", "z.dwg": "DXF_VALID"}
    assert "locked" in records[1]["error"] and len(batch.launches) == 2


def test_full_disk_is_retried_after_the_earlier_copies_are_gone(batch, monkeypatch):
    real = convert_batch.copy_hashed

    def copy(source, dest):
        if batch.copies():
            raise OSError(28, "No space left on device")
        return real(source, dest)

    monkeypatch.setattr(convert_batch, "copy_hashed", copy)
    records = batch.run([batch.dwg("a.dwg"), batch.dwg("b.dwg")])
    assert [r["status"] for r in records] == ["DXF_VALID"] * 2 and len(batch.launches) == 2


def test_stop_while_copying_starts_no_autocad_and_removes_the_copies(batch, monkeypatch):
    stop = threading.Event()
    real = convert_batch.copy_hashed

    def copy(source, dest):
        digest = real(source, dest)
        if Path(source).name == "b.dwg":
            stop.set()
        return digest

    monkeypatch.setattr(convert_batch, "copy_hashed", copy)
    records = batch.run([batch.dwg(f"{n}.dwg") for n in "abc"], stop_event=stop)
    assert _statuses(records) == {"a.dwg": "STOPPED"}
    assert batch.launches == [] and batch.copies() == []


def test_stop_during_a_launch_removes_the_copies(batch):
    stop = threading.Event()
    batch.before_launch = stop.set
    records = batch.run([batch.dwg("a.dwg", CRASH), batch.dwg("b.dwg")], stop_event=stop)
    assert _statuses(records) == {"a.dwg": "STOPPED"}
    assert len(batch.launches) == 1 and batch.copies() == []


def test_wrong_document_is_still_rejected_by_dwgname(batch, monkeypatch):
    """The open drawing's name is compared with the copy's unique name."""
    real = convert_batch._run_launch

    def launch(jobs, accore, cfg, timeout, stop, on_start, finalize, *rest):
        return real(jobs, accore, cfg, timeout, stop, on_start,
                    lambda job, name, elapsed: finalize(job, "a.dwg", elapsed), *rest)

    monkeypatch.setattr(convert_batch, "_run_launch", launch)
    [rec] = batch.run([batch.dwg("a.dwg")])
    assert rec["status"] == "DXF_INVALID" and "wrong drawing opened (a.dwg)" in rec["error"]


def test_parallel_workers_each_keep_their_own_copies(batch, monkeypatch):
    monkeypatch.setattr(convert_batch, "COPY_BATCH_FILES", 2)
    records = batch.run([batch.dwg(f"{i}.dwg") for i in range(6)], workers=2)
    assert [r["status"] for r in records] == ["DXF_VALID"] * 6
    assert sorted(len(launch) for launch in batch.launches) == [1, 1, 2, 2]
    assert max(batch.copies_on_disk) <= 4 and batch.copies() == []
