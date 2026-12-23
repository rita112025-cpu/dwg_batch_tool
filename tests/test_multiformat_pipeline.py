import csv
import json
import sqlite3
import sys
import time
from pathlib import Path
import pytest
from engineering_data import digest
from pipeline import run_multiformat


def make_inputs(path):
    import ezdxf
    import fitz
    from docx import Document
    import openpyxl
    path.mkdir(parents=True)
    cad = ezdxf.new(); cad.blocks.new('RTU-01'); cad.modelspace().add_blockref('RTU-01', (1, 2))
    cad.saveas(path / 'drawing.dxf')
    wb = openpyxl.Workbook(); ws = wb.active
    ws.append(['Item', 'Model', 'Description', 'Qty']); ws.append(['1','RTU01','RTU equipment',2]); wb.save(path / 'boq.xlsx')
    pdf = fitz.open(); page = pdf.new_page(); page.insert_text((30, 30), 'RTU and UPS'); pdf.save(path / 'spec.pdf'); pdf.close()
    doc = Document(); doc.add_heading('SCADA', 1); doc.add_paragraph('RTU shall be supplied.'); doc.save(path / 'sow.docx')
    from test_navisworks_analyzer import XML
    (path / 'clash.xml').write_text(XML)


def test_mixed_pipeline_isolation(tmp_path, engineering_cfg):
    inp, out = tmp_path / 'input', tmp_path / 'out'
    make_inputs(inp)
    (inp / 'broken.pdf').write_text('broken')
    hashes = {p: digest(p) for p in inp.iterdir()}
    cfg = dict(engineering_cfg, input_dir=str(inp), output_dir=str(out))
    result = run_multiformat(cfg)
    assert result['ok'] == 5 and result['failed'] == 1 and result['exit_code'] == 1
    assert all(digest(p) == h for p, h in hashes.items())
    for rel in ['excel/boq_items.csv','pdf/pdf_hits.csv','docx/requirements.csv','navisworks/navis_clashes.csv','cross_reference/cross_reference.csv','cad/scada_hits.csv']:
        assert (out / rel).exists()
    with sqlite3.connect(out / 'database/project.db') as db:
        assert db.execute('SELECT count(*) FROM project_files').fetchone()[0] == 6
        assert db.execute("SELECT count(*) FROM cross_reference_results WHERE result='NORMALIZED_MATCH' AND compliance_status='NOT_EVALUATED'").fetchone()[0] > 0
    assert 'broken.pdf' in (out / 'logs/errors.log').read_text(encoding='utf-8')


def test_missing_dependency_continues(tmp_path, engineering_cfg, monkeypatch):
    inp = tmp_path / 'input'; inp.mkdir()
    (inp / 'model.ifc').write_text('placeholder'); (inp / 'boq.csv').write_text('Item,Qty\n1,2\n')
    monkeypatch.setitem(sys.modules, 'ifcopenshell', None)
    out = tmp_path / 'out'
    result = run_multiformat(dict(engineering_cfg, input_dir=str(inp), output_dir=str(out)))
    assert result['ok'] == 1 and result['skipped'] == 1
    assert 'SKIPPED_DEPENDENCY' in (out / 'database/project_files.csv').read_text(encoding='utf-8-sig')


def test_rerun_replaces_rows_and_empty_reports(tmp_path, engineering_cfg):
    inp = tmp_path / 'input'; inp.mkdir(); p = inp / 'boq.csv'
    p.write_text('Item,Model,Qty\n1,RTU01,2\n')
    out = tmp_path / 'out'; cfg = dict(engineering_cfg, input_dir=str(inp), output_dir=str(out))
    run_multiformat(cfg); p.write_text('Other\nGeneral\n'); run_multiformat(cfg)
    with (out / 'excel/boq_items.csv').open(encoding='utf-8-sig') as f: assert not list(csv.DictReader(f))
    with sqlite3.connect(out / 'database/project.db') as db:
        assert db.execute('SELECT count(*) FROM project_files').fetchone()[0] == 1


