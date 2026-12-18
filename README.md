# Robotics projects

This repository contains the current hexapod work plus a small collection of
related robot builds and shared tooling. The hexapod history was extracted
(with full Git history and `exp/*` provenance tags) from the `weird_objects`
monorepo on 2026-08-29.

The top-level `hexapod_walker/` directory is kept intentionally — the RL
orchestrator, Makefiles, and provenance records use repo-root-relative
paths like `hexapod_walker/prototype_sts3215/...`, and preserving the
layout kept the extraction risk-free.

## Project families

- [`hexapod_walker/`](hexapod_walker/) — active hexapods, earlier actuator
  variants, and frozen walker generations.
- [`vehicles/`](vehicles/) — wheeled robot projects that do not share the
  hexapod architecture. The TT-motor kid truck lives here.
- [`tools/`](tools/) — repository-wide utilities used by more than one project.
- [`media/`](media/) — checked-in media referenced by project records.
- Robot Lab v2 (the experiment queue, loop and web/MCP service) lives in
  [lukas/hexapod-lab](https://github.com/lukas/hexapod-lab); it runs against a clone of this repo.

The current robot is
[`hexapod_walker/prototype_sts3215/`](hexapod_walker/prototype_sts3215/): an
18-servo Feetech STS3215 hexapod with MuJoCo/RL, robot control, and an
AprilTag tracker submodule. Start with that project's `README.md` and
`AGENTS.md`. The mechanical design (CAD, BOM, printing, BuildViz) is the
separate repo [lukas/hexapod-cad](https://github.com/lukas/hexapod-cad).

The hexapod has [two parallel walking goals](https://github.com/lukas/hexapod-orchestrator/blob/main/RL_GOALS.md):
smooth joystick control in simulation and on the physical robot by any
effective means, and that same result with walking learned entirely through RL without
demonstrations. The practical path keeps physical builds progressing while
the demonstration-free research continues.

`pyproject.toml` and `uv.lock` at the repository root define the ONE Python
environment for the whole repo: `uv sync` creates `.venv`, and `uv run ...`
uses it from any directory. The prototype packages are installed editable,
so `import rl_move` / `import hexapod_core` / the bare-module style used by
`linux_control/` and `motor_setup/` work without `sys.path` shims. `run.sh`
is the script runner the Makefiles use (it syncs the env, then runs a script
from its own directory).

The autonomous RL orchestrator (watcher, launcher, status server, MCP
server), the research-process rules (`RESEARCH_RULES.md`, `RL_PLAN.md`,
`RL_GOALS.md`, `EMERGENCY_HANDLING.md`, ...) and the runtime state it writes
(ledger, run stories, cycle log) live in their own repo,
[lukas/hexapod-orchestrator](https://github.com/lukas/hexapod-orchestrator). Sim tools here read the ledger
from `$HEXAPOD_STATE_DIR` (`rl_move/ledger.py`).

For the physical trial path, component ownership and evidence handoff, see
[experiment execution](hexapod_walker/prototype_sts3215/rl_move/scripts/EXPERIMENT_RUNNER.md).

After a fresh clone, initialize the tracker submodule:

```sh
git submodule update --init --recursive
```

## Conventions

See `AGENTS.md` (uv, BuildViz, hardware safety) and `.cursor/rules/`
(local dev environment, worktrees, STS3215 hardware safety).
