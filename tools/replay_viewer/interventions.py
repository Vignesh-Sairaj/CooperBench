"""Intervention classification, specialized channel parsers, and anomaly detectors.

Encapsulates CooperBench experiment taxonomy classification (prompt norms,
shared-log channels, STORM OCC workspaces, DeLM context boards), raw channel
log parsing, and infrastructure/runtime anomaly detection.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

# Public Algebraic Data Types (ordered top-down).


@dataclass(frozen=True, slots=True)
class SharedLogEntry:
    """Single structured post recorded in the append-only shared communication log."""

    seq: int
    seq_str: str
    timestamp: float
    iso_timestamp: str
    sender: str
    tag: str
    taxonomy: str
    message: str


@dataclass(frozen=True, slots=True)
class SharedLogReadEvent:
    """Agent read command targeting the shared log file and its stdout footprint."""

    agent_id: str
    step: int
    timestamp: float
    read_kind: Literal["cat", "tail", "grep", "wc", "sed", "head", "python", "other"]
    command: str
    chars_ingested: int
    lines_ingested: int


@dataclass(frozen=True, slots=True)
class SharedLogChannelData:
    """Compiled shared-log channel state, read telemetry, and tag breakdown."""

    entries: tuple[SharedLogEntry, ...]
    reads: tuple[SharedLogReadEvent, ...]
    taxonomy: str
    total_lines: int
    tag_counts: dict[str, int]
    read_counts: dict[str, int]
    total_chars_ingested: int


@dataclass(frozen=True, slots=True)
class DelmBoardEvent:
    """Structured event from a DeLM context board event stream."""

    sequence: int
    timestamp: float
    actor: str
    kind: str
    summary: str
    payload: dict[str, Any]
    wait_requested: float | None = None
    wait_actual: float | None = None
    woke_by: str | None = None


@dataclass(frozen=True, slots=True)
class DelmChannelData:
    """Compiled DeLM board queue state, wait/timeout counts, and event stream."""

    prepopulate_queue: bool
    preseed_max_sequence: int
    events: tuple[DelmBoardEvent, ...]
    summary: dict[str, Any]
    waits_total: int
    timeouts_total: int
    waited_seconds_total: float


@dataclass(frozen=True, slots=True)
class StormEvent:
    """Workspace versioning or OCC rejection event from STORM execution."""

    timestamp: float
    kind: str
    agent_id: str
    step: int | None
    summary: str
    writes: tuple[str, ...] = ()
    rolled_back: tuple[str, ...] = ()
    stale_deps: tuple[tuple[str, int, int, str], ...] = ()
    command: str | None = None


@dataclass(frozen=True, slots=True)
class StormChannelData:
    """Compiled STORM shared-workspace OCC settings, rejections, and write telemetry."""

    occ: bool
    rollback: bool
    settings: dict[str, Any]
    events: tuple[StormEvent, ...]
    reject_count: int
    would_reject_count: int
    blocked_command_count: int
    write_count: int
    files_versioned: int


@dataclass(frozen=True, slots=True)
class EvalAnomaly:
    """Infrastructure or runaway command anomaly detected in eval/trajectory logs."""

    kind: Literal["host_cpu_timeout_flake", "runaway_command_timeout"]
    severity: Literal["warning", "danger"]
    label: str
    details: str
    affected_features: tuple[int, ...] = ()
    agent_id: str | None = None
    step: int | None = None
    duration_seconds: float | None = None


# Regex patterns for anomaly detection and fallback log parsing.

_TIMEOUT_FLAKE_RE = re.compile(
    r"Server on port \d+ did not become ready within 10 seconds|did not become ready within 10 seconds"
)
_COMMS_LOG_LINE_RE = re.compile(
    r"^\[#(?P<seq>\d+)\s+(?P<iso>[^\s]+)\s+(?P<sender>\S+)\s+(?P<tag>[^\]]+)\]\s*(?P<body>.*)$"
)
_COMMAND_SPLIT_RE = re.compile(r"(?:&&|\|\||;|\n)+")
_TOKEN_SHARED_LOG_INTENTS_RE = re.compile(r"shared[-_]log[-_]intents")
_TOKEN_INTENTS_RE = re.compile(r"(?:^|[-_\s])intents(?:$|[-_\s])")
_TOKEN_STORM_RE = re.compile(r"(?:^|[-_\s])storm(?:$|[-_\s])")

_DELM_DISPLAY_KINDS = frozenset(
    {
        "item",
        "claim",
        "reserve",
        "status",
        "note",
        "wait",
        "done",
        "body",
        "attached",
        "expand",
        "apply",
        "apply_result",
    }
)


# Public API functions.


def extract_extended_config_flags(
    source_dict: dict[str, Any],
    run_log_dir: Path | None,
) -> dict[str, Any]:
    """Extracts harness config flags covering communication, prompt norms, STORM, and DeLM."""
    flags: dict[str, Any] = {
        "delivery_timing": False,
        "delivery_max_hold_steps": 4,
        "delivery_boundary_mode": "natural",
        "message_threading": False,
        "thread_pin_mode": "every_turn",
        "message_intents": False,
        "intent_filter_fyi": False,
        "intent_presubmit_check": False,
        "step_counter": False,
        "shared_log": False,
        "shared_log_taxonomy": None,
        "announce_task_prompt": False,
        "allow_shared_code_prompt": False,
        "storm": False,
        "storm_occ": False,
        "delm": False,
        "delm_prepopulate_queue": True,
    }

    yaml_flag_keys = (
        "delivery_timing",
        "delivery_max_hold_steps",
        "delivery_boundary_mode",
        "message_threading",
        "thread_pin_mode",
        "message_intents",
        "intent_filter_fyi",
        "intent_presubmit_check",
        "step_counter",
        "shared_log",
        "shared_log_taxonomy",
        "announce_task_prompt",
        "allow_shared_code_prompt",
        "storm",
        "storm_occ",
        "delm",
        "delm_prepopulate_queue",
    )

    storm_occ_explicit: bool | None = None
    raw_conf = source_dict.get("agent_config") or source_dict.get("agent") or {}
    if isinstance(raw_conf, str):
        for line in raw_conf.splitlines():
            line_s = line.strip()
            if not line_s or line_s.startswith("#") or ":" not in line_s:
                continue
            key_part, val_part = line_s.split(":", 1)
            key = key_part.strip()
            val_raw = val_part.strip()
            parsed_val = _parse_yaml_scalar(val_raw)
            if key == "storm_state_mgmt" and bool(parsed_val):
                flags["storm"] = True
            elif key == "storm_occ":
                storm_occ_explicit = bool(parsed_val)
                flags["storm_occ"] = bool(parsed_val)
            elif key == "prepopulate_queue":
                flags["delm_prepopulate_queue"] = bool(parsed_val)
            elif key in yaml_flag_keys:
                flags[key] = parsed_val
    elif isinstance(raw_conf, dict):
        for key in yaml_flag_keys:
            if key in raw_conf:
                flags[key] = raw_conf[key]
        if raw_conf.get("storm_state_mgmt"):
            flags["storm"] = True
        if "storm_occ" in raw_conf:
            storm_occ_explicit = bool(raw_conf["storm_occ"])
            flags["storm_occ"] = bool(raw_conf["storm_occ"])
        if "prepopulate_queue" in raw_conf:
            flags["delm_prepopulate_queue"] = bool(raw_conf["prepopulate_queue"])

    run_config_json = _safe_load_json(run_log_dir / "config.json") if run_log_dir else None
    meta_sources = [d for d in (source_dict, run_config_json) if isinstance(d, dict)]

    cmd = str(source_dict.get("command") or "")
    cfg_path = str(source_dict.get("agent_config_path") or "")
    run_name = run_log_dir.name if run_log_dir else str(source_dict.get("run_name") or "")
    combined_hints = " ".join((cmd, cfg_path, run_name)).lower()

    # Shared-log runs set shared_log + taxonomy without triggering legacy message_intents.
    if "shared-log-factfail" in combined_hints or "shared_log_factfail" in combined_hints:
        flags["shared_log"] = True
        flags["shared_log_taxonomy"] = "delm"
    elif "shared-log-intents" in combined_hints or "shared_log_intents" in combined_hints:
        flags["shared_log"] = True
        flags["shared_log_taxonomy"] = "intents"
    elif "shared-log" in combined_hints or "shared_log" in combined_hints:
        flags["shared_log"] = True

    if (
        any(m.get("agent_framework") == "delm_msa_v2" for m in meta_sources)
        or "delm_cb" in combined_hints
        or "-delm" in run_name.lower()
    ):
        flags["delm"] = True

    for meta in meta_sources:
        if "prepopulate_queue" in meta:
            flags["delm_prepopulate_queue"] = bool(meta["prepopulate_queue"])
            break
    if "--no-prepopulate-queue" in cmd.lower() or "delm-no-queue" in combined_hints:
        flags["delm"] = True
        flags["delm_prepopulate_queue"] = False

    if "storm-soft" in combined_hints or "storm_soft_isolation" in combined_hints:
        flags["storm"] = True
        flags["storm_occ"] = False
    elif _TOKEN_STORM_RE.search(run_name.lower()) or "storm_medium" in cfg_path.lower():
        flags["storm"] = True
        if storm_occ_explicit is None:
            flags["storm_occ"] = True
    elif flags["storm"] and storm_occ_explicit is None:
        flags["storm_occ"] = True

    if "collab-prompt" in combined_hints or "collab_prompt" in combined_hints:
        flags["announce_task_prompt"] = True
        flags["allow_shared_code_prompt"] = True
    if "allow-shared-code" in combined_hints or "allow_shared_code" in combined_hints:
        flags["allow_shared_code_prompt"] = True
    if "announce-task" in combined_hints or "announce_task" in combined_hints:
        flags["announce_task_prompt"] = True

    if "delivery-timing" in combined_hints:
        flags["delivery_timing"] = True
    if "delivery-periodic" in combined_hints:
        flags["delivery_timing"] = True
        flags["delivery_boundary_mode"] = "periodic"
    if "threading" in combined_hints:
        flags["message_threading"] = True
    if "stepcounter" in combined_hints:
        flags["step_counter"] = True

    if not flags["shared_log"]:
        cleaned_cmd = _TOKEN_SHARED_LOG_INTENTS_RE.sub("", cmd.lower())
        cleaned_name = _TOKEN_SHARED_LOG_INTENTS_RE.sub("", run_name.lower())
        if _TOKEN_INTENTS_RE.search(cleaned_cmd) or _TOKEN_INTENTS_RE.search(cleaned_name):
            flags["message_intents"] = True

    if "comm-combined" in combined_hints:
        flags["delivery_timing"] = True
        flags["message_threading"] = True
        flags["message_intents"] = True
        flags["step_counter"] = True

    return flags


def classify_intervention(
    run_name: str,
    setting: str,
    config_flags: dict[str, Any],
    metadata: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Classifies a run into an intervention slug and plain-English display label."""
    rlow = run_name.lower()
    _ = metadata  # Reserved for future metadata overrides without changing signature.

    if setting == "solo":
        return ("solo", "Solo (1 agent)")

    if config_flags.get("shared_log") or "shared-log-" in rlow:
        taxonomy = str(config_flags.get("shared_log_taxonomy") or "").lower()
        if taxonomy == "delm" or "factfail" in rlow:
            return ("shared-log-factfail", "Shared Log (FACT/FAIL)")
        return ("shared-log-intents", "Shared Log (Intents)")

    if config_flags.get("delm") or "-delm" in rlow:
        if not config_flags.get("delm_prepopulate_queue", True) or "no-queue" in rlow:
            return ("delm-no-queue", "DeLM (No Queue)")
        return ("delm", "DeLM")

    if config_flags.get("storm") or "-storm" in rlow:
        if not config_flags.get("storm_occ", True) or "storm-soft" in rlow:
            return ("storm-soft", "STORM (Soft)")
        return ("storm", "STORM (OCC)")

    has_announce = bool(config_flags.get("announce_task_prompt"))
    has_shared_code = bool(config_flags.get("allow_shared_code_prompt"))
    if (has_announce and has_shared_code) or "collab-prompt" in rlow:
        return ("collab-prompt", "Collab Prompt")
    if has_shared_code or "allow-shared-code" in rlow:
        return ("allow-shared-code", "Allow Shared Code")
    if has_announce or "announce-task" in rlow:
        return ("announce-task", "Announce Task")

    has_dt = bool(config_flags.get("delivery_timing"))
    has_th = bool(config_flags.get("message_threading"))
    has_in = bool(config_flags.get("message_intents"))
    if "comm-combined" in rlow or (has_dt and has_th and has_in):
        return ("comm-combined", "Comm Combined")
    if "delivery-periodic" in rlow or (has_dt and config_flags.get("delivery_boundary_mode") == "periodic"):
        return ("delivery-periodic", "Periodic Delivery")
    if has_dt or "delivery-timing" in rlow:
        return ("delivery-timing", "Delivery Timing")
    if has_th or "-threading" in rlow:
        return ("threading", "Threading")
    if has_in or _TOKEN_INTENTS_RE.search(rlow):
        return ("intents", "Intent Tags")
    if setting == "team":
        return ("team", "Team (Lead/Member)")
    return ("baseline", "Baseline")


