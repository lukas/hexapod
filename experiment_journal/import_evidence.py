"""Import finalized local campaign evidence without touching cameras or robots.

Run with `uv run python experiment_journal/import_evidence.py` from a checkout.
The historical December 16 seed is intentionally evidence-specific. New events
belong in the journal append API; this importer never infers success from filenames.
"""
from __future__ import annotations

import argparse
import csv
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import time
from datetime import datetime, timezone
from fractions import Fraction

CAMPAIGN = Path.home() / '.hexapod/experiments/hexapod2-autonomy-20261216'
DEFAULT_ROOTS = [CAMPAIGN, *[Path('/tmp') / ('hexapod2-' + part + '-20261216') for part in (
    'walk-comparison', 'cable-recovery', 'post-candidate-lower',
    'post-candidate-lower-attempt2', 'controlled-grounding')]]
ALLOWED = {'.mp4', '.jpg', '.png', '.json', '.jsonl', '.csv', '.txt', '.log', '.py'}


def read_json(path):
    return json.loads(Path(path).read_text())


def iso(value):
    if value in (None, ''):
        return None
    return datetime.fromtimestamp(float(value), timezone.utc).isoformat(timespec='milliseconds')


def number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def sha256(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def signature(path):
    stat = path.stat()
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


def open_files(root):
    result = subprocess.run(['lsof', '-Fn', '+D', str(root)], capture_output=True, text=True)
    if result.returncode not in (0, 1):
        raise RuntimeError(f'lsof failed for {root}: {result.stderr.strip()}')
    return {str(Path(line[1:]).resolve()) for line in result.stdout.splitlines() if line.startswith('n')}


def probe(path):
    result = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0',
        '-show_entries', 'stream=width,height,avg_frame_rate,nb_frames',
        '-show_entries', 'format=duration', '-of', 'json', str(path)],
        capture_output=True, text=True, timeout=20, check=True)
    data = json.loads(result.stdout)
    video = data['streams'][0]
    fps = float(Fraction(video['avg_frame_rate']))
    duration = float(data['format']['duration'])
    if fps <= 0 or duration <= 0:
        raise ValueError('Video has no finalized frames/duration')
    return {'width': video['width'], 'height': video['height'], 'fps': fps,
            'duration_seconds': duration, 'frame_count': int(video.get('nb_frames', 0))}


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.partial')
    temporary.write_text(json.dumps(value, separators=(',', ':'), allow_nan=False) + '\n')
    os.chmod(temporary, 0o600)
    temporary.replace(path)


def timestamps_for(video):
    candidates = [video.with_name(video.stem + '-timestamps.csv')]
    if video.name == 'camera_raw.mp4':
        candidates.insert(0, video.with_name('camera_timestamps.csv'))
    if video.name.startswith('camera-'):
        candidates.insert(0, video.with_name('timestamps-' + video.stem.split('-')[-1] + '.csv'))
    if video.name == 'close-comparison.mp4':
        candidates.insert(0, video.with_name('close-timestamps.csv'))
    return next((path for path in candidates if path.exists()), None)


def frame_index(csv_path, fps):
    """Keep source time separate from receipt and playback presentation time."""
    frames, gaps = [], []
    previous = None
    for row in csv.DictReader(Path(csv_path).open(newline='')):
        frame = int(row['frame'])
        captured = number(row.get('capture_unix_s'))
        received = number(row.get('unix_s'))
        entry = {'offset_seconds': frame / fps, 'captured_at': iso(captured),
                 'received_at': iso(received), 'sequence': None}
        if captured is None:
            entry['gap'] = 'source timestamp missing'
        elif previous is not None:
            if captured < previous:
                entry['gap'] = 'source clock regressed'
                gaps.append({'start_at': iso(captured), 'end_at': iso(previous),
                             'duration_seconds': previous - captured, 'reason': entry['gap']})
            elif captured == previous:
                entry['repeated_source_frame'] = True
            elif captured - previous > max(.75, 3 / fps):
                gaps.append({'start_at': iso(previous), 'end_at': iso(captured),
                             'duration_seconds': captured - previous,
                             'reason': 'gap between source captures'})
        frames.append(entry)
        if captured is not None:
            previous = captured
    return {'frames': frames, 'gaps': gaps, 'timestamp_basis': 'capture_unix_s',
            'playback_basis': 'frame index / encoded frame rate; repeated captures retained'}