def test_gui_analysis_smoke(tmp_path, engineering_cfg, monkeypatch, tk_root):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import app
    monkeypatch.setattr(app.App, '_check_env', lambda self: None)
    root = tk_root; root.withdraw()
    for w in root.winfo_children(): w.destroy()
    try:
        a = app.App(root)
        root.geometry('760x620'); root.update()
        assert a.form_canvas.bbox('all')[3] > 620
        a.form_canvas.yview_moveto(1); root.update()
        assert a.form_canvas.yview()[1] == 1
        inp = tmp_path / 'input'; inp.mkdir(); (inp / 'boq.csv').write_text('Item,Model,Qty\n1,RTU01,2\n')
        a.v_in.set(str(inp)); a.v_out.set(str(tmp_path / 'out'))
        assert not a.env_ok
        assert all(str(b['state']) == 'disabled' for b in a.analysis_outputs.values())
        a._start_analysis()
        deadline = time.time() + 20
        while (a.summary is None or a._busy() or a._batch is not None) and time.time() < deadline:
            root.update(); time.sleep(.02)
        assert a.summary and a.summary['ok'] == 1
        assert str(a.analysis_outputs['database/project.db']['state']) == 'normal'
    finally:
        root.deiconify()


def test_source_output_overlap_rejected(tmp_path, engineering_cfg):
    with pytest.raises(ValueError):
        run_multiformat(dict(engineering_cfg, input_dir=str(tmp_path), output_dir=str(tmp_path)))


def test_revision_comparison_excludes_old_from_cross_reference(tmp_path, engineering_cfg):
    inp = tmp_path / 'input'; inp.mkdir()
    (inp / 'new.csv').write_text('Item,Model,Qty\n1,RTU01,3\n')
    old = tmp_path / 'old.csv'; old.write_text('Item,Model,Qty\n1,RTU01,2\n')
    import ezdxf
    cad = ezdxf.new(); cad.blocks.new('RTU-01'); cad.modelspace().add_blockref('RTU-01', (0, 0)); cad.saveas(inp / 'a.dxf')
    out = tmp_path / 'out'
    result = run_multiformat(dict(engineering_cfg, input_dir=str(inp), output_dir=str(out)), compare=old)
    assert result['exit_code'] == 0
    with (out / 'excel/boq_compare.csv').open(encoding='utf-8-sig') as f:
        assert next(csv.DictReader(f))['result'] == 'QUANTITY_CHANGED'
    with sqlite3.connect(out / 'database/project.db') as db:
        assert db.execute("SELECT result FROM cross_reference_results WHERE check_type='CAD_OBJECT_VS_BOQ'").fetchone()[0] == 'NORMALIZED_MATCH'


def test_invalid_csv_is_isolated_and_xml_rollback(tmp_path, engineering_cfg):
    inp = tmp_path / 'input'; inp.mkdir()
    (inp / 'bad.csv').write_bytes(b'\xff\xfe\x00\x80')
    from test_navisworks_analyzer import XML
    (inp / 'bad.xml').write_text(XML + '<broken')
    (inp / 'good.csv').write_text('Item,Qty\n1,2\n')
    out = tmp_path / 'out'
    result = run_multiformat(dict(engineering_cfg, input_dir=str(inp), output_dir=str(out)))
    assert result['failed'] == 2 and result['ok'] == 1
    with sqlite3.connect(out / 'database/project.db') as db:
        assert db.execute('SELECT count(*) FROM clashes').fetchone()[0] == 0


def _snapshot(out):
    return {p.relative_to(out).as_posix(): p.read_bytes() for p in out.rglob('*') if p.is_file() and 'logs' not in p.relative_to(out).parts}


def test_export_failure_keeps_previous_publication(tmp_path, engineering_cfg, monkeypatch):
    """Fault injection: a failure mid-export must leave CSVs and project.db as the previous consistent run."""
    import engineering_data
    inp = tmp_path / 'input'; inp.mkdir(); p = inp / 'boq.csv'
    p.write_text('Item,Model,Qty\n1,RTU01,2\n')
    out = tmp_path / 'out'; cfg = dict(engineering_cfg, input_dir=str(inp), output_dir=str(out))
    run_multiformat(cfg)
    before = _snapshot(out)
    p.write_text('Item,Model,Qty\n1,PLC99,7\n2,UPS02,3\n')
    real, calls = engineering_data.Store._csv, []
    def flaky(path, rows, fields):
        calls.append(path)
        if len(calls) == 5: raise OSError('injected export failure')
        return real(path, rows, fields)
    monkeypatch.setattr(engineering_data.Store, '_csv', staticmethod(flaky))
    with pytest.raises(OSError, match='injected'):
        run_multiformat(cfg)
    assert len(calls) >= 5
    assert _snapshot(out) == before
    assert not list((out / 'database').glob('project_*.db'))


