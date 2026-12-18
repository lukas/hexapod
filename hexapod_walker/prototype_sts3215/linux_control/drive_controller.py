"""STS3215 drive loop: web/xbox command lines → TripodGait → FeetechBus.

Runs on the Uno Q Linux side. Prefer the MCU UART bridge (FE-URT on D0/D1);
fall back to a USB URT-2 if present.  Command language mirrors the v1
firmware enough that the web UI can stay familiar:

  ARM / X              arm torque / emergency limp
  P                    stand / park (planted stance)
  C                    centre all joints to 0°
  J vx vy omega [gait] live drive (vx,vy in mm/s; omega rad/s)
  K <lift_mm>          swing foot lift
  GTUNE key=value ...  tune GAIT 0 high-step tripod while stopped. Keys:
                       period, lift, stride, ramp, vx, vy, omega.
  GAIT <id> [alpha]    pick the walk gait: 0 = tripod (body-frame drag,
                       legacy), 1 = no-slip world-pinned tripod
                       (noslip_gait), 2 = no-slip RIPPLE (opposite
                       pairs, 4 feet down), 3 = no-slip WAVE (one leg
                       at a time, 5 feet down — steadiest, slowest),
                       4 = SE2 TETRAPOD (se2_foot_gait: per-leg
                       workspaces, Bézier swings, command auto-scaled
                       to reach), 5 = SE2 WAVE (same engine, one leg
                       at a time), 6 = SE2 CPG (same engine, loaded
                       parameters from a `cpg_controller_*.json`
                       search-track artifact — refused until CPGLOAD
                       picks one), 7 = no-slip CLAMP-FIT tripod
                       (smoothest measured timing under the servo clamp),
                       8 = middle-tuck quad crawl (middle legs up,
                       front/rear legs crawl), 9 = fluid no-slip tripod
                       (continuous body, near-zero shift/dwell), 10 = faster
                       fluid no-slip tripod with lower foot lift;
                       alpha 0..1 = body-motion overlap
                       for gait 1 (0 = step-then-shift, 1 =
                       continuous; ripple/wave/SE2/CPG run their
                       presets and ignore it). Swaps are refused while
                       walking — send J 0 0 0 first; alpha alone
                       retunes the live no-slip tripod at the next
                       phase boundary.
  CPGLIST              list available `cpg_controller_*.json` artifacts
                       (cpg track exports, `linux_control/policies` and
                       `rl_move/sim/policies`).
  CPGLOAD <name>       load one artifact's gait/period/swing_frac/lift/
                       cmd_tau/workspace_margin (does not swap gaits by
                       itself — send GAIT 6 after loading).
  # <j> <deg>          set one joint
  Q <j> <amp>          wiggle one joint
  HOLD                 freeze at present pose
"""
from __future__ import annotations

import os
import math
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
VENDOR = HERE / "vendor"
MOTOR_SETUP = HERE.parent / "motor_setup"
ROOT = HERE.parent

# Prefer vendored SDK (offline Uno Q), then canonical motor_setup, then
# linux_control itself. reversed(): each insert(0) puts the LAST-inserted
# first, so iterate the priority list back-to-front. (The urt2_setup
# bundle entries were retired 2026-08-29 — that duplicate tree is gone,
# so there is exactly one copy of every module and nothing to shadow.)
for p in reversed((str(VENDOR), str(MOTOR_SETUP), str(HERE), str(ROOT))):
    if Path(p).is_dir() and p not in sys.path:
        sys.path.insert(0, p)

from feetech_bus import (  # noqa: E402
    ADDR_TORQUE_ENABLE, BAUD_DEFAULT, N_JOINTS, SERVO_IDS, WALK_ACC,
    WALK_SPEED, deg_to_count, joint_to_servo_id, normalize_acc,
    normalize_speed, standing_pose_degrees,
)
from cpg_controller_loader import (  # noqa: E402
    list_cpg_controllers as _list_cpg_controllers,
    load_cpg_controller as _load_cpg_controller,
)
from mcu_feetech_bus import McuFirmwareError, open_feetech_bus  # noqa: E402
from hexapod_core.noslip_gait import NoSlipGait  # noqa: E402
from hexapod_core.scripted_walk_contract import (  # noqa: E402
    SCRIPTED_WALK_ACC_UNITS,
    SCRIPTED_WALK_CONTROL_HZ,
    SCRIPTED_WALK_DT_S,
    SCRIPTED_WALK_SPEED_COUNTS_S,
)
from hexapod_core.se2_foot_gait import SE2FootGait  # noqa: E402
from hexapod_core.tripod_gait import TripodGait  # noqa: E402
from hexapod_core.demo_tripod import (  # noqa: E402
    DEFAULT_DEMO_TRIPOD, DemoTripodPreset, format_demo_tripod,
    parse_demo_tripod_tune_tokens, tune_demo_tripod,
)
from hexapod_core.middle_tuck_quad_gait import MiddleTuckQuadGait  # noqa: E402

from hexapod_core.joint_frame import (  # noqa: E402
    WALK_START_HIP_ABS_DEG as SIM_WALK_START_HIP_DEG,
    WALK_START_TIBIA_ABS_DEG as SIM_WALK_START_KNEE_DEG,
    walk_start_pose_degrees,
)
from feetech_bus import raw_degree_to_count, robot_pose_to_raw_degrees  # noqa: E402

