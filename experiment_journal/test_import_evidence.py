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
