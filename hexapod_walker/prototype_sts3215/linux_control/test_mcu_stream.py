"""Off-robot tests for the MCU stream-bridge codec (2026-08-19 upgrade).

Run locally:  uv run pytest linux_control/test_mcu_stream.py -q
No hardware: a FakeSerial plays the firmware side of the 'S'/'s'
combined write+snapshot transaction, byte-exact against the framing in
firmware/feetech_bridge (sendSnapshot / feedHostByte).
"""
from __future__ import annotations

import struct
import threading
from unittest.mock import patch


from feetech_bus import (N_JOINTS, JOINT_SIGN, count_to_deg, deg_to_count,
                         raw_positions_to_robot_degrees, robot_pose_to_raw_degrees,
                         joint_to_servo_id, speed_counts_to_deg_s)
import pytest

import mcu_feetech_bus
from mcu_feetech_bus import (SNAP_AGE_INVALID, SNAP_HEAD_LEN, SNAP_REC_LEN,
                             STREAM_HANDSHAKE_ATTEMPTS, SYNC_WRITE_ATTEMPTS,
                             McuBridgeError, McuFeetechBus, McuFirmwareError,
                             ServoGoal, decode_motion_frame,
                             encode_sync_frame, parse_snapshot_payload)


# ---------------------------------------------------------------------------
# Unit conversion — the "wrong speed units" fix
# ---------------------------------------------------------------------------

def test_speed_counts_to_deg_s():
    # STS3215: counts/s, 4096/rev. 400 counts/s (the rl write_speed cap)
    # is ~35 deg/s — NOT the 0.732 rpm/unit SCS decode (which said 1757).
    assert abs(speed_counts_to_deg_s(400) - 35.15625) < 1e-9
    assert abs(speed_counts_to_deg_s(4096) - 360.0) < 1e-9
    assert speed_counts_to_deg_s(-100) == -speed_counts_to_deg_s(100)
    # The old bug was a ~50x inflation (49.97).
    assert abs((0.732 * 6.0) / (360.0 / 4096.0) - 50.0) < 0.05


# ---------------------------------------------------------------------------
# Frame encode (host -> MCU), matches firmware feedHostByte's reader
# ---------------------------------------------------------------------------

def _xor(data: bytes) -> int:
    x = 0
    for b in data:
        x ^= b
    return x


def test_encode_sync_frame_layout():
    items = [(2, 2048, 400, 20), (3, -12, 65535, 255)]
    frame = encode_sync_frame(ord("S"), items)
    assert frame[:2] == b"\xa5\x5a"
    assert frame[2] == ord("S")
    assert frame[3] == 2
    assert len(frame) == 4 + 2 * 6 + 1
    # Checksum covers cmd, n and the records (firmware binXor).
    assert frame[-1] == _xor(frame[2:-1])
    sid, pos, spd, acc = struct.unpack_from("<BhHB", frame, 4)
    assert (sid, pos, spd, acc) == (2, 2048, 400, 20)
    sid, pos, spd, acc = struct.unpack_from("<BhHB", frame, 10)
    assert (sid, pos, spd, acc) == (3, -12, 65535, 255)


def test_encode_snapshot_query():
    # n=0 'S' = read-only snapshot (positions+speed+IMU, no write).
    frame = encode_sync_frame(ord("S"), [])
    assert frame == bytes([0xA5, 0x5A, ord("S"), 0, ord("S") ^ 0])


@pytest.mark.parametrize("kind", ["W", "S"])
def test_decode_partial_goals_retains_wire_order_and_profile(kind):
    items = [(19, -12, 65535, 255), (2, 2048, 400, 20)]
    decoded = decode_motion_frame(encode_sync_frame(ord(kind), items))
    assert decoded.kind == kind and decoded.profile is None
    assert decoded.goals == tuple(ServoGoal(*item) for item in items)
    assert decode_motion_frame(encode_sync_frame(ord(kind), [])).goals == ()


def test_decode_tick_and_profile_do_not_infer_previous_state():
    counts = list(range(-9, 9))
    tick = decode_motion_frame(encode_tick_frame(counts))
    assert tick.kind == "T" and tick.profile is None
    assert tick.goals == tuple(ServoGoal(sid, pos, None, None)
                               for sid, pos in zip(mcu_feetech_bus.SERVO_IDS, counts))
    profile = decode_motion_frame(encode_profile_frame(65535, 255))
    assert profile.kind == "V" and profile.goals == ()
    assert profile.profile == (65535, 255)


@pytest.mark.parametrize("kind,count,payload", [
    ("W", 2, struct.pack("<BhHB", 2, 2048, 400, 20)),
    ("S", 0, b"\x00"),
    ("W", 19, bytes(19 * 6)),
    ("T", 17, bytes(36)),
    ("T", 18, bytes(34)),
    ("V", 0, bytes(3)),
    ("V", 1, bytes(4)),
])
def test_decode_rejects_inconsistent_count_or_length_with_valid_checksum(kind, count, payload):
    body = bytes([ord(kind), count]) + payload
    with pytest.raises(ValueError, match="length|requires"):
        decode_motion_frame(b"\xa5\x5a" + body + bytes([_xor(body)]))


@pytest.mark.parametrize("frame", [
    b"", b"\xa5\x5a", b"\xa5\x5aS\x00", b"\x00\x5aS\x00S",
    b"\xa5\x5aS\x00R",
])
def test_decode_rejects_bad_header_incomplete_frame_and_checksum(frame):
    with pytest.raises(ValueError, match="header|checksum"):
        decode_motion_frame(frame)


def test_decode_does_not_interpret_unsupported_commands():
    assert decode_motion_frame(b"\xa5\x5aF\x00F") is None


# ---------------------------------------------------------------------------
# Snapshot decode (MCU -> host), byte-exact vs firmware sendSnapshot
# ---------------------------------------------------------------------------

def _fw_snapshot_payload(seq, pos_age, imu_age, imu_raw, servos) -> bytes:
    payload = struct.pack("<HHH", seq, pos_age, imu_age)
    payload += struct.pack("<7h", *imu_raw)
    for sid, ok, pos, spd in servos:
        payload += struct.pack("<BBhh", sid, ok, pos, spd)
    return payload


def _fw_snapshot_frame(payload: bytes, n: int) -> bytes:
    body = bytes([ord("s"), n]) + payload
    return bytes([0xA5, 0x5A]) + body + bytes([_xor(body)])


def test_parse_snapshot_payload():
    imu_raw = (100, -200, 16384, -5, 6, -7, 1234)
    servos = [(2 + j, 1, 2048 + j, -30 + j) for j in range(18)]
    payload = _fw_snapshot_payload(7, 3, 2, imu_raw, servos)
    assert len(payload) == SNAP_HEAD_LEN + 18 * SNAP_REC_LEN
    snap = parse_snapshot_payload(18, payload)
    assert snap["seq"] == 7
    assert snap["pos_age_ms"] == 3
    assert snap["imu_age_ms"] == 2
    assert snap["imu_raw"] == imu_raw
    assert len(snap["servos"]) == 18
    assert snap["servos"][0] == {"id": 2, "ok": True,
                                 "pos_counts": 2048, "spd_counts_s": -30}
    assert snap["servos"][17]["spd_counts_s"] == -13