def parse_shared_log_channel(
    task_dir: Path,
    steps_by_agent: dict[str, list[Any]],
) -> SharedLogChannelData | None:
    """Parses append-only shared log posts and per-step agent read telemetry."""
    events_path = task_dir / "shared_log" / "meta" / "events.jsonl"
    comms_path = task_dir / "shared_log" / "public" / "comms.log"

    has_events = _safe_exists(events_path)
    has_comms = _safe_exists(comms_path)
    if not has_events and not has_comms:
        return None

    entries = _parse_shared_log_events_jsonl(events_path) if has_events else []
    if not entries and has_comms:
        entries = _parse_comms_log_fallback(comms_path)

    total_lines = 0
    if has_comms:
        try:
            total_lines = len(comms_path.read_text(encoding="utf-8", errors="replace").splitlines())
        except OSError:
            total_lines = 0
    if total_lines == 0 and entries:
        total_lines = sum(max(len(e.message.splitlines()), 1) for e in entries)

    taxonomy = "unknown"
    for entry in entries:
        if entry.taxonomy:
            taxonomy = entry.taxonomy
            break
    if taxonomy == "unknown" and entries:
        tags = {e.tag.upper() for e in entries}
        taxonomy = "delm" if tags & {"FACT", "FAIL"} else "intents"

    tag_counts: dict[str, int] = {}
    for entry in entries:
        tag_key = entry.tag or "UNKNOWN"
        tag_counts[tag_key] = tag_counts.get(tag_key, 0) + 1

    reads: list[SharedLogReadEvent] = []
    read_counts: dict[str, int] = {}
    total_chars = 0

    for agent_id, steps in steps_by_agent.items():
        for step in steps:
            cmd = getattr(step, "command", None) or ""
            if "comms.log" not in cmd:
                continue
            read_kinds = _extract_comms_log_read_kinds(cmd)
            if not read_kinds:
                continue
            output = getattr(step, "output", "") or ""
            out_chars = len(output)
            out_lines = len(output.splitlines()) if output else 0
            step_num = int(getattr(step, "step_number", 0))
            ts = float(getattr(step, "timestamp", 0.0))
            for idx, rkind in enumerate(read_kinds):
                chars_here = out_chars if idx == 0 else 0
                lines_here = out_lines if idx == 0 else 0
                reads.append(
                    SharedLogReadEvent(
                        agent_id=agent_id,
                        step=step_num,
                        timestamp=ts,
                        read_kind=rkind,
                        command=cmd,
                        chars_ingested=chars_here,
                        lines_ingested=lines_here,
                    )
                )
                read_counts[rkind] = read_counts.get(rkind, 0) + 1
                total_chars += chars_here

    reads.sort(key=lambda r: (r.timestamp, r.agent_id, r.step))

    return SharedLogChannelData(
        entries=tuple(entries),
        reads=tuple(reads),
        taxonomy=taxonomy,
        total_lines=total_lines,
        tag_counts=tag_counts,
        read_counts=read_counts,
        total_chars_ingested=total_chars,
    )