def feedback_sample(item):
    feedback = item.get('feedback', item)
    source = number(feedback.get('health_t_unix', feedback.get('t_unix')))
    if source is None:
        return None
    joints = feedback.get('joints', [])
    def vals(key):
        return [float(j[key]) for j in joints if number(j.get(key)) is not None]
    currents, volts, temps = vals('cur_a'), vals('volt'), vals('temp_c')
    sample = {'source_at': iso(source), 'health_source_at': iso(source),
        'imu_source_at': iso(feedback.get('imu_t_unix', source)),
        'position_source_at': iso(feedback.get('position_t_unix', source)),
        'received_at': iso(item.get('received')), 'sequence': feedback.get('snapshot_seq'),
        'voltage': min(volts) if volts else None,
        'current_ma': max(currents) * 1000 if currents else None,
        'max_temp_c': max(temps) if temps else None,
        'roll_deg': number(feedback.get('roll_deg')), 'pitch_deg': number(feedback.get('pitch_deg')),
        'position_deg': [j.get('deg') for j in joints], 'live': feedback.get('live')}
    return sample


def telemetry(paths):
    samples = []
    for path in paths:
        if path.suffix == '.jsonl':
            for line in path.read_text().splitlines():
                try:
                    sample = feedback_sample(json.loads(line))
                except (ValueError, TypeError):
                    continue
                if sample:
                    samples.append(sample)
        elif path.suffix == '.json':
            data = read_json(path)
            for item in data if isinstance(data, list) else [data]:
                sample = feedback_sample(item)
                if sample:
                    samples.append(sample)
        elif path.suffix == '.csv':
            for row in csv.DictReader(path.open(newline='')):
                source = number(row.get('unix_s'))
                if source is None:
                    continue
                # unix_s is the controller's recorded wall time. Ages preserve
                # sensor timing when they are present instead of hiding lag.
                sample = {'source_at': iso(source), 'timestamp_basis': 'controller unix_s',
                    'position_source_at': iso(source - (number(row.get('position_age_ms')) or 0) / 1000),
                    'imu_source_at': iso(source - (number(row.get('imu_age_ms')) or 0) / 1000),
                    'current_ma': (number(row.get('max_cur_a')) * 1000 if number(row.get('max_cur_a')) is not None else None),
                    'max_temp_c': number(row.get('max_temp_c')), 'voltage': number(row.get('min_voltage_v')),
                    'roll_deg': number(row.get('uncal_roll_deg', row.get('roll_deg'))),
                    'pitch_deg': number(row.get('uncal_pitch_deg', row.get('pitch_deg')))}
                if any(sample.get(k) is not None for k in ['current_ma', 'roll_deg', 'voltage']):
                    samples.append(sample)
    unique = {json.dumps(sample, sort_keys=True): sample for sample in samples}
    return {'samples': sorted(unique.values(), key=lambda sample: sample['source_at']),
            'current_metric': 'maximum single servo current, not total bus current',
            'clock_limit': 'Source wall clocks retained; no clock-offset calibration is assumed.'}


