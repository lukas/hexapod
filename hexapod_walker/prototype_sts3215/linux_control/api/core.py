"""BenchAPI route group: lifecycle, status display, servo watch, robot state/status/pose, command_pose, stand hold.

Moved verbatim from bench_api.py (2026-08-29 component-boundaries split);
mixed into ``bench_api.BenchAPI``. Route/JSON shapes are unchanged.
"""
from __future__ import annotations

import socket

from .common import *  # noqa: F401,F403
from async_bus_guard import bus_quarantine_status, recover_bus_quarantine


def _pose_arrival_reader(estimator, initial_state=None):
    """Fresh complete positions with one shared arrival identity/age contract.

    Without an admitted state, the first validated read supplies the physical
    start for an already enabled demo. It also seeds the identity baseline;
    subsequent arrival confirmations must advance beyond that sample.
    """
    from rl_policy import DRIVE_ASYNC_STATE_MAX_AGE_S, _u16_seq_advanced
    from rl_move.robot_state import RAD2DEG

    admit_first = initial_state is None
    previous_seq = (None if admit_first else
                    (initial_state.timing or {}).get("snapshot_seq"))
    previous_timestamp = None if admit_first else initial_state.timestamp

    def arrival_read():
        # Reuse the coherent position acquisition, without another
        # full-health scan. Cached, partial, or malformed samples
        # reset the glide's three-sample arrival confirmation.
        nonlocal previous_seq, previous_timestamp
        state = estimator.update(want_full_feedback=False)
        if state is None or not state.bus_ok:
            return None
        try:
            timing = state.timing or {}
            raw_seq = timing["snapshot_seq"]
            seq = float(raw_seq)
            if (isinstance(raw_seq, bool) or not math.isfinite(seq)
                    or not seq.is_integer() or not 0 <= seq <= 65535):
                return None
            timestamp = float(state.timestamp)
            host_age = time.monotonic() - timestamp
            source_age = float(timing["pos_age_ms"]) / 1000.0
            positions = [float(q) * RAD2DEG for q in state.joint_position]
            if (not math.isfinite(host_age) or not math.isfinite(source_age)
                    or host_age < 0 or source_age < 0
                    or host_age + source_age > DRIVE_ASYNC_STATE_MAX_AGE_S
                    or len(positions) != N_JOINTS
                    or not all(math.isfinite(q) for q in positions)):
                return None
        except (KeyError, TypeError, ValueError, AttributeError):
            return None
        if previous_seq is None:
            previous_seq, previous_timestamp = int(seq), timestamp
            return positions if admit_first else None
        if (timestamp <= previous_timestamp
                or not _u16_seq_advanced(int(seq), previous_seq)):
            return None
        previous_seq, previous_timestamp = int(seq), timestamp
        return positions

    return arrival_read


