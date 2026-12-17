"""Mechanics tests for evidence time and append safety; no campaign artifacts."""
import json
from pathlib import Path
from experiment_journal.import_evidence import Importer, feedback_sample, frame_index


def test_frame_time_uses_capture_and_encoded_index(tmp_path):
    source = tmp_path / 'times.csv'
    source.write_text('frame,elapsed_s,unix_s,capture_unix_s\n0,0,1002,1000\n1,1,1003,1000\n2,2,1004,\n3,3,1005,1004\n')
    index = frame_index(source, 10)
    assert index['frames'][1]['offset_seconds'] == .1
    assert index['frames'][1]['repeated_source_frame']
    assert index['frames'][2]['captured_at'] is None
    assert index['frames'][2]['received_at'] is not None
    assert index['gaps'][0]['duration_seconds'] == 4


def test_feedback_retains_sensor_sources_and_does_not_invent_from_receipt():
    assert feedback_sample({'received': 1005, 'feedback': {}}) is None
    sample = feedback_sample({'received': 1005, 'feedback': {'t_unix': 1000,
        'health_t_unix': 1001, 'imu_t_unix': 1002, 'position_t_unix': 1003,
        'joints': [{'cur_a': .12, 'temp_c': 35, 'volt': 12.1}]}})
    assert len({sample[k] for k in ['source_at', 'imu_source_at', 'position_source_at', 'received_at']}) == 4
    assert sample['current_ma'] == 120


def test_append_is_idempotent_without_rewriting(tmp_path):
    importer = Importer(tmp_path, [])
    event = {'id': 'example', 'title': 'original'}
    assert importer.append_events([event]) == 1
    original = (tmp_path/'events.jsonl').read_bytes()
    assert importer.append_events([dict(event, title='changed')]) == 0
    assert (tmp_path/'events.jsonl').read_bytes() == original
    assert importer.append_events([{'id':'correction', 'title':'explicit correction'}]) == 1
    assert (tmp_path/'events.jsonl').read_bytes().startswith(original)


def test_safe_import_skips_open_source_and_preserves_original(tmp_path, monkeypatch):
    source, destination = tmp_path/'source', tmp_path/'destination'
    source.mkdir()
    video = source/'recording.mp4'
    video.write_bytes(b'writer owns this')
    from experiment_journal import import_evidence as module
    monkeypatch.setattr(module, 'open_files', lambda _: {str(video.resolve())})
    monkeypatch.setattr(module.time, 'sleep', lambda _: None)
    importer = Importer(destination, [source])
    importer.copy_finalized()
    assert importer.imported == {}
    assert 'open' in importer.skipped[0]['reason']
    assert video.read_bytes() == b'writer owns this'


def test_native_png_evidence_preserves_bytes_and_budget_provenance(tmp_path, monkeypatch):
    import hashlib
    import os
    from experiment_journal import import_evidence as module

    monkeypatch.setattr(module, 'open_files', lambda _: set())
    monkeypatch.setattr(module.time, 'sleep', lambda _: None)
    source, destination = tmp_path/'source', tmp_path/'journal'
    source.mkdir()
    image = source/'native-crop.png'
    contents = b'\x89PNG\r\n\x1a\noriginal evidence bytes'
    image.write_bytes(contents)
    os.utime(image, (1, 1))
    importer = Importer(destination, [source], budget_bytes=len(contents))
    importer.copy_finalized()

    manifest = json.loads((destination/'import-manifest.json').read_text())
    assert len(manifest['files']) == 1
    record = manifest['files'][0]
    assert (destination/record['path'].lstrip('/')).read_bytes() == contents
    assert record['sha256'] == hashlib.sha256(contents).hexdigest()
    assert manifest['bytes'] == len(contents)
    assert image.read_bytes() == contents
    assert importer.videos == []


