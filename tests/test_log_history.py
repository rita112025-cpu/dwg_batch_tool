"""A new run moves the previous run's records to logs/history instead of overwriting them."""
import csv
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import batch_common  # noqa: E402
import fontfix_batch  # noqa: E402
import layerbatch  # noqa: E402
import proxybatch  # noqa: E402
import textbatch  # noqa: E402
import titleblock_batch  # noqa: E402

FAKE = Path(__file__).resolve().parent / "fake_accoreconsole.py"
HEADER = b"AC1032" + b"\x00" * 32


def _tb_write(src, dst):
    table = dst.parent / "edit.csv"
    if not table.exists():
        read = titleblock_batch.run_read(src, dst.parent / "read", FAKE, patterns="TITLE-*")
        with Path(read["csv"]).open(encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
        with table.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, rows[0].keys())
            writer.writeheader()
            writer.writerows(dict(row, TITLE="新標題") for row in rows)
    return titleblock_batch.run_write(src, dst, FAKE, csv_path=table)


# task -> (stem, extra records, runner)
TASKS = {
    "fontfix": ("fontfix", [], lambda s, d: fontfix_batch.run(s, d, FAKE)),
    "extract": ("textextract", ["textextract_hits.csv"],
                lambda s, d: textbatch.run_extract(s, d, FAKE, pattern="W12")),
    "replace": ("textreplace", ["textreplace_changes.csv"],
                lambda s, d: textbatch.run_replace(s, d, FAKE, find="W12", repl="W14")),
    "layer": ("layerclass", ["layerclass_moves.csv", "layerclass/圖 a.csv"],
              lambda s, d: layerbatch.run(s, d, FAKE, type_map="TEXT=TXT\nLWPOLYLINE=PL")),
    "proxy": ("proxygraphics", [], lambda s, d: proxybatch.run(s, d, FAKE)),
    "tb_read": ("titleblock_read", [], lambda s, d: titleblock_batch.run_read(s, d, FAKE, patterns="TITLE-*")),
    "tb_write": ("titleblock", [], _tb_write),
}


@pytest.mark.parametrize("task", sorted(TASKS))
def test_second_run_keeps_the_first_runs_records(task, tmp_path):
    stem, extra, run = TASKS[task]
    src, out = tmp_path / "in", tmp_path / "out"
    src.mkdir()
    (src / "圖 a.dwg").write_bytes(HEADER)
    names = [f"{stem}.log", f"{stem}_results.csv", f"{stem}_results.jsonl", *extra]

    first = run(src, out)
    assert first["fatal"] == "" and first["failed"] == 0
    assert not (out / "logs" / "history").exists()
    before = {name: (out / "logs" / name).read_bytes() for name in names}

    assert run(src, out)["fatal"] == ""
    folders = list((out / "logs" / "history").glob(f"{stem}_2*"))
    assert len(folders) == 1
    assert {name: (folders[0] / name).read_bytes() for name in names} == before
    assert (out / "logs" / f"{stem}_results.csv").is_file()      # the fixed name is the latest run

    assert run(src, out)["fatal"] == ""
    assert len(list((out / "logs" / "history").glob(f"{stem}_2*"))) == 2


def _records(logs, text):
    logs.mkdir(parents=True, exist_ok=True)
    for name in ("job.log", "job_results.csv", "job_results.jsonl"):
        (logs / name).write_text(text, encoding="utf-8")
        os.utime(logs / name, (1_700_000_000, 1_700_000_000))


def test_archives_of_the_same_second_do_not_collide(tmp_path):
    folders = []
    for text in ("one", "two", "three"):
        _records(tmp_path, text)
        folders.append(batch_common.archive_previous(tmp_path, "job"))
    assert len(set(folders)) == 3
    assert [(f / "job.log").read_text(encoding="utf-8") for f in folders] == ["one", "two", "three"]
    assert batch_common.archive_previous(tmp_path, "job") is None


