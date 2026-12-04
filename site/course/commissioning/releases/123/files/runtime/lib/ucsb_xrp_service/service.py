"""HTTP target service for the current RP2350 XRP.

The service is deliberately private infrastructure. Student code sees only
``ucsb_xrp`` and XRPLib. Browser clients use a small JSON API over either the
XRP access point or an ordinary local network, with bounded requests and
explicit control ownership.
"""

import gc
import hashlib
import builtins
import io
import json
import math
import os
import struct
import sys
import time

import _thread
import machine
import network
from phew import logging as phew_logging
from phew import server

from .protocol import (
    LineLogWriter,
    MAX_LOG_LINE_CHARS,
    PROTOCOL_VERSION,
    SERVICE_VERSION,
    ProtocolError,
)
from .protocol import reply as protocol_reply
from .protocol import project_revision, validate_project, validate_request_id
from .networking import (
    STATION_CONNECT_TIMEOUT_MS,
    begin_network_activation,
    current_network_state,
    finish_network_activation,
    poll_network_activation,
    public_network_state,
)
from .diagnostics import record_fault, flush_pending
from .http_admission import StreamingResponse

if sys.platform == "rp2":
    from .ram_block_copy import copy_into as _copy_ram_block
else:
    def _copy_ram_block(source, address, destination):
        destination[:] = source[address:address + len(destination)]


COURSE_RELEASE = "2026.09-dev.50"
REQUIRED_MICROPYTHON_VERSION = "1.29.0"
REQUIRED_MICROPYTHON_BUILD_ID = "ucsbxrp-rp2350-1.29.0-gcsync-net-20261105.1"
CONFIG_PATH = "/xrp_wifi.json"
SLOTS = ("a", "b")
RAM_PROJECT_MOUNTS = {
    "a": "/course_ram_a",
    "b": "/course_ram_b",
}
RAM_PROJECT_BLOCK_BYTES = 512
RAM_PROJECT_MIN_VOLUME_BYTES = 32 * 1024
RAM_PROJECT_MAX_VOLUME_BYTES = 384 * 1024
RAM_PROJECT_BASE_OVERHEAD_BYTES = 16 * 1024
RAM_PROJECT_ENTRY_OVERHEAD_BYTES = 1024
LEASE_MS = 6000
STARTUP_LEASE_MS = 10000
LAUNCH_AFTER_RESPONSE_MS = 80
SERVICE_WATCHDOG_MS = 7000
LOG_LIMIT = 160
TELEMETRY_LOG_BATCH_LIMIT = LOG_LIMIT
# Bound synchronous serialization so retained output cannot delay first connect
# or Stop. Cursor pages preserve all records, including escaped Unicode lines.
TELEMETRY_LOG_PAGE_BYTES = 8 * 1024
# Bound each synchronous page while preserving cursor-based catch-up.
TELEMETRY_SAMPLE_BATCH_LIMIT = 24
COMPACT_TELEMETRY_ENCODING = "row-v1"
PACKED_TELEMETRY_ENCODING = "packed-v1"
PACKED_TELEMETRY_SAMPLE_BATCH_LIMIT = 16
TELEMETRY_STREAM_INTERVAL_MS = 20
_pose_receiver = None
_pose_poll_error_reported = False
# UXT1 header (8), metadata (<=64 KiB), shared header (36) + UTF-8 sensor
# error (<=2048), sixteen rows with acquisition data (75 + 64 bytes each)
# and at most fifteen diagnostic changes (33 bytes each) fit within 70 KiB.
TELEMETRY_STREAM_FRAME_BYTES = 70 * 1024
SAMPLE_PLOT_PAGE_BYTES = 16384
MAX_WORLD_BYTES = 16384
REPLY_CACHE_BYTES = 32768
PACKED_TELEMETRY_MAGIC = b"UXT1"
PACKED_TELEMETRY_ROW_FORMAT = "<IIBB13fiifB"
PACKED_TELEMETRY_ROW_BYTES = struct.calcsize(PACKED_TELEMETRY_ROW_FORMAT)
ACQUISITION_FORMAT = "<7I2ifI3fBB"
ACQUISITION_ROW_BYTES = 64
DIAGNOSTIC_CHANGE_BYTES = 33
_ABSENT_TICK = 0xffffffff
_ABSENT_FLOAT = float("nan")
_TIMING_KINDS = (None, "raw", "course", "stop")
_LOCALIZATION_STATES = (None, "wheel_only", "awaiting_camera", "camera", "camera_stale")
PACKED_TELEMETRY_SHARED_FORMAT = "<H8fH"
IDLE_TELEMETRY_CADENCE_MS = 250
TELEMETRY_POLL_OWNER_LEASE_MS = IDLE_TELEMETRY_CADENCE_MS * 3
TELEMETRY_POLL_OWNER_MAX_CHARS = 64
STOP_GRACE_MS = 2500
PROJECT_WORKER_IDLE_MS = 5
PROJECT_WORKER_START_TIMEOUT_MS = 500
PROJECT_WORKER_STACK_BYTES = 16 * 1024
# Allocation since the previous collection, not reserved or live heap bytes.
RUNTIME_GC_THRESHOLD_MAX_BYTES = 256 * 1024
RUNTIME_GC_BLOCK_BYTES = 16  # Qualified 32-bit MicroPython GC allocation granule.
DEBUG_DIAGNOSTICS = False

_boot_ms = time.ticks_ms()
try:
    # RP2 reports deliberate machine.reset() through the watchdog cause too.
    # Retain the raw boot observation without inferring why it restarted.
    _boot_reset_cause = machine.reset_cause()
except Exception:
    _boot_reset_cause = None
try:
    _boot_id = "".join("{:02x}".format(value) for value in os.urandom(6))
except Exception:
    _boot_id = "ticks-{}".format(time.ticks_us())
_run_id = 0
_state = "ready"
_detail = "Physical XRP ready"
_thread_active = False
_launch_pending = False
_project_job = None
_project_worker_started = False
_project_worker_ready = False
_project_worker_shutdown = False
_project_worker_recovery_required = False
_project_wake_lock = None
_project_execution_lock = None
_lease_deadline = None
_stop_acknowledged_run_id = None
_service_watchdog = None
_logs = []
_log_seq = 0
_log_lock = _thread.allocate_lock()
_sample_seq = 0
_sample_epoch_start_ms = 0
_last_sample = None
_last_hardware = None
_idle_hardware = None
_idle_hardware_ticks_ms = None
_idle_sample = None
_telemetry_stream = None
_grid_records = None
_telemetry_poll_generation = None
_telemetry_poll_owner = None
_telemetry_poll_lease_deadline = None
_active_ram_slot = None
_active_ram_manifest = None
_telemetry_metadata_fragments = {}
_ram_project_volumes = {"a": None, "b": None}
_last_project_module_names = []
_last_reply_by_id = {}
_reply_order = []
_reply_cache_bytes = 0
_control_session = None
_control_generation = 0
_control_deadline = None
_network_state = None
_network_activation = None
_reset_pending = False
_reset_task_scheduled = False
_motor_stop_failure = None
_motor_recovery_requested = False
_command_phase = None
_command_source_path = None
_reported_imu_error = None


def _execution_active():
    return _thread_active or _launch_pending or _project_job is not None


def _firmware_identity():
    """Report the running interpreter independently of the installed course files."""
    implementation = sys.implementation
    version = implementation.version
    try:
        import ucsb_firmware

        build_id = getattr(ucsb_firmware, "build_id", None)
        if not isinstance(build_id, str) or not build_id or len(build_id) > 128:
            build_id = None
    except ImportError:
        build_id = None
    return {
        "implementation": implementation.name,
        "version": "{}.{}.{}".format(version[0], version[1], version[2]),
        "board": os.uname().machine,
        "mpy": getattr(implementation, "_mpy", None),
        "buildId": build_id,
    }


def _require_supported_firmware():
    identity = _firmware_identity()
    board = identity["board"].lower()
    if (
        identity["implementation"] != "micropython"
        or identity["version"] != REQUIRED_MICROPYTHON_VERSION
        or "sparkfun xrp controller" not in board
        or "rp2350" not in board
    ):
        raise ProtocolError(
            "firmware_required",
            "This XRP needs the course MicroPython {} firmware. "
            "Open Setup and repair the XRP over USB before running a project.".format(
                REQUIRED_MICROPYTHON_VERSION
            ),
        )
    if (
        REQUIRED_MICROPYTHON_BUILD_ID is not None
        and identity.get("buildId") != REQUIRED_MICROPYTHON_BUILD_ID
    ):
        raise ProtocolError(
            "firmware_required",
            "This XRP has MicroPython {}, but it needs the course firmware build. "
            "Open Setup and install course firmware over USB before running a project.".format(
                REQUIRED_MICROPYTHON_VERSION
            ),
        )