def parse_delm_channel(task_dir: Path) -> DelmChannelData | None:
    """Parses DeLM board event stream (`delm_board_events.json`), queue seed, and waits."""
    events_path = task_dir / "delm_board_events.json"
    data = _safe_load_json(events_path)
    if not isinstance(data, dict):
        return None

    raw_events = data.get("events")
    if not isinstance(raw_events, list):
        raw_events = []

    preseed_raw = data.get("preseed_max_sequence")
    preseed_max_sequence = int(preseed_raw) if isinstance(preseed_raw, (int, float)) else 0
    if "prepopulate_queue" in data:
        prepopulate_queue = bool(data["prepopulate_queue"])
    elif preseed_raw is not None:
        prepopulate_queue = preseed_max_sequence > 0
    else:
        prepopulate_queue = any(
            (e.get("actor") in (None, "system")) and e.get("kind") == "item" for e in raw_events if isinstance(e, dict)
        )

    epoch_offset = _compute_delm_epoch_offset(raw_events)

    parsed_events: list[DelmBoardEvent] = []
    waits_total = 0
    timeouts_total = 0
    waited_seconds_total = 0.0
    fallback_by_kind: dict[str, int] = {}

    for ev in raw_events:
        if not isinstance(ev, dict):
            continue
        kind = str(ev.get("kind") or "")
        fallback_by_kind[kind] = fallback_by_kind.get(kind, 0) + 1
        if kind not in _DELM_DISPLAY_KINDS:
            continue

        seq = int(ev.get("sequence") or 0)
        time_ns = float(ev.get("time_ns") or 0.0)
        ts = (time_ns / 1e9) + epoch_offset if time_ns > 0 else 0.0
        actor = str(ev.get("actor") or "system")
        payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}

        wait_requested: float | None = None
        wait_actual: float | None = None
        woke_by: str | None = None
        if kind == "wait":
            waits_total += 1
            req = payload.get("requested")
            act = payload.get("waited")
            wait_requested = float(req) if isinstance(req, (int, float)) else None
            wait_actual = float(act) if isinstance(act, (int, float)) else None
            if wait_actual is not None:
                waited_seconds_total += wait_actual
            woke_raw = payload.get("woke_by")
            woke_by = str(woke_raw) if woke_raw is not None else None
            if woke_by == "timeout":
                timeouts_total += 1

        parsed_events.append(
            DelmBoardEvent(
                sequence=seq,
                timestamp=ts,
                actor=actor,
                kind=kind,
                summary=_summarize_delm_event(kind, actor, payload),
                payload=payload,
                wait_requested=wait_requested,
                wait_actual=wait_actual,
                woke_by=woke_by,
            )
        )

    raw_summary = data.get("summary")
    summary: dict[str, Any] = (
        dict(raw_summary)
        if isinstance(raw_summary, dict)
        else {
            "total_events": len(raw_events),
            "by_kind": fallback_by_kind,
        }
    )

    return DelmChannelData(
        prepopulate_queue=prepopulate_queue,
        preseed_max_sequence=preseed_max_sequence,
        events=tuple(parsed_events),
        summary=summary,
        waits_total=waits_total,
        timeouts_total=timeouts_total,
        waited_seconds_total=round(waited_seconds_total, 3),
    )