@pytest.mark.parametrize('prior', [True, False], ids=['previous-output', 'fresh-output'])
@pytest.mark.parametrize('fail_at', [2, 'project.db'], ids=['2nd-file', 'project.db'])
def test_publish_move_failure_restores_previous_output(tmp_path, engineering_cfg, monkeypatch, prior, fail_at):
    """Fault injection: a failing os.replace while publishing must restore every output file, leave no staging/backup/temp files, and report the error."""
    import os
    inp = tmp_path / 'input'; inp.mkdir(); p = inp / 'boq.csv'
    p.write_text('Item,Model,Qty\n1,RTU01,2\n')
    out = tmp_path / 'out'; cfg = dict(engineering_cfg, input_dir=str(inp), output_dir=str(out))
    if prior: run_multiformat(cfg)
    before = _snapshot(out) if prior else {}
    p.write_text('Item,Model,Qty\n1,PLC99,7\n2,UPS02,3\n')
    real, forward = os.replace, []
    def flaky(src, dst, *a, **k):
        src, dst = Path(src), Path(dst)
        if ('new' in src.parts and any(x.startswith('.publish_') for x in src.parts)) or (dst.name == 'project.db' and src.name.startswith('project_')):
            forward.append(dst)   # publishing a new file; backup and restore moves are not counted
            if dst.name == 'project.db' if fail_at == 'project.db' else len(forward) == fail_at:
                raise PermissionError(13, 'injected publish failure', str(dst))
        return real(src, dst, *a, **k)
    monkeypatch.setattr(os, 'replace', flaky)
    with pytest.raises(PermissionError, match='injected publish failure'):
        run_multiformat(cfg)
    monkeypatch.undo()
    assert len(forward) >= 2
    assert _snapshot(out) == before
    assert not list((out / 'database').glob('project_*.db'))
    assert not [p for p in out.iterdir() if p.name.startswith('.publish_')]


@pytest.mark.parametrize('stop_at', ['before', 'progress', 'last_file', 'export'])
def test_cancel_preserves_previous_publication(tmp_path, engineering_cfg, monkeypatch, stop_at):
    import threading
    import engineering_data

    inp = tmp_path / 'input'
    inp.mkdir()
    source = inp / 'boq.csv'
    source.write_text('Item,Model,Qty\n1,RTU01,2\n')
    out = tmp_path / 'out'
    cfg = dict(engineering_cfg, input_dir=str(inp), output_dir=str(out))
    run_multiformat(cfg)
    before = _snapshot(out)
    source.write_text('Item,Model,Qty\n1,RTU01,9\n')
    event = threading.Event()
    if stop_at == 'before':
        event.set()
    original_export = engineering_data.Store.export

    def export_then_stop(store, target):
        original_export(store, target)
        event.set()

    if stop_at == 'export':
        monkeypatch.setattr(engineering_data.Store, 'export', export_then_stop)
    result = run_multiformat(
        cfg, stop_event=event,
        progress=lambda *args: event.set() if stop_at == 'progress' else None,
        log=lambda *args: event.set() if stop_at == 'last_file' else None,
    )
    assert result['stopped'] and result['exit_code'] == 1
    partial = Path(result['partial_dir'])
    assert partial.parent == out and (partial / 'database' / 'project.db').is_file()
    saved = {name: data for name, data in _snapshot(out).items() if not name.startswith(partial.name + '/')}
    assert saved == before
    assert not list(out.glob('.publish_*'))