# ---------------------------------------------------------------------------
# Full step_all transaction against a fake firmware
# ---------------------------------------------------------------------------

class FakeSerial:
    def __init__(self, reply: bytes):
        self._rx = bytearray(reply)
        self.tx = bytearray()

    def read(self, n: int = 1) -> bytes:
        out = bytes(self._rx[:n])
        del self._rx[:n]
        return out

    def write(self, data) -> None:
        self.tx += bytes(data)

    def flush(self) -> None:
        pass

    def reset_input_buffer(self) -> None:
        pass


def _mk_bus(reply: bytes) -> McuFeetechBus:
    bus = McuFeetechBus.__new__(McuFeetechBus)
    bus._ser = FakeSerial(reply)
    bus._lock = threading.Lock()
    bus.trims = [0.0] * N_JOINTS
    bus._pos_cache = {}
    bus._pos_cache_mono = 0.0
    bus._fb_cache = {}
    bus._fb_cache_mono = 0.0
    bus._live_cache = None
    bus._live_cache_t = 0.0
    bus._imu_calib = None
    bus._imu_mount = "normal"
    bus.streaming = True
    bus.sync_write_retries = 0
    bus.imu_wake_attempts = 0
    bus._imu_wake_mono = 0.0
    return bus


def _timed_bus(reply: bytes, clock: list[float]) -> McuFeetechBus:
    class TimedSerial(FakeSerial):
        def reset_input_buffer(self):
            clock[0] += 0.003

        def write(self, data):
            clock[0] += 0.007
            super().write(data)

        def flush(self):
            clock[0] += 0.053

        def read(self, n=1):
            clock[0] += 0.011
            return super().read(n)

    class TimedLock:
        def __enter__(self):
            clock[0] += 0.021

        def __exit__(self, *_args):
            pass

    bus = _mk_bus(reply)
    bus._ser = TimedSerial(reply)
    bus._lock = TimedLock()
    return bus


def test_snapshot_trace_separates_lock_write_flush_and_reply():
    clock = [10.0]
    payload = _fw_snapshot_payload(7, 3, 2, (0, 0, 16384, 0, 0, 0, 0),
                                   [(2 + j, 1, 2048, 0) for j in range(18)])
    bus = _timed_bus(_fw_snapshot_frame(payload, 18), clock)
    with patch("mcu_feetech_bus.time.monotonic", lambda: clock[0]):
        snap = bus.read_snapshot()

    assert snap is not None and snap["seq"] == 7
    assert bytes(bus._ser.tx) == encode_sync_frame(ord("S"), [])
    trace, = bus.debug_events()
    assert trace["ok"] is True
    assert trace["lock_wait_ms"] == 21.0
    assert trace["reset_input_ms"] == 3.0
    assert trace["serial_write_ms"] == 7.0
    # No tcdrain on the hot path since 2026-09-21: the key stays for readers.
    assert trace["serial_flush_ms"] == 0.0
    assert trace["write_flush_ms"] == 10.0
    assert trace["first_byte_wait_ms"] == 11.0
    # header (one read) then payload+checksum in ONE read
    assert trace["hdr_ms"] == 11.0
    assert trace["payload_ms"] == 11.0
    assert trace["checksum_ms"] == 0.0


def test_sync_write_trace_preserves_ack_and_retry():
    clock = [10.0]
    bus = _timed_bus(b"ERR\nOK\n", clock)
    items = [(2, 2048, 400, 20)]
    bus._pending = list(items)
    with patch("mcu_feetech_bus.time.monotonic", lambda: clock[0]):
        bus._flush_sync()

    assert bytes(bus._ser.tx) == encode_sync_frame(ord("W"), items) * 2
    first, second = bus.debug_events()
    assert first["ok"] is False and first["reason"] == "ack_rejected"
    assert first["attempt"] == 1 and first["reply"] == "ERR"
    assert second["ok"] is True and "reason" not in second
    assert second["attempt"] == 2 and second["reply"] == "OK"
    for trace in (first, second):
        assert trace["cmd"] == "W" and trace["want"] == "OK"
        assert trace["lock_wait_ms"] == 21.0
        assert trace["reset_input_ms"] == 3.0
        assert trace["serial_write_ms"] == 7.0
        assert trace["serial_flush_ms"] == 53.0
        assert trace["write_flush_ms"] == 63.0
    assert first["ack_wait_ms"] == 44.0
    assert second["ack_wait_ms"] == 33.0
    # The bounded re-send is counted so it can never be a quiet habit.
    assert bus.sync_write_retries == 1


class SnapshotSink:
    def __init__(self):
        self.offered = []

    def wants_snapshot(self):
        return True

    def __call__(self, kind, payload):
        self.offered.append((kind, payload))


def _scan_reply(ids: list[int]) -> bytes:
    return ("OK " + ",".join(str(sid) for sid in ids) + "\n").encode("ascii")


def test_scan_empty_reply_does_not_poison_live_cache():
    bus = _mk_bus(_scan_reply([2, 3, 4]) + b"OK \n" + _scan_reply([2, 3, 4]))

    assert bus.scan(range(2, 20)) == [2, 3, 4]
    bus._live_cache_t = -10.0

    assert bus.scan(range(2, 20)) == []
    assert bus._live_cache == [2, 3, 4]

    assert bus.scan(range(2, 20)) == [2, 3, 4]


def test_scan_reports_transport_errors_separately_from_empty_bus():
    for reply in (None, 'ERR busy', 'OK garbage'):
        bus = _mk_bus(b'')
        bus._transact = lambda *args, **kwargs: reply
        assert bus.scan() == []
        assert bus.last_scan_error
        bus._transact = lambda *args, **kwargs: 'OK '
        assert bus.scan() == []
        assert bus.last_scan_error is None