def parse_storm_channel(
    task_dir: Path,
    result_data: dict[str, Any],
) -> StormChannelData | None:
    """Parses STORM shared-workspace OCC events, rollbacks, and soft-isolation traces."""
    events_path = task_dir / "storm_events.json"
    raw_storm_events = _safe_load_any(events_path)
    storm_meta = result_data.get("storm") if isinstance(result_data.get("storm"), dict) else None

    if raw_storm_events is None and storm_meta is None:
        return None

    settings: dict[str, Any] = {}
    if isinstance(storm_meta, dict) and isinstance(storm_meta.get("settings"), dict):
        settings = dict(storm_meta["settings"])
    elif isinstance(raw_storm_events, dict) and isinstance(raw_storm_events.get("settings"), dict):
        settings = dict(raw_storm_events["settings"])

    occ = bool(settings.get("occ", True))
    rollback = bool(settings.get("rollback", occ))
    files_versioned = int((storm_meta or {}).get("files_versioned") or 0)

    raw_list: list[dict[str, Any]] = []
    if isinstance(raw_storm_events, list):
        raw_list = [e for e in raw_storm_events if isinstance(e, dict)]
    elif isinstance(raw_storm_events, dict) and isinstance(raw_storm_events.get("events"), list):
        raw_list = [e for e in raw_storm_events["events"] if isinstance(e, dict)]

    parsed_events: list[StormEvent] = []
    reject_count = 0
    would_reject_count = 0
    blocked_command_count = 0
    write_count = 0
    seen_files: set[str] = set()

    for ev in raw_list:
        kind = str(ev.get("kind") or "")
        if kind == "command":
            continue

        ts = float(ev.get("t") or ev.get("timestamp") or 0.0)
        agent_id = str(ev.get("agent") or ev.get("agent_id") or "")
        step_raw = ev.get("step")
        step_val = int(step_raw) if isinstance(step_raw, (int, float)) else None

        writes = _extract_storm_writes(ev)
        seen_files.update(writes)
        rolled_raw = ev.get("rolled_back")
        rolled_back = tuple(str(x) for x in rolled_raw) if isinstance(rolled_raw, list) else ()
        stale_deps = _extract_storm_stale_deps(ev.get("stale_deps"))
        cmd = str(ev["command"]) if ev.get("command") is not None else None

        if kind == "reject":
            reject_count += 1
        elif kind == "would_reject":
            would_reject_count += 1
        elif kind == "blocked_command":
            blocked_command_count += 1
        elif kind == "write":
            write_count += 1

        parsed_events.append(
            StormEvent(
                timestamp=ts,
                kind=kind,
                agent_id=agent_id,
                step=step_val,
                summary=_summarize_storm_event(kind, agent_id, writes, rolled_back, stale_deps, cmd, ev),
                writes=writes,
                rolled_back=rolled_back,
                stale_deps=stale_deps,
                command=cmd,
            )
        )

    if not raw_list and isinstance(storm_meta, dict):
        event_counts = storm_meta.get("event_counts")
        if isinstance(event_counts, dict):
            for counts in event_counts.values():
                if not isinstance(counts, dict):
                    continue
                reject_count += int(counts.get("reject") or 0)
                would_reject_count += int(counts.get("would_reject") or 0)
                blocked_command_count += int(counts.get("blocked_command") or 0)
                write_count += int(counts.get("write") or 0)

    if files_versioned == 0 and seen_files:
        files_versioned = len(seen_files)

    return StormChannelData(
        occ=occ,
        rollback=rollback,
        settings=settings,
        events=tuple(parsed_events),
        reject_count=reject_count,
        would_reject_count=would_reject_count,
        blocked_command_count=blocked_command_count,
        write_count=write_count,
        files_versioned=files_versioned,
    )