@pytest.mark.parametrize('extension', ['.dxf', '.dwg'])
@pytest.mark.parametrize('failure', ['export', 'publish'])
def test_cad_artifacts_rollback_with_database(tmp_path, engineering_cfg, monkeypatch, extension, failure):
    import os
    import ezdxf
    import convert_single
    import engineering_data

    inp = tmp_path / 'input'
    inp.mkdir()
    source = inp / ('drawing' + extension)
    doc = ezdxf.new()
    doc.modelspace().add_text('BEFORE')
    doc.saveas(source)

    def fake_convert(path, target, *args, **kwargs):
        target.parent.mkdir(parents=True, exist_ok=True)
        drawing = ezdxf.readfile(path)
        drawing.saveas(target)
        return dict(status='DXF_VALID', doc=drawing)

    monkeypatch.setattr(convert_single, 'convert', fake_convert)
    out = tmp_path / 'out'
    cfg = dict(engineering_cfg, input_dir=str(inp), output_dir=str(out))
    run_multiformat(cfg)
    before = _snapshot(out)
    assert any(name.startswith('cad/json/') for name in before)
    if extension == '.dwg':
        assert any(name.startswith('cad/dxf/') for name in before)
    doc.modelspace().add_text('AFTER')
    doc.saveas(source)
    original_replace = os.replace

    def fail_export(*args, **kwargs):
        raise OSError('injected CAD export failure')

    def fail_publish(src, dest):
        if Path(dest).name == 'project.db' and Path(src).name.startswith('project_'):
            raise OSError('injected CAD publish failure')
        return original_replace(src, dest)

    if failure == 'export':
        monkeypatch.setattr(engineering_data.Store, 'export', fail_export)
    else:
        monkeypatch.setattr(os, 'replace', fail_publish)
    with pytest.raises(OSError, match='injected CAD'):
        run_multiformat(cfg)
    assert _snapshot(out) == before
    assert not list(out.glob('.publish_*'))


@pytest.mark.parametrize('invalid_side', ['old', 'new'])
@pytest.mark.parametrize('content', [b'\xff\xfe\x00\x80', b'Other\nGeneral\n'])
def test_boq_comparison_rejects_failed_or_non_boq_source(tmp_path, engineering_cfg, invalid_side, content):
    inp = tmp_path / 'input'
    inp.mkdir()
    new = inp / 'new.csv'
    old = tmp_path / 'old.csv'
    old.write_text('Item,Model,Qty\n1,RTU01,2\n')
    new.write_text('Item,Model,Qty\n1,RTU01,3\n')
    out = tmp_path / 'out'
    cfg = dict(engineering_cfg, input_dir=str(inp), output_dir=str(out))
    run_multiformat(cfg, compare=old)
    before = _snapshot(out)
    (old if invalid_side == 'old' else new).write_bytes(content)
    with pytest.raises(ValueError, match='BOQ revision comparison'):
        run_multiformat(cfg, compare=old)
    assert _snapshot(out) == before
    assert not list(out.glob('.publish_*'))


def test_cp950_csvs_run_through_pipeline(tmp_path, engineering_cfg):
    inp = tmp_path / 'input'
    inp.mkdir()
    (inp / 'boq.csv').write_text('項次,型號,數量\n1,不斷電,2\n', encoding='cp950')
    (inp / 'clash.csv').write_text('clash_id,clash_name,object_a,object_b,status\n1,碰撞,A,B,new\n', encoding='cp950')
    out = tmp_path / 'out'
    result = run_multiformat(dict(engineering_cfg, input_dir=str(inp), output_dir=str(out)))
    assert result['ok'] == 2 and not result['failed_files']
    assert '不斷電' in (out / 'excel/boq_items.csv').read_text(encoding='utf-8-sig')
    assert '碰撞' in (out / 'navisworks/navis_clashes.csv').read_text(encoding='utf-8-sig')


def _cad_setup(tmp_path, engineering_cfg, monkeypatch):
    """One fake DWG plus a converter whose status and received timeout the test controls."""
    import ezdxf
    import convert_single

    state = dict(status='DXF_VALID')

    def fake_convert(path, target, *args, **kwargs):
        target.parent.mkdir(parents=True, exist_ok=True)
        doc = ezdxf.new()
        doc.saveas(target)
        return dict(status=state['status'], doc=doc)

    monkeypatch.setattr(convert_single, 'convert', fake_convert)
    inp = tmp_path / 'input'
    inp.mkdir()
    (inp / 'a.dwg').write_bytes(b'AC1032')
    out = tmp_path / 'out'
    return state, inp, out, dict(engineering_cfg, input_dir=str(inp), output_dir=str(out))


def _cad_files(out):
    return sorted(p.relative_to(out / 'cad').parent.as_posix() for p in (out / 'cad').rglob('a_*'))