def test_step_all_round_trip():
    imu_raw = (0, 0, 16384, 131, -131, 0, 0)   # flat, 1 g, ±1 dps
    servos = [(2 + j, 1, 2048 + 10 * j, 40) for j in range(18)]
    reply = _fw_snapshot_frame(
        _fw_snapshot_payload(42, 4, 1, imu_raw, servos), 18)
    bus = _mk_bus(reply)

    degrees = [float(j) for j in range(N_JOINTS)]
    snap = bus.step_all(degrees, speed=400, acc=20)
    assert snap is not None

    # TX side: exactly the 'S' frame write_all would have sync-written --
    # at the servo boundary knees go out as hinge angles (robot_abs - hip).
    raw = robot_pose_to_raw_degrees(degrees, bus.trims)
    want_items = [(joint_to_servo_id(j), deg_to_count(j, raw[j], 0.0),
                   400, 20) for j in range(N_JOINTS)]
    assert bytes(bus._ser.tx) == encode_sync_frame(ord("S"), want_items)

    # RX side: engineering units in robot_abs (knee = raw knee + hip).
    assert snap["seq"] == 42 and snap["pos_age_ms"] == 4
    want_pos = raw_positions_to_robot_degrees(
        {j: count_to_deg(j, 2048 + 10 * j) for j in range(N_JOINTS)}, bus.trims)
    for j in range(N_JOINTS):
        assert abs(snap["pos_deg"][j] - want_pos[j]) < 1e-9
        want_speed = JOINT_SIGN[j] * speed_counts_to_deg_s(40)
        if j % 3 == 2:
            want_speed += JOINT_SIGN[j - 1] * speed_counts_to_deg_s(40)
        assert abs(snap["speed_deg_s"][j] - want_speed) < 1e-9
    imu = snap["imu"]
    assert imu is not None
    assert abs(imu["az_g"] - 1.0) < 1e-6
    assert abs(imu["gx_dps"] - 1.0) < 1e-6
    assert abs(imu["gy_dps"] + 1.0) < 1e-6
    # Position cache refreshed for read_position_deg fast hits.
    assert abs(bus._pos_cache[0] - count_to_deg(0, 2048)) < 1e-9


def test_step_all_offers_passive_command_and_snapshot():
    imu_raw = (0, 0, 16384, 0, 0, 0, 0)
    servos = [(2 + j, 1, 2048 + j, 20) for j in range(18)]
    reply = _fw_snapshot_frame(
        _fw_snapshot_payload(9, 3, 2, imu_raw, servos), 18)
    bus = _mk_bus(reply)
    offered = []
    bus.set_telemetry_sink(lambda kind, payload: offered.append((kind, payload)))

    command = [float(j) for j in range(N_JOINTS)]
    assert bus.step_all(command, speed=400, acc=20) is not None

    kind, payload = next(row for row in offered if row[0] == "step")
    assert kind == "step"
    assert payload["command_deg"] == command
    assert len(payload["position_deg"]) == N_JOINTS
    assert len(payload["speed_deg_s"]) == N_JOINTS
    assert payload["snapshot_seq"] == 9
    assert payload["imu"]["az_g"] == 1.0
    assert b"".join(p["data"] for k, p in offered if k == "serial_rx") == reply
    assert b"".join(p["data"] for k, p in offered if k == "serial_tx") == bytes(bus._ser.tx)


def test_step_all_marks_dead_servo():
    imu_raw = (0, 0, 16384, 0, 0, 0, 0)
    servos = [(2 + j, 1 if j != 5 else 0, 2000, 0) for j in range(18)]
    reply = _fw_snapshot_frame(
        _fw_snapshot_payload(1, 2, 3, imu_raw, servos), 18)
    bus = _mk_bus(reply)
    sink = SnapshotSink()
    bus.set_telemetry_sink(sink)
    snap = bus.step_all([0.0] * N_JOINTS)
    assert snap is not None
    assert 5 not in snap["pos_deg"]          # dead servo omitted
    assert len(snap["pos_deg"]) == 17
    payload = next(p for k, p in sink.offered if k == "step")
    assert payload["missing_servo_ids"] == [7]
    assert payload["servo_reports"][5] == {
        "id": 7, "ok": False, "pos_counts": 2000, "spd_counts_s": 0,
    }


def test_step_all_bad_checksum_returns_none():
    imu_raw = (0, 0, 16384, 0, 0, 0, 0)
    servos = [(2 + j, 1, 2048, 0) for j in range(18)]
    frame = bytearray(_fw_snapshot_frame(
        _fw_snapshot_payload(1, 2, 3, imu_raw, servos), 18))
    frame[-1] ^= 0xFF                        # corrupt checksum
    bus = _mk_bus(bytes(frame))
    sink = SnapshotSink()
    bus.set_telemetry_sink(sink)
    assert bus.step_all([0.0] * N_JOINTS) is None
    assert b"".join(p["data"] for k, p in sink.offered if k == "serial_rx") == bytes(frame)
    result = next(p for k, p in sink.offered if k == "serial_result")
    assert not result["ok"] and result["reason"] == "checksum_mismatch"


def test_snapshot_imu_invalid_age():
    servos = [(2 + j, 1, 2048, 0) for j in range(18)]
    reply = _fw_snapshot_frame(
        _fw_snapshot_payload(1, 2, SNAP_AGE_INVALID,
                             (0, 0, 0, 0, 0, 0, 0), servos), 18)
    bus = _mk_bus(reply)
    snap = bus.read_snapshot()
    assert snap is not None
    assert snap["imu"] is None               # dead/asleep MPU -> no IMU
    # TX was the read-only n=0 query.
    assert bytes(bus._ser.tx) == encode_sync_frame(ord("S"), [])


def test_read_imu_prefers_stream_snapshot():
    imu_raw = (0, 0, 16384, 131, -131, 0, 0)
    servos = [(2 + j, 1, 2048, 0) for j in range(18)]
    reply = _fw_snapshot_frame(
        _fw_snapshot_payload(5, 2, 1, imu_raw, servos), 18)
    bus = _mk_bus(reply)

    imu = bus.read_imu()
    assert imu is not None
    assert abs(imu["az_g"] - 1.0) < 1e-6
    assert abs(imu["gx_dps"] - 1.0) < 1e-6
    assert abs(imu["gy_dps"] + 1.0) < 1e-6
    assert bytes(bus._ser.tx) == encode_sync_frame(ord("S"), [])


def test_flush_sync_raises_after_bounded_binary_retry():
    # Two identical W frames, then a loud failure. The ASCII ``SW`` re-encode
    # and the per-servo ``WP`` glide that used to follow are gone: they
    # re-sent the same goals through slower paths and hid a dropping link.
    item = (2, 2048, 2239, 200)
    bus = _mk_bus(b"ERR\n" * 6 + b"OK\n")
    bus._pending = [item]
    with pytest.raises(RuntimeError, match="SyncWrite failed after 2"):
        bus._flush_sync()
    tx = bytes(bus._ser.tx)
    assert tx == encode_sync_frame(ord("W"), [item]) * SYNC_WRITE_ATTEMPTS
    assert b"SW " not in tx and b"WP " not in tx
    assert bus.sync_write_retries == 0


def test_recording_preserves_sync_write_bytes_and_does_not_request_snapshot():
    bus = _mk_bus(b"OK\r\n")
    sink = SnapshotSink()
    bus.set_telemetry_sink(sink)
    item = (2, 2048, 400, 20)
    bus._pending = [item]

    bus._flush_sync()

    tx = bytes(bus._ser.tx)
    assert tx == encode_sync_frame(ord("W"), [item])
    assert not any(k == "step" for k, _ in sink.offered)
    assert b"".join(p["data"] for k, p in sink.offered if k == "serial_rx") == b"OK\r\n"
    assert b"".join(p["data"] for k, p in sink.offered if k == "serial_tx") == tx


