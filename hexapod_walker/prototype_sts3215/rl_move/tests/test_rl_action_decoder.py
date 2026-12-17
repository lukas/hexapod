"""Hardware policies require an explicit action-to-joint contract."""
from types import SimpleNamespace
import numpy as np
import pytest
from rl_move.action_decoder import joint_action_decoder_from_cfg


def test_runtime_policy_refuses_missing_map_and_uses_explicit_map(monkeypatch):
    from linux_control import rl_policy
    from hexapod_core.joint_frame import JOINT_CONTRACT
    meta = {"joint_frame": "robot_abs", "joint_contract": JOINT_CONTRACT}
    model = SimpleNamespace(meta=meta, recurrent=False)
    monkeypatch.setattr(rl_policy, "load_np_policy", lambda _path: model)
    with pytest.raises(ValueError, match="missing action_decoder"):
        rl_policy.NumpyPolicy()
    meta["action_decoder"] = joint_action_decoder_from_cfg({})
    policy = rl_policy.NumpyPolicy()
    np.testing.assert_allclose(
        np.rad2deg(policy.action_decoder.decode(np.zeros(18))),
        [0., -20., 65.] * 6, atol=1e-12)
