"""BenchAPI route group: stand-up lab modes.

Moved verbatim from bench_api.py (2026-08-29 component-boundaries split);
mixed into ``bench_api.BenchAPI``. Route/JSON shapes are unchanged.
"""
from __future__ import annotations

import os
import socket

from inplace_demos import STOP_HOLD_TORQUE  # every scripted loop holds at this after a stop
# most acute knee fold the stand-up may command (deg from straight); see the frames cap in standup()
# Per-robot mechanical stops live in hexapod_core.hardware_envelope (one source for the STEP fold
# caps here AND the RL safety layer): hexapod2's femur meets the top chassis near -55 and its knees
# stop near 126-136.  The baked STEP frames ask for hips -65/-78 and knees 146: commanding past a stop
# is a fight against plastic (8.2 A summed on 2026-09-22).  Cap per hostname; env vars override.
# Other robots keep the frames as baked.
from hexapod_core.hardware_envelope import stops_for as _stops_for  # noqa: E402
_host = socket.gethostname().split(".")[0]
_hip_cap_default, _knee_cap_default = _stops_for(_host)
KNEE_FOLD_CAP_DEG = float(os.environ.get("HEXAPOD_KNEE_FOLD_CAP_DEG", str(_knee_cap_default)))
HIP_FOLD_CAP_DEG = float(os.environ.get("HEXAPOD_HIP_FOLD_CAP_DEG", str(_hip_cap_default)))
STANDUP_SPEED_RANGE = (0.25, 10.0)
STANDUP_TORQUE_RANGE = (300, 1000)

from .common import *  # noqa: F401,F403
from hexapod_core.joint_frame import servo_relative_to_robot_abs  # noqa: E402


def _standup_frames(keyframes):
    """Apply the existing hinge caps before crossing the robot_abs boundary."""
    frames = [([min(float(v), KNEE_FOLD_CAP_DEG) if (i % 3 == 2) else
                (max(float(v), HIP_FOLD_CAP_DEG) if (i % 3 == 1) else float(v))
                for i, v in enumerate(kf["q_deg"])], float(kf["s"]))
              for kf in keyframes]
    return [(servo_relative_to_robot_abs(q), seconds) for q, seconds in frames]


def _entry_pose_reached(worst_robot_abs_deg: float) -> bool:
    """The same robot_abs entry band before and after lower alignment."""
    return 0.0 <= worst_robot_abs_deg <= 5.0


def _continued_hold(drive, first=None):
    """Read independent command provenance under the caller's drive lock.

    Count equality uses the same trim/conversion boundary as a motor write;
    encoder lag never supplies or relaxes the held-goal proof. No bus I/O.
    """
    if not drive.armed:
        return None, "continue_held requires an already armed robot"
    read_hold = getattr(drive.bus, "acknowledged_hold", None)
    if not callable(read_hold):
        return None, "continue_held requires independent acknowledged held goals"
    try:
        proof = read_hold()
        if (not isinstance(proof, dict)
                or proof.get("source") not in (
                    "mcu_acknowledged_commands", "servo_register_readback")
                or type(proof.get("revision")) is not int):
            return None, "continue_held requires complete acknowledged held goals and torque"
        from feetech_bus import robot_pose_to_raw_degrees, raw_degree_to_count
        if first is None:
            first = proof["goal_deg"]
        raw = robot_pose_to_raw_degrees(first, drive.bus.trims)
        expected = [raw_degree_to_count(j, value) for j, value in enumerate(raw)]
        if proof.get("goal_counts") != expected:
            return None, "continue_held first frame differs from acknowledged held goals"
    except Exception as exc:
        return None, f"continue_held cannot verify held goals: {exc}"
    return proof, None


