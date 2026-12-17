"""Bounded local continuation must isolate checkpoints and parse its batch."""
def test_cli_selects_isolated_output_and_explicit_minibatch(monkeypatch, tmp_path):
    from rl_move.sim import train_ppo_sim as trainer
    monkeypatch.setattr(trainer, "POLICY_DIR", trainer.POLICY_DIR)
    monkeypatch.setattr(trainer, "LINEAGE_FILE", trainer.LINEAGE_FILE)
    captured = {}

    def fake_train(args):
        captured.update(batch_size=args.batch_size, n_envs=args.n_envs,
                        output=trainer.POLICY_DIR, lineage=trainer.LINEAGE_FILE)
        return 0

    monkeypatch.setattr(trainer, "train", fake_train)
    assert trainer.main(["--n-envs", "4", "--batch-size", "512",
                         "--output-dir", str(tmp_path)]) == 0
    assert captured == {"batch_size": 512, "n_envs": 4,
                        "output": tmp_path, "lineage": tmp_path / "lineage.json"}
