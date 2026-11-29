import importlib.util
import json
import sys
import time
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from hub import native_auto
from hub.fleet_attempts import output_relative
from hub.pet_render import code_name, designer_folder_name
from test_hub import setup as hub_setup


def _load_worker_module(name, filename):
    worker_dir = Path(r'C:\Users\Admin\AppData\Local\PhucThanh\ArtworkInspector')
    path = worker_dir / filename
    if not path.is_file():
        return None
    if str(worker_dir) not in sys.path:
        sys.path.insert(0, str(worker_dir))
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_png_alpha_metrics_transparent_and_opaque(tmp_path):
    trans_path = tmp_path / 'non_88_position_1.png'
    im = Image.new('RGBA', (100, 20), (0, 0, 0, 0))
    for x in range(40, 60):
        for y in range(5, 15):
            im.putpixel((x, y), (255, 255, 255, 255))
    im.save(trans_path, format='PNG')
    m = native_auto._png_alpha_metrics(trans_path)
    assert m['alpha_min'] == 0
    assert m['alpha_max'] == 255
    assert m['transparent_pct'] == 90.0
    assert m['opaque_pct'] == 10.0
    assert m['transparent_corners'] == 4

    opaque_path = tmp_path / 'opaque.png'
    Image.new('RGBA', (10, 10), (10, 20, 30, 255)).save(opaque_path, format='PNG')
    m2 = native_auto._png_alpha_metrics(opaque_path)
    assert m2['alpha_min'] == 255 and m2['transparent_pct'] == 0.0 and m2['transparent_corners'] == 0


def test_native_auto_verify_includes_alpha_metrics_and_backdrop_rule(tmp_path):
    _, store, engine = hub_setup.__wrapped__(tmp_path)
    native_auto.initialize(engine)
    now = time.time()
    job_id = 'a' * 64
    scan_id = 'b' * 64
    brief_id = 'c' * 64
    pet_dir = engine.artwork_checks.pet.root / job_id
    pet_dir.mkdir(parents=True, exist_ok=True)
    png_name = 'non_88_position_1.png'
    im = Image.new('RGBA', (300, 100), (0, 0, 0, 0))
    for x in range(100, 200):
        for y in range(25, 75):
            im.putpixel((x, y), (255, 255, 255, 255))
    im.save(pet_dir / png_name, format='PNG')
    Image.new('RGB', (300, 100), (102, 102, 102)).save(pet_dir / 'non_88_position_1.preview.png', format='PNG')

    import base64
    import io
    buf = io.BytesIO()
    Image.new('RGBA', (10, 10), (255, 255, 255, 255)).save(buf, format='PNG')
    tiny_png_b64 = base64.b64encode(buf.getvalue()).decode('ascii')

    scan_payload = {
        'scan': {
            'artboards': [{'index': 0, 'bounds': [0.0, 0.0, 500.0, -500.0], 'preview': tiny_png_b64}],
            'candidates': [{'id': '0.3', 'kind': 'GroupItem', 'bounds': [100.0, -100.0, 200.0, -200.0], 'width_cm': 2.54, 'height_cm': 0.847, 'live_text_count': 0, 'preview': tiny_png_b64}],
        }
    }
    face = {
        'side': 'position_1',
        'candidate_ids': ['0.3'],
        'candidates': [{'id': '0.3', 'bounds': [100.0, -100.0, 200.0, -200.0]}],
        'width_cm': 2.54,
        'height_cm': 0.847,
        'basis': 'source_layout',
    }
    child_payload = {
        'scan_id': scan_id,
        'brief_id': brief_id,
        'auto_context': 'ctx1',
        'auto_face': face,
        'asset': {'name': 'File in PET nón 88.ai', 'sha256': 'd' * 64, 'relative_path': 'QUYEN/2026-11/originals/x.ai'},
        'pending_pet': {
            'brief_id': brief_id,
            'archive_folder': 'QUYEN',
            'archive_model': 'non_88',
            'plan': {'order_code': 'non_88', 'faces': []},
            'files': [{'name': png_name, 'sha256': 'e' * 64, 'width_cm': 2.54, 'height_cm': 0.847}],
            'source': {'asset': {'sha256': 'd' * 64}},
        },
    }
    with store.db() as db:
        db.execute('INSERT INTO design_briefs VALUES(?,?,?,?,?,?,?)', (brief_id, 'r1', 'wa-1', 'g1', 5, json.dumps({'id': brief_id}), now))
        db.execute('INSERT INTO native_selections VALUES(?,?,?,?,?,?)', (scan_id, brief_id, 'wa-1', 'candidates_ready', json.dumps(scan_payload), now))
        db.execute('INSERT INTO native_selections VALUES(?,?,?,?,?,?)', (job_id, brief_id, 'wa-1', 'png_check_queued', json.dumps(child_payload), now))

    captured = {}

    def fake_ask_once(_e, _r, _p, _stage, prompt, parts, _schema):
        captured['prompt'] = prompt
        captured['parts'] = parts
        return {'pass': True, 'issues': [], 'review_warnings': []}

    with patch.object(native_auto, 'ask_once', side_effect=fake_ask_once), \
         patch.object(native_auto, 'resolve', side_effect=lambda _e, _r, _p, _s, res, *_a: res), \
         patch.object(engine.artwork_checks.pet.workflow, 'current', return_value=True):
        native_auto.verify(engine, {'id': job_id, 'brief_id': brief_id, 'account': 'wa-1', 'created': now, 'payload': json.dumps(child_payload)}, child_payload, {'refs': ['file_metadata']})

    assert 'PREVIEW_BACKDROP_RULE' in captured['prompt']
    assert '#666666' in captured['prompt']
    texts = [pt['text'] for pt in captured['parts'] if isinstance(pt, dict) and 'text' in pt]
    assert any(t.startswith('ALPHA_VERIFIED_BY_CODE ') and '"transparent_corners": 4' in t for t in texts)
    assert any('synthetic #666666 grey backdrop' in t for t in texts)


def test_editable_and_pet_folders_align_with_archive_model():
    fleet_paths = _load_worker_module('fleet_paths_align_test', 'fleet_paths.py')
    asset_name = 'File in PET nón 88.ai'
    evid = '8b369ce44981dd978d1a9ad7b305c7f789215be6bd87dc4be98432f4143d2a28'
    archive_model = code_name(asset_name.rsplit('.', 1)[0])
    assert archive_model == 'non_88'

    hub_rel = output_relative(
        {
            'id': 'f' * 64,
            'archive_folder': 'QUYEN',
            'archive_model': archive_model,
            'plan': {'order_code': archive_model},
            'source': {'editable_version_id': evid},
        },
        'pet-exports',
        'local-backup',
    )
    assert hub_rel == f'QUYEN/DESIGNER/non_88/versions/{evid}/worker-results/local-backup'

    if fleet_paths is not None:
        job_with_model = {'asset': {'name': asset_name}, 'archive_model': archive_model}
        worker_model = fleet_paths.ascii_model(job_with_model.get('archive_model') or job_with_model['asset']['name'].rsplit('.', 1)[0])
        assert worker_model == designer_folder_name(archive_model) == 'non_88'
        legacy_job = {'asset': {'name': asset_name}}
        legacy_model = fleet_paths.ascii_model(legacy_job.get('archive_model') or legacy_job['asset']['name'].rsplit('.', 1)[0])
        assert legacy_model == 'FileinPETnon88'