class StandupApi:
    # -- stand-up lab ---------------------------------------------------------
    # Sim-validated stand-up strategies (rl_move/sim/compare_standup.py):
    # keyframes baked into standup_modes.json, played back as chained
    # ease_to_pose glides. See the JSON's per-mode descriptions.
    STANDUP_FILE = lc_dir() / "standup_modes.json"

    def _load_standup(self) -> dict:
        # Read fresh each call (small file) so a re-deployed bake is
        # picked up without restarting the service.
        return json.loads(self.STANDUP_FILE.read_text())

    def _sagged_stance(self, present) -> bool:
        """Up on its feet with the stance merely off (hips still positive,
        knees in the standing band, nothing folded under): the tripod
        re-plant + keyframes path handles it.  Anything else that is not a
        normal stance is folded/kneeling/low and goes through settle+glide."""
        try:
            hips = [float(present[joint_index(leg, "hip")]) for leg in range(6)]
            knees = [float(present[joint_index(leg, "knee")]) for leg in range(6)]
        except Exception:
            return False
        # ``present`` is robot_abs; these bands were measured on the servo
        # (hinge) knee, so judge the hinge angle: hinge = tibia_abs - hip.
        hinges = [k - h for h, k in zip(hips, knees)]
        hip_med, knee_med = self._median(hips), self._median(hinges)
        if hip_med <= 0.0 or not (40.0 <= knee_med <= 110.0):
            return False
        return not any(k > 115.0 and h < 0.0 for h, k in zip(hips, hinges))

    def standup_modes(self) -> dict:
        """List the available stand-up strategies (web UI selector)."""
        try:
            data = self._load_standup()
        except (OSError, ValueError) as e:
            return {"ok": False, "error": f"standup_modes.json: {e}"}
        return {
            "ok": True,
            "frame": data.get("frame", ""),
            "modes": [
                {"name": name,
                 "description": m.get("description", ""),
                 "keyframes": len(m.get("keyframes", [])),
                 "total_s": m.get("total_s")}
                for name, m in (data.get("modes") or {}).items()],
        }

    def standup(self, *, mode: str = "step", speed: float = 1.0,
                direction: str = "up", force: bool = False, start_keyframe: int = 0,
                torque: int = 700, abort_current_a: float = 3.0,
                sync_gen: int | None = None, continue_held: bool = False) -> dict:
        """Play one baked stand-up strategy (async).

        ``direction="up"`` normally starts from the ZERO pose (belly down,
        legs straight out); if the robot is already upright, it adjusts
        and verifies the sim walk-ready stance instead of re-running a rise.
        Otherwise it ACQUIRES zero first (08-11 directive), then plays
        the keyframes. ``direction="down"`` plays the same keyframes in
        reverse only when the robot is normally upright; down from a
        not-standing/tangled pose delegates to safe-zero recovery.
        Acquisition failure stops everything with an error and the
        keyframes never play.
        Aborts between keyframes if any servo peaked above
        ``abort_current_a`` (stall-fight = the pinned-feet failure this
        lab exists to fix; do not grind on it).

        ``sync_gen`` (internal): run the whole job INLINE in the
        calling worker thread under the caller's demo generation —
        used by ``_acquire_start`` to chain safe-zero → stand-up. No
        job-slot claim, no preempt, returns the final result dict.

        ``continue_held`` explicitly continues an already armed, independently
        acknowledged first goal despite encoder lag. It requires ``force``
        (no acquisition). A replanting DOWN mode may continue only from its
        acknowledged narrow entry, with the same wide-frame omission as
        normal DOWN playback. It skips the redundant initial alignment.
        Torque, health, streaming and final-replant behavior otherwise remain unchanged.

        Hardware truth 08-10: tuck stood at 2.48 A peak, step at
        2.97 A; blend stalled short at only 0.57 A (the servos give up
        quietly under the torque limit — matches the sim's low-torque
        rows). Faster tempos raise push currents toward the guard.
        """
        try:
            from inplace_demos import (
                IMPLAUSIBLE_FAULT_READS,
                CurrentPeakTracker, MotionGuard, PoseStreamer, _enable_torque,
                _live_robot_ids, _set_torque_limit, _write_pose,
                ease_to_pose,
            )
            from drive_controller import MAX_SAFE_DELTA_DEG
        except ImportError as e:
            return {"ok": False, "error": str(e)}
        if self.drive.dry_run or not self.drive.bus:
            return {"ok": False, "error": "no bus"}
        try:
            data = self._load_standup()
            if str(mode) == "plant":
                return {"ok": False,
                        "error": "stand-up mode 'plant' was removed; use 'step'"}
            down = str(direction) == "down"
            # The sit-down IS the stand-up played backwards (Lukas, 2026-09-22, after watching
            # the alternatives: one continuous motion, all six legs sharing the load, feet pulled
            # inward as the knees fold).  What made it fail on hexapod2 was the frames asking for
            # more fold than its hips/knees have -- fixed by the per-robot caps above, not by a
            # different lower.
            m = data["modes"][str(mode)]
            keyframes = m["keyframes"]
        except (OSError, ValueError, KeyError, ImportError) as e:
            return {"ok": False, "error": f"unknown stand-up mode: {e}"}
        # Fixed-feet bakes can opt out of automatic path/tempo changes.
        # Validate before preemption, acquisition, or any motor writes;
        # strings such as "false" must never enable a hidden replant.
        replant = m.get("replant", True)
        adaptive_timing = m.get("adaptive_timing", True)
        for name, value in (("replant", replant),
                            ("adaptive_timing", adaptive_timing)):
            if not isinstance(value, bool):
                return {"ok": False,
                        "error": f"stand-up mode {mode!r}: {name} must be a boolean"}
        if not isinstance(continue_held, bool):
            return {"ok": False, "error": "continue_held must be a boolean"}
        try:
            frames = _standup_frames(keyframes)
        except (KeyError, TypeError, ValueError) as exc:
            return {"ok": False, "error": f"invalid stand-up keyframes: {exc}"}
        continued_narrow = continue_held and down and replant
        if continue_held:
            if not force:
                return {"ok": False, "error": "continue_held requires force=true"}
            if (not frames or (start_keyframe and not
                    0 < int(start_keyframe) < len(frames))):
                return {"ok": False, "error": "continue_held has no valid first frame"}
            if continued_narrow and len(frames) - int(start_keyframe) < 2:
                return {"ok": False, "error": "continue_held has no narrow DOWN entry"}
            first_held = frames[(-2 if continued_narrow else -1)
                                if down else int(start_keyframe)][0]
            with self.drive._lock:
                _, error = _continued_hold(self.drive, first_held)
            if error:
                return {"ok": False, "error": error}
        if sync_gen is None and self._drive_active():
            return {"ok": False,
                    "error": ("drive session active/stopping; use End "
                              "session and wait for 'Session ended' before "
                              "stand/lower")}
        if sync_gen is None and (self._demo_thread
                                 and self._demo_thread.is_alive()):
            if not self._preempt_demo_thread(reason="→ standup",
                                             timeout=5.0):
                return {"ok": False, "error": "previous job still running"}

        if not force:
            # State machine for ordinary stand/lower requests:
            # - UP + already upright: adjust/verify the sim walk-ready stance.
            # - UP + not upright: safe-zero first, then STEP-up below.
            # - DOWN + upright: play the selected reverse keyframes
            #   (standard callers select STEP).
            # - DOWN + not upright/tangled: use safe-zero recovery instead
            #   of blindly reverse-playing stand-up keyframes.
            present, missing = self._present_pose18()
            standing = (None if missing else
                        self._normal_standing_pose(present))
        else:
            standing = None
        if not down and standing:
            res = self.go_zero(pose="stand", force=force)
            res["route"] = "stand_adjust"
            res["standing"] = standing
            return res
        careful_down = False
        if down and not force and standing is None:
            if self._sagged_stance(present):
                # UP, stance merely off (an RL hold sagged, a stopped move):
                # re-seat the feet by TRIPODS onto the stance, then play the
                # sit-down keyframes (operator rule 2026-09-20: never ease six
                # loaded legs at once).
                if not replant:
                    return {"ok": False,
                            "error": "mode disables replant; lower requires a verified start pose"}
                careful_down = True
            else:
                # folded / kneeling / low / odd: never play keyframes into it.
                # Settle + guarded glide to zero (ZeroApi._zero_sync), 2026-09-22.
                if sync_gen is None:
                    res = self.go_zero(pose="sit", force=force)
                else:
                    res = self._zero_sync(abort_check=self._demo_abort.is_set)
                res["route"] = "settle_zero_not_standing"
                return res
        acquire_zero_first = bool(not force and not down and standing is None)

        speed = max(STANDUP_SPEED_RANGE[0], min(STANDUP_SPEED_RANGE[1], float(speed)))
        torque = max(STANDUP_TORQUE_RANGE[0], min(STANDUP_TORQUE_RANGE[1], int(torque)))
        # frames: (18-joint target deg, glide seconds). Reversed playback
        # keeps each segment's duration with its segment: the glide from
        # keyframe i to i-1 takes what i-1 -> i took, plus a short
        # align glide onto the last keyframe first.
        # Knee fold cap (2026-09-22, hexapod2): the baked STEP keyframes fold
        # the knees to 146-148 deg in the tuck/push phase.  The software limit
        # is 150, but the knee reaches its MECHANICAL stop near 140 on hexapod2
        # (zero re-set that morning); commanding past it drove six knee servos
        # into the stop -- current with nothing moving, the guard tripped, the
        # robot parked tall on its knee stops.  Cap every commanded knee.
        # standup_modes.json is authored in the set_zero / servo hinge frame
        # (MuJoCo qpos, compare_standup.py --export); the caps above are hinge
        # limits (mechanical knee stop). Convert to robot_abs AFTER capping so
        # the bus boundary writes exactly the servo angles that were baked.
        # _standup_frames already capped and converted these before any
        # preemption, so continue_held checks the actual command endpoint.
        if start_keyframe:
            # resume a stand-up from a later keyframe (e.g. the STEP push from the tucked pose the
            # reversed sit-down parks in on hexapod2): align onto that frame from the present pose
            # and play on; no zero acquisition.
            if not (0 < int(start_keyframe) < len(frames)):
                return {"ok": False, "error": f"start_keyframe out of range (1..{len(frames) - 1})"}
            frames = frames[int(start_keyframe):]
            acquire_zero_first = False
        if down:
            qs = [q for q, _ in frames]
            ss = [s for _, s in frames]
            frames = [(qs[-1], 0.8)] + [
                (qs[i], ss[i + 1]) for i in range(len(qs) - 2, -1, -1)]
            if continued_narrow:
                # The native narrow-entry remainder, including its durations.
                # Count proof selects it; encoder lag cannot select another path.
                frames = frames[1:]
        first = frames[0][0]
        if not force:
            worst, j = self._delta_vs_present(first)
            if worst is None:
                return {"ok": False,
                        "error": ("no encoder readings (bus warming "
                                  "up after restart?) — cannot check "
                                  "the start pose; retry in a few "
                                  "seconds")}
            if worst > MAX_SAFE_DELTA_DEG and not down and not start_keyframe:
                acquire_zero_first = True   # acquire the start pose instead of refusing (08-11)

        verb = "sit-down" if down else "stand-up"
        if sync_gen is None:
            self._demo_gen += 1
            gen = self._demo_gen
            self._demo_abort.clear()
            with self._lock:
                self._demo_name = (f"standup_{mode}"
                                   + ("_down" if down else ""))
                self._demo_status = f"{verb} · {mode} (x{speed:.2f})"
                self._demo_params = {"mode": mode, "speed": speed,
                                     "direction": direction,
                                     "torque": torque,
                                     "continue_held": continue_held}
                self._cal_result = None
                self._cal_progress = {"msg": self._demo_status}
            self._set_activity("demo", self._demo_status)
        else:
            gen = int(sync_gen)
            with self._lock:
                self._cal_progress = {
                    "msg": f"{verb} · {mode} (x{speed:.2f})"}

        def _worker():
            d = self.drive
            continued_stream_started = False
            alignment_unverified = False
            entry_admitted = bool(d.armed)
            result: dict = {"ok": False, "mode": mode,
                            "direction": direction}
            with d._lock:
                _, error = _continued_hold(d, first) if continue_held else (None, None)
                if not error:
                    d.mode = "demo"
                    d.gait.stop()
            if error:
                result["error"] = error
                if gen == self._demo_gen:
                    with self._lock:
                        self._cal_result = result
                        self._demo_status = error
                        self._cal_progress = {"msg": error}
                return result
            live = _live_robot_ids(d.bus)
            tracker = CurrentPeakTracker()

            def sample_feedback() -> None:
                # MCU health reads do not refresh the position/IMU
                # snapshot. This worker owns the bus during demo mode,
                # so acquire that source alongside its existing sparse
                # sweep. Busy HTTP observers only consume this cache;
                # failed reads must leave its original timestamp intact.
                read_snapshot = getattr(d.bus, "read_snapshot", None)
                if callable(read_snapshot):
                    read_snapshot()
                tracker.sample(d.bus, live)

            # Worker-local copy: the down path drops the wide frame
            # (kf_path = kf_path[1:]); assigning to the closure name
            # `frames` would make it worker-local and blow up every
            # earlier read (UnboundLocalError — bit us 08-11).
            kf_path = list(frames)
            try:
                from event_log import emit
                emit("standup", f"{mode} {verb} x{speed:g} start",
                     data={"mode": mode, "direction": direction,
                           "speed": speed, "keyframes": len(kf_path),
                           "live_ids": sorted(live)})
            except Exception:
                pass
            try:
                self._bus_hot_begin()
                if not d.armed:
                    from rl_move.robot_state import RobotStateEstimator
                    from rl_policy import _arm_present_pose

                    _arm_present_pose(
                        d.bus, d, RobotStateEstimator(d.bus),
                        write_speed=180, write_acc=25,
                        abort_check=lambda: self._demo_abort.is_set() or gen != self._demo_gen,
                        status=f"{verb}: measured-pose entry", torque_limit=torque,
                        require_held_if_armed=True)
                    entry_admitted = True

                def _acq_prog(p: dict) -> None:
                    with self._lock:
                        self._cal_progress = dict(p)

                if acquire_zero_first:
                    res_a = self._acquire_start("zero", gen=gen,
                                                on_progress=_acq_prog)
                    if gen != self._demo_gen:
                        return
                    if not res_a.get("ok"):
                        result["error"] = (
                            "start pose not reached — "
                            + str(res_a.get("error") or "aborted"))
                        with self._lock:
                            self._cal_result = result
                            self._demo_status = result["error"]
                            self._cal_progress = {
                                "msg": self._demo_status}
                        return result

                if continue_held:
                    with d._lock:
                        _, error = _continued_hold(d, first)
                        if error or gen != self._demo_gen or self._demo_abort.is_set():
                            raise RuntimeError(error or "continue_held was cancelled before setup")
                        _set_torque_limit(d.bus, live, torque)
                        _enable_torque(d.bus, live)
                else:
                    _set_torque_limit(d.bus, live, torque)
                    _enable_torque(d.bus, live)
                n = len(kf_path)

                # ONE guard for every scripted loop (inplace_demos.MotionGuard):
                # per-servo hard cap, bus total, stall-fight, telemetry fault,
                # all with two-sweep confirmation.  Stop = hold the measured pose.
                guard = MotionGuard(tracker, stall_a=abort_current_a)

                def guard_msg() -> str:
                    return guard.message()

                def stall_trip() -> bool:
                    return guard.check()

                def _replant(target_q: list[float]) -> bool:
                    """Re-seat all six feet at target_q, one tripod
                    at a time. Loaded feet cannot slide sideways
                    against ground friction (sim-validated) — lifting
                    is the only way to move them. Lift via hip -6 /
                    knee +6: near tibia-vertical a knee-only lift
                    barely clears the floor (cos ~ 0), the hip raise
                    gives ~9 mm."""
                    for legs in ((0, 2, 4), (1, 3, 5)):
                        if self._demo_abort.is_set():
                            return False
                        q_lift = list(target_q)
                        for lg in legs:
                            # robot_abs pose: hip -6 with the absolute tibia
                            # angle unchanged IS "hip -6 / hinge knee +6".
                            q_lift[joint_index(lg, "hip")] -= 6.0
                        _write_pose(d.bus, q_lift, live,
                                    speed=400, acc=50)
                        time.sleep(0.4)
                        sample_feedback()
                        _write_pose(d.bus, target_q, live,
                                    speed=300, acc=40)
                        time.sleep(0.45)
                        sample_feedback()
                    return True

                # PURSUE — stream the interpolated keyframe path at
                # ~20 Hz for ALL tempos. Per-keyframe glides settle-
                # polled to within 2.5 deg at EVERY waypoint; loaded
                # joints never converge, so each waypoint burned its
                # full timeout (measured: 24 s for the 8.8 s tuck at
                # 1x — operator, 08-10: "ridiculously slow"). The old
                # "careful" per-keyframe path is gone; pursuit has the
                # same current guard and abort checks. Sizing gotchas
                # (operator, 08-10, "starts slow then pops up"): the
                # module MAX_STREAM_SPEED=450 (~40 deg/s) let targets
                # outrun the servos and the final settle covered the
                # backlog in one pop — pass an explicit cap; size each
                # write by the ACTUAL elapsed tick (the current sweep
                # steals 0.1-0.3 s).
                q0 = kf_path[0][0]
                aborted = False
                t_run0 = time.monotonic()
                if replant and down and len(kf_path) >= 2 and not continue_held:
                    # Sit starts at the wide (tibia-vertical) stance;
                    # the feet must come back UNDER the body before
                    # the fold, and loaded feet can't slide inward —
                    # re-seat them on the narrow stance by tripods.
                    # If the robot already stands narrow (old-stance
                    # or RL walk-ready start) skip the wide frame instead
                    # of easing outward pointlessly.
                    with self.drive._lock:
                        w_wide, _ = (self.drive
                                     ._max_delta_vs_present(
                                         kf_path[0][0]))
                        w_narrow, _ = (self.drive
                                       ._max_delta_vs_present(
                                           kf_path[1][0]))
                    if w_narrow <= w_wide:
                        kf_path = kf_path[1:]
                        q0 = kf_path[0][0]
                    else:
                        with self._lock:
                            self._cal_progress = {
                                "msg": f"{mode} {verb}: re-seating "
                                       "feet under body"}
                        if not _replant(kf_path[1][0]):
                            aborted = True
                        else:
                            kf_path = kf_path[1:]
                            q0 = kf_path[0][0]
                with self.drive._lock:
                    if continue_held:
                        proof, error = _continued_hold(d, q0)
                        if error:
                            raise RuntimeError(error)
                        result["continued_hold_revision"] = proof["revision"]
                    worst0, _ = self.drive._max_delta_vs_present(q0)
                if not _entry_pose_reached(worst0) and not aborted and not continue_held:
                    with self._lock:
                        self._cal_progress = {
                            "msg": f"{mode} {verb}: aligning"}
                    if careful_down:
                        # Off the stance while standing: re-seat the feet by TRIPODS, never ease six loaded legs at once
                        # (operator rule, 2026-09-20).  _replant lifts 0,2,4 then 1,3,5 onto q0.
                        with self._lock:
                            self._cal_progress = {"msg": f"{mode} {verb}: re-seating feet by tripods"}
                        ok = _replant(q0)
                        result["careful_replant"] = True
                    else:
                        arrival = {}
                        if down:
                            from .core import _pose_arrival_reader
                            from rl_move.robot_state import RobotStateEstimator
                            # Use pose's fresh evidence, but the same entry
                            # band as a lower that starts here. Requiring pose's
                            # tighter servo arrival made an unchanged retry
                            # succeed where this alignment timed out.
                            alignment_unverified = True
                            arrival_read = _pose_arrival_reader(RobotStateEstimator(d.bus))
                            start = arrival_read()
                            if start is None:
                                raise RuntimeError(
                                    "lower alignment requires fresh complete positions; "
                                    "last goal retained, motion unverified")
                            arrival = {
                                "_admitted_start": start,
                                "_arrival_read": arrival_read,
                                "_arrival_check": lambda goal, present: _entry_pose_reached(
                                    max(abs(g - p) for g, p in zip(goal, present))),
                            }
                        ok = ease_to_pose(
                            d.bus, q0,
                            abort_check=self._demo_abort.is_set,
                            seconds=max(0.6, kf_path[0][1] / speed),
                            label=f"{mode} align",
                            current_tracker=tracker,
                            **arrival)
                        if down:
                            if not ok:
                                result["aborted"] = True
                                raise RuntimeError(
                                    "lower alignment aborted; last goal retained, "
                                    "motion unverified")
                            alignment_unverified = False
                    aborted = not ok
                # Schedule: each segment gets max(authored/tempo,
                # travel-at-90deg/s). PER-SEGMENT, not a uniform
                # rescale: servo_fb traces (08-10, sit x10) showed
                # authored-duration pacing idles the servos through
                # slow phases (13 deg/s measured) then demands
                # 130 deg/s+ through fast ones — loaded servos fell
                # 76 deg behind and the settle glide did the last
                # quarter of the motion in one yank ("pauses a bunch
                # of times"). Travel-based pacing keeps the target
                # moving at a rate the hardware actually tracks.
                RATE_DPS = 90.0
                # 2026-09-11 (hexapod2, 16 rises on video + telemetry):
                # the segments where ALL SIX hips move together are the
                # loaded push (belly -> standing, or the reverse on the
                # way down). At 90 deg/s that 86 deg hip travel took
                # ~1 s with knee load pinned at the 70 % cap and 1.3-1.8 A
                # peaks -- the "pops up / crashes down" the operator
                # flagged. Tuck segments move one tripod through the air
                # and keep the fast rate; the six-leg segments are paced
                # at LOADED_RATE_DPS (~3 s for the push).
                LOADED_RATE_DPS = 30.0
                ts, qs = [0.0], [q0]
                loaded_seg = [False]     # loaded_seg[s]: segment s-1 -> s moves all six hips
                for q_deg, kf_s in kf_path[1:]:
                    d_seg = max(abs(b - a) for a, b in
                                zip(qs[-1], q_deg))
                    hips_moving = sum(
                        1 for lg in range(6)
                        if abs(q_deg[joint_index(lg, "hip")]
                               - qs[-1][joint_index(lg, "hip")]) > 2.0)
                    is_loaded = hips_moving >= 5
                    loaded_seg.append(is_loaded)
                    seg_rate = LOADED_RATE_DPS if is_loaded else RATE_DPS
                    ts.append(ts[-1] + max(0.02, kf_s / speed,
                                           d_seg / seg_rate))
                    qs.append(q_deg)
                streamer = PoseStreamer()
                # Prime: we are already at q0 (aligned / guarded), so
                # skip the streamer's gentle first-write ease (speed
                # 120 ≈ 10 deg/s — measured as a near-stalled first
                # 0.3 s of every run).
                streamer.last = list(q0)
                tripped = False
                seg, last_sample = 1, -1.0
                t0 = time.monotonic()
                align_s = t0 - t_run0
                t_prev = 0.0
                nticks, write_s, sample_s = 0, 0.0, 0.0
                # Carrot lookahead: command the pose ~2 ticks AHEAD of
                # the schedule. Sizing speeds to finish a step exactly
                # within one tick means any jitter makes the servo
                # arrive EARLY and park until the next write — an
                # ~18 Hz stutter (operator 08-10: "still glitchy").
                # With the target held ahead, the servo never runs out
                # of goal and moves continuously; the settle absorbs
                # the small trailing gap.
                LOOKAHEAD_S = 0.12

                def _q_at(tq: float) -> list[float]:
                    tq = min(tq, ts[-1])
                    s = seg
                    while s < len(qs) and tq > ts[s]:
                        s += 1
                    s = min(s, len(qs) - 1)
                    f = ((tq - ts[s - 1])
                         / max(ts[s] - ts[s - 1], 1e-6))
                    f = min(max(f, 0.0), 1.0)
                    return [a + (b - a) * f for a, b in
                            zip(qs[s - 1], qs[s])]

                # Adaptive tempo: the 90 deg/s base is the LOADED
                # tracking rate; unloaded the STS3215 does 270 deg/s
                # at 12 V (spec: 0.222 s/60deg no-load). Advance the
                # schedule through a rate multiplier steered by the
                # measured tracking error each feedback sweep — air
                # phases speed up toward the no-load ceiling, loaded
                # phases back off instead of piling up backlog.
                rate = 1.0
                t = 0.0
                wall_prev = t0
                while not aborted and not tripped:
                    if self._demo_abort.is_set():
                        aborted = True
                        break
                    wall = time.monotonic()
                    t += (wall - wall_prev) * rate
                    wall_prev = wall
                    while seg < len(qs) and t > ts[seg]:
                        seg += 1
                    if seg >= len(qs):
                        break
                    if loaded_seg[min(seg, len(loaded_seg) - 1)] and rate > 1.0:
                        rate = 1.0
                    q = _q_at(t + LOOKAHEAD_S * rate)
                    w0 = time.monotonic()
                    # dt*0.75: cancels _speed_for_delta's 0.9
                    # undershoot AND commands ~1.2x the carrot rate so
                    # accumulated lag drains — at exactly 1.0x a lag
                    # persists forever and pins the adaptive rate.
                    profile = dict(dt=min(max(wall - t0 - t_prev, 0.03), 0.25) * 0.75,
                                   deadband=0.3, max_speed=3000, max_acc=200)
                    if continue_held and nticks == 0:
                        with d._lock:
                            _, error = _continued_hold(d, q0)
                            if (error or gen != self._demo_gen
                                    or self._demo_abort.is_set()):
                                raise RuntimeError(error or "continue_held was cancelled before streaming")
                            streamer.write(d.bus, q, live, **profile)
                            continued_stream_started = True
                    else:
                        streamer.write(d.bus, q, live, **profile)
                    write_s += time.monotonic() - w0
                    nticks += 1
                    t_prev = wall - t0
                    if wall - t0 - last_sample > 0.25:
                        # feedback sweep costs real bus time —
                        # sample sparsely, mid-motion
                        s0 = time.monotonic()
                        sample_feedback()
                        sample_s += time.monotonic() - s0
                        _emit_servo_fb(
                            f"{mode} {verb} t={t:.1f}s r={rate:.1f}",
                            tracker, target=q)
                        last_sample = wall - t0
                        # lag vs the SCHEDULE pose (not the carrot,
                        # which is deliberately ahead by rate*look)
                        q_sched = _q_at(t)
                        err = max(
                            (abs(q_sched[fb["joint"]] - fb["deg"])
                             for fb in tracker.last_fb), default=0.0)
                        if adaptive_timing:
                            if err < 16.0:
                                rate = min(rate * 1.35, 2.8)
                            elif err > 28.0:
                                rate = max(rate * 0.6, 0.6)
                        # The adaptive speed-up is for air phases. On the
                        # six-leg loaded segments the servos track well
                        # (small err) precisely because they are slow,
                        # and a 2.7x tempo there is the pop-up/crash the
                        # LOADED_RATE_DPS schedule exists to prevent.
                        if loaded_seg[min(seg, len(loaded_seg) - 1)]:
                            rate = min(rate, 1.0)
                        with self._lock:
                            self._cal_progress = {
                                "msg": (f"{mode} {verb}: "
                                        f"{t:.1f}/{ts[-1]:.1f}s "
                                        f"x{rate:.1f} peak "
                                        f"{tracker.peak_a:.2f}A"),
                                    "keyframe": seg, "of": n}
                        tripped = stall_trip()
                    time.sleep(0.05)
                stream_s = time.monotonic() - t0
                if aborted or tripped:
                    # STOP MEANS STOP WHERE YOU ARE.  The streamer commands a
                    # carrot ~2 ticks ahead of the schedule, so at the moment
                    # of a trip every servo is still pulling toward a pose it
                    # has not reached.  Leaving that target in place after the
                    # loop exits made 18 servos fight geometry at 2-4 A for
                    # minutes (2026-09-22, hexapod2: tuck lower tripped the
                    # bus-total guard, hips sat at 60-70 % load until their
                    # own overload protection cut them; L5 hip 56 C).  Hold
                    # the MEASURED pose instead, at a torque that cannot
                    # sustain a fight; the servo watch releases anything that
                    # still strains at rest.
                    try:
                        MotionGuard.stop_hold(d.bus, live)
                        from event_log import emit as _emit_ev
                        _emit_ev("standup_stop_hold",
                                 f"{mode} {verb} stopped ({'aborted' if aborted else 'guard'}): "
                                 f"holding the measured pose at torque {STOP_HOLD_TORQUE}",
                                 src="standup", level="warn",
                                 data={"mode": mode, "direction": direction, "tripped": tripped,
                                       "aborted": aborted, "torque": STOP_HOLD_TORQUE})
                    except Exception as e:  # noqa: BLE001
                        print(f"[standup] stop-hold failed: {e}", flush=True)
                settle_s, worst = 0.0, -1.0
                if not aborted and not tripped:
                    # settle: direct command to the final pose, then
                    # up to 3 slow corrective RE-commands. Loaded
                    # joints stop a few degrees short on the first
                    # write (foot friction / stiction), and at high
                    # tempo the feet land with more scatter — the
                    # operator sees a "weird stance". Re-commanding
                    # the same absolute target at low speed nudges
                    # each joint the rest of the way; converge to
                    # 1.2 deg, not 2.5.
                    st0 = time.monotonic()
                    sample_feedback()
                    _write_pose(d.bus, qs[-1], live,
                                speed=900, acc=80)
                    deadline = st0 + 1.2
                    while time.monotonic() < deadline:
                        if self._demo_abort.is_set():
                            aborted = True
                            break
                        with self.drive._lock:
                            worst, _ = (self.drive
                                        ._max_delta_vs_present(
                                            qs[-1]))
                        # Position-only arrival reads do not advance health.
                        sample_feedback()
                        if worst < 2.5:
                            break
                        time.sleep(0.1)
                    with self.drive._lock:
                        worst, _ = (self.drive
                                    ._max_delta_vs_present(qs[-1]))
                    sample_feedback()
                    if (replant and verb == "stand-up" and worst > 1.5
                            and not aborted
                            and not self._demo_abort.is_set()):
                        # Stiction re-plant: re-commanding the same
                        # target can't drag a LOADED foot sideways —
                        # the joint just stalls against ground
                        # friction (measured: 3 corrective passes
                        # left 2.4 deg / 2.3 A). Re-seat each foot
                        # friction-free where it belongs.
                        if not _replant(qs[-1]):
                            aborted = True
                        with self.drive._lock:
                            worst, _ = (self.drive
                                        ._max_delta_vs_present(
                                            qs[-1]))
                    if verb == "stand-up" and not aborted:
                        # Hold at FULL torque: the motion ran at
                        # τ700 for the guard, but holding a loaded
                        # stance at 700 lets knees buckle within
                        # seconds (measured 08-11: leg 5 knee +13 deg
                        # ~10 s after a clean 1.9 deg settle). The
                        # legacy glide always held at τ1000.
                        sample_feedback()
                        _set_torque_limit(d.bus, live, 1000)
                        _write_pose(d.bus, qs[-1], live,
                                    speed=300, acc=40)
                    sample_feedback()
                    _emit_servo_fb(f"{mode} {verb} settle",
                                   tracker, target=qs[-1])
                    settle_s = time.monotonic() - st0
                    # Same correction as stall_trip(): judge the settle
                    # on the settle sweep's own plausible peak, not the
                    # whole phase's running max, and stop on a
                    # persistent telemetry fault rather than one
                    # corrupt sample.
                    settle_peak, _settle_joint = tracker.sweep_peak_a()
                    tripped = (settle_peak > MotionGuard.HARD_CAP_A
                               or tracker.telemetry_fault_joint is not None)
                timing = (f"align {align_s:.2f}s (worst0 "
                          f"{worst0:.1f}deg) + stream "
                          f"{stream_s:.2f}s (sched {ts[-1]:.2f}s, "
                          f"{nticks} ticks, write {write_s:.2f}s, "
                          f"sample {sample_s:.2f}s) + settle "
                          f"{settle_s:.2f}s (end err "
                          f"{worst:.1f}deg) = "
                          f"{time.monotonic() - t_run0:.2f}s")
                print(f"[standup] {mode} {verb} x{speed:g}: "
                      f"{timing}, peak {tracker.peak_a:.2f}A",
                      flush=True)
                result["timing"] = timing
                if tripped:
                    result["error"] = guard_msg()
                elif aborted:
                    result["aborted"] = True
                else:
                    result["ok"] = True
                result["keyframes_done"] = min(seg, n)
                result["peak_a"] = round(tracker.peak_a, 2)
                result["peak_total_a"] = round(tracker.peak_total_a, 2)
                result["peak_joint"] = tracker.peak_joint
                if tracker.discarded:
                    # Surface corruption instead of silently dropping it:
                    # a run that discarded samples is worth looking at
                    # even when it completed.
                    result["discarded_current_samples"] = tracker.discarded
                    result["discarded_peak_a"] = round(
                        tracker.discarded_peak_a, 2)
                if tracker.telemetry_fault_joint is not None:
                    result["telemetry_fault_joint"] = (
                        tracker.telemetry_fault_joint)
                if gen != self._demo_gen:
                    return
                with self._lock:
                    self._cal_result = result
                    self._demo_status = (
                        f"done · {mode} {verb} peak "
                        f"{tracker.peak_a:.2f} A"
                        if result["ok"] else
                        result.get("error", "aborted"))
                    self._cal_progress = {"msg": self._demo_status}
            except Exception as e:
                if gen != self._demo_gen:
                    return
                with self._lock:
                    self._demo_status = f"error: {e}"
                    result.update(ok=False, error=str(e))
                    if alignment_unverified:
                        result.update(alignment_verified=False, limped=False,
                                      motion_state="unverified")
                    self._cal_result = result
            finally:
                try:
                    if gen != self._demo_gen:
                        return
                    if entry_admitted and (not continue_held or continued_stream_started):
                        try:
                            # Retain the restore retry: the helper suppresses
                            # individual write failures, so it is not proven
                            # redundant. Keep ownership through the last read.
                            _set_torque_limit(d.bus, live, 1000)
                        except Exception:
                            pass
                        try:
                            sample_feedback()
                        except Exception as error:
                            # Keep the existing hold; a failed final read
                            # must not inherit the earlier successful result.
                            result.update(ok=False, final_feedback_error=str(error))
                            result.setdefault("error", f"final feedback: {error}")
                            with self._lock:
                                self._cal_result = result
                                self._demo_status = result["error"]
                                self._cal_progress = {"msg": self._demo_status}
                    with d._lock:
                        if d.mode == "demo":
                            d.mode = "idle"
                    with self._lock:
                        st = self._demo_status
                    self._set_activity(
                        "armed" if d.armed else "limp", st or "standup done")
                finally:
                    self._bus_hot_end()
            return result

        if sync_gen is not None:
            # Inline run inside the caller's worker (acquisition
            # chaining). Returns the final result, not a job handle.
            res = _worker()
            if res is None:
                res = {"ok": False, "mode": mode,
                       "error": "preempted by another job"}
            return res

        self._demo_thread = threading.Thread(target=_worker, daemon=True)
        self._demo_thread.start()
        return {"ok": True, "mode": mode, "speed": speed,
                "direction": direction, "keyframes": len(frames),
                "calibrate": self.calibrate_state()}

    # ------------------------------------------------------------------
    # Measurement lab (web UI "Measure" tab, 2026-08-10).
    #
    # Operator-run data collection that settles open sim-calibration
    # decisions (rl_docs/HARDWARE.md "Experiment backlog"):
    #   walk  — tape-measured distance vs commanded (slip / contact
    #           pricing; scripted gait, same caps as
    #           rl_move/scripts/tape_measure_walk.py). Also does the
    #           commanded-turn sign check (omega-only runs).
    #   hold  — planted-vs-hover per-servo holding currents (the last
    #           effort-pricing gap in the sim reward).
    #   note  — standalone operator record (e.g. tape distance for an
    #           RL walk episode; auto-attaches the newest rl_walk CSV).
    #
    # Every run samples /api/rl/feedback-shaped telemetry at ~3 Hz into
    # logs/meas_<stamp>_{servo,imu}.csv (the same CSV shapes the
    # calibration tooling reads). Runs that need a physical reading
    # leave a PENDING record; measure_annotate() merges the operator's
    # numbers and appends the finished record to logs/measurements.jsonl.
    # Fetch: scp arduino@hexapod.local:hexapod_sts/linux_control/logs/
    # {measurements.jsonl,meas_*.csv} rl_move/hardware_traces/

    MEAS_MAX_VX_MM = 60.0
    MEAS_MAX_VY_MM = 40.0
    MEAS_MAX_OMEGA = 0.5
    MEAS_MAX_WALK_S = 60.0
    MEAS_MAX_HOLD_S = 120.0
    MEAS_TILT_STOP_DEG = 30.0   # working gait rocks ±10-20°; 30 = wrong
    MEAS_POLL_S = 0.3