class Importer:
    def __init__(self, destination, roots, budget_bytes=1024**3):
        self.destination = Path(destination).expanduser()
        self.roots = [Path(root).expanduser() for root in roots]
        self.budget_bytes = budget_bytes
        self.imported = {}
        self.skipped = []
        self.videos = []
        self.destination.mkdir(parents=True, exist_ok=True)
        os.chmod(self.destination, 0o700)

    def url(self, path):
        return '/' + str(path.relative_to(self.destination))

    def copy_finalized(self):
        # Serialize import copies and index merges, including repeated --root runs.
        with (self.destination / '.import.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self._copy_finalized()
            self._publish_indexes()

    def _copy_finalized(self):
        for binary in ['lsof', 'ffprobe']:
            if not shutil.which(binary):
                raise RuntimeError(f'{binary} is required to verify finalized evidence; install it before importing.')
        candidates, opened, pending_videos = {}, set(), []
        for root in self.roots:
            if not root.is_dir():
                self.skipped.append({'path': str(root), 'reason': 'source directory missing'})
                continue
            opened.update(open_files(root))
            for source in root.rglob('*'):
                if source.is_file() and source.suffix in ALLOWED:
                    candidates[source] = (root, signature(source))
        time.sleep(.3)
        imported_root = self.destination / 'assets/imported'
        total = sum(p.stat().st_size for p in imported_root.rglob('*') if p.is_file())
        for source, (root, before) in candidates.items():
            try:
                if str(source.resolve()) in opened or signature(source) != before or time.time_ns() - before[2] < 2_000_000_000:
                    raise ValueError('source is open or still changing')
                metadata = probe(source) if source.suffix == '.mp4' else None
                digest = sha256(source)
                target = self.destination / 'assets/imported' / root.name / source.relative_to(root)
                if target.exists():
                    if sha256(target) != digest:
                        target = target.with_name(target.stem + '-' + digest[:12] + target.suffix)
                if not target.exists():
                    if total + before[1] > self.budget_bytes:
                        raise ValueError('historical evidence storage budget reached; originals retained')
                    target.parent.mkdir(parents=True, exist_ok=True)
                    temporary = target.with_suffix(target.suffix + '.partial')
                    shutil.copyfile(source, temporary)
                    if signature(source) != before or sha256(temporary) != digest:
                        temporary.unlink(missing_ok=True)
                        raise ValueError('source changed during copy')
                    os.chmod(temporary, 0o600)
                    temporary.replace(target)
                    total += before[1]
                record = {'source': str(source), 'path': self.url(target), 'sha256': digest, 'bytes': before[1]}
                self.imported[str(source)] = record
                if metadata:
                    pending_videos.append((source, target, metadata))
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
                self.skipped.append({'path': str(source), 'reason': str(error)})
        # Parse only immutable timestamp copies after all sources were checked.
        # An open/changing CSV cannot smuggle unfinalized timing into a valid video.
        for source, target, metadata in pending_videos:
            media = {**metadata, 'url': self.url(target), 'label': source.name,
                     'start_at': None, 'notable': True, 'source_path': str(source),
                     'resolution_note': 'Actual encoded resolution; not native camera resolution.'}
            timestamps = timestamps_for(source)
            timestamp_record = self.imported.get(str(timestamps))
            if timestamp_record:
                try:
                    finalized_csv = self.destination / timestamp_record['path'].lstrip('/')
                    index = frame_index(finalized_csv, metadata['fps'])
                    # Keep existing event links stable if a later CSV version changes.
                    sidecar = target.with_name(target.stem + '-frames-' + timestamp_record['sha256'][:12] + '.json')
                    sidecar_bytes = len((json.dumps(index, separators=(',', ':'), allow_nan=False) + '\n').encode())
                    previous_bytes = sidecar.stat().st_size if sidecar.exists() else 0
                    if total + sidecar_bytes - previous_bytes > self.budget_bytes:
                        raise ValueError('historical evidence storage budget reached before frame index')
                    atomic_json(sidecar, index)
                    total += sidecar_bytes - previous_bytes
                    media['frames_url'] = self.url(sidecar)
                    media['gaps'] = index['gaps']
                    media['start_at'] = next((f['captured_at'] for f in index['frames'] if f['captured_at']), None)
                except (OSError, ValueError, KeyError) as error:
                    self.skipped.append({'path': str(timestamps), 'reason': 'Video timing unavailable: ' + str(error)})
            elif timestamps:
                self.skipped.append({'path': str(timestamps), 'reason': 'Timestamp source was not finalized; video retained without synchronization'})
            media['sync_note'] = 'Per-frame source timestamps retained.' if media.get('frames_url') else 'Finalized source frame timestamps unavailable; video is not synchronized.'
            self.videos.append(media)

    def _publish_indexes(self):
        manifest_path = self.destination / 'import-manifest.json'
        previous = read_json(manifest_path) if manifest_path.exists() else {}
        files = {(item['source'], item['sha256'], item['path']): item
                 for item in previous.get('files', [])}
        files.update({(item['source'], item['sha256'], item['path']): item
                      for item in self.imported.values()})
        skipped = {(item['path'], item['reason']): item
                   for item in [*previous.get('skipped', []), *self.skipped]}
        imported_root = self.destination / 'assets/imported'
        total = sum(p.stat().st_size for p in imported_root.rglob('*') if p.is_file())
        atomic_json(manifest_path, {**previous, 'imported_at': iso(time.time()),
            'files': list(files.values()), 'skipped': list(skipped.values()), 'bytes': total,
            'historical_budget_bytes': self.budget_bytes})
        recordings_path = self.destination / 'imported-recordings.json'
        recordings = read_json(recordings_path) if recordings_path.exists() else {}
        by_url = {item['url']: item for item in recordings.get('recordings', [])}
        for item in self.videos:
            prior = by_url.get(item['url'])
            if prior and prior.get('frames_url') and not item.get('frames_url'):
                continue  # Keep a previously verified sync when today's CSV is open.
            by_url[item['url']] = item
        atomic_json(recordings_path, {**recordings, 'recordings': list(by_url.values())})

    def evidence(self, *paths):
        output = []
        for path in paths:
            record = self.imported.get(str(path))
            if record:
                output.append({'path': record['path'], 'label': str(Path(path).name),
                               'sha256': record['sha256'], 'source_path': str(path)})
        return output

    def event(self, ident, title, source_paths, media_paths=(), telemetry_paths=(), **details):
        if not all(str(path) in self.imported for path in source_paths):
            raise ValueError(f'{ident}: required evidence is unavailable or unfinished')
        media = [dict(v) for p in media_paths for v in self.videos if v['source_path'] == str(p)]
        tele = telemetry([Path(p) for p in telemetry_paths if str(p) in self.imported])
        telemetry_url = None
        if tele['samples']:
            target = self.destination / 'assets/imported' / (ident + '.telemetry.json')
            atomic_json(target, tele)
            telemetry_url = self.url(target)
            for item in media:
                item['telemetry_url'] = telemetry_url
        occurred = details.pop('occurred_at', None)
        basis = details.pop('timestamp_basis', None)
        if occurred is None and tele['samples']:
            occurred = tele['samples'][0]['source_at']
            basis = 'first available controller telemetry sample for this event'
        if occurred is None and media:
            occurred = media[0].get('start_at')
            basis = 'first available source camera capture for this event'
        return {'id': ident, 'title': title, 'occurred_at': occurred,
            'timestamp_basis': basis or 'Event time unavailable in source evidence; no receipt time substituted.',
            'timestamp_note': basis or 'Event time unavailable in source evidence; no receipt time substituted.',
            'kind': 'experiment', 'environment': 'hardware', 'status': 'completed',
            'summary': '', 'hypothesis': '', 'action': '', 'expected': '', 'observed': '',
            'correction': '', 'tags': [], 'evidence': self.evidence(*source_paths),
            'media': media, 'telemetry_url': telemetry_url, **details}

    def seed_december16(self):
        c = CAMPAIGN
        w = Path('/tmp/hexapod2-walk-comparison-20261216')
        cable = Path('/tmp/hexapod2-cable-recovery-20261216')
        ground = Path('/tmp/hexapod2-controlled-grounding-20261216')
        events = []
        lower = c / 'learned-recovery-trial'
        rise = c / 'folded-rise-trial'
        low_result, rise_result = read_json(lower/'result.json'), read_json(rise/'result.json')
        assert low_result['ok'] and low_result['held_pose'] and low_result['landing_unverified']
        assert rise_result['ok'] and rise_result['stood'] and not rise_result['fell']
        for ident, title, directory, video, summary, observed, correction in [
            ('h2-20261216-learned-lower', 'Learned lower completed and held', lower, 'close-recovery.mp4',
             '12-second learned lower completed; landing remained unverified.',
             f"{low_result['ticks']} ticks completed, maximum servo current {low_result['max_current_a']} A, held_pose=true, limped=false.",
             'Keep support until contact is verified; this run alone does not establish a safe torque release.'),
            ('h2-20261216-folded-rise', 'Learned rise from folded rest completed', rise, 'close.mp4',
             'A 15-second learned rise completed from an evaluated measured folded pose.',
             f"stood=true, fell=false, {rise_result['ticks']} ticks, maximum servo current {rise_result['max_current_a']} A; measured cadence 49.974 Hz.",
             'One completed rise is not repeated lifecycle reliability.')]:
            trial = next(directory.glob('rl_walk_trial_*'))
            events.append(self.event(ident, title, [directory/'result.json', c/'campaign.json'],
                [directory/video, trial/'camera_raw.mp4'], list(trial.glob('feedback.jsonl')),
                summary=summary, hypothesis='The evaluated measured-pose entry can support the learned transition.',
                action='Execute the bounded learned transition and preserve its final support pose.',
                expected='Complete the transition without a fall or an uncontrolled release.', observed=observed,
                correction=correction, tags=['learned', 'held support', 'hardware']))
        champion = w/'champion'
        result = read_json(champion/'result.json')
        debug = next(champion.glob('*debug.jsonl'))
        assert result['ok'] and 'start_replant_tripods' in debug.read_text()
        trial = next(champion.glob('rl_walk_trial_*'))
        events.append(self.event('h2-20261216-champion-walk', 'Champion short walk: scripted entry confound',
            [champion/'result.json', champion/'offline_analysis.json', debug, c/'campaign.json'],
            [trial/'camera_raw.mp4', w/'close-comparison.mp4'], [trial/'feedback.jsonl', next(champion.glob('rl_walk_*.csv'))],
            summary='3-second runner completed at low current, after a scripted tripod replant.',
            hypothesis='The older champion can execute a bounded walk after the rise.',
            action='Run the selected champion with its existing entry path.',
            expected='Stable, smooth translation from the held pose.',
            observed='150 ticks, maximum current 0.38 A, fell=false. Executed 0.08 m/s with rot60=false; request was 0.06 m/s with rot60=true. Translation was not quantified.',
            correction='The scripted replant prevents claiming a fully learned rise-to-walk lifecycle; do not rank walking quality from runner completion alone.',
            tags=['learned', 'scripted entry', 'confounded', 'walking']))
        visual = read_json(cable/'verified-leg-visual-evidence.json')
        assert 'no lead crosses shin' in visual['cable_after_clearance']['observation']
        for name in ['L5-lift-result.json', 'L5-retract-result.json', 'L5-land-result.json']:
            assert read_json(cable/name)['ok']
        events.append(self.event('h2-20261216-cable-clearance', 'Foot cleared from slack power lead',
            [cable/'verified-leg-visual-evidence.json', *[cable/name for name in ['L5-lift-result.json','L5-retract-result.json','L5-land-result.json']]],
            [cable/'L5-lift-camera0.mp4', cable/'L5-lift-camera1.mp4', cable/'clear-and-test-camera0.mp4'],
            list(cable.glob('*after-feedback.json')), occurred_at='2026-12-16T19:38:38.654-08:00',
            timestamp_basis='verified-leg-visual-evidence.json cable_after_clearance.capture_local',
            kind='intervention', summary='Filmed bounded lift, retract and landing cleared the near-right foot from the slack leads.',
            hypothesis='A verified isolated leg movement can clear the nearby slack power lead.',
            action='Identify leg motion visually, then lift, retract and land L5 in bounded movements.',
            expected='Toe lands on the body side of the cable without pulling it.',
            observed=visual['cable_after_clearance']['observation'],
            correction='Clearance was small; this observation does not establish that an arbitrary next stride is safe.',
            tags=['cable', 'recovery', 'filmed', 'scripted intervention']))
        candidate = w/'slew-candidate'
        result, analysis = read_json(candidate/'result.json'), read_json(candidate/'offline_analysis.json')
        assert result['ok'] and analysis['decoder_contract']['trained_center_deg'] == [0,20,100]
        trial = next(candidate.glob('rl_walk_trial_*'))
        events.append(self.event('h2-20261216-candidate-mismatch', 'Candidate crouched under the wrong action decoder',
            [candidate/'result.json', candidate/'offline_analysis.json'], [trial/'camera_raw.mp4', cable/'clear-and-test-camera0.mp4'],
            [trial/'feedback.jsonl', next(candidate.glob('rl_walk_*.csv'))],
            summary='The candidate completed its short runner, but runtime targets differed from its training contract.',
            hypothesis='The slew-smooth candidate may improve the bounded walk.',
            action='Run a 3-second candidate trial, then inspect recorded actions and targets.',
            expected='Training-consistent joint targets and stable translation.',
            observed='150 ticks, maximum servo current 2.58 A. Hip angles fell substantially in the first second. Training zero output was hip 20° / tibia 100°; runtime used hip −20° / tibia 65°.',
            correction='Treat the trial as a decoder integration failure, not valid evidence against the learned weights. Physically retest only after runtime parity is established.',
            tags=['decoder mismatch', 'confounded', 'walking']))
        for suffix, file, peak in [('', 'attempt1-result.json', '0.964'), ('-attempt2', 'result.json', '0.793')]:
            directory = Path('/tmp')/f'hexapod2-post-candidate-lower{suffix}-20261216'
            result = read_json(directory/file)
            assert not result['ok'] and result['held_pose'] and not result['limped']
            trial = next(directory.glob('rl_walk_trial_*'))
            events.append(self.event('h2-20261216-lower-rejected' + suffix, 'Lower entry refused after pose drift' + (' (attempt 2)' if suffix else ''),
                [directory/file], [directory/'close.mp4', trial/'camera_raw.mp4'], [trial/'feedback.jsonl'],
                status='incomplete', summary='The admission check refused the learned lower; the robot kept holding.',
                hypothesis='A newly evaluated measured-pose lower entry can recover the crouched posture.',
                action='Attempt the evaluated lower entry with its admission check.',
                expected='Enter only while measured pose stays inside the evaluated domain.',
                observed=f"{result['error']}; worst drift {peak}°. held_pose=true, limped=false.",
                correction='Do not count this as a completed lower. Continue from a verified supported pose.',
                tags=['recovery', 'incomplete', 'admission refused']))
        assert all(read_json(ground/f'descent{step}-result.json')['ok'] for step in [5,10,15])
        assert (ground/'release-response.txt').read_text().strip() == 'limp'
        after = read_json(ground/'after-release-feedback.json')
        assert max(j['cur_a'] for j in after['joints']) < .02
        events.append(self.event('h2-20261216-grounded-release', 'Controlled descent and low-rest release',
            [*[ground/f'descent{step}-result.json' for step in [5,10,15]],ground/'release-response.txt',ground/'after-release-feedback.json',ground/'release-before-three.json'],
            [ground/'release-camera0.mp4',ground/'release-camera1.mp4',ground/'camera0.mp4',ground/'settle-camera0.mp4'],
            [*ground.glob('*feedback.json'),ground/'release-before-three.json'],
            occurred_at=iso(after['t_unix']), timestamp_basis='after-release-feedback.json t_unix; this marks post-release observation, not command time',
            kind='intervention', summary='5 mm descent increments completed to a low rest, followed by a recorded torque-release response.',
            hypothesis='Small fixed-feet descent increments can obtain a supported low rest.',
            action='Complete 5, 10 and 15 mm descent targets, reduce holding torque, then release.',
            expected='Stable low rest with no forceful drop or cable pull.',
            observed='All three descent responses report success. Release response is “limp”; post-release telemetry shows maximum servo current 0.006 A. The exact 19:55:57.68 release time is controller-reported, not independently timestamped in this response file.',
            correction='The event time shown is the first saved post-release feedback timestamp. Review the attached source-timed video for physical settling and visibility limits.',
            tags=['rest', 'torque release', 'scripted recovery', 'timestamp limitation']))
        report = c/'action-decoder/runtime-parity-eval/report.json'
        parity = read_json(report)
        corrected = next(item for item in parity['summary'] if item['decoder']=='corrected_runtime')
        assert corrected['cases'] == corrected['finished_3s'] == 8
        assert corrected['max_active_decoder_parity_error_rad'] < 1e-12
        events.append(self.event('h2-20261216-decoder-parity', 'Corrected action decoder matches training in simulation',
            [report,c/'action-decoder/manifest.json',c/'action-decoder/actor-parity.json'],
            kind='correction', environment='simulation',
            summary='Explicit decoder metadata and eight finite simulation cases establish runtime mapping parity; hardware retest is pending.',
            hypothesis='Applying the recorded training action decoder removes the erroneous crouching targets.',
            action='Compare legacy and corrected runtime decoding on eight finite pose perturbations.',
            expected='Corrected targets match the training decoder on each sampled learned action.',
            observed='All 8 corrected cases finished 3 seconds. Maximum decoder error was 2.22×10⁻¹⁶ rad; final simulated height 123.8–127.2 mm versus 47.6–62.5 mm under legacy reproduction.',
            correction='No physical completion is established. The report explicitly says the corrected hardware trial has not run; simulation is not cable-clearance or current certification.',
            tags=['simulation', 'decoder', 'hardware retest pending']))
        return events

    def append_events(self, events):
        path = self.destination/'events.jsonl'
        with path.open('a+', encoding='utf-8') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            stream.seek(0)
            existing = {json.loads(line)['id'] for line in stream if line.strip()}
            stream.seek(0, 2)
            added = 0
            for event in events:
                if event['id'] not in existing:
                    stream.write(json.dumps(event, ensure_ascii=False, allow_nan=False) + '\n')
                    existing.add(event['id'])
                    added += 1
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(path, 0o600)
        return added


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--destination', type=Path, default=Path.home()/'.hexapod/journal')
    parser.add_argument('--root', type=Path, action='append')
    parser.add_argument('--budget-gib', type=float, default=1)
    parser.add_argument('--no-seed', action='store_true', help='Copy evidence without campaign-specific event seeds')
    args = parser.parse_args()
    importer = Importer(args.destination, args.root or DEFAULT_ROOTS, int(args.budget_gib * 1024**3))
    importer.copy_finalized()
    events = [] if args.no_seed else importer.seed_december16()
    added = importer.append_events(events)
    print(json.dumps({'imported_files': len(importer.imported), 'videos': len(importer.videos),
                      'skipped': importer.skipped, 'events_added': added, 'destination': str(args.destination)}, indent=2))


if __name__ == '__main__':
    main()