# Scripted gait and MuJoCo share this 100 Hz contract.  The MCU stream bridge
# reduced a full SyncWrite to ~1-2 ms, leaving margin inside the 10 ms budget.
DT = SCRIPTED_WALK_DT_S
# Scripted ticks as write+snapshot round trips (IMU at the loop rate in telemetry); HEXAPOD_SCRIPTED_SNAPSHOT=0
# restores bare SyncWrites.  In a static hold the loop reads a snapshot every HOLD_SNAPSHOT_EVERY ticks (50 Hz).
SCRIPTED_SNAPSHOT_WRITES = os.environ.get("HEXAPOD_SCRIPTED_SNAPSHOT", "1") != "0"
HOLD_SNAPSHOT_EVERY = 2
# Walk ticks: only every SNAPSHOT_EVERY-th write asks for the snapshot (50 Hz IMU at the 100 Hz loop);
# the others stay bare SyncWrites.  Measured 2026-09-23: the 'T' round trip costs a median 3.5 ms of the
# 10 ms period and every-tick snapshots raised deadline overruns to ~7 % of ticks.
SNAPSHOT_EVERY = int(os.environ.get("HEXAPOD_SCRIPTED_SNAPSHOT_EVERY", "2"))
LIVE_SCAN_PERIOD_S = 2.0
TIMED_WALK_HEALTH_PERIOD_S = 0.25
WALK_START_TOL_DEG = 30.0
DEMO_TRIPOD_PERIOD_S = DEFAULT_DEMO_TRIPOD.period_s
DEMO_TRIPOD_LIFT_M = DEFAULT_DEMO_TRIPOD.lift_m
DEMO_TRIPOD_RAMP_S = DEFAULT_DEMO_TRIPOD.ramp_s
DEMO_TRIPOD_STRIDE_SCALE = DEFAULT_DEMO_TRIPOD.stride_scale
DEMO_TRIPOD_MAX_VX_MPS = DEFAULT_DEMO_TRIPOD.max_vx_mps
DEMO_TRIPOD_MAX_VY_MPS = DEFAULT_DEMO_TRIPOD.max_vy_mps
DEMO_TRIPOD_MAX_OMEGA_RAD_S = DEFAULT_DEMO_TRIPOD.max_omega_rad_s
# Refuse absolute centre/stand SyncWrites that yank any live joint farther
# than this from its *present* angle (2026-08-06 cooked-motor incident).
# Keep a broad emergency delta guard for direct one-shot moves. Normal web
# Stand uses the acquisition route; direct /cmd P now targets the tall
# walk-ready pose and still refuses if that would yank too far.
MAX_SAFE_DELTA_DEG = 90.0


