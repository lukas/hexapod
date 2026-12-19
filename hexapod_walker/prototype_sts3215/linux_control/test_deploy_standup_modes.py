"""Deployment preserves custom mode values before replacing robot files."""
import json
from pathlib import Path
import subprocess

import pytest

from deploy_standup_modes import merge_staged_modes


def test_packaged_updates_and_custom_modes_survive(tmp_path):
    path = tmp_path / "standup_modes.json"
    packaged = {"frame": "packaged frame", "modes": {"step": {"version": 2}}}
    custom = {"keyframes": [{"q_deg": [0., 2., 3.] * 6, "s": .4}],
              "push_starts_at_keyframe": 0, "extra": {"calibrated": True}}
    path.write_text(json.dumps(packaged))
    previous = {"frame": "old frame", "modes": {"step": {"version": 1},
                                               "step_margin2": custom}}
    assert merge_staged_modes(path, json.dumps(previous)) == ["step_margin2"]
    assert json.loads(path.read_text()) == {
        **packaged, "modes": {**packaged["modes"], "step_margin2": custom}}


@pytest.mark.parametrize('bad', ['', '{', 'null', '{}', '{"modes":[]}',
                                '{"modes":{"custom":null}}',
                                '{"modes":{},"modes":{}}',
                                '{"modes":{"custom":{"s":NaN}}}'])
@pytest.mark.parametrize('source', ['robot', 'packaged'])
def test_malformed_modes_refuse_without_modifying_stage(tmp_path, bad, source):
    path = tmp_path / "standup_modes.json"
    good = '{"modes":{"step":{"keyframes":[]}}}'
    before = bad if source == 'packaged' else good
    path.write_text(before)
    with pytest.raises(ValueError, match=f'{source} standup_modes.json.*repair'):
        merge_staged_modes(path, bad if source == 'robot' else good)
    assert path.read_text() == before


def test_missing_remote_modes_are_explicit_first_install(tmp_path):
    manifest = Path(__file__).with_name('deploy_manifest.sh')
    command = 'REMOTE="$1"; source "$2"; eval "$REMOTE_READ_STANDUP_MODES"'
    result = subprocess.run(['bash', '-c', command, 'test', str(tmp_path), str(manifest)],
                            check=True, capture_output=True, text=True)
    assert json.loads(result.stdout) == {'modes': {}}
    (tmp_path / 'linux_control').mkdir()
    (tmp_path / 'linux_control' / 'standup_modes.json').write_text('{broken')
    result = subprocess.run(['bash', '-c', command, 'test', str(tmp_path), str(manifest)],
                            check=True, capture_output=True, text=True)
    assert result.stdout == '{broken'  # read does not silently replace invalid JSON


def test_both_transports_merge_before_remote_mutation():
    folder = Path(__file__).parent
    for name in ('deploy_ssh.sh', 'deploy_adb.sh'):
        source = (folder / name).read_text()
        assert source.index('| merge_deploy_standup_modes') < source.index('$REMOTE_CLEAR_STALE')


@pytest.mark.parametrize('kind', ['directory', 'broken_symlink'])
def test_remote_read_errors_are_not_first_install(tmp_path, kind):
    manifest = Path(__file__).with_name('deploy_manifest.sh')
    path = tmp_path / 'linux_control' / 'standup_modes.json'
    path.parent.mkdir()
    if kind == 'directory':
        path.mkdir()
    else:
        path.symlink_to(tmp_path / 'absent')
    result = subprocess.run(
        ['bash', '-c', 'REMOTE="$1"; source "$2"; eval "$REMOTE_READ_STANDUP_MODES"',
         'test', str(tmp_path), str(manifest)], capture_output=True, text=True)
    assert result.returncode != 0 and not result.stdout


def test_shared_merge_rewrites_receipt_after_effective_modes(tmp_path):
    folder = Path(__file__).parent
    (tmp_path / 'linux_control').mkdir()
    path = tmp_path / 'linux_control' / 'standup_modes.json'
    path.write_text('{"modes":{"step":{}}}')
    command = '''
REMOTE=/unused
source "$2/deploy_manifest.sh"
uv() { shift 2; "$PYTHON" "$@"; }
write_deploy_record() { cp "$1/linux_control/standup_modes.json" "$1/receipt-payload.json"; }
merge_deploy_standup_modes "$1" "$2"
'''
    import os
    import sys
    result = subprocess.run(['bash', '-c', command, 'test', str(tmp_path), str(folder)],
                            input='{"modes":{"step_margin2":{"value":42}}}',
                            env={**os.environ, 'PYTHON': sys.executable},
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / 'receipt-payload.json').read_text() == path.read_text()
    assert json.loads(path.read_text())['modes']['step_margin2'] == {'value': 42}


@pytest.mark.parametrize('failure', ['fetch', 'json'])
def test_read_or_merge_failure_blocks_remote_mutation(tmp_path, failure):
    import os
    import sys
    folder = Path(__file__).parent
    (tmp_path / 'linux_control').mkdir()
    path = tmp_path / 'linux_control' / 'standup_modes.json'
    path.write_text('{"modes":{"step":{}}}')
    command = '''
set -euo pipefail
REMOTE=/unused
source "$2/deploy_manifest.sh"
uv() { shift 2; "$PYTHON" "$@"; }
write_deploy_record() { :; }
fetch() { if [ "$FAILURE" = fetch ]; then printf '%s' '{"modes":{}}'; return 1; else printf '{bad'; fi; }
fetch | merge_deploy_standup_modes "$1" "$2"
touch "$1/remote-mutated"
'''
    result = subprocess.run(['bash', '-c', command, 'test', str(tmp_path), str(folder)],
                            env={**os.environ, 'PYTHON': sys.executable, 'FAILURE': failure},
                            capture_output=True, text=True)
    assert result.returncode != 0
    assert not (tmp_path / 'remote-mutated').exists()