def test_importing_new_roots_preserves_library_and_provenance(tmp_path, monkeypatch):
    import os
    from experiment_journal import import_evidence as module
    monkeypatch.setattr(module, 'open_files', lambda _: set())
    monkeypatch.setattr(module.time, 'sleep', lambda _: None)
    monkeypatch.setattr(module.shutil, 'which', lambda binary: '/test/' + binary)
    monkeypatch.setattr(module, 'probe', lambda _: {'width':640,'height':360,'fps':10,
                                                'duration_seconds':1,'frame_count':10})
    destination = tmp_path/'journal'
    routine = destination/'assets/routine'
    routine.mkdir(parents=True)
    (routine/'outside-import-budget.mp4').write_bytes(b'x' * 1000)
    originals = []
    for name in ['first', 'second']:
        source = tmp_path/name
        source.mkdir()
        video = source/'clip.mp4'
        video.write_bytes(name.encode())
        os.utime(video, (1,1))
        importer = Importer(destination, [source], budget_bytes=20)
        importer.copy_finalized()
        assert importer.skipped == []
        originals.extend(importer.imported.values())
    manifest = json.loads((destination/'import-manifest.json').read_text())
    library = json.loads((destination/'imported-recordings.json').read_text())
    assert manifest['files'] == originals
    assert manifest['bytes'] == len(b'firstsecond')
    assert {item['url'] for item in library['recordings']} == {item['path'] for item in originals}
    # Reimport a changed source without losing provenance for its old version.
    video.write_bytes(b'updated')
    os.utime(video, (1,1))
    Importer(destination, [source], budget_bytes=20).copy_finalized()
    manifest = json.loads((destination/'import-manifest.json').read_text())
    assert len(manifest['files']) == 3
    assert len(json.loads((destination/'imported-recordings.json').read_text())['recordings']) == 3
    assert (destination/originals[1]['path'].lstrip('/')).read_bytes() == b'second'


def test_open_timestamp_csv_leaves_finalized_video_unsynchronized(tmp_path, monkeypatch):
    import os
    from experiment_journal import import_evidence as module
    source = tmp_path/'source'
    source.mkdir()
    video, times = source/'camera0.mp4', source/'camera0-timestamps.csv'
    video.write_bytes(b'finalized')
    times.write_text('frame,elapsed_s,unix_s,capture_unix_s\n0,0,1002,1000\n')
    for path in [video, times]:
        os.utime(path, (1,1))
    monkeypatch.setattr(module, 'open_files', lambda _: {str(times.resolve())})
    monkeypatch.setattr(module.time, 'sleep', lambda _: None)
    monkeypatch.setattr(module.shutil, 'which', lambda binary: '/test/' + binary)
    monkeypatch.setattr(module, 'probe', lambda _: {'width':640,'height':360,'fps':10,
                                                'duration_seconds':1,'frame_count':10})
    importer = Importer(tmp_path/'journal', [source])
    importer.copy_finalized()
    assert len(importer.videos) == 1
    assert importer.videos[0]['start_at'] is None
    assert 'frames_url' not in importer.videos[0]
    assert 'not synchronized' in importer.videos[0]['sync_note']
    assert str(times) not in importer.imported
    assert any('not finalized' in item['reason'] for item in importer.skipped)


def test_reimport_keeps_verified_sync_when_current_timestamps_open(tmp_path, monkeypatch):
    from experiment_journal import import_evidence as module
    importer = Importer(tmp_path, [])
    prior = {'url':'/assets/imported/clip.mp4','frames_url':'/assets/imported/frames-old.json',
             'start_at':'2026-12-16T19:55:55-08:00','sync_note':'verified source timing'}
    module.atomic_json(tmp_path/'imported-recordings.json', {'recordings':[prior]})
    importer.videos = [{'url':prior['url'], 'start_at':None, 'sync_note':'unavailable'}]
    importer._publish_indexes()
    assert json.loads((tmp_path/'imported-recordings.json').read_text())['recordings'] == [prior]