def detect_eval_anomalies(
    eval_data: dict[str, Any],
    steps_by_agent: dict[str, list[Any]],
    result_data: dict[str, Any],
) -> list[EvalAnomaly]:
    """Detects evaluation port-readiness timeout flakes and runaway agent command timeouts."""
    anomalies: list[EvalAnomaly] = []

    affected_flake_features = _find_timeout_flake_features(eval_data, result_data)
    if affected_flake_features:
        feat_str = ", ".join(f"f{f}" for f in affected_flake_features)
        anomalies.append(
            EvalAnomaly(
                kind="host_cpu_timeout_flake",
                severity="warning",
                label="Host CPU 10s Server Startup Timeout",
                details=(
                    f"Test harness server readiness timed out within 10 seconds on feature(s): {feat_str}. "
                    "Indicates container startup contention rather than a patch defect."
                ),
                affected_features=tuple(affected_flake_features),
            )
        )

    for agent_id, steps in steps_by_agent.items():
        for idx, step in enumerate(steps):
            step_ts = float(getattr(step, "timestamp", 0.0))
            if step_ts <= 0:
                continue
            rc = getattr(step, "returncode", None)
            next_ts = float(getattr(steps[idx + 1], "timestamp", 0.0)) if idx + 1 < len(steps) else 0.0
            if next_ts <= step_ts:
                continue
            dur = next_ts - step_ts
            if (rc == -1 and dur >= 1800.0) or dur >= 3600.0:
                cmd = str(getattr(step, "command", None) or "").strip().replace("\n", " ")
                cmd_snip = cmd[:100] + ("..." if len(cmd) > 100 else "")
                step_num = int(getattr(step, "step_number", 0))
                anomalies.append(
                    EvalAnomaly(
                        kind="runaway_command_timeout",
                        severity="danger",
                        label=f"Runaway Command ({int(round(dur))}s)",
                        details=f"{agent_id} step {step_num} hung for {dur:.1f}s (rc={rc}): {cmd_snip}",
                        agent_id=agent_id,
                        step=step_num,
                        duration_seconds=round(dur, 1),
                    )
                )

    return anomalies