def test_partial_reply_bytes_survive_payload_timeout():
    partial = b"\xa5\x5as\x01\x12\x34"
    bus = _mk_bus(partial)
    sink = SnapshotSink()
    bus.set_telemetry_sink(sink)
    assert bus._bin_txn(encode_sync_frame(ord("S"), []), ord("s"),
                        SNAP_REC_LEN, SNAP_HEAD_LEN, timeout=0.003) is None
    assert b"".join(p["data"] for k, p in sink.offered if k == "serial_rx") == partial
    assert next(p for k, p in sink.offered if k == "serial_result")["reason"] == "payload_timeout"


def test_discarded_input_and_ascii_reply_are_retained():
    class BufferedSerial(FakeSerial):
        @property
        def in_waiting(self):
            return len(self._rx)

        def write(self, data):
            super().write(data)
            self._rx.extend(b"OK 18\r\n")

        def reset_input_buffer(self):
            self._rx.clear()

    bus = _mk_bus(b"")
    bus._ser = BufferedSerial(b"leftover\x00\xff")
    sink = SnapshotSink()
    bus.set_telemetry_sink(sink)
    assert bus._transact("SCAN") == "OK 18"
    reset = next(p for k, p in sink.offered if k == "serial_input_reset")
    assert reset["data"] == b"leftover\x00\xff" and reset["uncaptured_bytes"] == 0
    assert b"".join(p["data"] for k, p in sink.offered if k == "serial_tx") == b"SCAN\n"
    assert b"".join(p["data"] for k, p in sink.offered if k == "serial_rx") == b"OK 18\r\n"


def test_read_imu_without_snapshot_imu_returns_none_and_does_not_probe_ascii():
    # IMU age 0xFFFF = the MCU has no valid sample (sensor absent / I2C
    # failing; the firmware owns that retry). Until 2026-09-14 this fell
    # through to ASCII ``IMUR`` + an ``IMU`` wake (1 s timeout + sleep) and
    # blocked the bus for ~2 s per call during an IMU dropout.
    servos = [(2 + j, 1, 2048, 0) for j in range(18)]
    reply = _fw_snapshot_frame(
        _fw_snapshot_payload(3, 2, SNAP_AGE_INVALID,
                             (0, 0, 0, 0, 0, 0, 0), servos), 18)
    bus = _mk_bus(reply + b"OK 1 2 3 4 5 6 7\n")
    assert bus.read_imu() is None
    assert bytes(bus._ser.tx) == encode_sync_frame(ord("S"), [])
    assert bus.imu_wake_attempts == 0


def test_read_imu_wakes_a_sleeping_mpu_once_per_interval(monkeypatch):
    # Valid fresh age + all-zero frame = MPU asleep after a power glitch. The
    # firmware caches zeros as a good sample (it only re-inits on a failed
    # read), so the host sends ONE bounded ``IMU`` wake, prints and counts
    # it, and does not repeat inside IMU_WAKE_MIN_INTERVAL_S.
    clock = [50.0]
    monkeypatch.setattr(mcu_feetech_bus.time, "monotonic", lambda: clock[0])
    servos = [(2 + j, 1, 2048, 0) for j in range(18)]
    asleep = _fw_snapshot_frame(
        _fw_snapshot_payload(4, 2, 3, (0, 0, 0, 0, 0, 0, 0), servos), 18)
    bus = _mk_bus(asleep + b"OK 0x68\n" + asleep + asleep + b"ERR wake\n")

    assert bus.read_imu() is None
    assert bus.read_imu() is None          # inside the interval: no resend
    tx = bytes(bus._ser.tx)
    assert tx == (encode_sync_frame(ord("S"), []) + b"IMU\n"
                  + encode_sync_frame(ord("S"), []))
    assert bus.imu_wake_attempts == 1
    assert b"IMUR" not in tx

    clock[0] += mcu_feetech_bus.IMU_WAKE_MIN_INTERVAL_S
    assert bus.read_imu() is None
    assert bytes(bus._ser.tx).count(b"IMU\n") == 2
    assert bus.imu_wake_attempts == 2


# ---------------------------------------------------------------------------
# open(): the STREAM handshake is mandatory and its failure is loud
# ---------------------------------------------------------------------------

class _ScriptedSerial(FakeSerial):
    """Answers each written line with the next scripted reply."""

    def __init__(self, replies: list[bytes], clock: list[float]):
        super().__init__(b"")
        self.replies = list(replies)
        self.clock = clock
        self.lines: list[bytes] = []
        self.closed = False

    def write(self, data):
        super().write(data)
        self.lines.append(bytes(data))
        # A bare newline only terminates a half-line on the sketch (open()
        # sends one before HELLO since 2026-09-22); it is not a command.
        if bytes(data) != b"\n" and self.replies:
            self._rx.extend(self.replies.pop(0))

    def read(self, n: int = 1) -> bytes:
        out = super().read(n)
        if not out:
            # Idle link: let the driver's deadline expire without waiting.
            self.clock[0] += 0.05
        return out

    def close(self):
        self.closed = True