def _advance_periodic_deadline(deadline: float, now: float,
                               period: float = DT) -> tuple[float, int]:
    """Advance a fixed-rate deadline without accumulating work-time drift."""
    deadline += period
    skipped = 0
    if deadline <= now:
        skipped = int((now - deadline) // period) + 1
        deadline += skipped * period
    return deadline, skipped


class DriveController:
    def __init__(self, port: str | None = None, *, baud: int = BAUD_DEFAULT,
                 dry_run: bool = False):
        self.port = port
        self.baud = baud
        self.dry_run = dry_run
        self.bus = None  # FeetechBus | McuFeetechBus
        self._demo_tripod: DemoTripodPreset = DEFAULT_DEMO_TRIPOD
        self.gait = self._new_demo_tripod_gait()
        self.armed = False
        self.mode = "idle"  # idle | stand | walk
        self._lock = threading.Lock()
        # A walk that was told to stop keeps ticking the gait at zero velocity until this monotonic
        # deadline, so both leg groups re-pin at the neutral stance before the hold (see handle "J 0").
        self._settle_until: float | None = None
        self._timed_walk: dict | None = None
        self._timed_walk_generation = 0
        self._timed_walk_observation_generation: int | None = None
        self._timed_walk_health_due = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._loop_overruns = 0
        # 2026-09-23: scripted ticks go out as write+snapshot round trips (bus.step_all) so the
        # MCU's IMU/position snapshot rides back on the SAME transaction and the passive telemetry
        # logs it at the loop rate -- no extra bus traffic in the 100 Hz path.  Counters for /api.
        self._loop_ticks = 0
        self._snapshot_writes = 0
        self._snapshot_misses = 0
        self._hold_snapshots = 0
        self._vx = self._vy = self._omega = 0.0
        self._gait_id = 0            # 0 = tripod (drag), 1 = no-slip
        self._noslip_alpha = 0.0     # body-motion overlap (no-slip only)
        self._lift_mm: float | None = None   # last K value, re-applied on swap
        self._cpg_loaded: dict | None = None  # last CPGLOAD result (gait 6)
        self._last_pose = walk_start_pose_degrees()
        self.status = "init"
        self._live_ids_cache: set[int] = set()
        self._live_ids_t = 0.0
        self.present_pose_slow_reads = 0
        self.live_scan_errors = 0
        self.torque_bulk_failures = 0
        # Set when the bus could not be opened because the MCU runs the
        # wrong firmware; web_drive keeps serving so the operator sees it.
        self.bus_error: str | None = None
        # Set by web_drive after construction (optional bench JSON API).
        self.bench = None
        self._sync_gait_walk_stance()

    def _new_demo_tripod_gait(self) -> TripodGait:
        """Hardware-show preset for the legacy body-frame tripod.

        Gait 0 deliberately remains the simple legacy gait, but the old
        0.75 s / 25 mm swing asked too much of grippy boots on the shop
        floor: the feet skimmed, then jammed. This instance-local preset
        leaves sim/training ``TripodGait()`` defaults untouched.
        """
        return TripodGait(**self._demo_tripod.tripod_kwargs())

    def start(self) -> None:
        if not self.dry_run:
            try:
                self.bus, port = open_feetech_bus(self.port, baud=self.baud)
            except McuFirmwareError as e:
                # Wrong sketch on the MCU. Do NOT start in a degraded mode
                # (the old driver quietly used the slow legacy bus path
                # here). Keep serving HTTP with no bus so the operator sees
                # the error in /api/status, /api/robot and the UI header,
                # and every motion request is refused with it.
                self.bus = None
                self.bus_error = str(e)
                self.status = f"BUS FAULT: {e}"
                print(f"[drive] BUS FAULT -- no bus, motion refused: {e}")
                self._thread = threading.Thread(target=self._loop, daemon=True)
                self._thread.start()
                return
            self.port = port
            # Boot limp — nothing moves until ARM.
            self._torque_all(False)
            self.status = f"bus:{port} disarmed"
        else:
            self.status = "dry-run (no bus)"
            print("[drive] dry-run — no bus opened")
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2.0)
        try:
            if self.bus and self.armed:
                self._torque_all(False)
        except Exception:
            pass
        if self.bus:
            try:
                self.bus.close()
            except Exception:
                pass

    # -- bus helpers ---------------------------------------------------------
    def _live_ids(self, *, force: bool = False,
                  allow_stale: bool = False) -> set[int]:
        if not self.bus:
            return set()
        now = time.monotonic()
        if (not force and self._live_ids_cache
                and (allow_stale
                     or now - self._live_ids_t < LIVE_SCAN_PERIOD_S)):
            return self._live_ids_cache
        try:
            self._live_ids_cache = {sid for sid in self.bus.scan(SERVO_IDS)}
            self._live_ids_t = now
        except Exception as e:
            # Keep serving the previous scan (motion loops must not block on
            # a SCAN retry) but never quietly: count and print it.
            self.live_scan_errors += 1
            print(f"[drive] WARNING servo SCAN failed ({e!r}); using "
                  f"{sorted(self._live_ids_cache)} from "
                  f"{now - self._live_ids_t:.1f} s ago "
                  f"(count {self.live_scan_errors})")
        return self._live_ids_cache

    def _torque_all(self, on: bool) -> None:
        if not self.bus:
            return
        bulk_error: Exception | None = None
        if hasattr(self.bus, "enable_all_torque"):
            try:
                self.bus.enable_all_torque(on)
                return
            except Exception as e:
                bulk_error = e
                # The per-servo pass below is a real need (a TA timeout
                # leaves every servo's torque state unknown and each must be
                # certified), but a bulk command that fails is a bus fault
                # worth seeing even when the per-servo pass then succeeds.
                self.torque_bulk_failures += 1
                print(f"[drive] WARNING bulk torque "
                      f"{'enable' if on else 'disable'} failed ({e!r}); "
                      f"certifying per servo "
                      f"(count {self.torque_bulk_failures})")
        torque = getattr(self.bus, "torque", None)
        failures: list[str] = []
        # A failed bulk attempt leaves every configured servo's state unknown.
        # Do not narrow the fallback to a fresh scan: the very servo omitted
        # by a timeout is the one whose torque state cannot be certified.
        expected_ids = {joint_to_servo_id(j) for j in range(N_JOINTS)}
        for sid in sorted(expected_ids):
            try:
                if callable(torque):
                    # Both canonical transports validate their own reply.
                    torque(sid, on)
                else:
                    reply = self.bus.pkt.write1ByteTxRx(
                        sid, ADDR_TORQUE_ENABLE, 1 if on else 0)
                    if not isinstance(reply, tuple) or len(reply) < 2:
                        raise RuntimeError(f"unexpected reply {reply!r}")
                    comm, error = reply[-2:]
                    success = getattr(
                        getattr(self.bus, "scs", None), "COMM_SUCCESS", 0)
                    if comm != success or error:
                        raise RuntimeError(
                            f"comm={comm}, device_error={error}")
            except Exception as e:
                failures.append(f"{sid}:{e}")
        if failures:
            action = "enable" if on else "disable"
            detail = "; ".join(failures[:3])
            if len(failures) > 3:
                detail += f"; +{len(failures) - 3} more"
            if bulk_error is not None:
                detail = f"bulk={bulk_error}; fallback={detail}"
            raise RuntimeError(
                f"torque {action} not acknowledged for "
                f"{len(failures)} servo(s): {detail}")

    def _read_present_pose(self) -> list[float | None]:
        if not self.bus:
            return [None] * N_JOINTS
        # One cached snapshot transaction on the MCU bridge. A USB
        # ``FeetechBus`` (bench) has no snapshot and reads per joint.
        read_snapshot = getattr(self.bus, "read_snapshot", None)
        if read_snapshot is not None:
            snap = read_snapshot()
            pos = snap["pos_deg"] if snap is not None else {}
            if len(pos) >= N_JOINTS:
                return [pos.get(j) for j in range(N_JOINTS)]
            # Incomplete snapshot: name the slots and fall to per-joint
            # reads so the caller can still tell WHICH servo is silent.
            # Counted and printed; this must not be a quiet slow path.
            self.present_pose_slow_reads += 1
            missing = [j for j in range(N_JOINTS) if j not in pos]
            print(f"[drive] WARNING snapshot "
                  f"{'missing' if snap is None else f'incomplete {missing}'}"
                  f"; per-joint position reads "
                  f"(count {self.present_pose_slow_reads})")
        out: list[float | None] = []
        for j in range(N_JOINTS):
            try:
                out.append(self.bus.read_position_deg(j))
            except Exception:
                out.append(None)
        return out

    def _max_delta_vs_present(self, goal: list[float]
                              ) -> tuple[float, int | None]:
        """Largest |goal − present| on live joints that have a reading."""
        present = self._read_present_pose()
        live = self._live_ids()
        worst = 0.0
        worst_j: int | None = None
        for j, g in enumerate(goal):
            sid = joint_to_servo_id(j)
            if live and sid not in live:
                continue
            p = present[j] if j < len(present) else None
            if p is None:
                continue
            d = abs(float(g) - float(p))
            if d > worst:
                worst = d
                worst_j = j
        return worst, worst_j

    def _refuse_large_delta(self, goal: list[float], *,
                            force: bool, label: str) -> str | None:
        if force:
            return None
        worst, j = self._max_delta_vs_present(goal)
        if worst <= MAX_SAFE_DELTA_DEG:
            return None
        self.status = (
            f"refused {label}: max Δq={worst:.0f}° on j{j} "
            f"(>{MAX_SAFE_DELTA_DEG:.0f}°). set-zero-here or FORCE")
        return (
            f"refused {label}: would move j{j} by {worst:.1f}° "
            f"(max {MAX_SAFE_DELTA_DEG:.0f}° without FORCE). "
            f"If encoders disagree with the pose, POST /api/set_zero first."
        )

    def _write_pose(self, degrees: list[float], *,
                    speed: int = WALK_SPEED, acc: int = WALK_ACC) -> None:
        self._last_pose = list(degrees)
        if not self.bus or not self.armed:
            return
        speed = normalize_speed(speed)
        acc = normalize_acc(acc)
        # Never put a potentially 2.5 s SCAN transaction in the 100 Hz walk
        # loop. Walk start has already verified/populated the cache, while
        # the independent feedback guard continues to enforce missing-ID
        # safety during the run.
        live = self._live_ids(allow_stale=self.mode == "walk")
        step_all = getattr(self.bus, "step_all", None)
        if (SCRIPTED_SNAPSHOT_WRITES and callable(step_all) and len(degrees) == 18
                and (not live or len(live) == 18)
                and (self._loop_ticks % max(1, SNAPSHOT_EVERY)) == 0):
            # ONE round trip: SyncWrite the goals and get positions + IMU back (the RL tick's
            # transaction).  The servos see the command at the same moment as a bare SyncWrite; the
            # host merely reads the ~130-byte reply before its next 10 ms deadline.  None = one
            # missing sample (framing/timeout), never a re-send through another path.
            try:
                snap = step_all(degrees, speed=speed, acc=acc)
            except Exception as e:  # noqa: BLE001 -- quarantine / port error: fall back below
                snap = None
                print(f"[drive] step_all failed ({e}); bare SyncWrite", flush=True)
            else:
                self._snapshot_writes += 1
                if snap is None:
                    self._snapshot_misses += 1
                return
        raw = robot_pose_to_raw_degrees(degrees, self.bus.trims)   # servo boundary
        for joint, deg in enumerate(raw):
            sid = joint_to_servo_id(joint)
            if live and sid not in live:
                continue
            self.bus.pkt.SyncWritePosEx(sid, raw_degree_to_count(joint, deg), speed, acc)
        self.bus.pkt.groupSyncWrite.txPacket()
        self.bus.pkt.groupSyncWrite.clearParam()

    def _sample_hold_snapshot(self) -> None:
        """Static hold: read the MCU snapshot (positions + IMU) so telemetry has the noise floor at
        HOLD_SNAPSHOT_HZ.  Only while passive telemetry is active; the read is the same 'S' round trip
        the servo watch makes, on the same lock, with nothing else on the bus in stand mode."""
        bus = self.bus
        if bus is None or getattr(bus, "_telemetry_sink", None) is None:
            return
        read = getattr(bus, "read_snapshot", None)
        if not callable(read):
            return
        try:
            read()
            self._hold_snapshots += 1
        except Exception:  # noqa: BLE001
            pass

    def _hold_here(self) -> None:
        if not self.bus or not self.armed:
            return
        present = self._read_present_pose()
        pose = [0.0 if d is None else float(d) for d in present]
        self._write_pose(pose, speed=250, acc=30)

    def _sync_gait_walk_stance(self) -> None:
        """Make scripted gaits use the same tall pose as Stand/RL walk --
        or the operator's `PLANT hip knee` override (sim2real stance A/B,
        2026-09-26: the RL policies stand at knee ~100 and pogo, the
        scripted gaits stand at knee 80 and walk; the same scripted gait at
        both stances separates the physics from the controller)."""
        override = getattr(self, "_scripted_plant_override", None)
        if override is not None:
            self.gait.sync_plant_stance(override[0], override[1])
            return
        self.gait.sync_plant_stance(
            SIM_WALK_START_HIP_DEG, SIM_WALK_START_KNEE_DEG)

    def scripted_plant(self) -> tuple[float, float]:
        """The stance the scripted gaits are using (hip, knee degrees)."""
        override = getattr(self, "_scripted_plant_override", None)
        if override is not None:
            return (float(override[0]), float(override[1]))
        return (float(SIM_WALK_START_HIP_DEG), float(SIM_WALK_START_KNEE_DEG))

    def _walk_start_delta_vs_present(self) -> tuple[float | None, int | None]:
        if not self.bus:
            return 0.0, None
        present = self._read_present_pose()
        live = self._live_ids()
        goal = walk_start_pose_degrees()
        pairs = []
        for j, g in enumerate(goal):
            sid = joint_to_servo_id(j)
            if live and sid not in live:
                continue
            p = present[j] if j < len(present) else None
            if p is not None:
                pairs.append((j, float(p), float(g)))
        if len(pairs) < N_JOINTS - 4:
            return None, None
        worst = 0.0
        worst_j: int | None = None
        for j, p, g in pairs:
            d = abs(p - g)
            if d > worst:
                worst = d
                worst_j = j
        return worst, worst_j

    def _refuse_walk_if_not_ready(self) -> str | None:
        worst, j = self._walk_start_delta_vs_present()
        if worst is None:
            self.status = "refused walk: pose feedback unavailable"
            return ("refused walk: pose feedback unavailable - use Stand, "
                    "wait for stand verified, then retry")
        if worst <= WALK_START_TOL_DEG:
            return None
        self.status = (
            f"refused walk: not at walk-ready pose (max Δq={worst:.0f}° "
            f"on j{j})")
        return (
            f"refused walk: not at walk-ready pose (max Δq={worst:.1f}° "
            f"on j{j}; press Stand first and wait for stand verified)")

    # -- gait selection --------------------------------------------------------
    _GAIT_NAMES = {0: "tripod (drag)", 1: "noslip tripod",
                   2: "noslip RIPPLE (pairs)", 3: "noslip WAVE (one leg)",
                   4: "SE2 TETRAPOD (auto-scaled)",
                   5: "SE2 WAVE (auto-scaled)",
                   6: "SE2 CPG (loaded)",
                   7: "noslip CLAMP-FIT tripod",
                   8: "middle-tuck quad crawl",
                   9: "noslip FLUID tripod",
                   10: "noslip FLUID-FAST tripod",
                   11: "noslip FLUID-HYBRID tripod",
                   12: "noslip FLUID-PUSH tripod",
                   13: "noslip FLUID-PULSE tripod",
                   14: "noslip FLUID-MID tripod"}

    def _gait_desc(self) -> str:
        if self._gait_id == 0:
            return f"tripod high-step ({format_demo_tripod(self._demo_tripod)})"
        if self._gait_id == 1:
            return (f"noslip alpha={self._noslip_alpha:.2f} "
                    f"cap={self.gait.max_vx * 1000:.0f}mm/s")
        if self._gait_id == 7:
            return "noslip CLAMP-FIT tripod"
        if self._gait_id == 8:
            return "middle-tuck quad crawl"
        if self._gait_id == 9:
            return "noslip FLUID tripod (2.90s/18mm/continuous)"
        if self._gait_id == 10:
            return "noslip FLUID-FAST tripod (2.40s/14mm/continuous)"
        if self._gait_id == 11:
            return "noslip FLUID-HYBRID tripod (3.20s/18mm/alpha=.75)"
        if self._gait_id == 12:
            return "noslip FLUID-PUSH tripod (3.20s/18mm/alpha=.70)"
        if self._gait_id == 13:
            return "noslip FLUID-PULSE tripod (3.20s/18mm/alpha=.75)"
        if self._gait_id == 14:
            return "noslip FLUID-MID tripod (2.65s/16mm/continuous)"
        if self._gait_id == 6 and self._cpg_loaded is not None:
            return f"SE2 CPG ({self._cpg_loaded['name']})"
        return self._GAIT_NAMES.get(self._gait_id, "tripod (drag)")

    def _caps_for_gait(self, gait_id: int) -> tuple[float, float, float]:
        if int(gait_id) == 0:
            return (
                self._demo_tripod.max_vx_mps,
                self._demo_tripod.max_vy_mps,
                self._demo_tripod.max_omega_rad_s,
            )
        if int(gait_id) == 1:
            return (NoSlipGait.GAIT1_MAX_VX, NoSlipGait.MAX_VY,
                    NoSlipGait.MAX_OMEGA)
        return (0.20, 0.15, 0.9)

    def _moving(self) -> bool:
        return (
            self.mode == "walk"
            or abs(self._vx) + abs(self._vy) + abs(self._omega) > 1e-4
        )

    def scripted_contract_state(self) -> dict:
        """Operator-visible hardware/sim contract and missed deadlines."""
        state = {
            "control_hz": SCRIPTED_WALK_CONTROL_HZ,
            "servo_speed_counts_s": SCRIPTED_WALK_SPEED_COUNTS_S,
            "servo_acc_units": SCRIPTED_WALK_ACC_UNITS,
            "deadline_overruns": self._loop_overruns,
            "snapshot_writes": self._snapshot_writes,
            "snapshot_misses": self._snapshot_misses,
            "hold_snapshots": self._hold_snapshots,
        }
        if self._timed_walk is not None:
            state["timed_walk"] = dict(self._timed_walk)
        return state

    def _apply_demo_tripod_tune(self, updates: dict[str, float]) -> str:
        if self._moving():
            self.status = "tripod tune refused while walking (J 0 0 0 first)"
            return "refused GTUNE while walking - send J 0 0 0 first"
        try:
            tuned = tune_demo_tripod(self._demo_tripod, updates)
        except ValueError as e:
            return f"bad GTUNE: {e}"
        self._demo_tripod = tuned
        if "lift" in updates or "lift_mm" in updates:
            self._lift_mm = tuned.lift_mm
        if self._gait_id == 0:
            self.gait = self._new_demo_tripod_gait()
            self._sync_gait_walk_stance()
            self.gait.reset_phase(t=time.monotonic())
        self.status = f"GTUNE {format_demo_tripod(self._demo_tripod)}"
        return self.status

    def list_cpg_controllers(self) -> list[dict]:
        """List `cpg_controller_*.json` artifacts available to CPGLOAD."""
        return _list_cpg_controllers()

    def load_cpg_controller(self, name: str) -> str:
        """CPGLOAD: parse + validate one artifact (no motion, no gait swap).

        Does not touch ``self.gait`` — send ``GAIT 6`` afterward (while
        stopped) to actually swap onto it. Keeping load and swap
        separate means a bad/missing artifact name can never silently
        leave a walking robot on a stale gait.
        """
        try:
            result = _load_cpg_controller(name)
        except (ValueError, OSError) as e:
            return f"bad CPGLOAD: {e}"
        self._cpg_loaded = result
        gk = result["gait_kw"]
        self.status = (f"loaded CPG '{result['name']}' ({result['gait']}, "
                       f"period={gk['period']:.2f} "
                       f"swing_frac={gk['swing_frac']:.3f} "
                       f"lift={gk['lift'] * 1000:.1f}mm) "
                       f"- send GAIT 6 to use it")
        return self.status

    def _set_gait(self, gait_id: int, alpha: float | None = None) -> str:
        """Swap / retune the walk gait (call with the lock held).

        Swaps only happen while NOT walking: a fresh gait re-pins its
        feet at neutral, which would yank mid-stride legs. Alpha alone
        retunes the live no-slip tripod safely (phase-boundary
        semantics); ripple/wave/CPG run their (or their loaded)
        presets.
        """
        gait_id = int(gait_id)
        if gait_id not in self._GAIT_NAMES:
            self.status = f"gait selection refused: unknown GAIT {gait_id}"
            return f"refused unknown GAIT {gait_id}"
        if gait_id == 6 and self._cpg_loaded is None:
            return "refused GAIT 6 - CPGLOAD a controller first"
        if alpha is not None:
            self._noslip_alpha = max(0.0, min(1.0, float(alpha)))
            if gait_id == 1 and self._gait_id == 1:
                self.gait.set_alpha(self._noslip_alpha)
        if gait_id == self._gait_id and not (
                gait_id == 6 and getattr(self, '_active_cpg_loaded', None)
                is not self._cpg_loaded):
            return f"gait {self._gait_desc()}"
        moving = abs(self._vx) + abs(self._vy) + abs(self._omega) > 1e-4
        if self.mode == "walk" or moving:
            self.status = "gait swap refused while walking (J 0 0 0 first)"
            return "refused gait swap while walking - send J 0 0 0 first"
        if gait_id == 2:
            self.gait = NoSlipGait.ripple()
        elif gait_id == 3:
            self.gait = NoSlipGait.wave()
        elif gait_id == 4:
            self.gait = SE2FootGait.tetrapod()
        elif gait_id == 5:
            self.gait = SE2FootGait.wave()
        elif gait_id == 6:
            self.gait = SE2FootGait(gait=self._cpg_loaded["gait"],
                                    **self._cpg_loaded["gait_kw"])
        elif gait_id == 7:
            self.gait = NoSlipGait.clamp_fit()
        elif gait_id == 8:
            self.gait = MiddleTuckQuadGait.crawl()
        elif gait_id == 9:
            self.gait = NoSlipGait.fluid()
        elif gait_id == 10:
            self.gait = NoSlipGait.fluid_fast()
        elif gait_id == 11:
            self.gait = NoSlipGait.fluid_hybrid()
        elif gait_id == 12:
            self.gait = NoSlipGait.fluid_push()
        elif gait_id == 13:
            self.gait = NoSlipGait.fluid_pulse()
        elif gait_id == 14:
            self.gait = NoSlipGait.fluid_mid()
        elif gait_id == 1:
            self.gait = NoSlipGait.gait1(alpha=self._noslip_alpha)
        else:
            self.gait = self._new_demo_tripod_gait()
        self._sync_gait_walk_stance()
        if self._lift_mm is not None:
            self.gait.set_lift_mm(self._lift_mm)
        self.gait.reset_phase(t=time.monotonic())
        self._gait_id = gait_id
        if gait_id == 6:
            self._active_cpg_loaded = self._cpg_loaded
        self.status = f"gait -> {self._gait_desc()}"
        return f"gait {self._gait_desc()}"

    # -- command API ---------------------------------------------------------
    def start_timed_walk(self, *, vx_mm: float, vy_mm: float, omega: float,
                         duration_s: float, entry: str) -> dict:
        """Atomically admit one existing J command and bind its deadline to _loop."""
        if (entry != "armed_current_plant" or not all(math.isfinite(value) for value in
                (vx_mm, vy_mm, omega, duration_s)) or duration_s <= 0):
            return {"ok": False, "error": "timed walk requires finite commands and entry=armed_current_plant"}
        with self._lock:
            if not all(callable(getattr(self.bus, method, None)) for method in
                       ("read_all_feedback", "read_snapshot")):
                return {"ok": False, "error": "timed walk requires controller health and snapshot reads; deploy the matching MCU bus module"}
            if not self.armed or self.mode not in ("idle", "stand"):
                return {"ok": False, "error": "timed walk requires an already armed, stationary verified entry; no acquisition performed"}
            if self._timed_walk is not None and self._timed_walk.get("finished_mono") is None:
                return {"ok": False, "error": "previous timed walk still owns the controller"}
            if abs(vx_mm) + abs(vy_mm) + abs(omega) <= 1e-4:
                return {"ok": False, "error": "timed walk requires a nonzero velocity"}
            # The normal J admission remains authoritative, including its
            # existing readiness tolerance and configured PLANT. No re-arm,
            # stance acquisition or stricter encoder agreement is introduced.
            reply = self._handle_locked(f"J {vx_mm:.8g} {vy_mm:.8g} {omega:.8g}")
            if reply != "J":
                return {"ok": False, "error": reply}
            now = time.monotonic()
            self._timed_walk_generation += 1
            self._timed_walk_observation_generation = self._timed_walk_generation
            self._timed_walk_health_due = now
            self._timed_walk = {"generation": self._timed_walk_generation,
                "started_mono": now, "deadline_mono": now + duration_s,
                "requested_s": duration_s, "settle_s": self.settle_duration_s(),
                "velocity_stopped_mono": None,
                "finished_mono": None, "settled": False, "stop_reason": None,
                "vx_mm_s": self._vx * 1000., "vy_mm_s": self._vy * 1000.,
                "omega_rad_s": self._omega, "entry": entry,
                "health_reads": 0, "health_read_errors": 0, "health_error": None}
            return {"ok": True, **self._timed_walk}

    def release_timed_walk_observation(self, generation: int) -> None:
        with self._lock:
            if self._timed_walk_observation_generation == generation:
                self._timed_walk_observation_generation = None

    def _sample_timed_walk_health(self, tick: float) -> None:
        """Publish real sources from the drive owner, including evidence-tail holds.

        Busy ServoWatch runs every five seconds; position/IMU snapshots alone
        cannot refresh electrical health. Failed reads retain source timestamps
        so the existing external guard still detects stale or missing health.
        """
        run = self._timed_walk
        if (run is None or (run["finished_mono"] is not None
                and self._timed_walk_observation_generation != run["generation"])
                or not self.armed or self.mode not in ("walk", "idle", "stand")
                or tick < self._timed_walk_health_due):
            return
        self._timed_walk_health_due = tick + TIMED_WALK_HEALTH_PERIOD_S
        try:
            if not self.bus.read_all_feedback():
                raise RuntimeError("no timed walk health reply")
            if self.bus.read_snapshot() is None:
                raise RuntimeError("no timed walk snapshot reply")
            run["health_reads"] += 1
            run["health_error"] = None
        except Exception as exc:
            run["health_read_errors"] += 1
            run["health_error"] = str(exc)

    def timed_walk_state(self, generation: int) -> dict:
        with self._lock:
            if self._timed_walk is None or self._timed_walk["generation"] != generation:
                raise RuntimeError("timed walk controller ownership changed")
            return dict(self._timed_walk)

    def stop_timed_walk(self, generation: int, *, reason: str) -> None:
        """A stale measurement worker must never stop a later controller owner."""
        with self._lock:
            run = self._timed_walk
            if run is not None and run["generation"] == generation and run["finished_mono"] is None:
                if self.armed and self.mode == "walk" and self._settle_until is None:
                    self._begin_settle(reason=reason)

    def _timed_walk_tick(self, tick: float) -> None:
        """Runs only under the normal drive-loop lock, before producing a pose."""
        run = self._timed_walk
        if run is None or run["finished_mono"] is not None:
            return
        if not self.armed or self.mode != "walk":
            run.update(finished_mono=tick, stop_reason="controller_stopped", settled=False)
            return
        if run["velocity_stopped_mono"] is None and tick >= run["deadline_mono"]:
            self._begin_settle(reason="duration", now=tick)

    def handle(self, line: str) -> str:
        line = (line or "").strip()
        if not line:
            return "empty"
        with self._lock:
            return self._handle_locked(line)

    def _handle_locked(self, line: str) -> str:
        parts = line.split()
        cmd = parts[0].upper()
        owned = self._timed_walk is not None and self._timed_walk["finished_mono"] is None
        if owned:
            neutral_j = False
            if cmd == "J" and len(parts) >= 4:
                try:
                    neutral_j = all(float(value) == 0. for value in parts[1:4])
                except ValueError:
                    pass
            if cmd not in ("X", "DISARM", "RELAX", "GAITSTOP", "HOLD") and not neutral_j:
                return "refused: timed walk owns the controller; use J 0 0 0 or X to stop"

        if cmd in ("ARM",):
            self._torque_all(True)
            self.armed = True
            self.mode = "idle"
            self.status = "armed"
            return "armed"

        if cmd in ("X", "DISARM", "RELAX"):
            self.mode = "idle"
            self.gait.stop()
            self._vx = self._vy = self._omega = 0.0
            self.armed = False
            try:
                self._torque_all(False)
            except Exception:
                self.status = "disarm requested; torque unverified"
                raise
            self.status = "disarmed (limp)"
            return "limp"

        if cmd in ("SETTLE",):
            self.status = "SETTLE removed; use STEP lower, then X"
            return (
                "refused SETTLE: removed; run /api/standup "
                "direction=down, wait for done, then send X")

        if cmd == "P":
            if not self.armed:
                return "need ARM"
            force = any(p.upper() == "FORCE" for p in parts[1:])
            self.gait.stop()
            self._sync_gait_walk_stance()
            self.gait.reset_phase(t=time.monotonic())
            self._vx = self._vy = self._omega = 0.0
            stand = walk_start_pose_degrees()
            refused = self._refuse_large_delta(stand, force=force, label="stand")
            if refused:
                self.mode = "idle"
                return refused
            self.mode = "stand"
            self._last_pose = list(stand)
            self._write_pose(stand, speed=400, acc=20)
            self.status = "standing"
            return "stand"

        if cmd == "C":
            if not self.armed:
                return "need ARM"
            force = any(p.upper() == "FORCE" for p in parts[1:])
            goal = [0.0] * N_JOINTS
            refused = self._refuse_large_delta(goal, force=force, label="centre")
            if refused:
                self.mode = "idle"
                return refused
            self.mode = "idle"
            self.gait.stop()
            self._write_pose(goal, speed=300, acc=15)
            self.status = "centred"
            return "centre"

        if cmd == "HOLD":
            if self.armed:
                self.mode = "idle"
                self.gait.stop()
                self._hold_here()
            return "hold"

        if cmd == "GAITSTOP":
            if not self.armed:
                return "need ARM"
            if self.mode != "walk":
                return "not walking"
            # Keep the gait loop alive while its current swing finishes and
            # both groups repin at the neutral planted stance. J 0 follows
            # only after this bounded phase-aware settle interval.
            settle_s = self._begin_settle()
            return f"gaitstop_s={settle_s:.3f}"

        if cmd == "J" and len(parts) >= 4:
            if not self.armed:
                return "need ARM"
            try:
                vx_mm = float(parts[1])
                vy_mm = float(parts[2])
                omega = float(parts[3])
            except ValueError:
                return "bad J"
            gid = None
            if len(parts) >= 5:
                try:
                    gid = int(parts[4])
                except ValueError:
                    gid = None
            target_gid = self._gait_id if gid is None else gid
            vx_cap, vy_cap, om_cap = self._caps_for_gait(target_gid)
            # UI uses mm/s; gait wants m/s. Cap gently for first teleop.
            vx = max(-vx_cap, min(vx_cap, vx_mm / 1000.0))
            vy = max(-vy_cap, min(vy_cap, vy_mm / 1000.0))
            om = max(-om_cap, min(om_cap, omega))
            moving = abs(vx) + abs(vy) + abs(om) > 1e-4
            was_walking = self.mode == "walk"
            if not moving:
                if was_walking:
                    # Never freeze the legs mid-stride: a frozen stop left a
                    # swing leg's yaw 35 deg from the walk-ready stance and the
                    # next walk was refused until a full sit + stand
                    # (hexapod1, 2026-09-28). Keep the gait ticking at zero
                    # velocity for one settle interval so both groups re-pin
                    # at the neutral planted stance; _loop then holds there.
                    if self._settle_until is None:
                        self._begin_settle()
                    return "J"
                self.gait.stop()
                self._vx = self._vy = self._omega = 0.0
                self.mode = "idle"
                self.status = "quiet hold"
                return "J"
            if was_walking and self._settle_until is not None:
                # a new velocity during the settle simply resumes the walk
                self._settle_until = None
            if moving and not was_walking:
                refused = self._refuse_walk_if_not_ready()
                if refused:
                    self.gait.stop()
                    self._vx = self._vy = self._omega = 0.0
                    self.mode = "idle"
                    return refused
            if gid is not None and gid != self._gait_id:
                # Picker swap carried on the J stream: when starting from
                # stand, swap before publishing the nonzero command so the
                # gait selector does not misread this as a live swap.
                msg = self._set_gait(gid)
                if msg.startswith("refused"):
                    return msg
            self._vx, self._vy, self._omega = vx, vy, om
            self.mode = "walk" if moving else "stand"
            if not (was_walking and moving):
                # Scripted drive uses the same tall walk-ready stance as
                # Stand/RL walk. Never resync mid-walk: NoSlipGait's sync
                # re-pins the world anchors, which would snap planted feet
                # back to neutral under load.
                self._sync_gait_walk_stance()
                if moving:
                    # Fresh cycle on engage: re-pin feet under the robot
                    # NOW and restart the startup-softened phase machine.
                    self.gait.reset_phase(t=time.monotonic())
            self.gait.set_velocity(vx=vx, vy=vy, omega=om)
            self.status = (f"walk[{self._gait_desc()}] vx={self._vx:.3f} "
                           f"vy={self._vy:.3f} w={self._omega:.2f}")
            return "J"

        if cmd == "K" and len(parts) >= 2:
            try:
                lift_mm = float(parts[1])
            except ValueError:
                return "bad K"
            self._lift_mm = lift_mm       # survives gait swaps
            self.gait.set_lift_mm(lift_mm)
            if self._gait_id == 0:
                try:
                    self._demo_tripod = tune_demo_tripod(
                        self._demo_tripod, {"lift": lift_mm})
                except ValueError:
                    pass
            return "K"

        if cmd == "PLANT":
            # PLANT            -> report the scripted stance (hip knee deg)
            # PLANT hip knee   -> override it (refused mid-walk: NoSlipGait's
            #                     sync re-pins world anchors under load)
            # PLANT DEFAULT    -> back to the walk-ready stance
            hip, knee = self.scripted_plant()
            if len(parts) == 1:
                return f"PLANT {hip:.1f} {knee:.1f}"
            if abs(self._vx) > 1e-6 or abs(self._vy) > 1e-6 or abs(self._omega) > 1e-6:
                return "PLANT refused: stop the walk first (J 0 0 0)"
            if parts[1].upper() == "DEFAULT":
                self._scripted_plant_override = None
            else:
                try:
                    h, k = float(parts[1]), float(parts[2])
                except (IndexError, ValueError):
                    return "bad PLANT: PLANT <hip_deg> <knee_deg> | PLANT DEFAULT"
                if not (0.0 <= h <= 40.0 and 60.0 <= k <= 120.0):
                    return f"bad PLANT: hip 0..40 and knee 60..120 deg only, got {h:g} {k:g}"
                self._scripted_plant_override = (h, k)
            self._sync_gait_walk_stance()
            self.gait.reset_phase(t=time.monotonic())
            hip, knee = self.scripted_plant()
            return f"PLANT {hip:.1f} {knee:.1f}"

        if cmd == "GTUNE":
            if len(parts) == 1:
                return f"GTUNE {format_demo_tripod(self._demo_tripod)}"
            try:
                updates = parse_demo_tripod_tune_tokens(parts[1:])
            except ValueError as e:
                return f"bad GTUNE: {e}"
            return self._apply_demo_tripod_tune(updates)

        if cmd == "GAIT":
            if len(parts) < 2:
                return f"gait {self._gait_desc()}"
            try:
                gid = int(parts[1])
            except ValueError:
                return "bad GAIT"
            alpha = None
            if len(parts) >= 3:
                try:
                    alpha = float(parts[2])
                except ValueError:
                    return "bad GAIT"
            return self._set_gait(gid, alpha)

        if cmd == "CPGLIST":
            import json as _json
            return _json.dumps(self.list_cpg_controllers())

        if cmd == "CPGLOAD" and len(parts) >= 2:
            return self.load_cpg_controller(parts[1])

        if cmd == "#" and len(parts) >= 3:
            if not self.armed:
                return "need ARM"
            try:
                j = int(parts[1])
                deg = float(parts[2])
            except ValueError:
                return "bad #"
            if not (0 <= j < N_JOINTS):
                return "bad joint"
            force = any(p.upper() == "FORCE" for p in parts[3:])
            # Always seed from *present* encoders — never yank other joints
            # toward a stale stand/zero _last_pose (2026-08-06 incident).
            present = self._read_present_pose()
            pose: list[float] = []
            for i in range(N_JOINTS):
                d = present[i]
                if d is None:
                    d = self._last_pose[i] if i < len(self._last_pose) else 0.0
                pose.append(float(d))
            pose[j] = deg
            refused = self._refuse_large_delta(pose, force=force, label=f"#{j}")
            if refused:
                return refused
            self.mode = "idle"
            self._write_pose(pose, speed=400, acc=25)
            return f"#{j}"

        if cmd == "Q" and len(parts) >= 3:
            try:
                j = int(parts[1])
                amp = abs(float(parts[2]))
            except ValueError:
                return "bad Q"
            if not (0 <= j < N_JOINTS):
                return "bad joint"
            # Stop stand/walk re-hold so it can't overwrite the wiggle.
            if not self.armed:
                self._torque_all(True)
                self.armed = True
            self.mode = "idle"
            self.gait.stop()
            self._vx = self._vy = self._omega = 0.0
            threading.Thread(
                target=self._wiggle, args=(j, amp), daemon=True).start()
            self.status = f"wiggle j{j} ±{amp:.0f}°"
            return f"Q{j}"

        # Ignore v1-only config / dances politely.
        if cmd in ("E", "Z", "$", "U", "CROUCH", "SIT") or cmd.startswith("M"):
            return "ignored"
        if cmd in ("V", "B", "O", "T"):
            return "ignored"

        return f"unknown:{cmd}"

    def _wiggle(self, joint: int, amp: float) -> None:
        """Nudge one joint ±amp around its *present* angle, then return."""
        with self._lock:
            if not self.bus:
                return
            if not self.armed:
                self._torque_all(True)
                self.armed = True
            self.mode = "idle"
            # Prefer live encoder readings — _last_pose is often stale
            # (e.g. after set-zero-here or hand-posing while limp). Seed
            # ALL joints from present so a sync-write doesn't yank the
            # rest of the body toward an old stand pose.
            present = self._read_present_pose()
            base = present[joint]
            if base is None:
                base = self._last_pose[joint]
            pose = list(self._last_pose)
            for j in range(N_JOINTS):
                if present[j] is not None:
                    pose[j] = present[j]
            self._last_pose = list(pose)

        for sign in (+1, -1, 0):
            with self._lock:
                if not self.armed or not self.bus:
                    return
                self.mode = "idle"
                pose = list(self._last_pose)
                pose[joint] = base + sign * amp
                self._write_pose(pose, speed=500, acc=30)
            time.sleep(0.45)

    # -- background loop -----------------------------------------------------
    def settle_duration_s(self) -> float:
        return 1.5 * max(0.4, float(getattr(self.gait, "period", 3.2))) + 0.5

    def _begin_settle(self, *, reason: str = "requested_stop", now: float | None = None) -> float:
        """Stop commanding velocity but keep the gait loop alive for one
        phase-aware settle interval; returns the interval in seconds."""
        now = time.monotonic() if now is None else now
        self.gait.stop()
        self._vx = self._vy = self._omega = 0.0
        run = self._timed_walk
        if run is not None and run["finished_mono"] is None and run["velocity_stopped_mono"] is None:
            run.update(velocity_stopped_mono=now, stop_reason=reason,
                       actual_command_s=now - run["started_mono"],
                       deadline_overrun_s=max(0., now - run["deadline_mono"]))
        settle_s = self.settle_duration_s()
        self._settle_until = now + settle_s
        self.status = (f"walk stopping[{self._gait_desc()}]: settling gait "
                       f"to neutral ({settle_s:.2f}s)")
        return settle_s

    def _finish_settle_if_due(self, tick: float, pose: list[float]) -> bool:
        """Called from the walk tick: once the settle deadline has passed,
        hold the settled pose and leave walk mode. The hold pose is the
        gait's own last command (never the MCU's asynchronous position
        cache, which can lag by a swing)."""
        if self._settle_until is None or tick < self._settle_until:
            return False
        self._settle_until = None
        self._last_pose = list(pose)
        self.mode = "idle"
        self.status = f"walk stopped[{self._gait_desc()}] quiet hold"
        if self._timed_walk is not None and self._timed_walk["finished_mono"] is None:
            self._timed_walk.update(finished_mono=tick, settled=True)
        return True

    def _loop(self) -> None:
        t0 = time.monotonic()
        deadline = t0
        stand_hold_t = t0
        while not self._stop.is_set():
            tick = time.monotonic()
            self._loop_ticks += 1
            with self._lock:
                self._timed_walk_tick(time.monotonic())
                self._sample_timed_walk_health(time.monotonic())
                # A health transaction can consume time: never emit another
                # nonzero-velocity pose using the pre-read deadline decision.
                tick = time.monotonic()
                self._timed_walk_tick(tick)
                mode = self.mode
                armed = self.armed
                if mode == "demo":
                    pass  # bench / inplace_demos owns the bus
                elif armed and mode == "walk":
                    pose = self.gait.desired_deg(tick - t0)
                    self._write_pose(
                        pose,
                        speed=SCRIPTED_WALK_SPEED_COUNTS_S,
                        acc=SCRIPTED_WALK_ACC_UNITS,
                    )
                    self._finish_settle_if_due(tick, pose)
                elif armed and mode == "stand":
                    self._settle_until = None
                    # Occasional re-hold so stance doesn't droop. This
                    # must match the tall walk-ready stance used by
                    # Stand/RL walk and scripted J drive.
                    if tick - stand_hold_t >= 2.5:
                        hold = (list(self._last_pose)
                                if self._last_pose
                                else walk_start_pose_degrees())
                        self._write_pose(hold, speed=300, acc=20)
                        stand_hold_t = tick
                    elif SCRIPTED_SNAPSHOT_WRITES and (self._loop_ticks % HOLD_SNAPSHOT_EVERY) == 0:
                        self._sample_hold_snapshot()
                else:
                    stand_hold_t = tick
                    self._settle_until = None
                    # armed + idle (the lab's STEP stand leaves the drive here): same 50 Hz snapshot
                    # sampling as a stand hold, so a static planted hold has its IMU noise floor logged
                    if (armed and mode == "idle" and SCRIPTED_SNAPSHOT_WRITES
                            and (self._loop_ticks % HOLD_SNAPSHOT_EVERY) == 0):
                        self._sample_hold_snapshot()
            deadline, skipped = _advance_periodic_deadline(
                deadline, time.monotonic())
            self._loop_overruns += skipped
            wait_s = deadline - time.monotonic()
            if wait_s > 0.0:
                self._stop.wait(wait_s)