def test_a_locked_record_puts_everything_back(tmp_path, monkeypatch):
    _records(tmp_path, "keep")
    rename = os.rename

    def locked(src, dst):
        if Path(src).name == "job_results.csv":
            raise PermissionError("open in Excel")
        rename(src, dst)

    monkeypatch.setattr(batch_common.os, "rename", locked)
    with pytest.raises(PermissionError):
        batch_common.archive_previous(tmp_path, "job")
    assert sorted(p.name for p in tmp_path.iterdir() if p.is_file()) == [
        "job.log", "job_results.csv", "job_results.jsonl"]
    assert list((tmp_path / "history").iterdir()) == []


@pytest.mark.parametrize("task", sorted(TASKS))
def test_locked_records_stop_the_task_before_any_drawing(task, tmp_path, monkeypatch):
    stem, _extra, run = TASKS[task]
    src, out = tmp_path / "in", tmp_path / "out"
    src.mkdir()
    (src / "圖 a.dwg").write_bytes(HEADER)
    run(src, out)
    before = (out / "logs" / f"{stem}_results.csv").read_bytes()

    def locked(*_args):
        raise PermissionError("open in Excel")

    monkeypatch.setattr(batch_common.os, "rename", locked)
    summary = run(src, out)
    assert "open in Excel" in summary["fatal"] and summary["results"] == []
    assert (out / "logs" / f"{stem}_results.csv").read_bytes() == before


# ---------- the exported attribute table is user-editable, so a new export must keep it ----------
@pytest.fixture
def exported(tmp_path):
    src, out = tmp_path / "in", tmp_path / "out"
    src.mkdir()
    (src / "圖 a.dwg").write_bytes(HEADER)
    summary = titleblock_batch.run_read(src, out, FAKE, patterns="TITLE-*")
    table = Path(summary["csv"])
    fresh = table.read_bytes()
    edited = fresh.replace("一樓平面圖".encode(), "二樓平面圖".encode())
    assert edited != fresh
    table.write_bytes(edited)
    return src, out, table, fresh, edited


def _kept_tables(out):
    return sorted((out / "logs" / "history").glob("titleblock_attrs_*/titleblock_attrs.csv"))


def test_reexport_keeps_the_edited_table_and_it_can_still_be_written_back(exported):
    src, out, table, fresh, edited = exported
    messages = []
    summary = titleblock_batch.run_read(src, out, FAKE, patterns="TITLE-*",
                                        log=lambda level, message: messages.append(message))
    assert summary["fatal"] == "" and table.read_bytes() == fresh
    kept = _kept_tables(out)
    assert [path.read_bytes() for path in kept] == [edited]
    assert any(str(kept[0].parent) in message for message in messages)
    assert not list(out.glob("*.tmp"))
    written = titleblock_batch.run_write(src, out / "back", FAKE, csv_path=kept[0], dry_run=True)
    assert written["fatal"] == "" and written["changes"] == 1


def test_failed_export_leaves_the_edited_table_in_place(exported, monkeypatch):
    src, out, table, _fresh, edited = exported

    def broken(*_args):
        raise PermissionError("locked")

    monkeypatch.setattr(titleblock_batch, "move_to_history", broken)
    summary = titleblock_batch.run_read(src, out, FAKE, patterns="TITLE-*")
    assert "locked" in summary["fatal"]
    assert table.read_bytes() == edited and not list(out.glob("*.tmp"))


def test_table_open_in_excel_stops_before_reading_any_drawing(exported, monkeypatch):
    src, out, table, _fresh, edited = exported
    real_open = Path.open

    def locked(self, mode="r", *args, **kwargs):
        if self == table and mode == "r+b":
            raise PermissionError("in use")
        return real_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", locked)
    monkeypatch.setattr(titleblock_batch, "_dump", lambda *args: pytest.fail("a drawing was read"))
    summary = titleblock_batch.run_read(src, out, FAKE, patterns="TITLE-*")
    assert "titleblock_attrs.csv" in summary["fatal"] and "in use" in summary["fatal"]
    assert table.read_bytes() == edited and _kept_tables(out) == []