def has_timeout_flake_in_eval(eval_data: dict[str, Any]) -> bool:
    """Fast check for whether an eval.json payload hit the 10-second port-readiness flake."""
    return bool(_find_timeout_flake_features(eval_data, {}))


# Private helpers.


def _parse_yaml_scalar(val_raw: str) -> Any:
    cleaned = val_raw.split("#", 1)[0].strip().strip("\"'")
    low = cleaned.lower()
    if low in ("true", "yes"):
        return True
    if low in ("false", "no"):
        return False
    if cleaned.isdigit():
        return int(cleaned)
    return low


def _safe_exists(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return False


def _safe_load_json(path: Path) -> dict[str, Any] | None:
    data = _safe_load_any(path)
    return data if isinstance(data, dict) else None


def _safe_load_any(path: Path) -> Any:
    if not _safe_exists(path):
        return None
    try:
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _parse_shared_log_events_jsonl(events_path: Path) -> list[SharedLogEntry]:
    entries: list[SharedLogEntry] = []
    try:
        lines = events_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return entries

    for idx, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        seq = int(obj.get("seq") or idx)
        seq_str = str(obj.get("seq_str") or f"{seq:03d}")
        entries.append(
            SharedLogEntry(
                seq=seq,
                seq_str=seq_str,
                timestamp=float(obj.get("timestamp") or 0.0),
                iso_timestamp=str(obj.get("iso_timestamp") or ""),
                sender=str(obj.get("from") or obj.get("sender") or ""),
                tag=str(obj.get("tag") or "FYI"),
                taxonomy=str(obj.get("taxonomy") or ""),
                message=str(obj.get("message") or obj.get("body") or ""),
            )
        )
    return entries


def _parse_comms_log_fallback(comms_path: Path) -> list[SharedLogEntry]:
    entries: list[SharedLogEntry] = []
    try:
        lines = comms_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return entries

    curr: dict[str, Any] | None = None
    for line in lines:
        m = _COMMS_LOG_LINE_RE.match(line)
        if m:
            seq = int(m.group("seq"))
            if curr is not None and curr["seq"] == seq:
                curr["lines"].append(m.group("body"))
                continue
            if curr is not None:
                entries.append(_finalize_comms_entry(curr))
            curr = {
                "seq": seq,
                "seq_str": m.group("seq"),
                "iso": m.group("iso"),
                "sender": m.group("sender"),
                "tag": m.group("tag"),
                "lines": [m.group("body")],
            }
        elif curr is not None and line.strip():
            curr["lines"].append(line)

    if curr is not None:
        entries.append(_finalize_comms_entry(curr))
    return entries


def _finalize_comms_entry(curr: dict[str, Any]) -> SharedLogEntry:
    tag = str(curr["tag"])
    taxonomy = "delm" if tag.upper() in ("FACT", "FAIL") else "intents"
    return SharedLogEntry(
        seq=curr["seq"],
        seq_str=curr["seq_str"],
        timestamp=0.0,
        iso_timestamp=curr["iso"],
        sender=curr["sender"],
        tag=tag,
        taxonomy=taxonomy,
        message="\n".join(curr["lines"]).strip(),
    )


def _extract_comms_log_read_kinds(
    cmd: str,
) -> list[Literal["cat", "tail", "grep", "wc", "sed", "head", "python", "other"]]:
    # Strip heredoc payloads so mentions inside post_log <<'EOF' aren't miscounted.
    outside_heredoc = re.sub(r"<<-?\s*['\"]?(\w+)['\"]?.*?\n\1(?=\s|$|[;&|])", "", cmd, flags=re.DOTALL)
    kinds: list[Literal["cat", "tail", "grep", "wc", "sed", "head", "python", "other"]] = []
    for clause in _COMMAND_SPLIT_RE.split(outside_heredoc):
        c_low = clause.strip().lower()
        if "comms.log" not in c_low:
            continue
        if re.match(r"^(?:which\s+|post_log\b)", c_low) and not re.search(
            r"\b(?:cat|tail|head|grep|wc|sed|python[0-9.]*)\b", c_low
        ):
            continue
        # If pipelined (e.g. cat /shared/comms.log | tail -n 25), classify by the consumer.
        if re.search(r"\btail\b", c_low):
            kinds.append("tail")
        elif re.search(r"\bgrep\b", c_low):
            kinds.append("grep")
        elif re.search(r"\bhead\b", c_low):
            kinds.append("head")
        elif re.search(r"\bsed\b", c_low):
            kinds.append("sed")
        elif re.search(r"\bwc\b", c_low):
            kinds.append("wc")
        elif re.search(r"\bpython[0-9.]*\b", c_low):
            kinds.append("python")
        elif re.search(r"\bcat\b", c_low):
            kinds.append("cat")
        else:
            kinds.append("other")
    return kinds


def _compute_delm_epoch_offset(raw_events: list[Any]) -> float:
    for ev in raw_events:
        if not isinstance(ev, dict) or ev.get("kind") != "session":
            continue
        payload = ev.get("payload")
        time_ns = ev.get("time_ns")
        if not isinstance(payload, dict) or not isinstance(time_ns, (int, float)):
            continue
        rec_ns = payload.get("recorded_at_ns")
        if isinstance(rec_ns, (int, float)) and abs(float(rec_ns) - float(time_ns)) > 1e12:
            return (float(rec_ns) - float(time_ns)) / 1e9
    return 0.0


def _summarize_delm_event(kind: str, actor: str, payload: dict[str, Any]) -> str:
    if kind == "item":
        return f"Queued item: {str(payload.get('subject') or '')[:90]}"
    if kind == "reserve":
        return f"{actor} reserved: {str(payload.get('subject') or '')[:90]}"
    if kind == "claim":
        return f"{actor} claimed {str(payload.get('item') or '')[:12]}"
    if kind == "status":
        return f"{actor} status: {str(payload.get('text') or '')[:90]}"
    if kind == "note":
        ntype = str(payload.get("type") or "NOTE")
        text = str(payload.get("text") or "").replace("\n", " ")[:110]
        return f"{actor} note [{ntype}]: {text}"
    if kind == "wait":
        req = payload.get("requested")
        act = payload.get("waited")
        woke = payload.get("woke_by") or "unknown"
        req_s = f"{float(req):.0f}s" if isinstance(req, (int, float)) else "?"
        act_s = f"{float(act):.1f}s" if isinstance(act, (int, float)) else "?"
        return f"{actor} read --wait {req_s} -> {woke} ({act_s})"
    if kind == "done":
        return f"{actor} done: {str(payload.get('summary') or '')[:90]}"
    if kind in ("apply", "apply_result"):
        return f"{actor} {kind}: {str(payload.get('written') or payload.get('decisions') or '')[:90]}"
    return f"{actor} {kind}"


def _extract_storm_writes(ev: dict[str, Any]) -> tuple[str, ...]:
    writes = ev.get("writes")
    if isinstance(writes, list):
        return tuple(str(w) for w in writes)
    files = ev.get("files")
    if isinstance(files, dict):
        return tuple(str(k) for k in files)
    if ev.get("path") is not None:
        return (str(ev["path"]),)
    return ()


def _extract_storm_stale_deps(raw_deps: Any) -> tuple[tuple[str, int, int, str], ...]:
    if not isinstance(raw_deps, list):
        return ()
    out: list[tuple[str, int, int, str]] = []
    for item in raw_deps:
        if isinstance(item, (list, tuple)) and len(item) >= 4:
            out.append((str(item[0]), int(item[1]), int(item[2]), str(item[3])))
    return tuple(out)


def _summarize_storm_event(
    kind: str,
    agent_id: str,
    writes: tuple[str, ...],
    rolled_back: tuple[str, ...],
    stale_deps: tuple[tuple[str, int, int, str], ...],
    cmd: str | None,
    ev: dict[str, Any],
) -> str:
    if kind == "reject":
        rb = ", ".join(rolled_back or writes)
        dep_info = ""
        if stale_deps:
            p, v1, v2, by = stale_deps[0]
            dep_info = f" (stale {p} v{v1}->v{v2} by {by})"
        return f"OCC ROLLBACK {agent_id}: [{rb}]{dep_info}"
    if kind == "would_reject":
        wr = ", ".join(writes)
        stale_targets = ev.get("stale_targets") or []
        detail = ""
        if stale_deps:
            p, v1, v2, by = stale_deps[0]
            detail = f" (stale dep {p} v{v1}->v{v2} by {by})"
        elif isinstance(stale_targets, list) and stale_targets and isinstance(stale_targets[0], list):
            t0 = stale_targets[0]
            if len(t0) >= 4:
                detail = f" (stale target {t0[0]} v{t0[1]}->v{t0[2]} by {t0[3]})"
        return f"Soft would-reject {agent_id}: [{wr}]{detail}"
    if kind == "blocked_command":
        return f"Blocked cmd {agent_id}: {(cmd or '')[:80]}"
    if kind == "write":
        return f"{agent_id} wrote {', '.join(writes[:3])}"
    if kind == "deferred_change":
        return f"{agent_id} deferred change to {', '.join(writes[:2])}"
    if kind == "resumed_stopped_process":
        return f"{agent_id} resumed stopped pids {ev.get('pids') or []}"
    return f"{agent_id} {kind}"


def _find_timeout_flake_features(
    eval_data: dict[str, Any],
    result_data: dict[str, Any],
) -> list[int]:
    affected: list[int] = []
    feature_results = eval_data.get("feature_results")
    if isinstance(feature_results, list):
        for fr in feature_results:
            if not isinstance(fr, dict) or fr.get("passed"):
                continue
            out = str(fr.get("test_output") or fr.get("output") or "")
            if _TIMEOUT_FLAKE_RE.search(out):
                fid = fr.get("feature_id")
                if isinstance(fid, (int, float)):
                    affected.append(int(fid))
        return affected

    raw_feats = eval_data.get("features") or result_data.get("features") or []
    for idx, key in enumerate(("feature1", "feature2")):
        fobj = eval_data.get(key)
        if not isinstance(fobj, dict) or fobj.get("passed"):
            continue
        out = str(fobj.get("test_output") or fobj.get("output") or "")
        if _TIMEOUT_FLAKE_RE.search(out):
            fid = int(raw_feats[idx]) if idx < len(raw_feats) else idx + 1
            affected.append(fid)
    return affected