def test_cad_conversion_uses_configured_timeout(tmp_path, engineering_cfg, monkeypatch):
    import convert_single

    seen = []

    def fake_run(cmd, timeout, stop_event=None):
        seen.append(timeout)
        return -1, b'', b'', 'timeout'

    monkeypatch.setattr(convert_single, 'run_accore', fake_run)
    inp = tmp_path / 'input'
    inp.mkdir()
    (inp / 'a.dwg').write_bytes(b'AC1032')
    accore = tmp_path / 'accoreconsole.exe'
    accore.write_bytes(b'')
    result = run_multiformat(dict(engineering_cfg, input_dir=str(inp), output_dir=str(tmp_path / 'out'),
                                  accoreconsole=str(accore), timeout_seconds=7))
    assert seen == [7]
    assert 'timeout after 7s' in result['failed_files'][0]


def test_failed_cad_analysis_publishes_no_dxf(tmp_path, engineering_cfg, monkeypatch):
    import analyze_dxf

    def fail(*args, **kwargs):
        raise RuntimeError('injected')

    _, _, out, cfg = _cad_setup(tmp_path, engineering_cfg, monkeypatch)
    monkeypatch.setattr(analyze_dxf, 'analyze', fail)
    assert run_multiformat(cfg)['failed'] == 1
    assert _cad_files(out) == []


@pytest.mark.parametrize('cause', ['reconvert_failed', 'source_removed'])
def test_stale_cad_files_move_aside(tmp_path, engineering_cfg, monkeypatch, cause):
    state, inp, out, cfg = _cad_setup(tmp_path, engineering_cfg, monkeypatch)
    run_multiformat(cfg)
    assert _cad_files(out) == ['dxf', 'json']
    unrelated = out / 'cad' / 'dxf' / 'mine.dxf'
    unrelated.write_text('user file')
    (inp / 'b.csv').write_text('x\n1\n')
    if cause == 'reconvert_failed':
        state['status'] = 'DXF_INVALID'
    else:
        (inp / 'a.dwg').unlink()
    run_multiformat(cfg)
    assert _cad_files(out) == ['stale/dxf', 'stale/json']
    assert unrelated.read_text() == 'user file'


def test_stale_cad_files_restored_when_publish_fails(tmp_path, engineering_cfg, monkeypatch):
    import os

    _, inp, out, cfg = _cad_setup(tmp_path, engineering_cfg, monkeypatch)
    run_multiformat(cfg)
    before = _snapshot(out)
    (inp / 'a.dwg').unlink()
    original_replace = os.replace

    def fail_database(src, dest):
        if Path(dest).name == 'project.db' and Path(src).name.startswith('project_'):
            raise OSError('injected publish failure')
        return original_replace(src, dest)

    monkeypatch.setattr(os, 'replace', fail_database)
    with pytest.raises(OSError, match='injected publish'):
        run_multiformat(cfg)
    assert _snapshot(out) == before


def test_stop_skips_boq_comparison(tmp_path, engineering_cfg):
    import threading

    for name in ('new.csv', 'old.csv'):
        (tmp_path / name).write_text('Item,Model,Qty\n1,RTU01,2\n')
    event = threading.Event()
    result = run_multiformat(dict(engineering_cfg, output_dir=str(tmp_path / 'out')), [tmp_path / 'new.csv'],
                             compare=tmp_path / 'old.csv', stop_event=event, progress=lambda *args: event.set())
    assert result['stopped'] and result['ok'] == 1


def test_unrelated_failure_does_not_block_boq_comparison(tmp_path, engineering_cfg):
    inp = tmp_path / 'input'
    inp.mkdir()
    old = tmp_path / 'old.csv'
    old.write_text('Item,Model,Qty\n1,RTU01,2\n')
    (inp / 'new.csv').write_text('Item,Model,Qty\n1,RTU01,3\n')
    (inp / 'notes.csv').write_bytes(b'\xff\xfe\x00\x80')
    out = tmp_path / 'out'
    messages = []
    result = run_multiformat(dict(engineering_cfg, input_dir=str(inp), output_dir=str(out)), compare=old,
                             log=lambda level, msg: messages.append((level, msg)))
    assert result['failed'] == 1 and result['exit_code'] == 1
    with (out / 'excel/boq_compare.csv').open(encoding='utf-8-sig') as f:
        assert [r['result'] for r in csv.DictReader(f)] == ['QUANTITY_CHANGED']
    assert any(level == 'WARN' and 'not compared: notes.csv' in msg for level, msg in messages)