def _open_with_replies(monkeypatch, replies: list[bytes]) -> tuple:
    clock = [100.0]
    ser = _ScriptedSerial(replies, clock)
    import serial
    monkeypatch.setattr(serial, "Serial", lambda *a, **k: ser)
    monkeypatch.setattr(mcu_feetech_bus.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(mcu_feetech_bus.time, "sleep",
                        lambda dt: clock.__setitem__(0, clock[0] + dt))
    return ser, clock


def test_open_accepts_stream_firmware(monkeypatch):
    ser, _clock = _open_with_replies(
        monkeypatch, [b"HELLO feetech_bridge v3\n", b"OK STREAM 1\n"])
    bus = McuFeetechBus("/dev/fake", claim=False)
    assert bus.streaming is True
    assert ser.lines == [b"\n", b"HELLO\n", b"STREAM 1\n"]
    assert not hasattr(bus, "has_stream")


@pytest.mark.parametrize("reply", [b"ERR\n", b"OK STREAM 0\n", b"OK\n"])
def test_open_refuses_pre_stream_firmware_and_names_the_flash_script(
        monkeypatch, reply):
    # An explicit reply that is not ``OK STREAM 1`` is the wrong sketch:
    # no silent legacy path, no retry, one clear error naming the fix.
    ser, _clock = _open_with_replies(
        monkeypatch, [b"HELLO feetech_bridge\n", reply])
    with pytest.raises(McuFirmwareError) as info:
        McuFeetechBus("/dev/fake", claim=False)
    msg = str(info.value)
    assert "firmware/flash_feetech_bridge.sh arduino@<robot>.local" in msg
    assert reply.strip().decode() in msg
    assert ser.lines.count(b"STREAM 1\n") == 1
    assert ser.closed


def test_open_retries_empty_stream_reply_then_fails_as_boot_race(monkeypatch):
    # bb2071e98: a just-booted bridge can answer HELLO and then say nothing
    # to STREAM 1. Retry a bounded number of times; if it never answers this
    # is a bridge/boot fault (McuBridgeError), NOT a firmware mismatch.
    ser, _clock = _open_with_replies(
        monkeypatch, [b"HELLO feetech_bridge\n"])
    with pytest.raises(McuBridgeError) as info:
        McuFeetechBus("/dev/fake", claim=False)
    assert not isinstance(info.value, McuFirmwareError)
    assert "no reply to STREAM 1" in str(info.value)
    assert ser.lines.count(b"STREAM 1\n") == STREAM_HANDSHAKE_ATTEMPTS
    assert ser.closed


def test_open_recovers_when_a_later_stream_attempt_answers(monkeypatch):
    ser, _clock = _open_with_replies(
        monkeypatch, [b"HELLO feetech_bridge\n", b"", b"OK STREAM 1\n"])
    bus = McuFeetechBus("/dev/fake", claim=False)
    assert bus.streaming is True
    assert ser.lines.count(b"STREAM 1\n") == 2


def test_no_stream_opt_out_is_gone():
    assert "HEXAPOD_NO_STREAM" not in mcu_feetech_bus.__doc__
    assert not hasattr(McuFeetechBus, "read_all_positions")
    assert not hasattr(McuFeetechBus, "_flush_sync_ascii_fallback")
    assert not hasattr(McuFeetechBus, "_flush_sync_slow_wp_fallback")


def _main() -> int:
    fails = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS {name}")
            except AssertionError as e:
                fails += 1
                print(f"FAIL {name}: {e}")
    print("OK" if fails == 0 else f"{fails} FAILURES")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(_main())


# ---------------------------------------------------------------------------
# Compact tick (proto>=2, 2026-09-22): 'V' profile once, then 'T' -> 't'
# ---------------------------------------------------------------------------

from mcu_feetech_bus import (encode_profile_frame, encode_tick_frame,
                             parse_tick_payload, hello_proto,
                             TICK_HEAD_LEN, TICK_REC_LEN)


def _fw_tick_payload(seq, pos_age, imu_age, imu_raw, ok_bits, recs) -> bytes:
    payload = struct.pack("<HHH", seq, pos_age, imu_age)
    payload += struct.pack("<7h", *imu_raw)
    bits = bytearray(3)
    for k, ok in enumerate(ok_bits):
        if ok:
            bits[k >> 3] |= 1 << (k & 7)
    payload += bytes(bits)
    for pos, spd in recs:
        payload += struct.pack("<hh", pos, spd)
    return payload


def _fw_bin_reply(cmd: str, n: int, payload: bytes) -> bytes:
    body = bytes([ord(cmd), n]) + payload
    return bytes([0xA5, 0x5A]) + body + bytes([_xor(body)])


def test_hello_proto_parsing():
    assert hello_proto("HELLO feetech_bridge") == 1
    assert hello_proto("HELLO feetech_bridge baud=921600 ring=1024") == 1
    assert hello_proto("HELLO feetech_bridge baud=921600 ring=1024 proto=2") == 2
    assert hello_proto(None) == 1


def test_encode_profile_and_tick_frames_are_small():
    v = encode_profile_frame(400, 20)
    assert v[:4] == bytes([0xA5, 0x5A, ord("V"), 1])
    assert v[4:7] == struct.pack("<HB", 400, 20)
    assert len(v) == 8
    t = encode_tick_frame([2048 + j for j in range(18)])
    assert t[:4] == bytes([0xA5, 0x5A, ord("T"), 18])
    assert struct.unpack_from("<h", t, 4)[0] == 2048
    assert struct.unpack_from("<h", t, 4 + 17 * 2)[0] == 2065
    assert len(t) == 41            # was 113 for the 'S' frame
    assert t[-1] == _xor(t[2:-1])
    with pytest.raises(ValueError):
        encode_tick_frame([0] * 17)


def test_parse_tick_payload_matches_snapshot_shape():
    imu_raw = (100, -200, 16384, -5, 6, -7, 1234)
    ok = [True] * 18
    ok[5] = False
    recs = [(2048 + j, -30 + j) for j in range(18)]
    payload = _fw_tick_payload(7, 3, 2, imu_raw, ok, recs)
    assert len(payload) == TICK_HEAD_LEN + 18 * TICK_REC_LEN
    snap = parse_tick_payload(18, payload)
    ref = parse_snapshot_payload(18, _fw_snapshot_payload(
        7, 3, 2, imu_raw, [(2 + j, int(ok[j]), *recs[j]) for j in range(18)]))
    assert snap == ref            # identical dict for every downstream consumer
    assert snap["servos"][5] == {"id": 7, "ok": False,
                                 "pos_counts": 2053, "spd_counts_s": -25}


def _tick_bus(replies: bytes) -> McuFeetechBus:
    bus = _mk_bus(replies)
    bus.proto = 2
    bus._profile_sent = None
    return bus


def _supported_bus(extra_reply=b""):
    bus = _mk_bus(b"OK\nOK\n" + extra_reply)
    bus._pending = []
    bus.pkt = mcu_feetech_bus._PktProxy(bus)
    bus.write_all([0., 20., 100.] * 6)
    assert bus.acknowledged_hold() is None  # goal ACK is not torque proof
    bus.enable_all_torque(True)
    assert bus.acknowledged_hold() is not None
    return bus


@pytest.mark.parametrize("failure", ["partial_queue", "rejected_ack"])
def test_failed_full_pose_discards_queued_goals(monkeypatch, failure):
    bus = _mk_bus(b"ERR\n" * SYNC_WRITE_ATTEMPTS)
    bus._pending = []
    bus.pkt = mcu_feetech_bus._PktProxy(bus)
    original = bus.pkt.SyncWritePosEx
    if failure == "partial_queue":
        def queue(*args):
            if len(bus._pending) == 5:
                raise RuntimeError("sixth joint could not be queued")
            original(*args)
        monkeypatch.setattr(bus.pkt, "SyncWritePosEx", queue)
    with pytest.raises((RuntimeError, McuBridgeError)):
        bus.write_all([0., 20., 100.] * 6)
    assert bus._pending == []
    assert bus.acknowledged_hold() is None
    if failure == "partial_queue":
        assert not bus._ser.tx  # a partial pose was never transmitted


def test_acknowledged_hold_preserves_exact_wire_targets_and_trims():
    bus = _supported_bus(b"OK\nOK\n")
    before = bytes(bus._ser.tx)
    proof = bus.acknowledged_hold()
    assert bytes(bus._ser.tx) == before  # query adds no bus transaction
    expected = [deg_to_count(j, a, 0.) for j, a in enumerate([0., 20., 80.] * 6)]
    assert proof["goal_counts"] == expected
    raw = {j: count_to_deg(j, n) for j, n in enumerate(expected)}
    actual = raw_positions_to_robot_degrees(raw, bus.trims)
    assert proof["goal_deg"] == [actual[j] for j in range(18)]
    # An acknowledged raw single-joint move must update the same proof.
    bus.pkt.WritePosEx(3, expected[1] + 10, 500, 20)
    assert bus.acknowledged_hold()["goal_counts"][1] == expected[1] + 10
    bus.pkt.write2ByteTxRx(3, 48, 1000)  # torque-limit setup preserves loaded target
    assert bus.acknowledged_hold() is not None
    bus.trims[1] += 1.
    assert bus.acknowledged_hold() is None


def test_shared_decoder_keeps_partial_tick_and_profile_hold_provenance():
    bus = _supported_bus()
    before = bus.acknowledged_hold()
    for frame in (encode_profile_frame(700, 30), encode_sync_frame(ord("S"), []),
                  b"\xa5\x5aF\x00F"):
        bus._remember_acknowledged_command(frame)
        assert bus.acknowledged_hold() == before
    bus._remember_acknowledged_command(encode_sync_frame(ord("W"), [(19, 2000, 700, 30)]))
    expected = list(before["goal_counts"])
    expected[-1] = 2000
    assert bus.acknowledged_hold()["goal_counts"] == expected
    counts = [2048 + j for j in range(N_JOINTS)]
    bus._remember_acknowledged_command(encode_tick_frame(counts))
    assert bus.acknowledged_hold()["goal_counts"] == counts
    bad = encode_tick_frame(counts)[:-1] + b"\xff"
    with pytest.raises(ValueError, match="checksum"):
        bus._remember_acknowledged_command(bad)
    assert bus.acknowledged_hold() is None


@pytest.mark.parametrize("command,reply", [
    ("TA 0", b"OK\n"), ("T 3 0", b"OK\n"),
    ("W1 3 41 1", b"OK\n"), ("W2 3 42 2000", b"OK\n"),
    ("STREAM 1", b"OK STREAM 1\n"), ("TA 1", b"ERR\n"),
    ("RP 3", b"HELLO feetech_bridge\nOK 2000\n"),
])
def test_unknown_or_changed_session_cannot_reuse_loaded_hold(command, reply):
    bus = _supported_bus(reply)
    bus._transact(command)
    assert bus.acknowledged_hold() is None


def test_pose_helper_byte_torque_enable_preserves_loaded_support():
    from inplace_demos import _enable_torque, _set_torque_limit

    bus = _supported_bus(b"OK\n" * (2 * N_JOINTS + 1))
    before = bus.acknowledged_hold()
    live = set(mcu_feetech_bus.SERVO_IDS)
    _set_torque_limit(bus, live, 450)
    _enable_torque(bus, live)
    enabled = bus.acknowledged_hold()
    assert enabled["goal_counts"] == before["goal_counts"]
    assert enabled["revision"] > before["revision"]
    bus.write_all([0., -20., 92.] * 6)
    moved = bus.acknowledged_hold()
    assert moved is not None
    assert moved["goal_counts"] != before["goal_counts"]


def test_byte_torque_enable_requires_all_ids_and_cannot_restore_released_goals():
    bus = _mk_bus(b"OK\n" * (N_JOINTS + 2))
    bus._pending = []
    bus.pkt = mcu_feetech_bus._PktProxy(bus)
    bus.write_all([0., 20., 100.] * 6)
    ids = mcu_feetech_bus.SERVO_IDS
    for sid in ids[:-1]:
        bus.pkt.write1ByteTxRx(sid, mcu_feetech_bus.ADDR_TORQUE_ENABLE, 1)
        assert bus.acknowledged_hold() is None
    bus.pkt.write1ByteTxRx(ids[-1], mcu_feetech_bus.ADDR_TORQUE_ENABLE, 1)
    assert bus.acknowledged_hold() is not None
    bus.pkt.write1ByteTxRx(ids[0], mcu_feetech_bus.ADDR_TORQUE_ENABLE, 0)
    assert bus.acknowledged_hold() is None
    bus._ser._rx.extend(b"OK\n" * N_JOINTS)
    for sid in ids:
        bus.pkt.write1ByteTxRx(sid, mcu_feetech_bus.ADDR_TORQUE_ENABLE, 1)
    assert bus.acknowledged_hold() is None


@pytest.mark.parametrize("sid,value,reply", [
    (3, 0, b"OK\n"), (3, 2, b"OK\n"), (3, 128, b"OK\n"),
    (3, 257, b"OK\n"), (1, 1, b"OK\n"), (254, 1, b"OK\n"),
    (3, 1, b"ERR\n"),
])
def test_byte_torque_off_invalid_or_unacknowledged_erases_support(sid, value, reply):
    bus = _supported_bus(reply)
    bus.pkt.write1ByteTxRx(sid, mcu_feetech_bus.ADDR_TORQUE_ENABLE, value)
    assert bus.acknowledged_hold() is None


def test_failed_sync_retry_does_not_restore_old_torque_proof():
    bus = _supported_bus(b"ERR\nOK\n")
    bus.write_all([0., 21., 101.] * 6)
    assert bus.acknowledged_hold() is None


def test_partial_goals_or_new_connection_do_not_prove_loaded_support():
    bus = _mk_bus(b"OK\nOK\n")
    bus._transact("WP 3 2200 500 20")
    bus.enable_all_torque(True)
    assert bus.acknowledged_hold() is None
    assert _mk_bus(b"").acknowledged_hold() is None
    supported = _supported_bus(b"OK\n")
    supported.close()
    assert supported.acknowledged_hold() is None


def test_torque_reenable_cannot_resurrect_goals_from_before_release():
    bus = _supported_bus(b"OK\nOK\n")
    bus.enable_all_torque(False)
    bus.enable_all_torque(True)
    assert bus.acknowledged_hold() is None


def test_serial_exception_or_discarded_chatter_invalidates_support_provenance():
    bus = _supported_bus()
    def broken_write(_data):
        raise OSError("link disconnected")
    bus._ser.write = broken_write
    with pytest.raises(OSError, match="disconnected"):
        bus._transact("RP 3")
    assert bus.acknowledged_hold() is None
    bus = _supported_bus()
    bus._ser.in_waiting = 8  # buffered bytes could be a reboot HELLO
    bus._serial_reset_input()
    assert bus.acknowledged_hold() is None


def test_readonly_snapshot_preserves_goal_proof_but_bad_checksum_does_not():
    payload = _fw_snapshot_payload(
        1, 1, 1, (0, 0, 16384, 0, 0, 0, 0),
        [(sid, 1, 2048, 0) for sid in range(2, 20)])
    reply = _fw_bin_reply("s", 18, payload)
    bad = reply[:-1] + bytes([reply[-1] ^ 1])
    bus = _supported_bus(reply + bad)
    before = bus.acknowledged_hold()
    assert bus.read_snapshot() is not None
    assert bus.acknowledged_hold() == before
    assert bus.read_snapshot() is None
    assert bus.acknowledged_hold() is None


def test_request_reply_stream_preserves_hold_with_realistic_buffer_accounting():
    snapshot = _fw_bin_reply("s", 18, _fw_snapshot_payload(
        1, 1, 1, (0, 0, 16384, 0, 0, 0, 0),
        [(sid, 1, 2048, 0) for sid in range(2, 20)]))
    class RequestReplySerial(FakeSerial):
        @property
        def in_waiting(self):
            return len(self._rx)
        def write(self, data):
            assert not self._rx
            super().write(data)
            self._rx.extend(snapshot if data.startswith(b"\xa5\x5aS") else b"OK\r\n")
        def reset_input_buffer(self):
            self._rx.clear()
    bus = _mk_bus(b"")
    bus._ser = RequestReplySerial(b"")
    bus._pending = []
    bus.pkt = mcu_feetech_bus._PktProxy(bus)
    bus.write_all([0., 20., 100.] * 6)
    bus.enable_all_torque(True)
    proof = bus.acknowledged_hold()
    for _ in range(5):
        assert bus.read_snapshot() is not None
        assert bus.acknowledged_hold() == proof


def test_contact_gap_expires_provenance_before_firmware_autolimp(monkeypatch):
    from pathlib import Path
    import re
    firmware = Path(__file__).resolve().parents[1] / "firmware/feetech_bridge/feetech_bridge.ino"
    limp_ms = int(re.search(r"HOST_LIMP_MS\s*=\s*(\d+)", firmware.read_text()).group(1))
    assert mcu_feetech_bus.HOLD_PROVENANCE_MAX_IDLE_S * 1000 < limp_ms
    now = [100.]
    monkeypatch.setattr(mcu_feetech_bus.time, "monotonic", lambda: now[0])
    bus = _supported_bus(b"OK 2048\n")
    now[0] += limp_ms / 1000 + 1
    bus._transact("RP 3")  # fresh health/contact cannot restore old torque proof
    assert bus.acknowledged_hold() is None


def _register_recovery_bus(*, fault=None):
    counts = [deg_to_count(j, a, 0.) for j, a in enumerate([0., 20., 80.] * 6)]
    bus = _mk_bus(b"")
    bus._invalidate_hold("test lost command provenance")
    class RegisterSerial(FakeSerial):
        @property
        def in_waiting(self):
            return len(self._rx)
        def reset_input_buffer(self):
            self._rx.clear()
        def write(self, data):
            assert bus._lock.locked()
            assert not self._rx
            super().write(data)
            kind, sid, addr = data.decode().split()
            assert kind in ('R1', 'R2')  # recovery cannot issue a physical write
            sid, addr = int(sid), int(addr)
            value = counts[sid-2] if addr == mcu_feetech_bus.ADDR_GOAL_POSITION else 1
            reply = f'OK {value}\n'.encode()
            if fault and sid == 5:
                reply = fault(bus, kind, addr, reply)
            self._rx.extend(reply)
    bus._ser = RegisterSerial(b"")
    return bus, counts


def test_lost_hold_recovers_from_exact_goal_and_enabled_registers_without_writes():
    bus, counts = _register_recovery_bus()
    assert bus.torque_command_state() == 'unknown'
    recovered = bus.recover_acknowledged_hold(counts)
    assert recovered == bus.acknowledged_hold()
    assert recovered['source'] == 'servo_register_readback'
    assert recovered['goal_counts'] == counts
    assert bus.torque_command_state() == 'on'
    commands = bytes(bus._ser.tx).decode().splitlines()
    assert commands == [command for sid in mcu_feetech_bus.SERVO_IDS
                        for command in (f'R2 {sid} 42', f'R1 {sid} 40')]


@pytest.mark.parametrize('fault_name', ['goal', 'off', 'malformed', 'missing', 'hello',
                                        'session', 'trims', 'invalidate', 'buffered'])
def test_readback_failure_cannot_resurrect_hold_or_change_torque(monkeypatch, fault_name):
    def fault(bus, kind, addr, reply):
        if fault_name == 'goal' and kind == 'R2':
            return b'OK 2049\n'
        if fault_name == 'off' and kind == 'R1':
            return b'OK 0\n'
        if fault_name == 'malformed':
            return b'OK nonsense\n'
        if fault_name == 'missing':
            return b''
        if fault_name == 'hello':
            return b'HELLO feetech_bridge\n' + reply
        if fault_name == 'buffered':
            return reply + b'AUTOLIMP host silent\n'
        if fault_name == 'session':
            bus._ser = FakeSerial(reply)
        if fault_name == 'trims':
            bus.trims[0] += 1.
        if fault_name == 'invalidate':
            bus._invalidate_hold('unrelated mutation')
        return reply
    bus, counts = _register_recovery_bus(fault=fault)
    if fault_name == 'missing':
        real_readline = bus._readline
        monkeypatch.setattr(bus, '_readline', lambda timeout: real_readline(0.001))
    original_serial = bus._ser
    with pytest.raises((RuntimeError, TimeoutError)):
        bus.recover_acknowledged_hold(counts)
    assert bus.acknowledged_hold() is None and bus.torque_command_state() == 'unknown'
    assert all(line.startswith(('R1 ', 'R2 ')) for line in bytes(original_serial.tx).decode().splitlines())


@pytest.mark.parametrize('value', [None, [], [2048]*17, [2048.0]*18, [True]*18, [-1]*18, [4096]*18])
def test_invalid_readback_request_has_no_bus_effect(value):
    bus, _ = _register_recovery_bus()
    with pytest.raises(ValueError, match='expected_goal_counts'):
        bus.recover_acknowledged_hold(value)
    assert not bus._ser.tx


def test_register_readback_has_one_total_budget(monkeypatch):
    now = [100.]
    def fault(bus, kind, addr, reply):
        now[0] += mcu_feetech_bus.HOLD_READBACK_BUDGET_S + .1
        return reply
    bus, counts = _register_recovery_bus(fault=fault)
    monkeypatch.setattr(mcu_feetech_bus.time, 'monotonic', lambda: now[0])
    with pytest.raises(TimeoutError, match='budget'):
        bus.recover_acknowledged_hold(counts)
    assert bus.acknowledged_hold() is None and bus.torque_command_state() == 'unknown'


def test_only_acknowledged_full_torque_off_proves_limp():
    bus = _mk_bus(b'OK\nERR\n')
    assert bus.torque_command_state() == 'unknown'  # boot is not an off proof
    bus.enable_all_torque(False)
    assert bus.torque_command_state() == 'off'
    assert bus.acknowledged_hold() is None
    with pytest.raises(RuntimeError):
        bus.enable_all_torque(False)
    assert bus.torque_command_state() == 'unknown'


def test_per_servo_acknowledged_torque_off_requires_all_ids():
    bus = _mk_bus(b'OK\n' * N_JOINTS)
    for sid in mcu_feetech_bus.SERVO_IDS[:-1]:
        bus._transact(f'W1 {sid} 40 0')
        assert bus.torque_command_state() == 'unknown'
    bus._transact(f'W1 {mcu_feetech_bus.SERVO_IDS[-1]} 40 0')
    assert bus.torque_command_state() == 'off'


def test_missing_servo_or_autolimp_notice_invalidates_loaded_support():
    payload = _fw_snapshot_payload(
        1, 1, 1, (0, 0, 16384, 0, 0, 0, 0),
        [(sid, int(sid != 3), 2048, 0) for sid in range(2, 20)])
    bus = _supported_bus(_fw_bin_reply("s", 18, payload))
    assert bus.read_snapshot() is not None
    assert bus.acknowledged_hold() is None
    healthy = _fw_snapshot_payload(
        1, 1, 1, (0, 0, 16384, 0, 0, 0, 0),
        [(sid, 1, 2048, 0) for sid in range(2, 20)])
    bus = _supported_bus(b"AUTOLIMP host silent\n" + _fw_bin_reply("s", 18, healthy))
    assert bus.read_snapshot() is not None
    assert bus.acknowledged_hold() is None


@pytest.mark.parametrize("proto", [1, 2])
def test_step_goal_ack_tracks_both_protocols_and_forgets_rejected_tick(proto):
    imu = (0, 0, 16384, 0, 0, 0, 0)
    if proto == 1:
        reply = _fw_bin_reply("s", 18, _fw_snapshot_payload(
            1, 1, 1, imu, [(sid, 1, 2048, 0) for sid in range(2, 20)]))
    else:
        reply = _fw_bin_reply("v", 0, b"") + _fw_bin_reply(
            "t", 18, _fw_tick_payload(1, 1, 1, imu, [True] * 18, [(2048, 0)] * 18))
    bus = _supported_bus(reply + b"ERR\n")
    bus.proto = proto
    before = bus.acknowledged_hold()
    assert bus.step_all([0., 21., 102.] * 6) is not None
    after = bus.acknowledged_hold()
    assert after["revision"] > before["revision"]
    assert after["goal_counts"] != before["goal_counts"]
    assert bus.step_all([0., 22., 103.] * 6) is None
    assert bus.acknowledged_hold() is None


def test_step_all_uses_profile_then_tick_on_proto2():
    imu_raw = (0, 0, 16384, 131, -131, 0, 0)
    recs = [(2048 + 10 * j, 40) for j in range(18)]
    t_reply = _fw_bin_reply("t", 18, _fw_tick_payload(42, 4, 1, imu_raw,
                                                      [True] * 18, recs))
    v_reply = _fw_bin_reply("v", 0, b"")
    bus = _tick_bus(v_reply + t_reply + t_reply)
    degrees = [float(j) for j in range(N_JOINTS)]

    snap = bus.step_all(degrees, speed=400, acc=20)
    assert snap is not None and snap["seq"] == 42
    raw = robot_pose_to_raw_degrees(degrees, bus.trims)   # servo boundary
    counts = [deg_to_count(j, raw[j], 0.0) for j in range(N_JOINTS)]
    assert bytes(bus._ser.tx) == (encode_profile_frame(400, 20)
                                  + encode_tick_frame(counts))
    assert bus._profile_sent == (400, 20)
    want_pos = raw_positions_to_robot_degrees(
        {j: count_to_deg(j, 2048 + 10 * j) for j in range(N_JOINTS)}, bus.trims)
    for j in range(N_JOINTS):
        assert abs(snap["pos_deg"][j] - want_pos[j]) < 1e-9
        want_speed = JOINT_SIGN[j] * speed_counts_to_deg_s(40)
        if j % 3 == 2:
            want_speed += JOINT_SIGN[j - 1] * speed_counts_to_deg_s(40)
        assert abs(snap["speed_deg_s"][j] - want_speed) < 1e-9
    assert abs(snap["imu"]["az_g"] - 1.0) < 1e-6

    # Same profile again: only the 41-byte tick goes out.
    n_before = len(bus._ser.tx)
    assert bus.step_all(degrees, speed=400, acc=20) is not None
    assert bytes(bus._ser.tx[n_before:]) == encode_tick_frame(counts)


def test_step_all_resends_profile_when_it_changes_or_after_a_failed_tick():
    imu_raw = (0, 0, 16384, 0, 0, 0, 0)
    recs = [(2048, 0)] * 18
    t_reply = _fw_bin_reply("t", 18, _fw_tick_payload(1, 1, 1, imu_raw,
                                                      [True] * 18, recs))
    v_reply = _fw_bin_reply("v", 0, b"")
    # V, T ok; then a new speed -> V again, T ok; then T answers ERR
    # (MCU rebooted, profile gone) -> None and the profile is forgotten.
    bus = _tick_bus(v_reply + t_reply + v_reply + t_reply + b"ERR\n"
                    + v_reply + t_reply)
    degrees = [0.0] * N_JOINTS
    assert bus.step_all(degrees, speed=400, acc=20) is not None
    assert bus.step_all(degrees, speed=600, acc=20) is not None
    assert bus._profile_sent == (600, 20)
    tx = bytes(bus._ser.tx)
    assert tx.count(bytes([0xA5, 0x5A, ord("V")])) == 2
    assert bus.step_all(degrees, speed=600, acc=20) is None
    assert bus._profile_sent is None
    assert bus.step_all(degrees, speed=600, acc=20) is not None
    assert bytes(bus._ser.tx).count(bytes([0xA5, 0x5A, ord("V")])) == 3


def test_step_all_tick_bitmap_marks_dead_servo():
    imu_raw = (0, 0, 16384, 0, 0, 0, 0)
    ok = [True] * 18
    ok[3] = False
    recs = [(2048, 0)] * 18
    bus = _tick_bus(_fw_bin_reply("v", 0, b"")
                    + _fw_bin_reply("t", 18, _fw_tick_payload(
                        9, 1, 1, imu_raw, ok, recs)))
    snap = bus.step_all([0.0] * N_JOINTS, speed=400, acc=20)
    assert snap is not None
    assert 3 not in snap["pos_deg"] and 2 in snap["pos_deg"]
    assert snap["servo_reports"][3]["ok"] is False


def test_step_all_keeps_the_s_frame_on_proto1():
    imu_raw = (0, 0, 16384, 0, 0, 0, 0)
    servos = [(2 + j, 1, 2048, 0) for j in range(18)]
    bus = _mk_bus(_fw_snapshot_frame(
        _fw_snapshot_payload(1, 1, 1, imu_raw, servos), 18))
    assert bus.step_all([0.0] * N_JOINTS, speed=400, acc=20) is not None
    assert bytes(bus._ser.tx)[:3] == bytes([0xA5, 0x5A, ord("S")])
