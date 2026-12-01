"""engineering_data.evidence: source_file is resolved once per path, not once per row."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import engineering_data  # noqa: E402


def test_source_file_matches_path_resolve(tmp_path):
    src = tmp_path / "a.dxf"
    src.write_text("x")
    for given in (src, str(src)):
        row = engineering_data.evidence(given, "CAD", "h1", layer="0")
        assert row["source_file"] == str(src.resolve())
        assert (row["source_type"], row["source_location"], row["layer"]) == ("CAD", "h1", "0")


def test_relative_path_follows_the_current_directory(tmp_path, monkeypatch):
    first, second = tmp_path / "one", tmp_path / "two"
    first.mkdir()
    second.mkdir()
    monkeypatch.chdir(first)
    assert engineering_data.evidence("a.dxf", "CAD")["source_file"] == str((first / "a.dxf").resolve())
    monkeypatch.chdir(second)
    assert engineering_data.evidence("a.dxf", "CAD")["source_file"] == str((second / "a.dxf").resolve())


def test_repeated_rows_resolve_the_path_once(tmp_path, monkeypatch):
    calls = []
    real_resolve = Path.resolve
    monkeypatch.setattr(Path, "resolve", lambda self, *a, **k: calls.append(self) or real_resolve(self, *a, **k))
    src = tmp_path / "unique_for_cache_test.dxf"
    for handle in range(50):
        engineering_data.evidence(src, "CAD", str(handle))
    assert len(calls) == 1