def _configure_runtime_gc():
    """Own automatic GC policy once at supported-runtime startup, before core 1."""
    if _project_worker_started or _execution_active():
        return None
    threshold = getattr(gc, "threshold", None)
    mem_free = getattr(gc, "mem_free", None)
    if not callable(threshold) or not callable(mem_free):
        return None
    try:
        # This heap scan belongs to startup only. Below the cap, limiting the
        # allocation interval to half the observed free heap is a conservative
        # heuristic; it cannot guarantee contiguous space or bounded GC pauses.
        free_bytes = mem_free()
        if type(free_bytes) is not int or free_bytes <= 0:
            return None
        allocation_bytes = min(RUNTIME_GC_THRESHOLD_MAX_BYTES, free_bytes // 2)
        allocation_bytes -= allocation_bytes % RUNTIME_GC_BLOCK_BYTES
        if allocation_bytes < RUNTIME_GC_BLOCK_BYTES:
            return None
        threshold(allocation_bytes)
        return allocation_bytes
    except Exception:
        # Keep the native/import-time policy when this optional capability is
        # unavailable. Never disable automatic or allocation-failure collection.
        return None


def _control_state():
    remaining = (
        max(0, time.ticks_diff(_control_deadline, time.ticks_ms()))
        if _control_deadline is not None else 0
    )
    return {
        "sessionId": _control_session if remaining or _execution_active() else None,
        "generation": _control_generation,
        "leaseRemainingMs": remaining,
        "runId": _run_id,
    }


def _validate_epoch(body):
    if body.get("bootId") != _boot_id:
        raise ProtocolError("boot_changed", "The XRP restarted; reconnect before this operation")
    if "runId" in body and (type(body["runId"]) is not int or body["runId"] != _run_id):
        raise ProtocolError("stale_run", "This request belongs to an earlier run")


def _authorize_control(body, request=None):
    _validate_epoch(body)
    if "runId" not in body:
        raise ProtocolError("stale_run", "An explicit run identity is required")
    if _reset_pending:
        raise ProtocolError("target_restarting", "The XRP is restarting; wait for reconnection")
    if (
        not _control_session
        or body.get("sessionId") != _control_session
        or type(body.get("controlGeneration")) is not int
        or body.get("controlGeneration") != _control_generation
    ):
        raise ProtocolError("control_required", "This browser does not hold control of the XRP; claim control while stopped")
    # An idle project transfer can outlast the lease during parsing. Check
    # when its HTTP body began arriving; a takeover still changes generation.
    arrival = getattr(request, "upload_started_ms", None) if "project" in body and not _execution_active() else None
    if arrival is None:
        arrival = time.ticks_ms()
    if _control_deadline is None or time.ticks_diff(_control_deadline, arrival) <= 0:
        raise ProtocolError("control_required", "This browser's control lease expired; claim control while stopped")


def _renew_control(duration_ms=LEASE_MS):
    global _control_deadline
    candidate = time.ticks_add(time.ticks_ms(), duration_ms)
    if _control_deadline is None or time.ticks_diff(candidate, _control_deadline) > 0:
        _control_deadline = candidate


def _query_controls_run(query):
    try:
        return (
            query.get("bootId") == _boot_id
            and query.get("sessionId") == _control_session
            and int(query.get("controlGeneration", "0")) == _control_generation
            and int(query.get("runId", "-1")) == _run_id
            and _control_state()["leaseRemainingMs"] > 0
        )
    except (TypeError, ValueError):
        return False


def _command_controls_run(body):
    """Identify a current controller without granting authority to a command."""
    return (
        not _reset_pending
        and body.get("bootId") == _boot_id
        and type(body.get("runId")) is int
        and body["runId"] == _run_id
        and body.get("sessionId") == _control_session
        and type(body.get("controlGeneration")) is int
        and body["controlGeneration"] == _control_generation
        and _control_state()["leaseRemainingMs"] > 0
    )


def _renew_successful_command(controlling):
    if not controlling:
        return
    _renew_control()
    # Stop and Reset deliberately clear the deadline. Do not resurrect it while
    # core 1 is still acknowledging the stop request.
    if _thread_active and _lease_deadline is not None:
        _extend_run_lease(LEASE_MS)


def _runtime_identity():
    """Return one release identity for both legacy and slotted installs."""
    try:
        import course_boot

        context = course_boot.runtime_identity()
    except (ImportError, AttributeError):
        context = None
    if not isinstance(context, dict):
        context = {}
    release_id = context.get("releaseId")
    if not isinstance(release_id, str) or not release_id:
        release_id = COURSE_RELEASE
    service_version = context.get("serviceVersion")
    if not isinstance(service_version, str) or not service_version:
        service_version = SERVICE_VERSION
    course_library_version = context.get("courseLibraryVersion")
    if not isinstance(course_library_version, str) or not course_library_version:
        try:
            import ucsb_xrp

            course_library_version = getattr(ucsb_xrp, "__version__", None)
        except Exception:
            course_library_version = None
    release_sequence = context.get("releaseSequence")
    if not isinstance(release_sequence, int) or isinstance(release_sequence, bool):
        release_sequence = None
    runtime_generation = context.get("generation")
    if not isinstance(runtime_generation, int) or isinstance(runtime_generation, bool):
        runtime_generation = None
    protocol_revision = context.get("protocolRevision", PROTOCOL_VERSION)
    if not isinstance(protocol_revision, int) or isinstance(protocol_revision, bool):
        protocol_revision = PROTOCOL_VERSION
    bootstrap_version = context.get("bootstrapVersion", 1)
    if not isinstance(bootstrap_version, int) or isinstance(bootstrap_version, bool):
        bootstrap_version = 1
    manifest_digest = context.get("runtimeManifestSha256")
    if not isinstance(manifest_digest, str):
        manifest_digest = None
    course_api_revision = context.get("courseApiRevision")
    if not isinstance(course_api_revision, str):
        course_api_revision = None
    return {
        "runtimeRelease": release_id,
        "runtimeReleaseSequence": release_sequence,
        "runtimeGeneration": runtime_generation,
        "runtimeManifestSha256": manifest_digest,
        "courseApiRevision": course_api_revision,
        "courseLibraryVersion": course_library_version,
        "serviceVersion": service_version,
        "protocolRevision": protocol_revision,
        "bootstrapVersion": bootstrap_version,
    }


def _robot_id():
    """Return the controller's stable hardware identifier as lowercase hex."""
    try:
        value = machine.unique_id()
        return "".join("{:02x}".format(byte) for byte in value)
    except Exception:
        return None


def _cors_headers():
    return {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type, X-Requested-With",
        "Access-Control-Allow-Private-Network": "true",
        "Access-Control-Max-Age": "600",
        "Cache-Control": "no-store",
        "Content-Type": "application/json; charset=utf-8",
    }


def _poll_external_poses():
    global _pose_poll_error_reported
    if _pose_receiver is not None:
        try:
            _pose_receiver.poll()
        except Exception as error:
            if not _pose_poll_error_reported:
                _pose_poll_error_reported = True
                try:
                    _append_log("stderr", "Camera pose receiver poll failed: "
                                + type(error).__name__ + ": " + str(error)[:160])
                except Exception:
                    pass


def _state_json(value):
    """Reuse the two static JSON fields without making replies depend on history."""
    if "project" not in value and "runtimeJson" not in value:
        return json.dumps(value, separators=(",", ":")).encode("utf-8")
    dynamic = {}
    fragments = []
    for key, item in value.items():
        if key not in ("project", "runtimeJson"):
            dynamic[key] = item
            continue
        previous = _telemetry_metadata_fragments.get(key)
        unchanged = (previous is not None and
                     (previous[0] is item if key == "project" else previous[0] == item))
        if not unchanged:
            encoded = json.dumps(item, separators=(",", ":")).encode("utf-8")
            previous = (item, ('"' + key + '":').encode() + encoded)
            _telemetry_metadata_fragments[key] = previous
        fragments.append(previous[1])
    body = json.dumps(dynamic, separators=(",", ":")).encode("utf-8")
    return body[:-1] + (b"," if dynamic else b"") + b",".join(fragments) + b"}"


def _json_response(value, status=200):
    _poll_external_poses()
    body = _state_json(value)
    _poll_external_poses()
    headers = _cors_headers()
    headers["Content-Length"] = str(len(body))
    return server.Response(body, status=status, headers=headers)


def _packed_telemetry_response(
    value, packed_shared, packed_rows, status=200
):
    body, _ = _packed_telemetry_payload(value, packed_shared, packed_rows)
    return _packed_payload_response(body, status)


def _packed_payload_response(body, status=200):
    headers = _cors_headers()
    headers["Content-Type"] = "application/octet-stream"
    headers["Content-Length"] = str(len(body))
    return server.Response(body, status=status, headers=headers)


def _packed_telemetry_payload(value, packed_shared, packed_rows=b"", frames=None, hardware=None,
                              diagnostic_changes=()):
    """Frame state metadata, shared diagnostics, then fixed-width rows."""
    _poll_external_poses()
    # A routine negotiated page contains only s, r, m, n and acquisitionRows.
    # State transitions, logs and sparse events continue to carry metadata.
    fixed = value.get("acquisitionRows") == 1 and value.get("s") == 2 and len(value) == 5
    metadata = b"" if fixed else _state_json(value)
    # A page with long Unicode live descriptors may leave less space for log
    # lines. Retain those lines for the next cursor page instead of exceeding
    # the browser's 64 KiB metadata decoder boundary.
    while len(metadata) > 60000 and value.get("logs"):
        value["logs"].pop()
        value["moreLogs"] = True
        metadata = _state_json(value)
    if len(metadata) > 65536:
        raise ValueError("Telemetry metadata exceeds the bounded decoder contract")
    if frames is None:
        # Legacy/terminal callers already own packed rows. Retain their original
        # assembly so a full bytearray + bytes copy does not add to that peak.
        body = (PACKED_TELEMETRY_MAGIC + struct.pack("<I", len(metadata))
                + metadata + packed_shared + packed_rows)
        _poll_external_poses()
        return body, None
    row_bytes = len(frames) * PACKED_TELEMETRY_ROW_BYTES
    acquisition_bytes = len(frames) * ACQUISITION_ROW_BYTES if value.get("acquisitionRows") else 0
    offset = 10 if fixed else 8 + len(metadata)
    body = bytearray(offset + len(packed_shared) + row_bytes + acquisition_bytes
                     + DIAGNOSTIC_CHANGE_BYTES * len(diagnostic_changes))
    if fixed:
        struct.pack_into("<4sIBB", body, 0, b"UXF1", value["r"], value["n"], value["m"])
    else:
        body[:4] = PACKED_TELEMETRY_MAGIC
        struct.pack_into("<I", body, 4, len(metadata))
        body[8:offset] = metadata
    body[offset:offset + len(packed_shared)] = packed_shared
    offset += len(packed_shared)
    metadata = None
    packed_shared = None
    last_sample = _pack_course_frames_into(body, offset, frames, hardware)
    if acquisition_bytes:
        _pack_acquisition_rows(body, offset + row_bytes, frames)
    offset += row_bytes + acquisition_bytes
    for index, item in diagnostic_changes:
        acceleration, angular, temperature, battery = item[:4]
        missing = (_ABSENT_FLOAT, _ABSENT_FLOAT, _ABSENT_FLOAT)
        acceleration = acceleration if acceleration is not None else missing
        angular = angular if angular is not None else missing
        struct.pack_into("<B8f", body, offset, index, acceleration[0], acceleration[1], acceleration[2],
                         angular[0], angular[1], angular[2], _ABSENT_FLOAT if temperature is None else temperature,
                         _ABSENT_FLOAT if battery is None else battery)
        offset += DIAGNOSTIC_CHANGE_BYTES
    _poll_external_poses()
    return body, last_sample


def _pack_acquisition_rows(buffer, offset, frames):
    # One fixed-width record per retained sample. Missing timing records have
    # kind zero. The camera status/age also apply to raw or stopped samples.
    for frame in frames:
        timing = frame[-2]
        if timing is not None:
            struct.pack_into(ACQUISITION_FORMAT, buffer, offset,
                timing[0], timing[1], timing[2],
                _ABSENT_TICK if timing[3] is None else timing[3],
                _ABSENT_TICK if timing[4] is None else timing[4],
                _ABSENT_TICK if timing[5] is None else timing[5],
                _ABSENT_TICK if timing[6] is None else timing[6],
                timing[7], timing[8], _ABSENT_FLOAT if timing[9] is None else timing[9],
                timing[10], _ABSENT_FLOAT if timing[11] is None else timing[11],
                _ABSENT_FLOAT if timing[12] is None else timing[12],
                _ABSENT_FLOAT if timing[13] is None else timing[13],
                _TIMING_KINDS.index(timing[14]), int(timing[15]))
        diagnostics = frame[-1]
        if diagnostics is not None and len(diagnostics) > 5:
            location = diagnostics[5]
            if location is not None:
                struct.pack_into("<Bxf", buffer, offset + 58,
                    _LOCALIZATION_STATES.index(location[3]),
                    _ABSENT_FLOAT if location[4] is None else location[4])
        offset += ACQUISITION_ROW_BYTES


def _error_response(request_id, code, detail, status=400):
    return _json_response(
        protocol_reply(
            request_id,
            ok=False,
            error={"code": code, "detail": detail},
        ),
        status=status,
    )


def _append_log(stream, line):
    global _log_seq
    text = str(line)
    lines = text.split("\n")
    if text.endswith("\n"):
        lines.pop()
    for source_line in lines:
        while len(source_line) > MAX_LOG_LINE_CHARS:
            _append_log_record(stream, source_line[:MAX_LOG_LINE_CHARS])
            source_line = source_line[MAX_LOG_LINE_CHARS:]
        _append_log_record(stream, source_line)


def _append_log_record(stream, line):
    global _log_seq
    record = {
        "seq": None,
        "tMs": time.ticks_diff(time.ticks_ms(), _boot_ms),
        "runId": _run_id,
        "stream": stream,
        "line": line,
    }
    # RP2 runs both Python cores without a GIL. Sequence assignment, list
    # growth and compaction must therefore share one explicit boundary.
    _log_lock.acquire()
    try:
        _log_seq += 1
        record["seq"] = _log_seq
        _logs.append(record)
        if len(_logs) > LOG_LIMIT:
            del _logs[: len(_logs) - LOG_LIMIT]
    finally:
        _log_lock.release()


def _set_state(state, detail):
    global _state, _detail
    _log_lock.acquire()
    try:
        _state = state
        _detail = detail
    finally:
        _log_lock.release()
    _append_log("system", detail)


def _extend_run_lease(duration_ms):
    """Extend the active deadline without shortening an existing grace period."""
    global _lease_deadline
    candidate = time.ticks_add(time.ticks_ms(), duration_ms)
    if (
        _lease_deadline is None
        or time.ticks_diff(candidate, _lease_deadline) > 0
    ):
        _lease_deadline = candidate


def _clear_telemetry_poll_owner():
    global _telemetry_poll_generation, _telemetry_poll_owner
    global _telemetry_poll_lease_deadline, _telemetry_stream
    if _telemetry_stream is not None:
        _telemetry_stream.abort()
        _telemetry_stream = None
    _telemetry_poll_generation = None
    _telemetry_poll_owner = None
    _telemetry_poll_lease_deadline = None


def _telemetry_poll_identity(query):
    """Return one valid generated-poller identity or the legacy identity."""
    raw_generation = query.get("pollGeneration")
    try:
        generation = int(raw_generation)
    except (TypeError, ValueError):
        return None, None
    if generation <= 0:
        return None, None

    owner = query.get("pollOwner")
    if (
        not isinstance(owner, str)
        or not owner
        or len(owner) > TELEMETRY_POLL_OWNER_MAX_CHARS
    ):
        return None, None
    return generation, owner


def _begin_telemetry_poll(query):
    """Claim or verify the short lease protecting telemetry response work."""
    global _telemetry_poll_generation, _telemetry_poll_owner
    global _telemetry_poll_lease_deadline
    generation, owner = _telemetry_poll_identity(query)
    if _telemetry_stream is not None and _telemetry_stream.valid():
        return False, generation, owner, {
            "accepted": False,
            "ownerGeneration": _telemetry_stream.generation,
            "leaseRemainingMs": TELEMETRY_POLL_OWNER_LEASE_MS,
        }
    now = time.ticks_ms()
    if (
        _telemetry_poll_lease_deadline is not None
        and time.ticks_diff(_telemetry_poll_lease_deadline, now) <= 0
    ):
        _clear_telemetry_poll_owner()

    active = (
        _telemetry_poll_generation is not None
        and _telemetry_poll_lease_deadline is not None
    )
    accepted = not active
    if active:
        accepted = (
            generation is not None
            and (
                generation > _telemetry_poll_generation
                or (
                    generation == _telemetry_poll_generation
                    and owner == _telemetry_poll_owner
                )
            )
        )

    if not accepted:
        remaining_ms = max(
            0, time.ticks_diff(_telemetry_poll_lease_deadline, now)
        )
        return (
            False,
            generation,
            owner,
            {
                "accepted": False,
                "ownerGeneration": _telemetry_poll_generation,
                "leaseRemainingMs": remaining_ms,
            },
        )

    if generation is None:
        return True, None, None, None

    _telemetry_poll_generation = generation
    _telemetry_poll_owner = owner
    # Establish ownership during the synchronous handler. The deadline is
    # renewed after response serialization so slow hardware work cannot consume
    # the useful lease seen by the next request.
    _telemetry_poll_lease_deadline = time.ticks_add(
        now, TELEMETRY_POLL_OWNER_LEASE_MS
    )
    return (
        True,
        generation,
        owner,
        {"accepted": True, "ownerGeneration": generation},
    )


def _renew_telemetry_poll_owner(generation, owner):
    global _telemetry_poll_lease_deadline
    if (
        generation is None
        or generation != _telemetry_poll_generation
        or owner != _telemetry_poll_owner
    ):
        return
    _telemetry_poll_lease_deadline = time.ticks_add(
        time.ticks_ms(), TELEMETRY_POLL_OWNER_LEASE_MS
    )


def _invalidate_idle_telemetry():
    global _idle_hardware, _idle_hardware_ticks_ms, _idle_sample
    _idle_hardware = None
    _idle_hardware_ticks_ms = None
    _idle_sample = None


def _feed_watchdog_now():
    """Feed the service watchdog during synchronous project work."""
    if _service_watchdog is not None:
        _service_watchdog.feed()


def _disable_http_flash_logging():
    """Keep Phew request accounting out of the controller filesystem."""
    phew_logging.disable_logging_types(phew_logging.LOG_ALL)


def _stop_motors():
    global _motor_stop_failure, _motor_recovery_requested, _reset_pending
    first_error = None
    try:
        from XRPLib.encoded_motor import EncodedMotor

        for index in (1, 2):
            try:
                EncodedMotor.get_default_encoded_motor(index=index).set_effort(0.0)
            except Exception as exc:
                if first_error is None:
                    first_error = exc
    except Exception as exc:
        first_error = exc
    if first_error is not None and _motor_stop_failure is None:
        _motor_stop_failure = first_error
        # This function also runs on core 1. Publish a recovery request here;
        # only the service core may schedule an asyncio reset task.
        _motor_recovery_requested = True
        _reset_pending = True
        _set_state("error", "Motor stop could not be confirmed; restarting the XRP")
        _record_runtime_fault("hardware.motor_stop_failed", first_error, _diagnostic_context("stop_motors", phase="motor_zero"))
    return _motor_stop_failure is None


def _ensure_dir(path):
    try:
        os.mkdir(path)
    except OSError:
        pass


def _make_parent_dirs(root, relative_path):
    parts = relative_path.split("/")[:-1]
    current = root
    for part in parts:
        current += "/" + part
        _ensure_dir(current)


class RamProjectBlockDevice:
    """Bytearray storage implementing MicroPython's extended block protocol."""

    def __init__(self, byte_count):
        if byte_count <= 0 or byte_count % RAM_PROJECT_BLOCK_BYTES:
            raise ValueError("RAM project volume size must use complete blocks")
        self.block_size = RAM_PROJECT_BLOCK_BYTES
        self.data = bytearray(byte_count)

    def readblocks(self, block_num, buffer, offset=0):
        address = block_num * self.block_size + offset
        end = address + len(buffer)
        if address < 0 or end > len(self.data):
            return -5
        _copy_ram_block(self.data, address, buffer)
        return 0

    def writeblocks(self, block_num, buffer, offset=None):
        if offset is None:
            offset = 0
        address = block_num * self.block_size + offset
        end = address + len(buffer)
        if address < 0 or end > len(self.data):
            return -5
        self.data[address:end] = buffer
        return 0

    def ioctl(self, operation, argument):
        if operation in (1, 2, 3):
            return 0
        if operation == 4:
            return len(self.data) // self.block_size
        if operation == 5:
            return self.block_size
        if operation == 6:
            address = argument * self.block_size
            end = address + self.block_size
            if address < 0 or end > len(self.data):
                return -5
            self.data[address:end] = bytes(self.block_size)
            return 0
        return None


class RamProjectFilesystem:
    """Serve prepared Python imports from immutable bytes on the mounted volume."""

    def __init__(self, filesystem):
        self.filesystem = filesystem
        self.sources = None

    def __getattr__(self, name):
        return getattr(self.filesystem, name)

    def retain_sources(self, files):
        self.sources = {path.lower(): source.encode("utf-8") for path, source in files.items()
                        if path.lower().endswith(".py")}

    def open(self, path, mode):
        if mode == "rb" and isinstance(path, str) and path.lower().endswith(".py"):
            if self.sources is not None:
                key = path if path.startswith("/") else self.filesystem.getcwd().rstrip("/") + "/" + path
                data = self.sources.get(key.lstrip("/").lower())
                if data is not None:
                    return io.BytesIO(data)
            with self.filesystem.open(path, mode) as source:
                return io.BytesIO(source.read())
        handle = self.filesystem.open(path, mode)
        if mode not in ("r", "rt", "rb"):
            # FAT also accepts short names and case aliases. After a write,
            # read future imports from the filesystem where the edit occurred.
            self.sources = None
        return handle

    def rename(self, old, new):
        self.filesystem.rename(old, new)
        self.sources = None

    def remove(self, path):
        self.filesystem.remove(path)
        self.sources = None

    def rmdir(self, path):
        self.filesystem.rmdir(path)
        self.sources = None


def _ram_project_directory_count(project):
    directories = set()
    for path in project["files"]:
        parts = path.split("/")[:-1]
        current = ""
        for part in parts:
            current = part if not current else current + "/" + part
            directories.add(current)
    return len(directories)


def _ram_project_capacity(project):
    """Size one FAT volume for project text, entries, and filesystem metadata."""
    entry_count = len(project["files"]) + _ram_project_directory_count(project)
    required = (
        project["bytes"]
        + RAM_PROJECT_BASE_OVERHEAD_BYTES
        + entry_count * RAM_PROJECT_ENTRY_OVERHEAD_BYTES
    )
    required = max(required, RAM_PROJECT_MIN_VOLUME_BYTES)
    allocation_unit = 8 * RAM_PROJECT_BLOCK_BYTES
    capacity = (
        (required + allocation_unit - 1) // allocation_unit
    ) * allocation_unit
    if capacity > RAM_PROJECT_MAX_VOLUME_BYTES:
        raise ProtocolError(
            "project_too_large",
            "project needs a RAM volume larger than {} bytes".format(
                RAM_PROJECT_MAX_VOLUME_BYTES
            ),
        )
    return capacity


def _vfs_module():
    """Load the MicroPython VFS module only when a RAM project is prepared."""
    try:
        import vfs

        return vfs
    except ImportError:
        # Older MicroPython builds expose VfsFat and mount through ``os``.
        return os


def _ensure_ram_project_mounts():
    """Create the two persistent mountpoint entries before core 1 starts."""
    for slot in SLOTS:
        _ensure_dir(RAM_PROJECT_MOUNTS[slot])


def _initialize_project_worker(watchdog):
    """Establish RAM-project mountpoints, then start persistent core 1."""
    _ensure_ram_project_mounts()
    watchdog.feed()
    _start_project_worker(watchdog)


def _discard_ram_project_volume(slot, vfs_module=None):
    global _ram_project_volumes
    if _ram_project_volumes.get(slot) is None:
        return
    if vfs_module is None:
        vfs_module = _vfs_module()
    try:
        vfs_module.umount(RAM_PROJECT_MOUNTS[slot])
    except OSError:
        pass
    _ram_project_volumes[slot] = None
    gc.collect()


def _write_ram_project_files(root, project):
    for path, content in project["files"].items():
        _feed_watchdog_now()
        _make_parent_dirs(root, path)
        with open(root + "/" + path, "w") as handle:
            handle.write(content)
        _feed_watchdog_now()


def _ram_project_manifest(project):
    manifest = {
        "name": project["name"],
        "entrypoint": project["entrypoint"],
        "files": sorted(project["files"].keys()),
        "bytes": project["bytes"],
        "revision": project_revision(project),
        "lifetime": "boot",
    }
    if "world.json" in project["files"]:
        manifest["worldJson"] = project["files"]["world.json"]
    return manifest


def _prepare_ram_project(project):
    """Build the inactive RAM volume, then publish it as one atomic project."""
    global _active_ram_slot, _active_ram_manifest, _ram_project_volumes
    global _command_phase, _command_source_path
    _command_phase = "prepare_volume"
    _command_source_path = None
    previous_active = _active_ram_slot
    inactive = "b" if previous_active == "a" else "a"
    mount_path = RAM_PROJECT_MOUNTS[inactive]
    capacity = _ram_project_capacity(project)
    vfs_module = _vfs_module()
    _discard_ram_project_volume(inactive, vfs_module=vfs_module)
    try:
        block_device = RamProjectBlockDevice(capacity)
    except MemoryError:
        raise ProtocolError(
            "project_too_large",
            "not enough controller RAM for the prepared project",
        )

    mounted = False
    try:
        _feed_watchdog_now()
        vfs_module.VfsFat.mkfs(block_device)
        filesystem = RamProjectFilesystem(vfs_module.VfsFat(block_device))
        vfs_module.mount(filesystem, mount_path)
        mounted = True
        _write_ram_project_files(mount_path, project)
        filesystem.retain_sources(project["files"])
        manifest = _ram_project_manifest(project)
        _feed_watchdog_now()
    except Exception:
        if mounted:
            try:
                vfs_module.umount(mount_path)
            except OSError:
                pass
        gc.collect()
        raise

    _ram_project_volumes[inactive] = {
        "blockDevice": block_device,
        "filesystem": filesystem,
        "capacityBytes": capacity,
    }
    _active_ram_slot = inactive
    _active_ram_manifest = manifest
    _discard_ram_project_volume(previous_active, vfs_module=vfs_module)
    return manifest


def _active_project_path():
    if _active_ram_slot in SLOTS and _active_ram_manifest is not None:
        return RAM_PROJECT_MOUNTS[_active_ram_slot]
    return None


def _read_manifest():
    """Return the project prepared during this controller boot, if any."""
    return _active_ram_manifest


MAX_COMPILER_TRACEBACK_BYTES = 4096


class _CompilerTraceback(io.IOBase):
    """Keep the recent source frames without retaining an unbounded traceback."""

    def __init__(self):
        self.data = bytearray()
        self.truncated = False

    def write(self, data):
        size = len(data)
        self.truncated = self.truncated or len(self.data) + size > MAX_COMPILER_TRACEBACK_BYTES
        self.data.extend(data[-MAX_COMPILER_TRACEBACK_BYTES:])
        self.data = self.data[-MAX_COMPILER_TRACEBACK_BYTES:]
        return size

    def getvalue(self):
        # A retained UTF-8 tail may begin inside a multibyte character.
        start = 0
        while start < len(self.data) and self.data[start] & 0xC0 == 0x80:
            start += 1
        text = self.data[start:].decode()
        return ("[Earlier traceback text omitted]\n" if self.truncated else "") + text


def _syntax_error_detail(exception, source_path=None):
    # MicroPython stores the compiler location in its traceback, not the
    # filename/lineno attributes provided by CPython's SyntaxError.
    try:
        output = _CompilerTraceback()
        sys.print_exception(exception, output)
        text = output.getvalue().strip()
        if text:
            if source_path and 'File "{}"'.format(source_path) not in text:
                # Retain a known compile input even when no source frame exists.
                text = '  File "{}"\n'.format(str(source_path)[:160]) + text
            return text
    except Exception:
        pass

    # Host tests and a runtime without traceback printing can still report
    # an explicitly supplied location. Missing positions remain missing.
    path = getattr(exception, "filename", None) or source_path
    line = getattr(exception, "lineno", None)
    frame = '  File "{}"'.format(str(path)[:160]) if path else ""
    if frame and type(line) is int and line > 0:
        frame += ", line {}".format(line)
    message = getattr(exception, "msg", None) or str(exception)
    summary = type(exception).__name__ + ": " + str(message)[:MAX_COMPILER_TRACEBACK_BYTES]
    return (frame + "\n" if frame else "") + summary


def _compile_project(project):
    global _command_phase, _command_source_path
    checked = 0
    for path, source in project["files"].items():
        if path.endswith(".py"):
            _command_phase = "compile"
            _command_source_path = path
            _feed_watchdog_now()
            code = compile(source, path, "exec")
            if path == project["entrypoint"]:
                project["entry_code"] = code
            checked += 1
            _feed_watchdog_now()
    return checked


def _diagnostic_context(operation=None, request_id=None, phase=None):
    return {
        "operation": operation,
        "requestId": request_id,
        "bootId": _boot_id,
        "runId": _run_id,
        "controlGeneration": _control_generation,
        "phase": phase if phase is not None else _command_phase,
        "sourcePath": _command_source_path,
        # RP2350 PSRAM heap scans take about 160 ms on the course controller.
        # Fault persistence may measure memory while idle; command diagnostics
        # must not delay Stop or block the program core's allocator.
        "freeBytes": None,
        "runtimeRelease": _runtime_identity().get("runtimeRelease", COURSE_RELEASE),
    }


def _record_runtime_fault(event, exc, context):
    """Preserve the failing operation and traceback before the next reset."""
    fault_id = record_fault(event, exc, context)
    try:
        prefix = "XRP runtime fault" + (" " + fault_id if fault_id else "")
        _append_log("stderr", prefix + " " + json.dumps(context))
        trace = io.StringIO()
        sys.print_exception(exc, trace)
        _append_log("stderr", trace.getvalue()[-8192:].strip())
    except Exception:
        try:
            _append_log("stderr", type(exc).__name__ + ": " + str(exc))
        except Exception:
            pass  # Fault reporting must not replace the original exception.
    return fault_id


def _http_runtime_fault(exc, request, phase):
    """Correlate route failures without collecting queries, headers or bodies."""
    operation = "http"
    request_id = None
    if request is not None:
        operation = "{} {}".format(request.method, request.path)
        body = getattr(request, "data", None)
        if isinstance(body, dict):
            try:
                request_id = validate_request_id(body.get("requestId"))
            except ProtocolError:
                pass
    context = _diagnostic_context(operation, request_id, phase)
    context["sourcePath"] = None
    return _record_runtime_fault("http.exception", exc, context)


def _initialize_optional_imu(retry=False):
    global _reported_imu_error
    from ucsb_xrp._hardware import get_course_imu, course_imu_error

    imu = get_course_imu(retry=retry)
    error = course_imu_error()
    if error is not None and error is not _reported_imu_error:
        _reported_imu_error = error
        _record_runtime_fault("hardware.imu_unavailable", error, _diagnostic_context("initialize_imu", phase="hardware"))
        _append_log("system", "IMU measurements are unavailable; other robot functions remain available. Reset retries the IMU.")
    elif error is None:
        _reported_imu_error = None
    return imu


def _project_module_names(manifest):
    names = []
    entrypoint = manifest["entrypoint"]
    for path in manifest["files"]:
        if path == entrypoint or not path.endswith(".py"):
            continue
        module_name = path[:-3].replace("/", ".")
        if module_name.endswith(".__init__"):
            module_name = module_name[: -len(".__init__")]
        if module_name and module_name not in names:
            names.append(module_name)
    return names


def _clear_project_modules(manifest):
    """Discard imports owned by the previous project before another run.

    The HTTP service and student program use separate RP2350 cores. Project
    imports therefore happen only on the student core, while this cleanup runs
    before that core starts. Keeping the manifest in memory also prevents the
    service core from reading the flash filesystem while those imports occur.
    """
    global _last_project_module_names
    current_names = _project_module_names(manifest)
    names = list(_last_project_module_names)
    for module_name in current_names:
        if module_name not in names:
            names.append(module_name)
    # Remove children first so a package cannot retain an old child attribute.
    names.sort(key=lambda value: value.count("."), reverse=True)
    for module_name in names:
        try:
            del sys.modules[module_name]
        except KeyError:
            pass
    _last_project_module_names = current_names


def _project_runner(slot_path, entrypoint, entry_code, run_id):
    global _thread_active, _lease_deadline, _stop_acknowledged_run_id
    previous_cwd = os.getcwd()
    stdout = LineLogWriter("stdout", _append_log)
    previous_print = builtins.print
    inserted_path = False
    outcome_state = "ready"
    outcome_detail = "Program completed"
    managed_start = None
    try:
        os.chdir(slot_path)
        if not sys.path or sys.path[0] != slot_path:
            sys.path.insert(0, slot_path)
            inserted_path = True
        from ucsb_xrp.robot import _set_managed_start
        from ucsb_xrp._run_control import ProgramStopped, clear_stop

        managed_start = _set_managed_start
        managed_start(True)
        # MicroPython does not expose ``sys.stdout``. Replacing the built-in
        # print function captures output from imported project modules as well
        # as main.py, then the finally block restores it for the service.
        builtins.print = stdout.print
        globals_value = {
            "__name__": "__main__",
            "__file__": entrypoint,
            "print": stdout.print,
        }
        exec(entry_code, globals_value, globals_value)
    except ProgramStopped:
        # Acknowledge the cooperative signal before motor and interpreter
        # cleanup. The service can then distinguish slow cleanup from a
        # program that never observed the request.
        _stop_acknowledged_run_id = run_id
        outcome_state = "ready"
        outcome_detail = "Program stopped"
    except BaseException as exc:
        record_fault("program.exception", exc, _diagnostic_context("run", phase="program"))
        buffer = io.StringIO()
        try:
            sys.print_exception(exc, buffer)
            detail = buffer.getvalue().strip()
        except Exception:
            detail = type(exc).__name__ + ": " + str(exc)
        _append_log("stderr", detail)
        outcome_state = "error"
        outcome_detail = "Program stopped after an exception"
    finally:
        builtins.print = previous_print
        if managed_start is not None:
            managed_start(False)
        try:
            clear_stop()
        except Exception:
            pass
        motors_stopped = _stop_motors()
        stdout.flush()
        if inserted_path:
            try:
                sys.path.remove(slot_path)
            except ValueError:
                pass
        os.chdir(previous_cwd)
        _lease_deadline = None
        _finish_grid_records(run_id)
        _thread_active = False
        if run_id == _run_id and motors_stopped is not False and not _reset_pending:
            _set_state(outcome_state, outcome_detail)


def _project_worker_step():
    """Run one queued project and return whether work was available."""
    global _project_job
    job = _project_job
    if job is None:
        return False
    _project_job = None
    _project_runner(*job)
    return True


def _project_worker():
    """Keep core 1 alive with a cooperative sleep between project runs.

    The execution lock defines the cleanup/activation boundary. A nonblocking
    wake check avoids native mutex spinning while idle and lets the firmware's
    sleep safepoints acknowledge collection on the service core.
    """
    global _project_worker_ready, _project_worker_started
    global _thread_active, _lease_deadline, _project_job
    wake_lock = _project_wake_lock
    execution_lock = _project_execution_lock
    if wake_lock is None or execution_lock is None:
        raise RuntimeError("Project worker locks are unavailable")
    _project_worker_ready = True
    try:
        while True:
            while not wake_lock.acquire(False):
                if _project_worker_shutdown:
                    return
                time.sleep_ms(PROJECT_WORKER_IDLE_MS)
            if _project_worker_shutdown:
                break
            execution_lock.acquire()
            try:
                try:
                    _project_worker_step()
                except BaseException as exc:
                    # A cleanup failure must not destroy the only core-1
                    # worker. Keep the service responsive, stop the motors,
                    # and report the failure before accepting another run.
                    _project_job = None
                    _thread_active = True
                    try:
                        motors_stopped = _stop_motors()
                        detail = "Project worker recovered from {}: {}".format(
                            type(exc).__name__, str(exc)
                        )
                        _record_runtime_fault("worker.exception", exc, _diagnostic_context("run", phase="worker_cleanup"))
                        if motors_stopped is not False and not _reset_pending:
                            _set_state("error", detail)
                    finally:
                        _lease_deadline = None
                        _thread_active = False
            finally:
                # _thread_active becomes false near the end of project
                # cleanup. This lock remains held until the worker has fully
                # returned, so the service core cannot activate a new project
                # or start the next run during those final instructions.
                execution_lock.release()
            if _project_worker_shutdown:
                break
    finally:
        _project_worker_ready = False
        _project_worker_started = False


def _start_project_worker(watchdog):
    """Start core 1 once during service startup and verify that it is idle."""
    global _project_worker_started, _project_worker_shutdown
    global _project_wake_lock, _project_execution_lock
    if _reset_pending or _project_worker_recovery_required:
        raise RuntimeError("Project worker recovery requires an XRP restart")
    if _project_worker_started:
        return
    _project_worker_shutdown = False
    wake_lock = _thread.allocate_lock()
    wake_lock.acquire()
    _project_wake_lock = wake_lock
    _project_execution_lock = _thread.allocate_lock()
    deadline = time.ticks_add(time.ticks_ms(), PROJECT_WORKER_START_TIMEOUT_MS)
    previous_stack_size = _thread.stack_size(PROJECT_WORKER_STACK_BYTES)
    try:
        while True:
            try:
                _thread.start_new_thread(_project_worker, ())
                _project_worker_started = True
                break
            except OSError:
                # Core 1 can remain natively occupied for a few instructions after
                # its Python worker clears the ready flag. Retry against the actual
                # core-availability signal instead of imposing a fixed delay.
                watchdog.feed()
                if time.ticks_diff(deadline, time.ticks_ms()) <= 0:
                    raise RuntimeError("Project worker core did not become available")
                time.sleep_ms(1)
        while not _project_worker_ready:
            watchdog.feed()
            if time.ticks_diff(deadline, time.ticks_ms()) <= 0:
                raise RuntimeError("Project worker did not start")
            time.sleep_ms(PROJECT_WORKER_IDLE_MS)
    except BaseException:
        # A launched core may enter Python after this deadline. Keep its locks
        # and started flag until the worker itself exits; only reset can make
        # the native core safe to reuse after this failed handshake.
        _latch_project_worker_recovery()
        raise
    finally:
        _thread.stack_size(previous_stack_size)


def _latch_project_worker_recovery():
    global _project_worker_recovery_required, _reset_pending
    global _project_job, _lease_deadline
    _project_worker_recovery_required = True
    _reset_pending = True
    _project_job = None
    _lease_deadline = None
    _begin_project_worker_shutdown()


def _recover_project_worker_startup(exc):
    _latch_project_worker_recovery()
    try:
        _stop_motors()
        detail = "Project worker could not start: {}: {}; restarting the XRP".format(
            type(exc).__name__, str(exc)
        )
        _record_runtime_fault(
            "worker.startup_failed", exc,
            _diagnostic_context("run", phase="worker_startup"),
        )
        _set_state("error", detail)
    finally:
        # Low-memory diagnostics must not suppress the independent recovery.
        _schedule_reset(0)


def _begin_project_worker_shutdown():
    """Ask core 1 to exit before reset or a USB raw-REPL session."""
    global _project_worker_shutdown, _launch_pending, _project_job
    _project_worker_shutdown = True
    _launch_pending = False
    if _project_job is not None and not _thread_active:
        _project_job = None
    if _thread_active:
        try:
            from ucsb_xrp._run_control import request_stop

            request_stop()
        except Exception:
            pass
    elif _project_wake_lock is not None:
        # Wake a successfully launched but not-yet-ready core as well. It
        # captures this lock on entry and must observe shutdown before a job.
        try:
            _project_wake_lock.release()
        except (AttributeError, RuntimeError):
            pass


def prepare_for_repl(timeout_ms=300):
    """Retire core 1 so Web Serial can enter raw REPL reliably."""
    _begin_project_worker_shutdown()
    deadline = time.ticks_add(time.ticks_ms(), timeout_ms)
    while (
        _project_worker_ready
        and time.ticks_diff(deadline, time.ticks_ms()) > 0
    ):
        time.sleep_ms(PROJECT_WORKER_IDLE_MS)


async def _launch_project_after_response(slot_path, entrypoint, entry_code, run_id):
    """Dispatch work to core 1 after the small run response has left core 0.

    RP2350 MicroPython shares one interpreter and heap across both cores.
    Starting project execution while the HTTP handler is still allocating its
    response can make an allocator lockup unrecoverable. The browser treats
    ``loading`` as an active run state, so this short deferred dispatch is
    visible without adding another student-facing step.
    """
    global _launch_pending, _thread_active, _lease_deadline, _project_job
    import uasyncio

    await uasyncio.sleep_ms(LAUNCH_AFTER_RESPONSE_MS)
    if _reset_pending or not _launch_pending or run_id != _run_id:
        return
    if not _project_worker_ready:
        try:
            _start_project_worker(_service_watchdog)
        except Exception as exc:
            _recover_project_worker_startup(exc)
            return
    _launch_pending = False
    _thread_active = True
    # The first telemetry poll is sent only after the browser's startup quiet
    # interval. Give that exchange time to arrive even when core 1 is importing
    # project code. Later telemetry polls renew the shorter normal lease; the
    # hardware watchdog remains the faster recovery for an interpreter lock.
    _extend_run_lease(STARTUP_LEASE_MS)
    _renew_control(STARTUP_LEASE_MS)
    _set_state("running", "Running " + entrypoint)
    if _project_job is not None:
        _thread_active = False
        _lease_deadline = None
        detail = "Project worker is unavailable"
        _append_log("stderr", detail)
        _set_state("error", detail)
        return
    _project_job = (
        slot_path,
        entrypoint,
        entry_code,
        run_id,
    )
    _project_wake_lock.release()


async def _reset_after_response(delay_ms):
    import uasyncio

    await uasyncio.sleep_ms(delay_ms)
    _begin_project_worker_shutdown()
    deadline = time.ticks_add(time.ticks_ms(), 300)
    while (
        (
            _project_worker_ready
            or (_project_worker_recovery_required and _project_worker_started)
        )
        and time.ticks_diff(deadline, time.ticks_ms()) > 0
    ):
        await uasyncio.sleep_ms(PROJECT_WORKER_IDLE_MS)
    # Retain fault evidence only after the program core has retired. Never
    # delay recovery waiting for the execution lock of an unresponsive core.
    execution_lock = _project_execution_lock
    if (
        not _project_worker_started
        and not _project_worker_ready
        and not _project_worker_recovery_required
        and not _execution_active()
    ):
        acquired = execution_lock is None or execution_lock.acquire(False)
        if acquired:
            try:
                flush_pending()
            finally:
                if execution_lock is not None:
                    execution_lock.release()
    machine.reset()


def _schedule_reset(delay_ms=220):
    # Hardware Timer callbacks run in interrupt context, where importing and
    # reset setup are unreliable. An event-loop task lets the HTTP response
    # leave first, then resets in ordinary MicroPython execution context.
    global _reset_pending, _reset_task_scheduled, _motor_recovery_requested
    _reset_pending = True
    _motor_recovery_requested = False
    if _reset_task_scheduled:
        return
    _reset_task_scheduled = True
    server.loop.create_task(_reset_after_response(delay_ms))


async def _reset_if_program_does_not_stop(run_id):
    """Keep Wi-Fi active for normal course programs; reset only as fallback."""
    import uasyncio

    await uasyncio.sleep_ms(STOP_GRACE_MS)
    if (
        _thread_active
        and run_id == _run_id
        and _stop_acknowledged_run_id != run_id
    ):
        record_fault("program.stop_timeout", RuntimeError("Program did not acknowledge Stop"), _diagnostic_context("stop", phase="cooperative_stop"))
        _set_state("error", "Program did not stop; restarting target service")
        _schedule_reset()


def _clear_course_run_state(detail="Program state reset"):
    """Return the course runtime to its idle state without rebooting Wi-Fi."""
    global _sample_seq, _sample_epoch_start_ms, _last_sample
    global _stop_acknowledged_run_id, _grid_records
    _grid_records = None
    if _stop_motors() is False:
        _schedule_reset(0)
        return False
    _initialize_optional_imu(retry=True)
    from ucsb_xrp._telemetry import clear_state
    from ucsb_xrp._run_control import clear_stop
    from ucsb_xrp.live import clear as clear_runtime

    clear_state()
    clear_stop()
    clear_runtime()
    _sample_seq = 0
    _sample_epoch_start_ms = time.ticks_diff(time.ticks_ms(), _boot_ms)
    _last_sample = None
    _invalidate_idle_telemetry()
    _stop_acknowledged_run_id = None
    _set_state("ready", detail)
    return True


async def _reset_course_run_after_response(run_id):
    """Stop the current program, then reset only its course-visible state."""
    import uasyncio

    await uasyncio.sleep_ms(LAUNCH_AFTER_RESPONSE_MS)
    if run_id != _run_id or _reset_pending:
        return
    if _thread_active and run_id == _run_id:
        from ucsb_xrp._run_control import request_stop

        request_stop()
        deadline = time.ticks_add(time.ticks_ms(), STOP_GRACE_MS)
        while (
            _thread_active
            and run_id == _run_id
            and time.ticks_diff(deadline, time.ticks_ms()) > 0
        ):
            await uasyncio.sleep_ms(PROJECT_WORKER_IDLE_MS)
    if _thread_active and run_id == _run_id:
        # Student code that never yields cannot be recovered safely from the
        # service core. A controller restart remains the exceptional fallback.
        _set_state("error", "Program did not stop; restarting target service")
        _schedule_reset()
        return
    if run_id != _run_id or _reset_pending:
        return
    execution_lock = _project_execution_lock
    if execution_lock is not None:
        execution_lock.acquire()
    try:
        if run_id == _run_id and not _execution_active() and not _reset_pending:
            _clear_course_run_state()
    finally:
        if execution_lock is not None:
            execution_lock.release()


async def _request_stop_after_response(run_id):
    """Signal core 1 only after the Stop response has left the service core."""
    import uasyncio

    await uasyncio.sleep_ms(LAUNCH_AFTER_RESPONSE_MS)
    if (
        not _thread_active
        or run_id != _run_id
        or _stop_acknowledged_run_id == run_id
    ):
        return
    from ucsb_xrp._run_control import request_stop

    request_stop()
    server.loop.create_task(_reset_if_program_does_not_stop(run_id))


def _read_hardware():
    global _last_hardware
    values = {
        "leftEncoderCount": 0,
        "rightEncoderCount": 0,
        "rangeMm": None,
        "buttonPressed": False,
        "accelerationMg": None,
        "angularRateMdps": None,
        "temperatureC": None,
        "batteryV": None,
        "sensorError": None,
    }
    try:
        from XRPLib.board import Board
        from XRPLib.encoded_motor import EncodedMotor
        from ucsb_xrp._hardware import get_course_imu, get_course_rangefinder, read_imu_diagnostics

        values["leftEncoderCount"] = int(
            EncodedMotor.get_default_encoded_motor(index=1).get_position_counts()
        )
        values["rightEncoderCount"] = int(
            EncodedMotor.get_default_encoded_motor(index=2).get_position_counts()
        )
        values["rangeMm"] = get_course_rangefinder().read()[2]
        board = Board.get_default_board()
        values["buttonPressed"] = bool(board.is_button_pressed())
        values["batteryV"] = float(board.get_battery_voltage())
        imu = get_course_imu()
        if imu is not None:
            acceleration, angular_rate, temperature = read_imu_diagnostics(imu)
            values["accelerationMg"] = acceleration
            values["angularRateMdps"] = angular_rate
            values["temperatureC"] = temperature
        else:
            values["sensorError"] = "IMU unavailable; Reset retries initialization"
    except Exception as exc:
        values["sensorError"] = type(exc).__name__ + ": " + str(exc)
    _last_hardware = values
    return values


def _normalize_range_mm(raw_range_cm):
    """Convert one XRPLib range reading, rejecting its timeout sentinel."""
    if isinstance(raw_range_cm, bool) or not isinstance(raw_range_cm, (int, float)):
        return None
    range_cm = float(raw_range_cm)
    if not math.isfinite(range_cm) or range_cm <= 0 or range_cm > 400:
        return None
    return range_cm * 10.0


def _empty_hardware():
    return {
        "leftEncoderCount": 0,
        "rightEncoderCount": 0,
        "rangeMm": None,
        "buttonPressed": False,
        "accelerationMg": None,
        "angularRateMdps": None,
        "temperatureC": None,
        "batteryV": None,
        "sensorError": None,
    }


def _sample_plot_values(pose):
    values = None if pose is None else pose.get("plotValues")
    if values is None:
        return None
    return [
        {"name": name, "label": label, "unit": unit, "value": value}
        for name, label, unit, value in values
    ]


def _sample_value(pose, hardware, sequence, time_ms, left_speed, right_speed):
    """Build one wire sample without reading any device."""
    pose_available = pose is not None and pose.get("poseAvailable", True)
    diagnostics = None if pose is None else pose.get("diagnostics")
    if diagnostics is None:
        diagnostics = _compact_telemetry_shared(hardware)
    left_count = (
        hardware["leftEncoderCount"]
        if pose is None or pose.get("leftEncoderCount") is None
        else pose["leftEncoderCount"]
    )
    right_count = (
        hardware["rightEncoderCount"]
        if pose is None or pose.get("rightEncoderCount") is None
        else pose["rightEncoderCount"]
    )
    return {
        "tMs": time_ms,
        "seq": sequence,
        "source": "physical",
        "poseAvailable": pose_available,
        "xMm": 0.0 if pose is None else pose["xMm"],
        "yMm": 0.0 if pose is None else pose["yMm"],
        "headingRad": 0.0 if pose is None else pose["headingRad"],
        "estimatedPoseAvailable": pose_available,
        "estimatedXmm": pose["xMm"] if pose_available else None,
        "estimatedYmm": pose["yMm"] if pose_available else None,
        "estimatedHeadingRad": pose["headingRad"] if pose_available else None,
        "groundTruthPoseAvailable": False,
        "groundTruthXmm": None,
        "groundTruthYmm": None,
        "groundTruthHeadingRad": None,
        "requestedForwardSpeedMmS": (
            None if pose is None else pose.get("requestedForwardSpeedMmS")
        ),
        "requestedSteeringRateRadS": (
            None if pose is None else pose.get("requestedSteeringRateRadS")
        ),
        "targetLeftWheelSpeedMmS": (
            None if pose is None else pose.get("targetLeftWheelSpeedMmS")
        ),
        "targetRightWheelSpeedMmS": (
            None if pose is None else pose.get("targetRightWheelSpeedMmS")
        ),
        "leftEffort": (
            hardware.get("leftEffort", 0.0)
            if pose is None
            else pose["leftEffort"]
        ),
        "rightEffort": (
            hardware.get("rightEffort", 0.0)
            if pose is None
            else pose["rightEffort"]
        ),
        "leftWheelSpeedMmS": left_speed,
        "rightWheelSpeedMmS": right_speed,
        "leftWheelDistanceMm": (
            None if pose is None else pose.get("leftWheelDistanceMm")
        ),
        "rightWheelDistanceMm": (
            None if pose is None else pose.get("rightWheelDistanceMm")
        ),
        "leftEncoderCount": left_count,
        "rightEncoderCount": right_count,
        "collision": False,
        "rangeMm": (
            hardware["rangeMm"]
            if pose is None
            else pose["rangeMm"]
        ),
        "buttonPressed": (
            hardware["buttonPressed"]
            if pose is None
            else pose["buttonPressed"]
        ),
        "accelerationMg": diagnostics[0],
        "angularRateMdps": diagnostics[1],
        "temperatureC": diagnostics[2],
        "batteryV": diagnostics[3],
        "sensorError": diagnostics[4],
        "plotValues": _sample_plot_values(pose),
        "timingValues": None if pose is None else pose.get("timing"),
        "localizationValues": None if pose is None else pose.get("localization"),
    }


def _course_sample_identity(pose):
    """Resolve one retained publication's stable wire sequence and time."""
    return _publication_identity(pose.get("sampleSeq"), pose.get("sampleTimeMs"))


def _publication_identity(sequence, elapsed_ms):
    global _sample_seq
    if not isinstance(sequence, int) or sequence <= 0:
        _sample_seq += 1
        sequence = _sample_seq
    elif sequence > _sample_seq:
        _sample_seq = sequence
    if not isinstance(elapsed_ms, int) or elapsed_ms < 0:
        time_ms = time.ticks_diff(time.ticks_ms(), _boot_ms)
    else:
        time_ms = _sample_epoch_start_ms + elapsed_ms
    return sequence, time_ms


def _course_sample(pose, hardware):
    """Translate one retained Robot.step publication without device I/O."""
    sequence, time_ms = _course_sample_identity(pose)
    return _sample_value(
        pose,
        hardware,
        sequence,
        time_ms,
        pose["leftWheelSpeedMmS"],
        pose["rightWheelSpeedMmS"],
    )


def _idle_hardware_snapshot():
    """Return one stationary peripheral read for the whole idle cadence."""
    global _idle_hardware, _idle_hardware_ticks_ms, _idle_sample
    now = time.ticks_ms()
    if _idle_hardware is not None and _idle_hardware_ticks_ms is not None:
        age_ms = time.ticks_diff(now, _idle_hardware_ticks_ms)
        if 0 <= age_ms < IDLE_TELEMETRY_CADENCE_MS:
            return _idle_hardware, _idle_hardware_ticks_ms

    hardware = _read_hardware()
    sampled_at_ms = time.ticks_ms()
    _idle_hardware = hardware
    _idle_hardware_ticks_ms = sampled_at_ms
    _idle_sample = None
    return hardware, sampled_at_ms


def _hardware_sample():
    global _sample_seq, _last_sample, _idle_sample
    if not _thread_active:
        hardware, sampled_at_ms = _idle_hardware_snapshot()
        if _idle_sample is not None:
            return _idle_sample
        try:
            from ucsb_xrp._telemetry import state_snapshot

            pose = state_snapshot()
        except Exception:
            pose = None

        left_count = hardware["leftEncoderCount"]
        right_count = hardware["rightEncoderCount"]
        left_speed = 0.0
        right_speed = 0.0
        if _last_sample is not None:
            dt_ms = time.ticks_diff(sampled_at_ms, _last_sample[0])
            if dt_ms > 0:
                millimeters_per_count = math.pi * 60.0 / 585.0
                left_speed = (
                    (left_count - _last_sample[1])
                    * millimeters_per_count
                    * 1000.0
                    / dt_ms
                )
                right_speed = (
                    (right_count - _last_sample[2])
                    * millimeters_per_count
                    * 1000.0
                    / dt_ms
                )
        _last_sample = (sampled_at_ms, left_count, right_count)
        _sample_seq += 1
        _idle_sample = _sample_value(
            pose,
            hardware,
            _sample_seq,
            time.ticks_diff(sampled_at_ms, _boot_ms),
            left_speed,
            right_speed,
        )
        # Idle rows combine a fresh hardware view with the final odometry pose;
        # they are not another acquisition of the completed course state.
        _idle_sample["timingValues"] = None
        localization = _idle_sample.get("localizationValues")
        if localization is not None:
            # A stopped-state refresh is not another external observation.
            _idle_sample["localizationValues"] = tuple(localization[:5]) + (None, None, None)
        for key in (
            "leftEncoderCount", "rightEncoderCount", "rangeMm", "buttonPressed",
            "accelerationMg", "angularRateMdps", "temperatureC", "batteryV", "sensorError",
        ):
            _idle_sample[key] = hardware.get(key)
        _idle_sample["leftEffort"] = hardware.get("leftEffort", 0.0)
        _idle_sample["rightEffort"] = hardware.get("rightEffort", 0.0)
        for key in (
            "requestedForwardSpeedMmS", "requestedSteeringRateRadS",
            "targetLeftWheelSpeedMmS", "targetRightWheelSpeedMmS",
        ):
            _idle_sample[key] = None
        return _idle_sample

    try:
        from ucsb_xrp._telemetry import state_snapshot

        pose = state_snapshot()
    except Exception:
        pose = None
    try:
        from ucsb_xrp._telemetry import hardware_snapshot

        mirrored_hardware = hardware_snapshot()
    except (ImportError, AttributeError):
        mirrored_hardware = None

    # XRPLib's I2C and encoder drivers are not safe for concurrent access from
    # both RP2350 cores. While a student program is active, use its published
    # course state and the latest stationary peripheral sample.
    hardware = mirrored_hardware or _last_hardware or _empty_hardware()
    if pose is not None:
        return _course_sample(pose, hardware)
    return _sample_value(None, hardware, 0, 0, 0.0, 0.0)


def _buffered_course_page(after_sample_seq, maximum=None):
    """Read retained publications and their shared hardware snapshot."""
    try:
        from ucsb_xrp._telemetry import buffered_state_snapshots

        try:
            from ucsb_xrp._telemetry import buffered_state_snapshot_page
        except ImportError:
            buffered_state_snapshot_page = None
        if maximum is not None and buffered_state_snapshot_page is not None:
            snapshots, more = buffered_state_snapshot_page(after_sample_seq, maximum)
        else:
            snapshots = buffered_state_snapshots(after_sample_seq)
            more = maximum is not None and len(snapshots) > maximum
            if more:
                snapshots = snapshots[:maximum]
    except (ImportError, AttributeError):
        # A service installed beside an older course package still exposes the
        # legacy single-sample response instead of failing the endpoint.
        snapshots = ()
        more = False
    descriptors = set()
    plot_bytes = 0
    for index, snapshot in enumerate(snapshots):
        plots = snapshot.get("plotValues") or ()
        if not plots:
            continue
        # Count each descriptor once per page without constructing a temporary
        # set and set difference for every retained sample. Numeric pairs keep
        # the same conservative fixed allowance; values are finite.
        added = len(plots) * 40
        for item in plots:
            key = (item[0], item[1], item[2])
            if key not in descriptors:
                descriptors.add(key)
                added += len(json.dumps({"name": key[0], "label": key[1], "unit": key[2]}).encode("utf-8"))
        if index and plot_bytes + added > SAMPLE_PLOT_PAGE_BYTES:
            snapshots = snapshots[:index]
            more = True
            break
        plot_bytes += added
    try:
        from ucsb_xrp._telemetry import hardware_snapshot

        mirrored_hardware = hardware_snapshot()
    except (ImportError, AttributeError):
        mirrored_hardware = None
    if not snapshots:
        return (), None, more
    # Retained publications already carry their acquisition provenance. Do not
    # read live peripherals while draining history after the worker stops.
    hardware = mirrored_hardware or _last_hardware or _empty_hardware()
    return snapshots, hardware, more


def _buffered_course_samples(after_sample_seq, maximum=None):
    """Expand one ordered page for the legacy object wire format."""
    snapshots, hardware, more = _buffered_course_page(after_sample_seq, maximum)
    return [_course_sample(snapshot, hardware) for snapshot in snapshots], more


def _plan_packed_course_page(frames):
    """Budget and encode plot descriptions once per schema in this page."""
    descriptors, encoded = [], []
    by_identity, plans = {}, {}
    plot_bytes = 0
    for row_index, frame in enumerate(frames):
        plots = frame[-3]  # Both saved layouts end with plots, timing, diagnostics.
        if plots is None:
            encoded.append(None)
            continue
        schema = getattr(plots, "schema", None)
        if schema is None:
            # Older saved plot tuples remain supported; current live values
            # expose shared schema/value tuples without expanding each record.
            schema = tuple((item[0], item[1], item[2]) for item in plots)
            values = tuple(item[3] for item in plots)
        else:
            values = plots.values
        indices = plans.get(schema)
        new_schema = indices is None
        added = len(values) * 40
        if new_schema:
            new_descriptors = []
            indices, pending = [], {}
            for key in schema:
                index = by_identity.get(key)
                if index is None:
                    index = pending.get(key)
                    if index is None:
                        index = len(descriptors) + len(new_descriptors)
                        pending[key] = index
                        descriptor = {"name": key[0], "label": key[1], "unit": key[2]}
                        new_descriptors.append(descriptor)
                        added += len(json.dumps(descriptor).encode("utf-8"))
                indices.append(index)
        if row_index and plot_bytes + added > SAMPLE_PLOT_PAGE_BYTES:
            return frames[:row_index], True, descriptors, encoded
        plot_bytes += added
        if new_schema:
            # Only accepted rows contribute descriptions and their indices.
            by_identity.update(pending)
            descriptors.extend(new_descriptors)
            plans[schema] = indices
        row = []
        for index in range(len(values)):
            row.append((indices[index], values[index]))
        encoded.append(row)
    return frames, False, descriptors, encoded


def _buffered_packed_course_page(after_sample_seq, maximum):
    """Select saved tuples; None retains the older course-reader fallback."""
    try:
        from ucsb_xrp._telemetry import _buffered_state_frame_page
    except ImportError:
        return None
    frames, more = _buffered_state_frame_page(after_sample_seq, maximum)
    frames, limited, descriptors, plots = _plan_packed_course_page(frames)
    if not frames:
        return frames, None, more or limited, descriptors, plots
    try:
        from ucsb_xrp._telemetry import hardware_snapshot
        mirrored_hardware = hardware_snapshot()
    except (ImportError, AttributeError):
        mirrored_hardware = None
    # Retained publications already carry their acquisition provenance. Do not
    # read live peripherals while draining history after the worker stops.
    hardware = mirrored_hardware or _last_hardware or _empty_hardware()
    return frames, hardware, more or limited, descriptors, plots


def _pack_course_frames_into(buffer, offset, frames, hardware):
    """Write saved _COURSE_FIELDS/_RAW_FIELDS directly to packed-v1 rows."""
    last_sample = None
    for frame in frames:
        sequence, time_ms = _publication_identity(frame[0], frame[1])
        if len(frame) == 24:  # _COURSE_FIELDS; producer layout remains unchanged.
            pose_available = True
            x, y, heading = frame[2], frame[3], frame[4]
            left_speed, right_speed = frame[5], frame[6]
            left_distance, right_distance = frame[7], frame[8]
            left_count, right_count = frame[9], frame[10]
            range_mm, button = frame[11], frame[12]
            left_effort, right_effort = frame[15], frame[16]
            forward, turn = frame[17], frame[18]
            target_left, target_right = frame[19], frame[20]
        else:  # _RAW_FIELDS
            pose_available = frame[2]
            x, y, heading = frame[3], frame[4], frame[5]
            left_speed, right_speed = frame[6], frame[7]
            left_count, right_count = frame[8], frame[9]
            range_mm, button = frame[10], frame[11]
            left_effort, right_effort = frame[12], frame[13]
            forward = turn = target_left = target_right = None
            left_distance = right_distance = None
        if left_count is None:
            left_count = hardware["leftEncoderCount"]
        if right_count is None:
            right_count = hardware["rightEncoderCount"]
        null_mask = ((1 if forward is None else 0)
                     | (2 if turn is None else 0)
                     | (4 if target_left is None else 0)
                     | (8 if target_right is None else 0)
                     | (16 if left_distance is None else 0)
                     | (32 if right_distance is None else 0)
                     | (64 if range_mm is None else 0))
        struct.pack_into(
            PACKED_TELEMETRY_ROW_FORMAT, buffer, offset,
            int(time_ms), int(sequence), 1 if pose_available else 0, null_mask,
            0.0 if x is None else float(x),
            0.0 if y is None else float(y),
            0.0 if heading is None else float(heading),
            0.0 if forward is None else float(forward),
            0.0 if turn is None else float(turn),
            0.0 if target_left is None else float(target_left),
            0.0 if target_right is None else float(target_right),
            0.0 if left_effort is None else float(left_effort),
            0.0 if right_effort is None else float(right_effort),
            0.0 if left_speed is None else float(left_speed),
            0.0 if right_speed is None else float(right_speed),
            0.0 if left_distance is None else float(left_distance),
            0.0 if right_distance is None else float(right_distance),
            int(left_count), int(right_count),
            0.0 if range_mm is None else float(range_mm), 1 if button else 0,
        )
        offset += PACKED_TELEMETRY_ROW_BYTES
        last_sample = sequence
    return last_sample


def _compact_telemetry_row(sample):
    """Encode one physical sample without repeating JSON field names."""
    return [
        sample["tMs"],
        sample["seq"],
        sample["poseAvailable"],
        sample["xMm"],
        sample["yMm"],
        sample["headingRad"],
        sample.get("requestedForwardSpeedMmS"),
        sample.get("requestedSteeringRateRadS"),
        sample.get("targetLeftWheelSpeedMmS"),
        sample.get("targetRightWheelSpeedMmS"),
        sample["leftEffort"],
        sample["rightEffort"],
        sample["leftWheelSpeedMmS"],
        sample["rightWheelSpeedMmS"],
        sample.get("leftWheelDistanceMm"),
        sample.get("rightWheelDistanceMm"),
        sample["leftEncoderCount"],
        sample["rightEncoderCount"],
        sample["rangeMm"],
        sample["buttonPressed"],
    ]


def _compact_course_telemetry_row(pose, hardware):
    """Encode one retained publication without allocating a wire dictionary."""
    sequence, time_ms = _course_sample_identity(pose)
    left_count = (
        hardware["leftEncoderCount"]
        if pose.get("leftEncoderCount") is None
        else pose["leftEncoderCount"]
    )
    right_count = (
        hardware["rightEncoderCount"]
        if pose.get("rightEncoderCount") is None
        else pose["rightEncoderCount"]
    )
    return [
        time_ms,
        sequence,
        pose.get("poseAvailable", True),
        pose["xMm"],
        pose["yMm"],
        pose["headingRad"],
        pose.get("requestedForwardSpeedMmS"),
        pose.get("requestedSteeringRateRadS"),
        pose.get("targetLeftWheelSpeedMmS"),
        pose.get("targetRightWheelSpeedMmS"),
        pose["leftEffort"],
        pose["rightEffort"],
        pose["leftWheelSpeedMmS"],
        pose["rightWheelSpeedMmS"],
        pose.get("leftWheelDistanceMm"),
        pose.get("rightWheelDistanceMm"),
        left_count,
        right_count,
        pose["rangeMm"],
        pose["buttonPressed"],
    ]


def _compact_telemetry_shared(sample):
    """Return hardware diagnostics shared by every row in one sample page."""
    return [
        sample["accelerationMg"],
        sample["angularRateMdps"],
        sample["temperatureC"],
        sample["batteryV"],
        sample["sensorError"],
    ]


def _pack_telemetry_rows(rows):
    """Pack compact rows without repeating JSON punctuation or number text."""
    packed = bytearray(len(rows) * PACKED_TELEMETRY_ROW_BYTES)
    offset = 0
    for row in rows:
        null_mask = 0
        for bit, index in enumerate((6, 7, 8, 9, 14, 15, 18)):
            if row[index] is None:
                null_mask |= 1 << bit
        struct.pack_into(
            PACKED_TELEMETRY_ROW_FORMAT,
            packed,
            offset,
            int(row[0]),
            int(row[1]),
            1 if row[2] else 0,
            null_mask,
            0.0 if row[3] is None else float(row[3]),
            0.0 if row[4] is None else float(row[4]),
            0.0 if row[5] is None else float(row[5]),
            0.0 if row[6] is None else float(row[6]),
            0.0 if row[7] is None else float(row[7]),
            0.0 if row[8] is None else float(row[8]),
            0.0 if row[9] is None else float(row[9]),
            0.0 if row[10] is None else float(row[10]),
            0.0 if row[11] is None else float(row[11]),
            0.0 if row[12] is None else float(row[12]),
            0.0 if row[13] is None else float(row[13]),
            0.0 if row[14] is None else float(row[14]),
            0.0 if row[15] is None else float(row[15]),
            int(row[16]),
            int(row[17]),
            0.0 if row[18] is None else float(row[18]),
            1 if row[19] else 0,
        )
        offset += PACKED_TELEMETRY_ROW_BYTES
    return bytes(packed)


def _pack_telemetry_shared(shared):
    """Pack page-wide diagnostics once, with exact nullable-value markers."""
    acceleration, angular_rate, temperature, battery, sensor_error = shared
    values = []
    null_mask = 0
    for vector in (acceleration, angular_rate):
        if vector is None:
            for _ in range(3):
                null_mask |= 1 << len(values)
                values.append(0.0)
        else:
            values.extend(float(value) for value in vector)
    for value in (temperature, battery):
        if value is None:
            null_mask |= 1 << len(values)
            values.append(0.0)
        else:
            values.append(float(value))
    if sensor_error is None:
        null_mask |= 1 << 8
        error_bytes = b""
    else:
        # Sensor errors are status text, not an unbounded transport channel.
        # Slice characters before encoding so UTF-8 remains complete.
        error_bytes = str(sensor_error)[:512].encode("utf-8")
    return struct.pack(
        PACKED_TELEMETRY_SHARED_FORMAT,
        null_mask,
        *values,
        len(error_bytes),
    ) + error_bytes


def _runtime_snapshot_json():
    try:
        from ucsb_xrp.live import runtime_snapshot_json

        value = runtime_snapshot_json()
        if not isinstance(value, str) or len(value.encode("utf-8")) > 32768:
            raise ValueError("runtime snapshot is invalid")
        return value
    except Exception:
        return '{"revision":0,"parameters":[],"watches":[],"plots":[]}'


def _state_summary():
    """Small read-only status for observers; no samples, logs or runtime work."""
    return {
        "bootId": _boot_id,
        "state": _state,
        "detail": _detail,
        "runId": _run_id,
        "control": _control_state(),
    }


def _state_result(after_log_seq=0, maximum_logs=None, metadata=None):
    _log_lock.acquire()
    try:
        state, detail = _state, _detail
        log_tail = _logs[-1] if _logs else None
        log_tail_seq = log_tail["seq"] if log_tail is not None else 0
        log_tail_run_id = log_tail.get("runId", _run_id) if log_tail is not None else _run_id
        retained_logs = tuple(_logs) if log_tail_seq > after_log_seq else ()
    finally:
        _log_lock.release()
    pending_logs = [item for item in retained_logs if item["seq"] > after_log_seq]
    logs = pending_logs
    more_logs = False
    if maximum_logs is not None:
        logs = []
        page_bytes = 2  # JSON array brackets.
        for item in pending_logs[:maximum_logs]:
            # Use the response serializer itself so escaping and UTF-8 expansion
            # are included without retaining a second serialized page in memory.
            item_bytes = len(
                json.dumps(item, separators=(",", ":")).encode("utf-8")
            )
            next_bytes = page_bytes + (1 if logs else 0) + item_bytes
            if logs and next_bytes > TELEMETRY_LOG_PAGE_BYTES:
                break
            logs.append(item)
            page_bytes = next_bytes
        more_logs = len(logs) < len(pending_logs)
    value = {
        "bootId": _boot_id,
        "state": state,
        "detail": detail,
        "runId": _run_id,
        "project": _read_manifest(),
        "runtimeJson": _runtime_snapshot_json(),
        "control": _control_state(),
        "logs": logs,
        "logTailSeq": log_tail_seq,
        "logTailRunId": log_tail_run_id,
    }
    if maximum_logs is not None:
        value["moreLogs"] = more_logs
    if metadata is not None:
        # The current stream decoder retains absent metadata. Reconnect starts
        # with an empty cache, so every new subscriber receives a complete view.
        for key in ("project", "runtimeJson"):
            item = value[key]
            unchanged = (key in metadata and
                         (metadata[key] is item if key == "project" else metadata[key] == item))
            if unchanged:
                del value[key]
            else:
                metadata[key] = item
    return value


def _encode_sample_plots(rows):
    descriptors = []
    by_identity = {}
    encoded = []
    for row in rows:
        if row is None:
            encoded.append(None)
            continue
        values = []
        for item in row:
            if isinstance(item, dict):
                key = (item["name"], item["label"], item.get("unit", ""))
                value = item["value"]
            else:
                # The active course reader already owns immutable plot tuples.
                # Keep them intact instead of allocating a dictionary per value.
                name, label, unit, value = item
                key = (name, label, unit)
            index = by_identity.get(key)
            if index is None:
                index = len(descriptors)
                by_identity[key] = index
                descriptors.append({"name": key[0], "label": key[1], "unit": key[2]})
            values.append([index, value])
        encoded.append(values)
    return descriptors, encoded


def _remember_reply(request_id, value, fingerprint=None):
    global _reply_cache_bytes
    if request_id in _last_reply_by_id:
        return
    size = len(json.dumps(value).encode("utf-8"))
    _last_reply_by_id[request_id] = (fingerprint, value, size)
    _reply_order.append(request_id)
    _reply_cache_bytes += size
    while len(_reply_order) > 20 or (len(_reply_order) > 1 and _reply_cache_bytes > REPLY_CACHE_BYTES):
        old = _reply_order.pop(0)
        _reply_cache_bytes -= _last_reply_by_id[old][2]
        del _last_reply_by_id[old]


def _validate_network_project(value):
    # Worlds are repeated in reconnect/telemetry project identity. Bound them
    # before compile or staging so a valid upload remains a decodable run.
    if isinstance(value, dict) and isinstance(value.get("files"), dict):
        world = value["files"].get("world.json")
        if isinstance(world, str) and len(world.encode("utf-8")) > MAX_WORLD_BYTES:
            raise ProtocolError("project_too_large", "world.json exceeds the XRP's 16 KiB limit; simplify the world before running")
    return validate_project(value)


def _request_fingerprint(name, body):
    digest = hashlib.sha256()

    def visit(value, root=False):
        if isinstance(value, dict):
            digest.update(b"{")
            for key in sorted(value):
                if root and key == "requestId":
                    continue
                visit(key)
                visit(value[key])
            digest.update(b"}")
        elif isinstance(value, list):
            digest.update(b"[")
            for item in value:
                visit(item)
            digest.update(b"]")
        else:
            # Source text need not be JSON-escaped again to identify a retry.
            # Type and byte length delimit every value, including Unicode text.
            if isinstance(value, str):
                digest.update(b"s")
                data = value.encode("utf-8")
            else:
                digest.update(b"v")
                data = json.dumps(value).encode()
            digest.update(str(len(data)).encode())
            digest.update(b":")
            digest.update(data)

    visit(name)
    visit(body, root=True)
    return digest.digest()


def _command(request, operation, name=None):
    global _command_phase, _command_source_path
    request_id = None
    command_name = name or getattr(request, "path", "command")
    started_ms = time.ticks_ms() if DEBUG_DIAGNOSTICS else None
    outcome = "ok"
    _command_phase = "decode"
    _command_source_path = None
    try:
        body = request.data if isinstance(request.data, dict) else {}
        request_id = validate_request_id(body.get("requestId"))
        controlling = _command_controls_run(body)
        _command_phase = "fingerprint"
        fingerprint = _request_fingerprint(command_name, body)
        previous = _last_reply_by_id.get(request_id)
        if previous is not None:
            if previous[0] != fingerprint:
                raise ProtocolError("request_id_reused", "A request ID was reused for a different operation")
            # Exact retries replay acknowledgement only; they never execute work.
            if "bootId" in body:
                if body["bootId"] != _boot_id:
                    raise ProtocolError("boot_changed", "The XRP restarted; reconnect before retrying")
            if command_name != "renew_lease":
                _renew_successful_command(controlling)
            return _json_response(previous[1])
        _command_phase = "execute"
        result = operation(body)
        if command_name != "renew_lease":
            _renew_successful_command(controlling)
        _command_phase = "reply"
        _command_source_path = None
        value = protocol_reply(request_id, result=result)
        _remember_reply(request_id, value, fingerprint)
        return _json_response(value)
    except ProtocolError as exc:
        outcome = exc.code
        return _error_response(request_id, exc.code, exc.detail)
    except SyntaxError as exc:
        outcome = "syntax_error"
        detail = _syntax_error_detail(exc, _command_source_path)
        return _error_response(request_id, "syntax_error", detail, status=422)
    except Exception as exc:
        outcome = "internal_error"
        _record_runtime_fault("command.exception", exc, _diagnostic_context(command_name, request_id))
        return _error_response(
            request_id,
            "internal_error",
            type(exc).__name__ + ": " + str(exc),
            status=500,
        )
    finally:
        if DEBUG_DIAGNOSTICS:
            try:
                context = _diagnostic_context(command_name, request_id)
                context["elapsedMs"] = time.ticks_diff(time.ticks_ms(), started_ms)
                context["outcome"] = outcome
                _append_log("system", "XRP command " + json.dumps(context))
            except Exception:
                pass
        _command_phase = None
        _command_source_path = None


@server.route("/api/v1/info")
def info(request):
    identity = _runtime_identity()
    volume = _ram_project_volumes.get(_active_ram_slot)
    station_profile = None
    if isinstance(_network_activation, dict):
        station_profile = _network_activation.get("config", {}).get("station")
    network_state = current_network_state(_network_state or {}, network, station_profile)
    return _json_response(
        {
            "protocol": PROTOCOL_VERSION,
            # Keep these two names for older clients while exposing the
            # independent compatibility fields used by current clients.
            "serviceVersion": identity["serviceVersion"],
            "courseRelease": identity["runtimeRelease"],
            "runtimeRelease": identity["runtimeRelease"],
            "runtimeReleaseSequence": identity["runtimeReleaseSequence"],
            "runtimeGeneration": identity["runtimeGeneration"],
            "runtimeManifestSha256": identity["runtimeManifestSha256"],
            "courseApiRevision": identity["courseApiRevision"],
            "courseLibraryVersion": identity["courseLibraryVersion"],
            "protocolRevision": identity["protocolRevision"],
            "bootstrapVersion": identity["bootstrapVersion"],
            "firmware": _firmware_identity(),
            "robotId": _robot_id(),
            "recoveryWatchdogMs": SERVICE_WATCHDOG_MS,
            "bootId": _boot_id,
            "resetCause": _boot_reset_cause,
            "serviceUptimeMs": time.ticks_diff(time.ticks_ms(), _boot_ms),
            "runId": _run_id,
            "robotName": network.hostname(),
            "address": network_state.get("address"),
            "network": public_network_state(network_state),
            "project": _read_manifest(),
            "projectFilesUnchanged": volume is not None and volume["filesystem"].sources is not None,
            "runtimeJson": _runtime_snapshot_json(),
            "control": _control_state(),
            "limits": {"maxRequestBodyBytes": 131072, "maxWorldBytes": MAX_WORLD_BYTES},
            "poseReceiver": {"protocol": 1, "port": 5810, "ready": _pose_receiver is not None and _pose_receiver.socket is not None},
            "capabilities": [
                "control.session-v1",
                "project.check",
                "project.prepare",
                "project.run",
                "project.current",
                "program.run",
                "program.stop",
                "target.reset",
                "telemetry.poll",
                "telemetry.compact-v1",
                "telemetry.packed-v1",
                "telemetry.acquisition-rows-v1",
                "telemetry.stream-v1",
                "telemetry.timing-v1",
                "pose.udp-v1",
                "logs.poll",
                "runtime.parameters",
                "runtime.initial-parameters",
                "runtime.parameter-ack-v1",
            ],
        }
    )


@server.route("/api/v1/state")
def state(request):
    if request.query.get("summary") == "1":
        return _json_response(_state_summary())
    try:
        after = int(request.query.get("afterLogSeq", "0"))
    except ValueError:
        after = 0
    return _json_response(_state_result(after, TELEMETRY_LOG_BATCH_LIMIT))


@server.route("/api/v1/control", methods=["POST"])
def claim_control(request):
    def operation(body):
        global _control_session, _control_generation
        _validate_epoch(body)
        if _reset_pending:
            raise ProtocolError("target_restarting", "The XRP is restarting")
        session = body.get("sessionId")
        if not isinstance(session, str) or not 8 <= len(session) <= 96:
            raise ProtocolError("invalid_session", "A bounded browser session identity is required")
        control = _control_state()
        if control["sessionId"] != session:
            if _execution_active():
                raise ProtocolError("control_owned", "Another browser controls this run. Stop the run before taking control.")
            if control["sessionId"] and body.get("takeover") is not True:
                raise ProtocolError("control_owned", "Another browser owns this stopped XRP. Choose Take control of this XRP in the target menu.")
            _control_generation += 1
            _control_session = session
            _clear_telemetry_poll_owner()
        _renew_control()
        return {"control": _control_state(), "bootId": _boot_id, "runId": _run_id}

    return _command(request, operation, "control")


@server.route("/api/v1/telemetry")
def telemetry(request):
    return _telemetry_response(request.query)


def _telemetry_response(query, streaming=False, metadata=None):
    # Admission precedes poll-owner arbitration and any sensor/ring access.
    if not _query_controls_run(query):
        return _error_response(None, "control_required", "Claim control for this boot and run before requesting telemetry", status=409)
    requested_encoding = query.get("sampleEncoding")
    compact_requested = requested_encoding == COMPACT_TELEMETRY_ENCODING
    packed_requested = requested_encoding == PACKED_TELEMETRY_ENCODING
    packed_updates_requested = (
        not packed_requested or query.get("includeUpdates") != "0"
    )
    accepted, poll_generation, poll_owner, poll_ownership = (
        (True, None, None, None) if streaming else _begin_telemetry_poll(query)
    )
    if not accepted:
        if packed_requested:
            return _packed_telemetry_response(
                {
                    "sampleCount": 0,
                    "pollOwnership": poll_ownership,
                },
                b"",
                b"",
            )
        return _json_response({"pollOwnership": poll_ownership})
    try:
        after = int(query.get("afterLogSeq", "0"))
    except ValueError:
        after = 0
    try:
        after_sample = int(query.get("afterSampleSeq", "0"))
    except ValueError:
        after_sample = 0
    if after_sample < 0:
        after_sample = 0
    try:
        requested_run = int(query.get("runId", "0"))
    except ValueError:
        requested_run = 0
    controlling = _query_controls_run(query)
    if controlling and not streaming:
        _renew_control()
    if _thread_active and _lease_deadline is not None and requested_run == _run_id and controlling and not streaming:
        # A successful telemetry request is already proof that the controlling
        # browser is present. Renew the run here instead of requiring a second
        # serialized HTTP request before the next poll or a Stop command.
        _extend_run_lease(LEASE_MS)
    packed_fast_response = (
        packed_requested
        and not packed_updates_requested
        and _state == "running"
    )
    if packed_fast_response:
        value = {
            # Short private wire keys leave the active response budget to its
            # ordered sample page. The browser expands them before the state
            # reaches any application consumer.
            "s": 2,
            "r": _run_id,
        }
    else:
        value = _state_result(after, TELEMETRY_LOG_BATCH_LIMIT, metadata)
    row_encoding_requested = compact_requested or packed_requested
    sample_limit = (
        PACKED_TELEMETRY_SAMPLE_BATCH_LIMIT
        if packed_requested
        else TELEMETRY_SAMPLE_BATCH_LIMIT
    )
    compact_rows = None
    compact_shared = None
    sample_plots = None
    sample_timing = None
    sample_diagnostics = None
    sample_localization = None
    direct_frames = None
    acquisition_rows = False
    diagnostic_changes = ()
    packed_page = (
        _buffered_packed_course_page(after_sample, sample_limit)
        if packed_requested else None
    )
    if packed_page is not None:
        frames, hardware, more_samples, descriptors, plot_rows = packed_page
        samples = []
        if frames or _thread_active:
            direct_frames = frames
            acquisition_rows = bool(frames) and query.get("acquisitionRows") == "1"
            compact_rows = []  # The scalars will be written into the final message.
            sample_timing, sample_diagnostics = [], []
            sample_localization = []
            for frame in frames:
                if not acquisition_rows:
                    sample_timing.append(frame[-2])
                diagnostics = frame[-1]
                sample_diagnostics.append(diagnostics[:5] if diagnostics is not None else None)
                sample_localization.append(diagnostics[5] if diagnostics is not None and len(diagnostics) > 5 else None)
            if frames:
                compact_shared = _compact_telemetry_shared(hardware)
        # An empty stopped page falls through to the fresh stationary sample.
    elif row_encoding_requested and _thread_active:
        snapshots, hardware, more_samples = _buffered_course_page(
            after_sample, sample_limit
        )
        # If the program ended concurrently, use the established terminal-tail
        # path below. During a running page, build wire rows directly from
        # immutable course snapshots instead of temporary 35-key dictionaries.
        if _thread_active:
            # Keep aligned fields in one pass. Explicit loops also avoid
            # transient comprehension functions in the RP2350's active
            # telemetry handler while the project executes on its other core.
            compact_rows = []
            sample_plots = []
            sample_timing = []
            sample_diagnostics = []
            sample_localization = []
            for item in snapshots:
                compact_rows.append(_compact_course_telemetry_row(item, hardware))
                sample_plots.append(item.get("plotValues"))
                sample_timing.append(item.get("timing"))
                diagnostics = item.get("diagnostics")
                sample_diagnostics.append(diagnostics[:5] if diagnostics is not None else None)
                sample_localization.append(item.get("localization"))
            if compact_rows:
                compact_shared = _compact_telemetry_shared(hardware)
            samples = []
        else:
            samples = []
            for item in snapshots:
                samples.append(_course_sample(item, hardware))
    else:
        samples, more_samples = _buffered_course_samples(
            after_sample, sample_limit
        )
    if packed_fast_response and _state != "running":
        # A program can finish while its retained page is being copied. Send
        # the complete terminal state immediately instead of one stale compact
        # running envelope followed by a delayed status refresh.
        value = _state_result(after, TELEMETRY_LOG_BATCH_LIMIT, metadata)
        packed_fast_response = False
    if packed_fast_response:
        value["m"] = 1 if more_samples else 0
    else:
        value["moreSamples"] = more_samples
    if compact_rows is not None:
        sample = None
        if (direct_frames or compact_rows) and value.get("state") in ("ready", "error"):
            # These are retained course rows, not the fresh stopped sample.
            # Keep the recording open until the following terminal-tail poll.
            value["moreSamples"] = True
    elif _thread_active and samples:
        sample = samples[-1]
    elif _thread_active:
        # No new Robot.step publication is available yet. Keep the legacy
        # latest-sample field for older clients, but an empty batch tells newer
        # clients not to duplicate it.
        sample = _hardware_sample()
    elif _launch_pending:
        sample = _sample_value(
            None,
            _last_hardware or _empty_hardware(),
            0,
            0,
            0.0,
            0.0,
        )
    elif samples:
        # A run can finish after the retained page is read but before this
        # response is assembled. Return only course-loop samples and force one
        # more poll; that poll drains any tail samples before it appends the
        # newer stationary sample.
        sample = samples[-1]
        value["moreSamples"] = True
    else:
        # Preserve any final course-loop samples not yet collected, then end
        # the batch with a fresh stopped sample. A newly opened Monitor must
        # never present the last moving wheel speed as the current ready state.
        sample = _hardware_sample()
        if sample["seq"] > after_sample:
            samples.append(sample)
    if row_encoding_requested:
        if not packed_requested:
            value["sampleEncoding"] = COMPACT_TELEMETRY_ENCODING
        if compact_rows is None:
            compact_rows = []
            sample_plots = []
            sample_timing = []
            sample_diagnostics = []
            sample_localization = []
            for item in samples:
                compact_rows.append(_compact_telemetry_row(item))
                sample_plots.append(item.get("plotValues"))
                sample_timing.append(item.get("timingValues"))
                sample_diagnostics.append(_compact_telemetry_shared(item))
                sample_localization.append(item.get("localizationValues"))
            if compact_rows:
                compact_shared = _compact_telemetry_shared(samples[-1])
        if acquisition_rows:
            fallback = compact_shared
            compact_shared = sample_diagnostics[0] or fallback
            previous = compact_shared
            for index in range(1, len(sample_diagnostics)):
                item = sample_diagnostics[index] or fallback
                if item != previous:
                    if item[:4] != previous[:4]:
                        if not diagnostic_changes:
                            diagnostic_changes = []
                        diagnostic_changes.append((index, item))
                    if item[4] != previous[4]:
                        if "sensorErrors" not in value:
                            value["sensorErrors"] = {}
                        value["sensorErrors"][str(index)] = item[4]
                    previous = item
            sample_diagnostics = None
        shared_diagnostics = bool(sample_diagnostics) and sample_diagnostics[0] is not None
        if shared_diagnostics:
            for item in sample_diagnostics:
                if item != sample_diagnostics[0]:
                    shared_diagnostics = False
                    break
        if shared_diagnostics:
            # Reuse the recorded values, not a newer hardware read. Mixed or
            # legacy missing records still need their aligned per-row values.
            compact_shared = sample_diagnostics[0]
            sample_diagnostics = None
        if compact_shared is not None and not packed_requested:
            value["sampleShared"] = compact_shared
        row_count = len(direct_frames) if direct_frames is not None else len(compact_rows)
        if packed_requested:
            if packed_fast_response:
                value["n"] = row_count
            else:
                value["sampleCount"] = row_count
        else:
            value["sampleRows"] = compact_rows
        if direct_frames is None:
            descriptors, plot_rows = _encode_sample_plots(sample_plots)
        if descriptors or not acquisition_rows:
            value["samplePlotDescriptors"] = descriptors
            value["samplePlots"] = plot_rows
        if acquisition_rows:
            value["acquisitionRows"] = 1
        else:
            value["sampleTiming"] = sample_timing
        if acquisition_rows:
            for index, item in enumerate(sample_localization):
                if item is not None and (item[0] is not None or item[5] is not None
                                         or item[6] is not None or item[7] is not None):
                    if "cameraEvents" not in value:
                        value["cameraEvents"] = {}
                    value["cameraEvents"][str(index)] = item
        elif sample_localization and any(item is not None for item in sample_localization):
            value["sampleLocalization"] = sample_localization
        if sample_diagnostics is not None:
            value["sampleDiagnostics"] = sample_diagnostics
    else:
        value["samples"] = samples
        value["sample"] = sample
    if poll_ownership is not None and not packed_requested:
        value["pollOwnership"] = poll_ownership
    last_sample = None
    if packed_requested:
        payload, last_sample = _packed_telemetry_payload(
            value,
            (
                _pack_telemetry_shared(compact_shared)
                if row_count and compact_shared is not None
                else b""
            ),
            _pack_telemetry_rows(compact_rows) if direct_frames is None else b"",
            direct_frames,
            hardware if direct_frames is not None else None,
            diagnostic_changes,
        )
        response = payload if streaming else _packed_payload_response(payload)
    else:
        response = _json_response(value)
    _renew_telemetry_poll_owner(poll_generation, poll_owner)
    if streaming:
        if last_sample is None:
            last_sample = compact_rows[-1][1] if compact_rows else after_sample
        return response, value, last_sample
    return response


def configure_grid_records(grid, planner, cell_mm, elapsed_ms, send_map, send_search):
    global _grid_records
    from .grid_records import GridRecords
    _grid_records = GridRecords(_run_id, grid, planner, cell_mm, elapsed_ms, send_map, send_search)
    return _grid_records


def _finish_grid_records(run_id):
    global _grid_records
    if _grid_records is None or _grid_records.run_id != run_id:
        return
    search = _grid_records.search
    _grid_records = None
    if search is not None:
        search.elapsed_ms = None
        stream = _telemetry_stream
        if (stream is not None and stream.send_grid and not stream.aborted
                and stream.query.get("runId") == str(run_id) and search.path is not None
                and stream.sent_search != search.serial):
            stream.final_search = search


class _TelemetryStream(StreamingResponse):
    def __init__(self, query, generation, owner):
        headers = _cors_headers()
        headers["Content-Type"] = "application/octet-stream"
        StreamingResponse.__init__(self, headers, TELEMETRY_STREAM_FRAME_BYTES)
        self.query = dict(query)
        self.send_grid = query.get("mapRecords") == "1"
        self.sent_map_ms = -1
        self.sent_search = -1
        self.final_search = None
        self.terminal_payload = None
        self.after_grid = False
        self.query["sampleEncoding"] = PACKED_TELEMETRY_ENCODING
        self.generation, self.owner = generation, owner
        self.last_state = None
        self.last_updates = None
        self.updates_delivered = False
        self.backlog = False
        self.log_backlog = False
        self.finished = False
        self.metadata = {}

    def valid(self):
        return (not self.aborted and _telemetry_stream is self
                and not _reset_pending and _query_controls_run(self.query))

    def close(self):
        global _telemetry_stream
        StreamingResponse.close(self)
        self.final_search = None
        self.terminal_payload = None
        if _telemetry_stream is self:
            _telemetry_stream = None

    def search_frame(self, search):
        if search is None or search.path is None or search.serial == self.sent_search:
            return None
        self.sent_search = search.serial
        try:
            return search.read(self.sent_search)
        except (MemoryError, ValueError, OverflowError, IndexError, TypeError, AttributeError):
            return None

    async def next_frame(self):
        import uasyncio
        if self.updates_delivered:
            # The HTTP writer requests the next frame only after drain. Anchor
            # the quiet interval here so slow encoding or delivery cannot make
            # every following frame request a complete update again.
            self.last_updates = time.ticks_ms()
            self.updates_delivered = False
        while self.valid():
            if self.finished:
                payload = self.terminal_payload
                self.terminal_payload = None
                return payload
            records = _grid_records
            if (self.send_grid and records is not None and records.run_id == _run_id
                    and self.last_state is not None and not self.backlog and not self.after_grid):
                frame = self.search_frame(records.search)
                if frame is not None:
                    self.after_grid = True
                    return frame
                occupancy = records.occupancy
                if occupancy is not None and occupancy.timestamp != self.sent_map_ms:
                    self.sent_map_ms = occupancy.timestamp
                    try:
                        frame = occupancy.read(self.sent_map_ms)
                    except (MemoryError, ValueError, OverflowError, IndexError, TypeError):
                        frame = None
                    if frame is not None:
                        self.after_grid = True
                        return frame
            self.after_grid = False
            if self.last_updates is not None:
                await uasyncio.sleep_ms(0 if self.backlog else TELEMETRY_STREAM_INTERVAL_MS)
                if not self.valid():
                    return None
            now = time.ticks_ms()
            updates = (self.last_updates is None or self.log_backlog or _state != self.last_state
                       or time.ticks_diff(now, self.last_updates) >= IDLE_TELEMETRY_CADENCE_MS)
            self.query["includeUpdates"] = "1" if updates else "0"
            payload, value, sample_seq = _telemetry_response(
                self.query, streaming=True, metadata=self.metadata)
            count = value.get("sampleCount", value.get("n", 0))
            self.log_backlog = bool(value.get("moreLogs"))
            self.backlog = bool(value.get("moreSamples", value.get("m", False)) or self.log_backlog)
            self.query["afterSampleSeq"] = str(sample_seq)
            logs = value.get("logs", ())
            if logs:
                self.query["afterLogSeq"] = str(logs[-1]["seq"])
            self.last_state = value.get("state", "running")
            # Terminal metadata is emitted only after all retained sample/log
            # pages. The next read terminates the HTTP response cleanly.
            self.finished = (not _execution_active() and value.get("state") in ("ready", "error")
                             and not self.backlog)
            if self.finished and self.final_search is not None:
                frame = self.search_frame(self.final_search)
                self.final_search = None
                if frame is not None:
                    self.terminal_payload = payload
                    return frame
            if count or updates or self.finished:
                self.updates_delivered = updates
                return payload
        return None


@server.route("/api/v1/telemetry/stream")
def telemetry_stream(request):
    global _telemetry_stream
    query = request.query
    if not _query_controls_run(query) or _reset_pending:
        return _error_response(None, "control_required", "Claim control for this boot and run before requesting telemetry", status=409)
    generation, owner = _telemetry_poll_identity(query)
    if generation is None:
        return _error_response(None, "invalid_stream_owner", "Telemetry streaming requires a coordinator identity", status=409)
    previous = _telemetry_stream
    if previous is not None and previous.valid():
        accepted = generation > previous.generation or (generation == previous.generation and owner == previous.owner)
    else:
        accepted, _, _, _ = _begin_telemetry_poll(query)
    if not accepted:
        return _error_response(None, "telemetry_owned", "Another coordinator owns telemetry", status=409)
    producer = _TelemetryStream(query, generation, owner)
    _telemetry_stream = producer
    if previous is not None:
        previous.abort()
    return producer


@server.route("/api/v1/check", methods=["POST"])
def check(request):
    def operation(body):
        _authorize_control(body, request)
        if _execution_active():
            raise ProtocolError("target_busy", "Stop the program before checking another project")
        execution_lock = _project_execution_lock
        if execution_lock is not None:
            execution_lock.acquire()
        try:
            if _execution_active():
                raise ProtocolError("target_busy", "Stop the program before checking another project")
            project = _validate_network_project(body.get("project"))
            checked = _compile_project(project)
            _renew_control()
            return {"detail": "{} Python files compiled".format(checked)}
        finally:
            if execution_lock is not None:
                execution_lock.release()

    return _command(request, operation, "check")


@server.route("/api/v1/sync", methods=["POST"])
def sync(request):
    def operation(body):
        raise ProtocolError(
            "persistent_project_requires_usb",
            "persistent project installation requires USB setup/repair",
        )

    return _command(request, operation, "sync")


@server.route("/api/v1/prepare", methods=["POST"])
def prepare_project(request):
    def operation(body):
        _authorize_control(body, request)
        if _thread_active or _launch_pending or _project_job is not None:
            raise ProtocolError("target_busy", "stop the program before preparing")
        execution_lock = _project_execution_lock
        if execution_lock is not None:
            execution_lock.acquire()
        try:
            # Core 1 may have been completing cleanup when the request arrived.
            # Hold the same execution boundary used by Run through validation,
            # compilation, inactive-volume construction, and final activation.
            if _thread_active or _launch_pending or _project_job is not None:
                raise ProtocolError(
                    "target_busy", "stop the program before preparing"
                )
            project = _validate_network_project(body.get("project"))
            checked = _compile_project(project)
            manifest = _prepare_ram_project(project)
            _set_state("ready", "Project prepared in RAM")
            _renew_control()
            return {
                "detail": "Project prepared in RAM",
                "checked": checked,
                "project": manifest,
            }
        finally:
            if execution_lock is not None:
                execution_lock.release()

    return _command(request, operation, "prepare_project")


@server.route("/api/v1/run", methods=["POST"])
def run_project(request):
    def operation(body):
        _authorize_control(body, request)
        _require_supported_firmware()
        initial_parameters = body.get("initialParameters")
        if initial_parameters is not None and not isinstance(initial_parameters, dict):
            raise ProtocolError("invalid_parameter", "initialParameters must contain parameter names and values")
        global _run_id, _launch_pending, _lease_deadline, _grid_records
        global _stop_acknowledged_run_id
        global _sample_seq, _sample_epoch_start_ms, _last_sample
        if _thread_active or _launch_pending or _project_job is not None:
            raise ProtocolError("target_busy", "a program is already running")
        execution_lock = _project_execution_lock
        if execution_lock is not None:
            execution_lock.acquire()
        try:
            if _thread_active or _launch_pending or _project_job is not None:
                raise ProtocolError("target_busy", "a program is already running")
            checked = None
            requested_project = body.get("project")
            if requested_project is not None:
                # A changed browser project is compiled, staged, and started
                # under one execution lock. This avoids a second HTTP request
                # between Prepare and Run on the single-request XRP service.
                project = _validate_network_project(requested_project)
                checked = _compile_project(project)
                manifest = _prepare_ram_project(project)
            else:
                manifest = _read_manifest()
                if manifest and body.get("expectedProjectRevision") != manifest["revision"]:
                    raise ProtocolError("project_revision_mismatch", "The prepared project changed; send the current project again")
            if manifest is None:
                raise ProtocolError(
                    "no_project", "prepare a project before running"
                )
            slot_path = _active_project_path()
            if slot_path is None:
                raise ProtocolError(
                    "no_project", "prepare a project before running"
                )
            entrypoint = manifest["entrypoint"]
            if requested_project is not None:
                entry_code = project["entry_code"]
            else:
                # The RAM filesystem serves binary Python reads from its
                # retained source until the running program edits its files.
                with open(slot_path + "/" + entrypoint, "rb") as handle:
                    entry_code = compile(handle.read().decode("utf-8"), entrypoint, "exec")
            _clear_project_modules(manifest)
            if _stop_motors() is False:
                _schedule_reset(0)
                raise ProtocolError("target_restarting", _detail)
            from ucsb_xrp._telemetry import clear_state
            from ucsb_xrp._run_control import clear_stop
            from ucsb_xrp.live import clear as clear_runtime

            clear_state()
            clear_stop()
            clear_runtime(initial_parameters)
            # The run ID and telemetry sequence together define one sample epoch.
            # The browser resets its cursor when the run changes, so every project
            # starts at sample 1 without colliding with prior idle telemetry.
            _sample_seq = 0
            _sample_epoch_start_ms = time.ticks_diff(time.ticks_ms(), _boot_ms)
            _last_sample = None
            _invalidate_idle_telemetry()
            _grid_records = None
            gc.collect()
            _run_id += 1
            _stop_acknowledged_run_id = None
            _launch_pending = True
            _lease_deadline = None
            _set_state("loading", "Starting " + entrypoint)
            server.loop.create_task(
                _launch_project_after_response(
                    slot_path, entrypoint, entry_code, _run_id
                )
            )
            result = {"detail": _detail, "runId": _run_id}
            if checked is not None:
                result["detail"] = "{} Python files compiled; starting {}".format(
                    checked, entrypoint
                )
                result["checked"] = checked
                result["project"] = manifest
            return result
        finally:
            if execution_lock is not None:
                execution_lock.release()

    return _command(request, operation, "run_project")


@server.route("/api/v1/parameter", methods=["POST"])
def set_runtime_parameter(request):
    def operation(body):
        _authorize_control(body)
        if (
            not _thread_active
            or _state != "running"
            or _lease_deadline is None
        ):
            raise ProtocolError("target_idle", "start a program before changing parameters")
        from ucsb_xrp.live import queue_update

        try:
            compact = body.get("compactAck") is True
            value = queue_update(
                body.get("name"), body.get("value"), defer_snapshot=compact
            )
        except (TypeError, ValueError) as exc:
            raise ProtocolError("invalid_parameter", str(exc))
        if compact:
            return {"accepted": True, "name": body.get("name"), "value": value}
        from ucsb_xrp.live import runtime_snapshot_json

        return {"runtimeJson": runtime_snapshot_json()}

    return _command(request, operation, "set_runtime_parameter")


@server.route("/api/v1/lease", methods=["POST"])
def renew_lease(request):
    def operation(body):
        _authorize_control(body)
        requested_run = body.get("runId")
        if (_thread_active and _lease_deadline is not None
                and requested_run == _run_id and body.get("renewRun") is not False):
            _extend_run_lease(LEASE_MS)
        _renew_control()
        return {"state": _state, "runId": _run_id}

    return _command(request, operation, "renew_lease")


@server.route("/api/v1/stop", methods=["POST"])
def stop(request):
    def operation(body):
        _validate_epoch(body)
        global _launch_pending, _lease_deadline
        _launch_pending = False
        _lease_deadline = None
        if _reset_pending:
            return {"detail": _detail, "reconnecting": True}
        if _thread_active:
            _set_state("loading", "Stopping program")
            server.loop.create_task(_request_stop_after_response(_run_id))
            return {"detail": "Stopping program", "reconnecting": False}
        if _stop_motors() is False:
            _schedule_reset(0)
            return {"detail": _detail, "reconnecting": True}
        _set_state("ready", "Program already stopped")
        return {"detail": "Program already stopped", "reconnecting": False}

    return _command(request, operation, "stop")


@server.route("/api/v1/reset", methods=["POST"])
def reset(request):
    def operation(body):
        _authorize_control(body)
        global _launch_pending, _lease_deadline
        _launch_pending = False
        _lease_deadline = None
        if _thread_active:
            _set_state("loading", "Resetting program state")
            server.loop.create_task(_reset_course_run_after_response(_run_id))
            return {
                "detail": "Resetting program state",
                "reconnecting": False,
            }
        if _clear_course_run_state() is False:
            return {"detail": _detail, "reconnecting": True}
        return {"detail": "Program state reset", "reconnecting": False}

    return _command(request, operation, "reset")


@server.catchall()
def catchall(request):
    if request.method == "OPTIONS":
        return _json_response({}, status=204)
    return _json_response(
        {"ok": False, "error": {"code": "not_found", "detail": "Unknown endpoint"}},
        status=404,
    )


async def _watch_run_lease():
    global _lease_deadline
    import uasyncio

    while True:
        if (
            _thread_active
            and _lease_deadline is not None
            and time.ticks_diff(_lease_deadline, time.ticks_ms()) <= 0
        ):
            _lease_deadline = None
            record_fault(
                "program.lease_expired",
                RuntimeError("The controlling browser stopped renewing the run connection"),
                _diagnostic_context("run", phase="connection_lease"),
            )
            _set_state("error", "Run connection expired; restarting target service")
            _schedule_reset()
        await uasyncio.sleep_ms(200)


async def _feed_service_watchdog(watchdog):
    """Keep a hardware recovery path independent of the Python VM locks."""
    import uasyncio

    while True:
        if _motor_recovery_requested:
            _schedule_reset(0)
        if not _reset_pending:
            watchdog.feed()
            _maintain_wifi(watchdog)
            if not _execution_active():
                execution_lock = _project_execution_lock
                acquired = execution_lock is None or execution_lock.acquire(False)
                if acquired:
                    try:
                        if not _execution_active():
                            watchdog.feed()
                            flush_pending()
                            watchdog.feed()
                    finally:
                        if execution_lock is not None:
                            execution_lock.release()
        await uasyncio.sleep_ms(500)


async def _receive_external_poses():
    """Bound receive work independently of student execution and HTTP reads."""
    import uasyncio
    global _pose_receiver
    from .pose_receiver import PoseReceiver
    from ucsb_xrp.localization import PoseFix, publish_pose_fix
    from ucsb_xrp import Pose
    try:
        _pose_receiver = PoseReceiver(
            _robot_id(), _boot_id, publish_pose_fix, PoseFix, Pose,
            time.ticks_ms, time.ticks_diff,
            time.ticks_add(0, -1) + 1,
        )
        _pose_receiver.open()
    except OSError as exc:
        _pose_receiver = None
        _append_log("system", "Camera pose receiver unavailable: " + str(exc))
        return
    try:
        while True:
            _pose_receiver.poll()
            await uasyncio.sleep_ms(5)
    finally:
        _pose_receiver.close()
        _pose_receiver = None


async def _start_server_and_confirm_runtime():
    """Bind the single HTTP listener before confirming a trial runtime."""
    import uasyncio

    try:
        # Phew's run() schedules this independently and discards its result.
        # Await the actual bind so a failed listener cannot confirm a trial.
        await uasyncio.start_server(server._handle_request, "0.0.0.0", 80)
    except Exception as exc:
        _record_runtime_fault("http.startup_failed", exc, _diagnostic_context("http_startup", phase="listener_bind"))
        _set_state("error", "XRP web service could not start; restarting target service")
        _schedule_reset()
        return
    # Imports, hardware, the worker, network recovery, recurring tasks, and the
    # listener are ready. An unavailable router is not a failed runtime.
    try:
        import course_boot

        confirmed = course_boot.confirm_active_runtime()
        if confirmed:
            _append_log("system", "Course runtime confirmed")
    except Exception as exc:
        _append_log(
            "stderr",
            "Could not confirm course runtime: {}: {}".format(
                type(exc).__name__, str(exc)
            ),
        )
        # An unconfirmed candidate must not appear healthy until a later reset
        # unexpectedly returns to the prior release. Reset now so the stable
        # bootstrap performs that fallback immediately.
        _schedule_reset()


def _connect_wifi(timeout_ms=STATION_CONNECT_TIMEOUT_MS, watchdog=None, activation=None):
    global _network_state, _network_activation
    if activation is None:
        config = json.load(open(CONFIG_PATH))
        activation = begin_network_activation(
            config,
            watchdog=watchdog,
            network_module=network,
        )
    _network_activation = activation
    _network_state = finish_network_activation(
        activation,
        timeout_ms=timeout_ms,
        watchdog=watchdog,
        time_module=time,
    )
    _log_wifi_change(None, _network_state)
    power_management = _network_state.get("power_management")
    if (
        _network_state.get("mode") == "station"
        and isinstance(power_management, dict)
        and not power_management.get("verified")
    ):
        _append_log(
            "system",
            "Station Wi-Fi power management: {}".format(
                power_management.get("status", "unknown")
            ),
        )
    return _network_state.get("address")


def _log_wifi_change(previous, current):
    keys = ("ready", "status", "address", "connection_attempts", "last_failure")
    if previous is None or any(previous.get(key) != current.get(key) for key in keys):
        _append_log("system", "Wi-Fi state " + json.dumps(public_network_state(current)))


def _maintain_wifi(watchdog):
    """Advance association in the existing service loop, without new workers."""
    global _network_state
    activation = _network_activation
    if not isinstance(activation, dict) or activation["config"]["mode"] != "station":
        return
    if _execution_active():
        # Even nominally nonblocking WLAN operations enter the native driver.
        # Let Stop and the run lease finish the worker before touching its radio.
        return
    execution_lock = _project_execution_lock
    acquired = execution_lock is None or execution_lock.acquire(False)
    if not acquired:
        return
    try:
        # The worker clears its active flag shortly before releasing this lock.
        # Native radio work must wait for that final cleanup to finish as well.
        if _execution_active() or _reset_pending:
            return
        current = poll_network_activation(
            activation, watchdog=watchdog, time_module=time, background=True,
        )
        _log_wifi_change(_network_state, current)
        _network_state = current
    finally:
        if execution_lock is not None:
            execution_lock.release()


def run(watchdog=None, network_activation=None):
    global _service_watchdog
    if watchdog is None:
        watchdog = machine.WDT(timeout=SERVICE_WATCHDOG_MS)
    _service_watchdog = watchdog
    # Phew otherwise appends one line to flash after every HTTP response and
    # periodically rewrites that file. Telemetry polling must never create
    # hidden flash traffic or block the event loop that feeds the watchdog.
    _disable_http_flash_logging()
    watchdog.feed()
    if DEBUG_DIAGNOSTICS:
        try:
            identity = _runtime_identity()
            _append_log("system", "XRP startup " + json.dumps({
                "bootId": _boot_id,
                "resetCause": _boot_reset_cause,
                "firmware": _firmware_identity(),
                "runtimeRelease": identity["runtimeRelease"],
                "runtimeReleaseSequence": identity["runtimeReleaseSequence"],
                "runtimeGeneration": identity["runtimeGeneration"],
                "runtimeManifestSha256": identity["runtimeManifestSha256"],
            }))
        except Exception:
            pass  # Diagnostic allocation must not prevent service startup.
    watchdog.feed()
    if _stop_motors() is False:
        raise RuntimeError(_detail)
    watchdog.feed()
    # MicroPython filesystem imports are not reliable when first performed on
    # the second core. Load the shared course packages once on the service core;
    # student threads then reuse the normal module cache.
    import ucsb_xrp
    import ucsb_xrp_reference
    _append_log("system", "Course API loaded")
    watchdog.feed()
    from XRPLib.board import Board
    from XRPLib.rangefinder import Rangefinder
    from ucsb_xrp._hardware import get_course_motor
    watchdog.feed()

    # Resolve the singleton drivers before the student thread begins. In
    # addition to avoiding second-core filesystem imports, this gives service
    # telemetry and course code the same XRPLib device instances.
    Board.get_default_board()
    watchdog.feed()
    get_course_motor(1)
    get_course_motor(2)
    watchdog.feed()
    _initialize_optional_imu()
    Rangefinder.get_default_rangefinder()
    _append_log("system", "XRP hardware interfaces ready")
    watchdog.feed()

    # Creating the mountpoint entries can touch internal flash on a new board.
    # Do it once before core 1 starts; project files themselves live only in
    # bytearrays. The worker then remains blocked on its wake lock between runs
    # for the service lifetime.
    try:
        _require_supported_firmware()
    except ProtocolError as exc:
        # Keep repair, identity, and Stop available without starting core 1 on
        # a native runtime that has not passed the physical qualification.
        _set_state("error", exc.detail)
    else:
        try:
            allocation_bytes = _configure_runtime_gc()
            if allocation_bytes is not None:
                _append_log("system", "Automatic GC allocation threshold {} bytes".format(allocation_bytes))
            watchdog.feed()
            _initialize_project_worker(watchdog)
        except Exception as exc:
            # Do not let bootstrap unload this service and import a fallback
            # while a late native worker can still reference its interpreter
            # state. Run only the bounded reset task, before Wi-Fi or runtime
            # confirmation, with the hardware watchdog as the final fallback.
            try:
                _recover_project_worker_startup(exc)
                server.loop.run_forever()
            except Exception:
                # If the reset task cannot be prepared or dispatched, do not
                # propagate into bootstrap's fallback import. The watchdog is
                # already active and is no longer fed if this reset also fails.
                try:
                    machine.reset()
                except Exception:
                    pass
            return
        _append_log("system", "Program runner ready")
    watchdog.feed()

    address = _connect_wifi(
        watchdog=watchdog,
        activation=network_activation,
    )
    identity = _runtime_identity()
    if address:
        _append_log("system", "Course service {} at {} ({})".format(identity["serviceVersion"], address, _network_state["mode"]))
        print("UCSB XRP course service at http://{}".format(address))
    else:
        _append_log("system", "Course service {} ready; waiting for configured Wi-Fi ({})".format(identity["serviceVersion"], _network_state.get("status", "unknown")))
        print("UCSB XRP course service ready; waiting for configured Wi-Fi ({}). USB remains available.".format(_network_state.get("status", "unknown")))
    server.loop.create_task(_feed_service_watchdog(watchdog))
    server.loop.create_task(_watch_run_lease())
    server.loop.create_task(_receive_external_poses())
    server.loop.create_task(_start_server_and_confirm_runtime())
    from .http_admission import install as install_http_admission

    install_http_admission(server, on_error=_http_runtime_fault)
    server.loop.run_forever()