class CoreApi:
    def __init__(self, drive: "DriveController"):
        self.drive = drive
        # Detailed telemetry is operator-toggleable and passive: it receives
        # only bus data that the active test already acquired.
        from telemetry_recorder import TelemetryRecorder
        self._telemetry_recorder = TelemetryRecorder()
        self.names = _load_names()
        self._demo_thread: threading.Thread | None = None
        self._demo_abort = threading.Event()
        self._demo_gen = 0  # bumps on each new demo/zero so stale workers exit
        self._demo_name: str | None = None
        self._demo_status = "idle"
        self._demo_params: dict = {}
        # LIVE tempo multiplier (web slider while a demo runs). Streamed
        # demos read it every tick; breathe at each half-breath.
        self._demo_speed_live = 1.0
        # What the robot is *trying* to do (UI-facing intent).
        # idle | limp | armed | demo | zeroing | stopping | calibrating
        self._activity = "idle"
        self._activity_detail = ""
        self._lock = threading.Lock()
        # Last / in-progress step-calibrate report (web Calibrate tab).
        self._cal_result: dict | None = None
        self._cal_progress: dict = {}
        # Last demo cmd-vs-actual telemetry (auto-logged from web demos).
        self._demo_telemetry: dict | None = None
        # Refcount while a motion/test job owns timing on the MCU link.
        # The TFT display thread must NOT transact then: even "display only"
        # DJ redraws hold the shared serial path long enough to pause motion.
        self._bus_hot = 0
        # Measure tab: finished run awaiting the operator's tape reading.
        self._meas_pending: dict | None = None
        self._status_display = None
        self._servo_watch = None
        self._tft_progress_lock = threading.Lock()
        self._tft_progress_thread: threading.Thread | None = None
        self._tft_progress_key = ""
        self._tft_progress_t = 0.0
        # Live drive session (rl_policy.DriveCommand) — set while an
        # rl_drive worker owns the demo slot, None otherwise.
        self._drive_cmd = None
        # Quad-mode session state. Split quad controls require the operator
        # to rear up first; walk/trot/down then run from that held stance.
        self._quad_reared = False

    def start_status_display(self) -> None:
        """Mirror web status + Σ motor current onto the MCU ST7789."""
        if self._status_display is not None:
            return
        try:
            from status_display import StatusDisplay
        except ImportError:
            return

        def _bus():
            return self.drive.bus

        self._status_display = StatusDisplay(
            _bus, lambda: self.robot_state(), period_s=1.8)
        self._status_display.start()
        if self._status_display._recovered:
            print("[web] TFT recovered (hard reinit OK)")
        else:
            err = self._status_display._last_err or "unknown"
            print(f"[web] TFT recover FAILED: {err}")

    def stop_status_display(self) -> None:
        if self._status_display is not None:
            self._status_display.stop()
            self._status_display = None

    def tft_ready(self) -> dict:
        """Clear a stale deploy/job banner with one normal TFT repaint.

        This is intentionally a one-shot endpoint for deploy scripts. The
        continuous status-display thread stays opt-in because screen redraws
        share the MCU serial link with robot motion.
        """
        d = self.drive
        bus = getattr(d, "bus", None)
        if getattr(d, "dry_run", False) or bus is None:
            return {"ok": False, "skipped": True, "error": "no bus"}
        with self._lock:
            busy = (
                self._bus_hot > 0
                or bool(self._demo_thread and self._demo_thread.is_alive())
                or self._activity in ("calibrating", "zeroing", "stopping", "demo")
            )
        if busy:
            return {
                "ok": False,
                "skipped": True,
                "error": "motion or calibration owns the MCU link",
            }
        push = getattr(bus, "display_push", None)
        if not callable(push):
            return {"ok": False, "skipped": True, "error": "no TFT display API"}
        lines = [
            "WEB READY",
            "control online",
            "servos unchanged",
            time.strftime("%H:%M:%S"),
        ]
        try:
            painted = push(lines, timeout=5.0)
        except Exception as e:
            return {"ok": False, "error": f"TFT ready repaint failed: {e}"}
        if painted is None:
            return {"ok": False, "error": "TFT ready repaint failed"}
        return {"ok": True, "mode": "tft_ready", "display": painted}

    def tft_recover(self) -> dict:
        """Hard-reset/reinitialize the TFT through the MCU ``DI`` command."""
        d = self.drive
        bus = getattr(d, "bus", None)
        if getattr(d, "dry_run", False) or bus is None:
            return {"ok": False, "skipped": True, "error": "no bus"}
        with self._lock:
            busy = (
                self._bus_hot > 0
                or bool(self._demo_thread and self._demo_thread.is_alive())
                or self._activity in ("calibrating", "zeroing", "stopping", "demo")
            )
        if busy:
            return {
                "ok": False,
                "skipped": True,
                "error": "motion or calibration owns the MCU link",
            }
        recover = getattr(bus, "display_recover", None)
        if not callable(recover):
            return {"ok": False, "skipped": True, "error": "no TFT display API"}
        try:
            ok = bool(recover(attempts=3, timeout=6.0))
        except Exception as e:
            return {"ok": False, "error": f"TFT recover failed: {e}"}
        return {"ok": ok, "mode": "tft_recover"}

    def tft_selftest(self) -> dict:
        """Run the TFT white/red/green/blue firmware self-test."""
        d = self.drive
        bus = getattr(d, "bus", None)
        if getattr(d, "dry_run", False) or bus is None:
            return {"ok": False, "skipped": True, "error": "no bus"}
        with self._lock:
            busy = (
                self._bus_hot > 0
                or bool(self._demo_thread and self._demo_thread.is_alive())
                or self._activity in ("calibrating", "zeroing", "stopping", "demo")
            )
        if busy:
            return {
                "ok": False,
                "skipped": True,
                "error": "motion or calibration owns the MCU link",
            }
        selftest = getattr(bus, "display_self_test", None)
        if not callable(selftest):
            return {"ok": False, "skipped": True, "error": "no TFT self-test API"}
        try:
            ok = bool(selftest(timeout=6.0))
        except Exception as e:
            return {"ok": False, "error": f"TFT self-test failed: {e}"}
        return {"ok": ok, "mode": "tft_selftest"}

    def _bus_hot_begin(self) -> None:
        with self._lock:
            self._bus_hot = int(self._bus_hot) + 1

    def _bus_hot_end(self) -> None:
        with self._lock:
            self._bus_hot = max(0, int(self._bus_hot) - 1)

    def bus_access_state(self, *, recover: bool = True) -> dict:
        """Return bus ownership state without transacting on the bus.

        Recovery is deliberately limited to joining retained async readers
        that have already exited.  A live or unprovable reader remains
        quarantined, so this method is safe for status endpoints.
        """
        bus = getattr(self.drive, "bus", None)
        if bus is None:
            return {"bus_quarantined": False, "bus_available": False}
        before = bus_quarantine_status(bus)
        if not recover:
            return before
        after = recover_bus_quarantine(bus)
        if before.get("bus_quarantined") and not after.get("bus_quarantined"):
            self._mark_bus_unverified_disarmed(
                "async reader exited; bus recovered, explicit re-arm required")
        return after

    def _mark_bus_unverified_disarmed(self, detail: str) -> None:
        """Update logical state only; never transact on the physical bus."""
        d = self.drive
        with d._lock:
            d.armed = False
            d.status = detail
        self._set_activity("error", detail)

    def bus_status(self) -> dict:
        """No-I/O quarantine status for ``GET /api/bus/status``."""
        state = self.bus_access_state(recover=False)
        with self.drive._lock:
            armed = bool(self.drive.armed)
        if state.get("bus_quarantined"):
            armed = False
        provenance = None
        if not state.get("bus_quarantined"):
            read_provenance = getattr(self.drive.bus, "hold_provenance_status", None)
            if callable(read_provenance):
                provenance = read_provenance()
        return {
            "ok": True,
            **state,
            "armed": armed,
            "hold_provenance": provenance,
            **({"code": "bus_quarantined"}
               if state.get("bus_quarantined") else {}),
        }

    def bus_recover(self) -> dict:
        """Reap proven-dead readers without bus I/O; never re-arm torque."""
        before = self.bus_access_state(recover=False)
        if not before.get("bus_quarantined"):
            return {
                "ok": False,
                "code": "bus_not_quarantined",
                "error": "bus is not quarantined",
                **before,
            }
        after = self.bus_access_state(recover=True)
        if after.get("bus_quarantined"):
            self._mark_bus_unverified_disarmed(
                "bus quarantine remains active; torque state unverified")
            return {"ok": False, "code": "bus_quarantined", **after,
                    "armed": False}
        # bus_access_state already marked the drive logically disarmed.  The
        # physical torque state remains unknown until an explicit later arm.
        return {
            "ok": True,
            "recovered": True,
            **after,
            "armed": False,
            "torque_state": "unverified",
        }

    def _bus_admission_error(self) -> dict | None:
        """Fail closed before a new API transaction on a quarantined bus."""
        state = self.bus_access_state(recover=True)
        if not state.get("bus_quarantined"):
            return None
        return {"ok": False, **state}

    def _calibration_tft_pct(self, progress: dict) -> int:
        idx, total = progress.get("index"), progress.get("total")
        if isinstance(idx, int) and isinstance(total, int) and total > 0:
            return int(round(100.0 * (idx + 0.5) / total))
        phase = str(progress.get("phase") or "").strip().lower()
        if phase in CAL_TFT_PHASE_ORDER:
            i = CAL_TFT_PHASE_ORDER.index(phase)
            return int(round(100.0 * (i + 0.5) / len(CAL_TFT_PHASE_ORDER)))
        return -1

    def _calibration_tft_lines(self, progress: dict, *,
                               final: bool = False) -> list[str]:
        try:
            from status_display import calibration_phase_title
        except ImportError:
            def calibration_phase_title(phase):
                return str(phase or "").replace("_", " ").upper()[:26]

        def wrap(text: str, width: int, max_lines: int) -> list[str]:
            words = str(text).split()
            lines: list[str] = []
            cur = ""
            for word in words:
                if not cur:
                    cur = word
                elif len(cur) + 1 + len(word) <= width:
                    cur += " " + word
                else:
                    lines.append(cur)
                    if len(lines) == max_lines:
                        return lines
                    cur = word
            if cur:
                lines.append(cur)
            return lines[:max_lines]

        msg = str(progress.get("msg") or "calibrating").replace("…", "...")
        low = msg.lower()
        if final:
            title = (
                "CALIBRATION STOPPED"
                if ("abort" in low or "error" in low or "failed" in low)
                else "CALIBRATION DONE"
            )
        else:
            title = "CALIBRATING"
        phase = str(progress.get("phase") or progress.get("mode") or "")
        phase_title = calibration_phase_title(phase) or "CHECKUP"
        body = [phase_title]
        body.extend(wrap(msg, 26, 2))
        while len(body) < 4:
            body.append("")
        armed = False
        try:
            with self.drive._lock:
                armed = bool(self.drive.armed)
        except Exception:
            pass
        footer = "ARMED" if armed else "limp"
        if not final and not armed:
            footer = "watch robot"
        return [title] + body[:4] + [footer]

    def _queue_calibration_tft(self, progress: dict, *, force: bool = False,
                               final: bool = False) -> None:
        """Opportunistic TFT progress hint; never waits to acquire the MCU lock."""
        if not _env_truthy("HEXAPOD_TFT_CAL_PROGRESS", True):
            return
        d = self.drive
        bus = None if getattr(d, "dry_run", False) else getattr(d, "bus", None)
        display = getattr(bus, "display_job_try", None)
        if not callable(display):
            return
        now = time.monotonic()
        phase = str(progress.get("phase") or progress.get("mode") or "")
        msg = str(progress.get("msg") or "")
        key = phase or msg[:40]
        with self._tft_progress_lock:
            busy = (
                self._tft_progress_thread is not None
                and self._tft_progress_thread.is_alive()
            )
            phase_changed = bool(key and key != self._tft_progress_key)
            rate_ok = now - self._tft_progress_t >= CAL_TFT_MIN_PERIOD_S
            if busy or not (force or phase_changed or rate_ok):
                return
            lines = self._calibration_tft_lines(progress, final=final)
            pct = self._calibration_tft_pct(progress)
            self._tft_progress_key = key
            self._tft_progress_t = now

            def _paint() -> None:
                try:
                    display(lines, pct=pct, timeout=1.8)
                except Exception:
                    pass

            thread = threading.Thread(
                target=_paint, name="hexapod-cal-tft", daemon=True)
            self._tft_progress_thread = thread
            thread.start()

    def start_servo_watch(self) -> None:
        """Liveness + over-temp watchdog (TFT error panel, 65C cutoff)."""
        if self._servo_watch is not None or self.drive.dry_run:
            return
        try:
            from servo_watch import ServoWatch
        except ImportError:
            return
        try:
            from idle_guard import IdleGuard
            from command_journal import last_request_mono
            idle_guard = IdleGuard()
        except ImportError:
            idle_guard, last_request_mono = None, None
        self._servo_watch = ServoWatch(
            lambda: self.drive.bus,
            lambda: bool(self._demo_thread and self._demo_thread.is_alive()),
            lambda j: joint_label(j, self.names),
            on_trip=self.thermal_panic,
            is_armed=lambda: bool(self.drive.armed),
            on_strain=self.static_strain_release,
            on_torque_lost=self.torque_lost,
            idle_guard=idle_guard,
            standing_fn=lambda present: self._normal_standing_pose(present) is not None,
            rl_active_fn=self._drive_active,
            last_request_fn=last_request_mono,
            on_idle_sit=self.idle_sit,
            on_idle_limp=self.static_strain_release)
        self._servo_watch.start()

    def idle_sit(self) -> dict:
        """Idle guard action: the robot has stood with no request for the
        configured time -> play STEP down (the ONE way down).  Only when the
        classifier says the robot is upright; anything else is left alone and
        logged, never routed into a recovery on the guard's own initiative."""
        try:
            res = self.standup(mode="step", direction="down")
        except Exception as e:  # noqa: BLE001
            res = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        try:
            from event_log import emit
            emit("idle_sit_result", f"idle guard sit -> {res}", src="servo_watch",
                 data=res if isinstance(res, dict) else {"result": str(res)},
                 level="info" if isinstance(res, dict) and res.get("ok", True) else "warn")
        except Exception:
            pass
        return res if isinstance(res, dict) else {"ok": bool(res)}

    def torque_lost(self, reason: str, info: dict) -> None:
        """Servos dropped torque on their own (voltage unload, MCU host-lost
        auto-limp, ...).  The host's armed flag is a lie now: record it,
        mark the robot limp so nothing assumes it can stand, never re-arm."""
        d = self.drive
        try:
            from event_log import emit
            emit("torque_lost", f"TORQUE LOST: {reason}", src="servo_watch", data=info, level="error")
        except Exception:
            print(f"[torque_lost] {reason}", flush=True)
        with d._lock:
            d.mode = "idle"
            try:
                d.gait.stop()
            except Exception:
                pass
            d.armed = False
            d.status = "limp: servos dropped torque on their own (see torque_lost event)"

    def mcu_dbg(self) -> dict:
        """The MCU bridge's DBG counters (auto_limps, desync, checksum, ...)."""
        bus = self.drive.bus
        if bus is None or not hasattr(bus, "_transact"):
            return {"ok": False, "error": "no MCU bus"}
        blocked = self._bus_admission_error()
        if blocked:
            return blocked
        line = bus._transact("DBG", timeout=1.5)
        if not line or not line.startswith("OK"):
            return {"ok": False, "error": f"DBG answered {line!r}"}
        out = {}
        for tok in line.split()[1:]:
            if "=" in tok:
                k, v = tok.split("=", 1)
                try:
                    out[k] = int(v)
                except ValueError:
                    out[k] = v
        return {"ok": True, "dbg": out}

    def servo_regs(self, addr: int, size: int = 1, ids=None) -> dict:
        """Read-only: one register from each servo (STS3215 memory table).

        2026-09-22: four legs went limp after a clean STEP stand with no
        software release and no heat; answering "did the servo's own
        overload protection unload it?" needs the status byte (65) and the
        protection settings (26-28, 34-36) -- there was no way to read a
        register through the running service."""
        bus = self.drive.bus
        if bus is None:
            return {"ok": False, "error": "no bus"}
        blocked = self._bus_admission_error()
        if blocked:
            return blocked
        addr = int(addr)
        size = 2 if int(size) == 2 else 1
        want = sorted(set(int(i) for i in ids)) if ids else sorted(SERVO_IDS)
        fn = bus.pkt.read2ByteTxRx if size == 2 else bus.pkt.read1ByteTxRx
        out: dict = {}
        for sid in want:
            try:
                value, comm, err = fn(sid, addr)
                out[str(sid)] = {"value": (int(value) if comm == 0 else None), "comm": int(comm), "err": int(err)}
            except Exception as e:  # noqa: BLE001
                out[str(sid)] = {"value": None, "error": str(e)[:80]}
        return {"ok": True, "addr": addr, "size": size, "servos": out}

    def static_strain_release(self, reason: str, info: dict) -> None:
        """Release only for confirmed hard idle current or the one-hour idle rule.

        Low static-load warnings retain the supported pose in ServoWatch and
        never call this action. Active job current/thermal/tip guards keep
        their own ownership and stop paths.
        """
        d = self.drive
        bus = d.bus
        try:
            from event_log import emit
            emit("static_strain_release", f"STATIC STRAIN: {reason} — stepping torque down, then off",
                 src="servo_watch", data=info, level="warn")
        except Exception:
            print(f"[static_strain] {reason}", flush=True)
        if bus is None:
            return
        try:
            from inplace_demos import _live_robot_ids, _set_torque_limit
            live = _live_robot_ids(bus)
            for limit in (500, 300, 180, 100):
                _set_torque_limit(bus, live, limit)
                time.sleep(1.0)
        except Exception as e:
            print(f"[static_strain] torque ramp failed: {e}", flush=True)
        with d._lock:
            d.mode = "idle"
            try:
                d.gait.stop()
            except Exception:
                pass
            try:
                d._torque_all(False)
            except Exception as e:
                print(f"[static_strain] torque off failed: {e}", flush=True)
            d.armed = False
            d.status = "limp: released after static strain"
        try:
            from inplace_demos import _live_robot_ids, _set_torque_limit
            _set_torque_limit(bus, _live_robot_ids(bus), 1000)   # leave the limit as the next job expects
        except Exception:
            pass
        try:
            from event_log import emit
            emit("static_strain_release", "released: torque off, robot limp", src="servo_watch", data=info)
        except Exception:
            pass

    def thermal_panic(self, reason: str) -> None:
        """Kill ALL motion and limp the robot — the watchdog's overtemp
        response (08-11: two hips crossed shutoff mid-glide; the old
        single-servo cut would have left the job driving the other 17
        joints on a robot with one dead leg). Runs on the watchdog
        thread; never raises."""
        try:
            from event_log import emit
            emit("thermal_panic",
                 f"THERMAL PANIC: {reason} — stopping all motion, "
                 "torque off all", src="servo_watch", level="error")
        except Exception:
            print(f"[thermal_panic] {reason}")
        freed = self._preempt_demo_thread(reason=f"thermal: {reason}",
                                          timeout=4.0)
        d = self.drive
        with d._lock:
            d.mode = "idle"
            try:
                d.gait.stop()
            except Exception:
                pass
            d.armed = False
            if freed:
                # Bus rule (stop_demo): no writes while a stuck worker
                # might still be mid-SyncWrite — that hang cooked the MCU
                # bridge before. If the join timed out, the per-servo cut
                # + the servo's own EEPROM limit (~70C) stay the backstop.
                try:
                    d._torque_all(False)
                except Exception:
                    pass
        with self._lock:
            self._activity = "limp"
            self._activity_detail = f"thermal panic: {reason}"

    def stop_servo_watch(self) -> None:
        if self._servo_watch is not None:
            self._servo_watch.stop()
            self._servo_watch = None

    # -- passive telemetry recorder ----------------------------------------
    def telemetry_state(self, marker_id: str | None = None) -> dict:
        status = (self._telemetry_recorder.status()
                  if marker_id is None
                  else self._telemetry_recorder.status(marker_id=marker_id))
        return {
            "ok": True,
            **status,
        }

    def telemetry_start(self, *, label: str = "session",
                        max_hz: float | None = None) -> dict:
        bus = getattr(self.drive, "bus", None)
        if bus is None:
            return {"ok": False, "error": "no bus"}
        return self._telemetry_recorder.start(
            bus, label=label, max_hz=max_hz)

    def telemetry_stop(self) -> dict:
        return self._telemetry_recorder.stop()

    def telemetry_mark(self, label: str, data: dict | None = None) -> dict:
        return self._telemetry_recorder.mark(label, data=data)

    # -- robot / demo state --------------------------------------------------
    def _set_activity(self, activity: str, detail: str = "") -> None:
        with self._lock:
            self._activity = activity
            self._activity_detail = detail
        # Errors/refusals that only surface via status polling still get
        # a line in the event log + logs/errors.jsonl.
        low = (detail or "").lower()
        if "error" in low or "refused" in low:
            try:
                from event_log import emit
                emit("error", f"{activity}: {detail}", src="bench",
                     level="error", data={"activity": activity})
            except Exception:
                pass

    def demo_state(self) -> dict:
        with self._lock:
            return {
                "name": self._demo_name,
                "status": self._demo_status,
                "running": bool(self._demo_thread and self._demo_thread.is_alive()),
                "speed_live": self._demo_speed_live,
                "params": dict(self._demo_params),
                # Live worker progress (msg + optional joint/index/total) —
                # the TFT job panel renders counts/percent from this.
                "progress": dict(self._cal_progress)
                if self._cal_progress else None,
                "telemetry": dict(self._demo_telemetry)
                if self._demo_telemetry else None,
                "bus_hot": bool(
                    self._bus_hot and self._demo_thread
                    and self._demo_thread.is_alive()),
            }

    def robot_state(self, *, check_zero: bool = False) -> dict:
        """Global intent + drive mode (+ optional near-zero probe)."""
        d = self.drive
        with d._lock:
            armed = d.armed
            mode = d.mode
            dry = d.dry_run
            drive_status = d.status
            scripted_walk = d.scripted_contract_state()
        demo = self.demo_state()
        with self._lock:
            activity = self._activity
            detail = self._activity_detail
        bus_state = self.bus_access_state(recover=True)
        # Derive a clearer activity if the worker hasn't set one yet.
        if demo["running"] and activity not in ("demo", "zeroing", "stopping"):
            activity = "demo"
        elif not demo["running"] and activity in ("demo", "zeroing", "stopping"):
            # Stale — worker finished without clearing (shouldn't happen).
            if demo["status"] in ("done", "aborted", "idle", "skipped"):
                activity = "armed" if armed else "limp"
                detail = demo["status"]
        if not armed and activity in ("idle", "armed"):
            activity = "limp"
        if bus_state.get("bus_quarantined"):
            armed = False
            activity = "error"
            detail = str(bus_state.get("error") or "serial bus quarantined")
        bus_error = getattr(d, "bus_error", None)
        if bus_error:
            armed = False
            activity = "error"
            detail = bus_error

        out = {
            "activity": activity,
            "detail": detail,
            "armed": armed,
            "mode": mode,
            "dry_run": dry,
            "drive_status": drive_status,
            "scripted_walk": scripted_walk,
            "demo": demo,
            "air_demos_need_zero": True,
            "zero_tol_deg": ZERO_TOL_DEG,
            "telemetry": self._telemetry_recorder.status(),
            **bus_state,
        }
        if bus_error:
            out["bus_error"] = bus_error
        if self._servo_watch is not None:
            out["servo"] = self._servo_watch.state()
        if check_zero:
            out["zero"] = self.check_near_zero()
        return out

    def check_near_zero(self, tol_deg: float = ZERO_TOL_DEG) -> dict:
        """Read present pose; ``at_zero`` if all live joints within tol of 0°."""
        d = self.drive
        if d.dry_run:
            return {"at_zero": True, "max_err_deg": 0.0, "live": 0, "tol_deg": tol_deg}
        if not d.bus:
            return {"at_zero": False, "max_err_deg": None, "live": 0,
                    "tol_deg": tol_deg, "error": "no bus"}
        blocked = self._bus_admission_error()
        if blocked is not None:
            return {"at_zero": False, "max_err_deg": None, "live": 0,
                    "tol_deg": tol_deg, **blocked}
        # Avoid fighting an active demo thread on the serial bus.
        if self._demo_thread and self._demo_thread.is_alive():
            return {"at_zero": False, "max_err_deg": None, "live": 0,
                    "tol_deg": tol_deg, "error": "busy", "busy": True}
        max_err = 0.0
        n = 0
        try:
            with d._lock:
                bus = d.bus
                for joint in range(N_JOINTS):
                    deg = bus.read_position_deg(joint)
                    if deg is None:
                        continue
                    n += 1
                    max_err = max(max_err, abs(float(deg)))
        except Exception as e:
            return {"at_zero": False, "max_err_deg": None, "live": n,
                    "tol_deg": tol_deg, "error": str(e)}
        if n == 0:
            return {"at_zero": False, "max_err_deg": None, "live": 0,
                    "tol_deg": tol_deg, "error": "no feedback"}
        return {
            "at_zero": max_err <= float(tol_deg),
            "max_err_deg": round(max_err, 2),
            "live": n,
            "tol_deg": float(tol_deg),
        }

    # -- status (motors table) -----------------------------------------------
    def status(self) -> dict:
        d = self.drive
        with d._lock:
            port = d.port
            dry = d.dry_run
            armed = d.armed
            mode = d.mode
            bus = d.bus
            drive_status = d.status
        motors = []
        live: list[int] = []
        blocked = self._bus_admission_error() if bus is not None else None
        if blocked is not None:
            return {
                "port": port, "dry_run": dry, "armed": False, "mode": mode,
                "status": drive_status, "live_ids": [], "motors": [],
                "demo": self.demo_state(), "robot": self.robot_state(),
                **blocked,
            }
        if bus is not None and not (self._demo_thread and self._demo_thread.is_alive()):
            try:
                from urt2_bench import read_servo_health
                live = sorted(bus.scan(range(1, 31)))
                for sid in live:
                    try:
                        h = read_servo_health(bus, sid)
                    except Exception as e:
                        motors.append({
                            "id": sid, "ok": False, "error": str(e),
                        })
                        continue
                    joint = joint_of_servo(sid) if sid in SERVO_IDS else None
                    motors.append({
                        "id": sid,
                        "ok": True,
                        "joint": joint,
                        "name": (joint_label(joint, self.names)
                                 if joint is not None
                                 else self.names.get(sid, f"ID{sid}")),
                        "deg": round(float(h.get("deg", 0.0)), 2),
                        "load_pct": round(float(h.get("load_pct", 0.0)), 1),
                        "current_a": round(float(h.get("current_a", 0.0)), 3),
                        "volt": round(float(h.get("volt", 0.0)), 2),
                        "temp_c": int(h.get("temp_c") or 0),
                        "moving": int(h.get("moving") or 0),
                        "torque": int(h.get("torque_enable") or 0),
                        "alarm": bool(h.get("alarm")),
                        "status_bits": [n for n, _ in (h.get("status_bits") or [])],
                        "volt_limit_max": h.get("volt_limit_max"),
                    })
            except Exception as e:
                return {
                    "port": port, "dry_run": dry, "armed": armed, "mode": mode,
                    "status": drive_status, "error": str(e),
                    "live_ids": [], "motors": [],
                    "demo": self.demo_state(),
                    "robot": self.robot_state(),
                }
        out = {
            "port": port,
            "dry_run": dry,
            "armed": armed,
            "mode": mode,
            "status": drive_status,
            "live_ids": live,
            "motors": motors,
            "demo": self.demo_state(),
            "robot": self.robot_state(),
        }
        bus_error = getattr(d, "bus_error", None)
        if bus_error:
            out["bus_error"] = bus_error
        return out

    def pose(self) -> dict:
        """Fast present-angle snapshot for the live schematic (no health scan).

        Returns 18 logical joint degrees (yaw/hip/knee × 6).  Missing servos
        are ``null``.  Does **not** hold the drive lock across the whole scan
        (that starved stand/rise SyncWrites when Live was open).
        """
        d = self.drive
        with d._lock:
            dry = d.dry_run
            armed = d.armed
            mode = d.mode
            bus = d.bus
        geom = {
            "coxa_mm": 12.5,
            "femur_mm": 90.0,
            "tibia_mm": 150.0,
            "body_r_mm": 55.0,
        }
        demo = self.demo_state()
        if dry:
            # Sit-ish default so the page still draws something offline.
            deg = []
            for _ in range(6):
                deg.extend([0.0, 0.0, 0.0])
            return {
                "ok": True, "dry_run": True, "armed": armed, "mode": mode,
                "degrees": deg, "live": 0, "ts": time.time(), "geom": geom,
                "demo": demo,
            }
        if not bus:
            return {
                "ok": False, "error": "no bus", "degrees": [None] * N_JOINTS,
                "live": 0, "ts": time.time(), "geom": geom,
                "demo": demo,
            }
        blocked = self._bus_admission_error()
        if blocked is not None:
            return {
                "degrees": [None] * N_JOINTS, "live": 0,
                "ts": time.time(), "geom": geom, "demo": demo,
                "armed": False, "mode": mode, **blocked,
            }
        degrees: list[float | None] = [None] * N_JOINTS
        live = 0
        try:
            # Bus has its own lock; avoid holding drive._lock here.
            for joint in range(N_JOINTS):
                try:
                    v = bus.read_position_deg(joint)
                except Exception:
                    v = None
                if v is None:
                    continue
                degrees[joint] = round(float(v), 2)
                live += 1
        except Exception as e:
            return {
                "ok": False, "error": str(e), "degrees": degrees,
                "live": live, "ts": time.time(), "geom": geom,
                "demo": demo,
            }
        return {
            "ok": True, "dry_run": False, "armed": armed, "mode": mode,
            "degrees": degrees, "live": live, "ts": time.time(), "geom": geom,
            "demo": demo,
        }

    def recover_pose_hold(self, expected_goal_counts) -> dict:
        """Read back an unchanged loaded hold; no target or torque writes."""
        from mcu_feetech_bus import validate_hold_goal_counts
        try:
            expected_goal_counts = validate_hold_goal_counts(expected_goal_counts)
        except ValueError as error:
            return {"ok": False, "error": str(error)}
        if self.drive.dry_run or self.drive.bus is None:
            return {"ok": False, "error": "physical bus required for hold readback"}
        blocked = self._bus_admission_error()
        if blocked is not None:
            return blocked
        recover = getattr(self.drive.bus, "recover_acknowledged_hold", None)
        if not callable(recover):
            return {"ok": False, "error": "deploy the MCU hold-register readback contract"}
        d = self.drive
        with d._lock:
            if d.mode != "idle" or (self._demo_thread and self._demo_thread.is_alive()):
                return {"ok": False, "error": "hold recovery requires an idle motion owner; stop the active job first"}
            self._demo_gen += 1
            gen = self._demo_gen
            self._demo_abort.clear()
            try:
                held = recover(expected_goal_counts)
                if gen != self._demo_gen or self._demo_abort.is_set():
                    return {"ok": False, "aborted": True, "error": "hold recovery superseded"}
                d.armed = True
                d.status = "held goals and enabled torque verified by register readback"
                self._set_activity("armed", d.status)
                return {"ok": True, "armed": True, "initial_hold": held,
                        "torque_state": "on", "motion_state": "unverified",
                        "writes": 0, "health_admission_required": True}
            except Exception as error:
                if gen != self._demo_gen or self._demo_abort.is_set():
                    return {"ok": False, "aborted": True, "error": "hold recovery superseded"}
                # Revoke logical motion permission, not physical support.
                # Strict pose admission still sees unknown, never torque off.
                d.armed = False
                d.status = f"held register readback unverified: {error}"
                self._set_activity("error", d.status)
                return {"ok": False, "error": str(error), "armed": False,
                        "torque_state": "unverified", "motion_state": "unverified",
                        "limped": False, "writes": 0}

    def command_pose(self, q_deg, *, seconds: float = 2.0,
                     torque: int = 450, force: bool = False,
                     limp_after: bool = False,
                     label: str = "api_pose",
                     arrival_scope: str = "all") -> dict:
        """Guarded direct 18-joint pose command.

        This is intentionally boring: one absolute target, one servo-side
        glide, one result.  It uses the bench/demo stop path first so API
        commands do not fight an existing streamed routine.
        """
        if arrival_scope not in ("all", "changed_hinges"):
            return {"ok": False, "error": "arrival_scope must be all or changed_hinges"}
        if self.drive.dry_run:
            return {"ok": True, "dry_run": True}
        if not self.drive.bus:
            return {"ok": False, "error": "no bus"}
        blocked = self._bus_admission_error()
        if blocked is not None:
            return blocked
        try:
            from inplace_demos import (
                CurrentPeakTracker, _limp_all, ease_to_pose,
            )
            from drive_controller import MAX_SAFE_DELTA_DEG
            from motor_setup.feetech_bus import (
                DEFAULT_ACC, DEFAULT_SPEED, robot_pose_to_raw_degrees, raw_degree_to_count,
            )
            from hexapod_core.hardware_envelope import clip_robot_abs, stops_for
            from rl_policy import _arm_present_pose
            from rl_move.robot_state import RAD2DEG, RobotStateEstimator
        except ImportError as e:
            return {"ok": False, "error": str(e)}
        if not isinstance(q_deg, (list, tuple)) or len(q_deg) != N_JOINTS:
            return {"ok": False,
                    "error": f"q_deg must be a list of {N_JOINTS} numbers"}
        try:
            goal = [float(v) for v in q_deg]
            seconds = max(0.2, min(20.0, float(seconds)))
            torque = max(150, min(1000, int(round(float(torque)))))
            label = str(label or "api_pose")[:80]
        except (TypeError, ValueError):
            return {"ok": False, "error": "bad pose command value"}
        try:
            robot_pose_to_raw_degrees(goal, getattr(self.drive.bus, "trims", None))
        except ValueError as error:
            return {"ok": False, "error": f"pose outside servo limits: {error}"}
        stops = stops_for(socket.gethostname())
        bounded = clip_robot_abs(goal, *stops)
        if any(not math.isclose(q, bounded_q, rel_tol=0, abs_tol=1e-9)
               for q, bounded_q in zip(goal, bounded)):
            return {"ok": False, "error": "pose outside measured hardware stops",
                    "hip_min_deg": stops[0], "knee_hinge_max_deg": stops[1]}
        # The envelope comparison refuses an unsafe target; never command the
        # clipped alternative, or clip the measured preload during arming.
        if self._demo_thread and self._demo_thread.is_alive():
            if not self._preempt_demo_thread(reason=f"→ {label}",
                                             timeout=5.0):
                return {"ok": False, "error": "previous job still running",
                        "demo": self.demo_state(), "robot": self.robot_state()}

        worst, worst_joint = self._delta_vs_present(goal)
        if worst is None:
            return {"ok": False,
                    "error": ("no encoder readings — cannot check pose "
                              "delta; retry in a few seconds")}
        if not force and worst > MAX_SAFE_DELTA_DEG:
            return {"ok": False,
                    "error": (f"pose delta {worst:.1f}° on "
                              f"{joint_label(worst_joint, self.names)}; "
                              "pass force=true for large deliberate moves"),
                    "worst_delta_deg": round(worst, 2),
                    "worst_joint": worst_joint,
                    "robot": self.robot_state()}

        owner = threading.current_thread()
        tracker = CurrentPeakTracker()
        with self._lock:
            # The HTTP handler is the synchronous motion worker. Register it
            # with existing stop/join ownership before admitting any writes.
            if self._demo_thread and self._demo_thread.is_alive():
                return {"ok": False, "error": "another motion owner started during pose admission"}
            self._demo_thread = owner
            self._demo_gen += 1
            gen = self._demo_gen
            self._demo_abort.clear()
            self._demo_name = "api_pose"
            self._demo_status = f"{label} · {seconds:.1f}s · τ{torque}"
            self._demo_params = {
                "label": label, "seconds": seconds, "torque": torque,
                "force": bool(force), "limp_after": bool(limp_after),
                "worst_delta_deg": round(worst, 2),
                "worst_joint": worst_joint,
                "arrival_scope": arrival_scope,
            }
            self._demo_telemetry = None
        d = self.drive
        live: set[int] = set()
        ok = False
        bus_hot = False
        limp_completed = False
        aborted_hold = None
        arrival = {"arrival_scope": arrival_scope,
                   "arrival_joint_indices": list(range(N_JOINTS)) if arrival_scope == "all" else None,
                   "arrival_state": "unverified"}
        try:
            self._set_activity("demo", self._demo_status)
            self._bus_hot_begin()
            bus_hot = True
            check = lambda: self._demo_abort.is_set() or gen != self._demo_gen
            # One complete fresh sample admits all joints. The shared helper
            # preserves proven loaded goals, or preloads the measured pose
            # before torque enable; TA1 must never replay an old target.
            estimator = RobotStateEstimator(d.bus)
            armed_state = _arm_present_pose(
                d.bus, d, estimator,
                write_speed=DEFAULT_SPEED, write_acc=DEFAULT_ACC,
                abort_check=check, status=self._demo_status, torque_limit=torque,
                require_held_if_armed=True)
            live = set(SERVO_IDS)
            start = (armed_state.joint_position * RAD2DEG).tolist()
            arrival_read = _pose_arrival_reader(estimator, armed_state)
            arrival_joints = None
            if arrival_scope == "changed_hinges":
                held = d.bus.acknowledged_hold()
                admitted_hold = (armed_state.timing or {}).get("arm_hold")
                if held is None or (admitted_hold is not None and held != admitted_hold):
                    raise RuntimeError("changed-hinge arrival requires unchanged verified initial held goals")
                trims = getattr(d.bus, "trims", None)
                # This boundary uses canonical robot_abs_to_servo_relative,
                # including hip/tibia coupling, live trims and wire quantization.
                initial_raw = robot_pose_to_raw_degrees(held["goal_deg"], trims)
                final_raw = robot_pose_to_raw_degrees(goal, trims)
                arrival_joints = [j for j in range(N_JOINTS)
                                  if raw_degree_to_count(j, initial_raw[j]) !=
                                  raw_degree_to_count(j, final_raw[j])]
                arrival["arrival_joint_indices"] = arrival_joints

            ok = ease_to_pose(
                d.bus, goal,
                abort_check=check,
                seconds=seconds,
                label=label,
                current_tracker=tracker,
                _admitted_start=start,
                _arrival_read=arrival_read,
                _arrival_joints=arrival_joints,
                _arrival_report=arrival,
            )
            if gen != self._demo_gen:
                return {"ok": False, "aborted": True,
                        "error": "superseded by another job"}
            if not ok:
                reader = getattr(d.bus, "acknowledged_hold", None)
                aborted_hold = reader() if callable(reader) else None
                if aborted_hold is None:
                    raise RuntimeError("pose aborted; retained goal/torque proof unavailable, motion unverified")
            if ok and limp_after:
                _limp_all(d.bus, live)
                limp_completed = True
            if ok:
                arrival["arrival_state"] = (
                    "all_hinges_verified" if arrival_scope == "all" else
                    "changed_hinges_verified" if arrival_joints else "no_active_changed_joints")
            with d._lock:
                d.armed = d.armed and not limp_completed
                if d.mode == "demo":
                    d.mode = "idle"
            with self._lock:
                self._demo_status = (
                    "done" if ok and not limp_completed else
                    "done · limp" if ok else "aborted")
                self._demo_telemetry = {
                    **arrival,
                    "ok": bool(ok),
                    "label": label,
                    "goal_deg": [round(x, 2) for x in goal],
                    "peak_a": round(tracker.peak_a, 3),
                    "peak_joint": tracker.peak_joint,
                }
                if not ok:
                    self._demo_telemetry.update(
                        aborted=True, last_goal_preserved=True, held_goal=aborted_hold,
                        torque_command_state="on", torque_state="unverified",
                        motion_state="unverified")
            self._set_activity("armed" if d.armed else "limp",
                               self._demo_status)
            # Motion and bus cleanup finish before publishing completion.
            # The HTTP/1.1 request thread may remain alive for keep-alive.
            self._bus_hot_end()
            bus_hot = False
            with self._lock:
                if self._demo_thread is owner:
                    self._demo_thread = None
            return {
                **arrival,
                "ok": bool(ok),
                "label": label,
                "seconds": seconds,
                "torque": torque,
                "limp_after": bool(limp_after),
                "limped": limp_completed,
                "worst_delta_deg": round(worst, 2),
                "worst_joint": worst_joint,
                "peak_a": round(tracker.peak_a, 3),
                "peak_joint": tracker.peak_joint,
                "live": sorted(live),
                "demo": self.demo_state(),
                "robot": self.robot_state(),
                **({"aborted": True, "last_goal_preserved": True,
                    "held_goal": aborted_hold, "torque_command_state": "on",
                    "torque_state": "unverified", "motion_state": "unverified"}
                   if not ok else {}),
            }
        except Exception as e:
            if gen != self._demo_gen:
                return {"ok": False, "aborted": True,
                        "error": "superseded by another job"}
            # A polling/reporting bug is not a physical fault. Do not remove
            # support or replace loaded goals with measured positions. The
            # servo-side glide may still be moving: retention is not a
            # stationary-hold or physical torque-readback claim.
            with d._lock, self._lock:
                if gen != self._demo_gen:
                    return {"ok": False, "aborted": True,
                            "error": "superseded by another job"}
                access = bus_quarantine_status(d.bus)
                held = None
                try:
                    read_hold = getattr(d.bus, "acknowledged_hold", None)
                    if not access["bus_quarantined"] and callable(read_hold):
                        held = read_hold()  # no I/O; retain drive ownership
                except Exception:
                    access = bus_quarantine_status(d.bus)
                # A newer owner may have superseded this request while the
                # provenance lookup waited for the bus lock.
                if gen != self._demo_gen:
                    return {"ok": False, "aborted": True,
                            "error": "superseded by another job"}
                retained = bool(d.armed and held is not None
                                and not limp_completed)
                stopped = not d.armed and self._activity == "limp"
                if d.mode == "demo":
                    d.mode = "idle"
                d.armed = retained
                self._demo_status = f"error: {e}"
                if not stopped:
                    d.status = self._demo_status
                    self._activity = "limp" if limp_completed else "error"
                    self._activity_detail = self._demo_status
                result = {
                    **arrival,
                    "ok": False, "error": str(e), "armed": retained,
                    "limped": limp_completed,
                    "last_goal_preserved": True if retained else None,
                    "torque_command_state": ("on" if retained else
                                             "off" if limp_completed else
                                             "unverified"),
                    "torque_state": "off" if limp_completed else "unverified",
                    "motion_state": "unverified",
                    "bus_quarantined": access["bus_quarantined"],
                    "bus_available": access["bus_available"],
                }
                self._demo_telemetry = dict(result)
            # Do not re-enter the status/reporting function that may have
            # caused the original exception, or write through a quarantine.
            try:
                from event_log import emit
                emit("error", f"api_pose: {e}", src="bench", level="error",
                     data=result)
            except Exception:
                pass
            return result
        finally:
            try:
                if bus_hot:
                    self._bus_hot_end()
            finally:
                with self._lock:
                    if self._demo_thread is owner:
                        self._demo_thread = None

    def _enter_stand_hold(self) -> None:
        """Keep re-holding the sim walk-ready stance after planted demos."""
        d = self.drive
        try:
            from hexapod_core.joint_frame import walk_start_pose_degrees
            stand = walk_start_pose_degrees()
        except Exception:
            stand = None
        # Full torque for weight-bearing hold (demos leave soft limits on).
        try:
            from inplace_demos import (STAND_TORQUE_LIMIT, _live_robot_ids,
                                       _set_torque_limit)
            if d.bus is not None:
                _set_torque_limit(d.bus, _live_robot_ids(d.bus),
                                  STAND_TORQUE_LIMIT)
        except Exception:
            pass
        with d._lock:
            d.armed = True
            d.mode = "stand"
            d.gait.stop()
            if stand is not None:
                d._last_pose = list(stand)
            d.status = "standing"
