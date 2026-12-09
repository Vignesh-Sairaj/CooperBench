"""Data compiler for the 3-pane CooperBench multi-agent replay viewer.

Discovers benchmark runs, parses and stitches solver/summarizer trajectory
segments, matches sent and received messages with delivery buffering,
reconstructs evolving thread board state, and compiles chronological timelines.
"""

from __future__ import annotations

import csv
import json
import re
import shlex
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from cooperbench.agents.mini_swe_agent_v2.agents.communication import (
    COMPACTION_BOARD_HEADING,
    classify_command,
)

from .interventions import (
    DelmChannelData,
    SharedLogChannelData,
    StormChannelData,
    classify_intervention,
    detect_eval_anomalies,
    extract_extended_config_flags,
    has_timeout_flake_in_eval,
    parse_delm_channel,
    parse_shared_log_channel,
    parse_storm_channel,
)


def _resolve_default_repo_root() -> Path:
    """Resolve repository root supporting both normal checkouts and git worktrees."""
    checkout_root = Path(__file__).resolve().parents[2]
    if (checkout_root / "logs").exists():
        return checkout_root
    git_file = checkout_root / ".git"
    if git_file.is_file():
        try:
            line = git_file.read_text(encoding="utf-8").strip()
            if line.startswith("gitdir:"):
                gitdir_path = Path(line.split(":", 1)[1].strip())
                if len(gitdir_path.parents) >= 3 and (gitdir_path.parents[2] / "logs").exists():
                    return gitdir_path.parents[2]
        except Exception:
            pass
    return checkout_root


MAIN_REPO_ROOT = _resolve_default_repo_root()

# Regular expressions with re.VERBOSE for robust trajectory parsing.

_SEND_WORD_RE = re.compile(r"(?<![\w-])send_message\b")
_POST_LOG_WORD_RE = re.compile(r"(?<![\w-])post_log\b")
_AGENT_TOKEN_RE = re.compile(r"^agent\d+$")
_FEATURES_DIR_RE = re.compile(r"^f\d+(?:_f\d+)*$")
_SHARD_RUN_RE = re.compile(r"[-_]shard\d+of\d+", re.IGNORECASE)
_RUN_THINKING_RE = re.compile(r"(?:^|[-_])(low|medium|high)(?:$|[-_])")

_SEND_HEREDOC_RE = re.compile(
    r"""
    (?<![\w-])send_message
    (?P<header>[ \t]+[^\n]*?)
    [ \t]*<<-?[ \t]*['"]?(?P<tag>\w+)['"]?[ \t]*\n
    (?P<body>.*?)
    \n[ \t]*(?P=tag)(?=\s|$|[;&|])
    """,
    re.DOTALL | re.VERBOSE,
)

_SEND_QUOTED_RE = re.compile(
    r"""
    (?<![\w-])send_message
    (?P<header>(?:[ \t]+(?:[^\s;&|'"]+|"(?:\\.|[^"\\])*"|'[^']*'))+)
    [ \t]+(?:
        "(?P<dq>(?:\\.|[^"\\])*)"
        |
        '(?P<sq>[^']*)'
    )
    (?=\s|$|[;&|])
    """,
    re.VERBOSE,
)

_TOOL_CONFIRM_RE = re.compile(
    r"""
    Message[ \t]+sent[ \t]+to[ \t]+(?P<recipient>\w+)
    (?:[ \t]*\((?P<meta>[^)]*)\))?
    """,
    re.VERBOSE,
)

_INCOMING_MSG_RE = re.compile(
    r"""
    ^\[
    (?P<kind>Message|Reply)
    (?:[ \t]+(?P<id>m\d+|\w+))?
    [ \t]+from[ \t]+(?P<sender>\w+)
    (?:\s*\((?P<meta>[^)]*)\))?
    (?:[ \t]*—[ \t]*(?P<blocked>[^\]]*))?
    \]:?[ \t]*
    (?P<body>.*)$
    """,
    re.DOTALL | re.VERBOSE,
)

_FOOTER_OPEN_THREADS_RE = re.compile(
    r"""
    \[Open[ \t]+threads[ \t]*\((?P<count>\d+)\):
    (?P<body>.*?)
    \]
    """,
    re.DOTALL | re.VERBOSE,
)

_FOOTER_PENDING_RE = re.compile(
    r"""
    \[Pending[ \t]+colleague[ \t]+requests/proposals[ \t]*\((?P<count>\d+)\):
    (?P<body>.*?)
    \]
    """,
    re.DOTALL | re.VERBOSE,
)

_FOOTER_STEP_COUNTER_RE = re.compile(
    r"""
    \[Step[ \t]+(?P<curr>\d+)[ \t]+of[ \t]+(?P<total>\d+):
    [ \t]*(?P<left>\d+)[ \t]*left\.[^\]]*\]
    """,
    re.VERBOSE,
)

_TOUCHED_FILE_RE = re.compile(
    r"""
    (?:
        (?:cat|tee|nl|head|tail|sed|python[0-9.]*|pytest|git\s+apply|patch)[ \t]+[^\n]*?
        (?P<file1>[a-zA-Z0-9_.-]+(?:/[a-zA-Z0-9_.-]+)*\.(?:py|go|rs|js|ts|tsx|jsx|json|md|txt|sh|toml|yaml|yml))
        |
        (?:>|>>)[ \t]*(?P<file2>[a-zA-Z0-9_.-]+(?:/[a-zA-Z0-9_.-]+)*\.(?:py|go|rs|js|ts|tsx|jsx|json|md|txt|sh|toml|yaml|yml))
    )
    """,
    re.VERBOSE,
)

_HARNESS_CONFIG_DIR = Path(__file__).resolve().parents[2] / "src/cooperbench/agents/mini_swe_agent_v2/config"
_STEP_LIMIT_RE = re.compile(r"^[ \t]*step_limit:[ \t]*(?P<val>\d+)", re.MULTILINE)
_COMPACTION_TRIGGER_RE = re.compile(r"^[ \t]*compaction_token_trigger:[ \t]*(?P<val>\d+)", re.MULTILINE)
_THINKING_LEVEL_RE = re.compile(r"^[ \t]*thinkingLevel:[ \t]*(?P<val>[A-Za-z]+)", re.MULTILINE)
_CLI_MODEL_RE = re.compile(r"(?:^|[ \t])(?:-m|--model)[ \t=]+(?P<model>[^\s]+)")

# Algebraic Data Types for disjoint event/parse outcomes.


@dataclass(frozen=True, slots=True)
class CompactionEvent:
    """Context compaction boundary where history was replaced by a summary."""

    agent_id: str
    step: int
    timestamp: float
    summary: str
    pinned_board: str | None = None
    kept_turns_count: int = 0


@dataclass(frozen=True, slots=True)
class NudgeEvent:
    """Harness nudge injected into agent context to guide coordination or submission."""

    agent_id: str
    kind: Literal["held_flush", "uncommitted_submit", "obligation_presubmit", "peer_exited"]
    step: int
    timestamp: float
    message: str


@dataclass(frozen=True, slots=True)
class MessageEvent:
    """Inter-agent message with delivery timing, threading, and intent metadata."""

    id: str
    sender: str
    recipient: str
    content: str
    intent: str | None
    reply_to: str | None
    resolve: bool
    wait: bool
    sent_step: int
    sent_at: float
    receiver_step_at_send: int
    receiver_action_at_send: str
    receiver_rc_at_send: int
    delivered_step: int | None
    delivered_at: float | None
    held_steps: int
    hold_reason: str
    flush_reason: str
    delivery_status: Literal["immediate", "held", "filtered_fyi", "undelivered_peer_exited"]


@dataclass(slots=True)
class ThreadEntry:
    """Tracked conversation thread keyed by root message ID."""

    thread_id: str
    opened_by: str
    opened_step: int
    status: Literal["open", "resolved"]
    last_sender: str
    last_message_id: str
    last_step: int
    last_intent: str | None
    root_summary: str
    last_summary: str
    history: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class AgentStep:
    """Single execution step taken by an agent."""

    agent_id: str
    step_number: int
    timestamp: float
    thought: str | None
    command: str | None
    action_phase: str
    touched_files: tuple[str, ...]
    returncode: int | None
    output: str
    diff_snippet: str | None
    prompt_tokens: int
    completion_tokens: int
    cumulative_cost: float
    footers: tuple[str, ...]
    injected_user_messages: tuple[str, ...] = ()


# Public API functions.


def list_runs(
    logs_dir: Path | str | None = None,
    results_dir: Path | str | None = None,
    extra_logs_dirs: Sequence[Path | str] | None = None,
) -> list[dict[str, Any]]:
    """Returns all discovered benchmark runs across primary and extra log roots."""
    ld, rd, extra_roots = _resolve_dirs(logs_dir, results_dir, extra_logs_dirs)
    discovered: dict[str, dict[str, Any]] = {}

    log_roots: list[tuple[Path, bool]] = [(ld, True), *((eld, False) for eld in extra_roots)]
    candidate_runs: list[tuple[Path, Path, bool]] = []
    seen_names: set[str] = set()
    for root_dir, is_primary in log_roots:
        if not _safe_exists(root_dir):
            continue
        root_entries, _ = _safe_iterdir(root_dir)
        for run_path in sorted(root_entries):
            if not _safe_is_dir(run_path):
                continue
            run_name = run_path.name
            if run_name in seen_names:
                continue
            seen_names.add(run_name)
            candidate_runs.append((run_path, root_dir, is_primary))

    def _build_run_entry(item: tuple[Path, Path, bool]) -> dict[str, Any] | None:
        run_path, root_dir, is_primary = item
        run_name = run_path.name
        config = _load_json(run_path / "config.json") or {}
        summary = _load_json(run_path / "summary.json") or {}
        launch = _load_json(run_path / "launch.json") or {}

        setting = _extract_run_setting(run_name, config, launch, summary, run_path=run_path)
        if setting not in ("coop", "team", "solo"):
            return None

        merged_meta = {**config, **summary, **launch}
        config_flags = extract_extended_config_flags(merged_meta, run_path)
        budgets = _extract_budgets(setting, merged_meta)
        git_enabled = bool(
            launch["git_enabled"]
            if "git_enabled" in launch
            else (launch.get("git") or config.get("git_enabled") or ("-git" in run_name))
        )
        headline = {
            "both_passed_count": summary.get("both_passed_count", 0),
            "total_pairs_count": summary.get("total_pairs_count", 0),
            "pass_rate_both": summary.get("pass_rate_both", 0.0),
            "total_messages_sent": summary.get("total_messages_sent", 0),
            "total_cost_usd": summary.get("total_cost_usd", 0.0),
        }

        source_kind, source_label = _classify_run_source(run_path, root_dir, is_primary)
        intervention, intervention_label = classify_intervention(run_name, setting, config_flags, merged_meta)
        team_size, feature_count, perm_skipped = _inspect_run_tree(run_path, setting, config, summary, launch)
        thinking_level = _extract_thinking_level(run_name, budgets)

        return {
            "run_name": run_name,
            "setting": setting,
            "model": _extract_model(run_name, config, launch, summary),
            "subset": launch.get("subset")
            or config.get("subset")
            or ("flash_10" if "flash_10" in run_name else "core"),
            "git_enabled": git_enabled,
            "budgets": budgets,
            "headline": headline,
            "config_flags": config_flags,
            "has_results_dir": False,
            "team_size": team_size,
            "feature_count": feature_count,
            "intervention": intervention,
            "intervention_label": intervention_label,
            "source_kind": source_kind,
            "source_label": source_label,
            "is_shard": bool(_SHARD_RUN_RE.search(run_name)),
            "thinking_level": thinking_level,
            "permission_errors_skipped": perm_skipped,
            "_log_dir": str(run_path),
            "_raw_meta": merged_meta,
        }

    if len(candidate_runs) > 1:
        with ThreadPoolExecutor(max_workers=min(16, len(candidate_runs))) as pool:
            built_entries = list(pool.map(_build_run_entry, candidate_runs))
    else:
        built_entries = [_build_run_entry(c) for c in candidate_runs]

    for entry in built_entries:
        if entry is not None:
            discovered[entry["run_name"]] = entry

    if _safe_exists(rd):
        res_entries, _ = _safe_iterdir(rd)
        for res_path in sorted(res_entries):
            if not _safe_is_dir(res_path):
                continue
            run_name = res_path.name
            run_json = _load_json(res_path / "run.json") or {}
            if not run_json:
                continue
            existing = discovered.get(run_name, {})
            existing_log_path = Path(existing["_log_dir"]) if existing.get("_log_dir") else None
            existing_raw_meta = existing.get("_raw_meta") if isinstance(existing.get("_raw_meta"), dict) else {}
            merged_res_meta = {**existing_raw_meta, **run_json}
            setting = _extract_run_setting(run_name, run_json, existing, run_path=existing_log_path)
            if setting not in ("coop", "team", "solo"):
                continue

            headline = run_json.get("headline") or existing.get("headline") or {}
            config_flags = extract_extended_config_flags(merged_res_meta, existing_log_path)
            budgets = _extract_budgets(setting, merged_res_meta)
            git_raw = run_json.get("git_enabled")
            git_enabled = (
                bool(git_raw) if git_raw is not None else bool(existing.get("git_enabled") or ("-git" in run_name))
            )
            intervention, intervention_label = classify_intervention(run_name, setting, config_flags, merged_res_meta)
            thinking_level = _extract_thinking_level(run_name, budgets) or existing.get("thinking_level")

            discovered[run_name] = {
                "run_name": run_name,
                "setting": setting,
                "model": _extract_model(run_name, run_json, existing),
                "subset": run_json.get("subset") or existing.get("subset", ""),
                "git_enabled": git_enabled,
                "budgets": budgets,
                "headline": headline,
                "config_flags": config_flags,
                "has_results_dir": True,
                "team_size": existing.get("team_size")
                or (1 if setting == "solo" else (4 if "team4" in run_name else 2)),
                "feature_count": existing.get("feature_count") or (4 if "team4" in run_name else 2),
                "intervention": intervention,
                "intervention_label": intervention_label,
                "source_kind": existing.get("source_kind", "local"),
                "source_label": existing.get("source_label", "local"),
                "is_shard": existing.get("is_shard", bool(_SHARD_RUN_RE.search(run_name))),
                "thinking_level": thinking_level,
                "permission_errors_skipped": existing.get("permission_errors_skipped", 0),
            }

    cleaned: list[dict[str, Any]] = []
    for run in discovered.values():
        run.pop("_log_dir", None)
        run.pop("_raw_meta", None)
        cleaned.append(run)
    return sorted(cleaned, key=lambda r: r["run_name"])


def list_pairs_index(
    logs_dir: Path | str | None = None,
    results_dir: Path | str | None = None,
    extra_logs_dirs: Sequence[Path | str] | None = None,
) -> list[dict[str, Any]]:
    """Returns a cross-run task index mapping each replayable task group to every run that executed it."""
    ld, rd, extra_roots = _resolve_dirs(logs_dir, results_dir, extra_logs_dirs)
    runs = list_runs(ld, rd, extra_roots)
    run_dir_map = _build_run_dir_map(ld, extra_roots)
    pair_map: dict[tuple[str, int, tuple[int, ...]], dict[str, Any]] = {}

    scan_targets: list[tuple[dict[str, Any], Path]] = []
    for run in runs:
        run_name = run["run_name"]
        run_log_dir = run_dir_map.get(run_name)
        if run_log_dir is not None and _safe_is_dir(run_log_dir):
            scan_targets.append((run, run_log_dir))

    def _scan_one_run(item: tuple[dict[str, Any], Path]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        run_item, r_log_dir = item
        pairs_data, _ = _load_run_pairs(run_item["run_name"], r_log_dir, rd, run_setting=run_item["setting"])
        return run_item, pairs_data

    if len(scan_targets) > 1:
        with ThreadPoolExecutor(max_workers=min(16, len(scan_targets))) as pool:
            scanned_runs = list(pool.map(_scan_one_run, scan_targets))
    else:
        scanned_runs = [_scan_one_run(t) for t in scan_targets]

    for run, pairs_data in scanned_runs:
        run_name = run["run_name"]
        for p in pairs_data:
            repo = p["repo"]
            task_id = int(p["task_id"])
            feat_tuple = tuple(int(f) for f in p["features"])
            if not feat_tuple:
                continue

            key = (repo, task_id, feat_tuple)
            if key not in pair_map:
                pair_id = f"{repo}:{task_id}:{'_'.join(f'f{f}' for f in feat_tuple)}"
                pair_map[key] = {
                    "repo": repo,
                    "task_id": task_id,
                    "feature_a": feat_tuple[0],
                    "feature_b": feat_tuple[1] if len(feat_tuple) >= 2 else None,
                    "features": list(feat_tuple),
                    "n_features": len(feat_tuple),
                    "team_size_max": int(p.get("team_size") or run.get("team_size") or 2),
                    "pair_id": pair_id,
                    "runs": {},
                }
            else:
                pair_map[key]["team_size_max"] = max(
                    int(pair_map[key]["team_size_max"]),
                    int(p.get("team_size") or run.get("team_size") or 2),
                )

            pair_map[key]["runs"][run_name] = {
                "run_name": run_name,
                "setting": run["setting"],
                "git_enabled": run["git_enabled"],
                "model": run["model"],
                "budgets": run["budgets"],
                "both_passed": p["all_passed"],
                "all_passed": p["all_passed"],
                "n_passed": p["n_passed"],
                "n_features": p["n_features"],
                "feature_statuses": p["feature_statuses"],
                "merge_status": p["merge_status"],
                "messages_sent": p["messages_sent"],
                "steps_total": p["steps_total"],
                "cost_usd": p["cost_usd"],
                "config_flags": run["config_flags"],
                "team_size": p.get("team_size") or run["team_size"],
                "intervention": run["intervention"],
                "intervention_label": run["intervention_label"],
                "source_kind": run["source_kind"],
                "source_label": run["source_label"],
                "has_timeout_flake": bool(p.get("has_timeout_flake", False)),
                "duration_seconds": float(p.get("duration_seconds") or 0.0),
                "is_shard": bool(run["is_shard"]),
            }

    return sorted(
        pair_map.values(),
        key=lambda item: (item["repo"], item["task_id"], tuple(item["features"])),
    )


def load_story_traces(
    logs_dir: Path | str | None = None,
    results_dir: Path | str | None = None,
    extra_logs_dirs: Sequence[Path | str] | None = None,
    pairs_index: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Loads curated story_traces.json manifest and enriches entries with availability and run summaries."""
    manifest_path = Path(__file__).resolve().parent / "story_traces.json"
    raw_manifest = _load_json(manifest_path)
    if not isinstance(raw_manifest, list):
        return []

    index_items = (
        pairs_index
        if pairs_index is not None
        else list_pairs_index(logs_dir=logs_dir, results_dir=results_dir, extra_logs_dirs=extra_logs_dirs)
    )
    by_pair_id = {item["pair_id"]: item for item in index_items}
    by_feature_set: dict[tuple[str, int, frozenset[int]], dict[str, Any]] = {
        (item["repo"], int(item["task_id"]), frozenset(int(f) for f in item["features"])): item for item in index_items
    }

    enriched: list[dict[str, Any]] = []
    for entry in raw_manifest:
        if not isinstance(entry, dict):
            continue
        repo = str(entry.get("repo") or "")
        task_id = int(entry.get("task_id") or 0)
        features = [int(f) for f in (entry.get("features") or ())]
        canonical_pair_id = f"{repo}:{task_id}:{'_'.join(f'f{f}' for f in features)}"
        pair_entry = by_pair_id.get(canonical_pair_id) or by_feature_set.get((repo, task_id, frozenset(features)))

        run_name = str(entry.get("run_name") or "")
        compare_run_name = entry.get("compare_run_name")
        runs_dict = pair_entry["runs"] if pair_entry else {}
        available = run_name in runs_dict
        compare_available = bool(compare_run_name and compare_run_name in runs_dict)
        available_compare_runs = sorted(r for r in runs_dict if r != run_name)

        enriched.append(
            {
                **entry,
                "pair_id": pair_entry["pair_id"] if pair_entry else canonical_pair_id,
                "available": available,
                "compare_available": compare_available,
                "run_summary": runs_dict.get(run_name),
                "compare_summary": runs_dict.get(compare_run_name) if compare_run_name else None,
                "available_compare_runs": available_compare_runs,
            }
        )

    return sorted(enriched, key=lambda item: (int(item.get("order") or 999), str(item.get("id") or "")))


def compile_pair_replay(
    run_name: str,
    repo: str,
    task_id: int | str,
    features: Sequence[int] | str,
    *,
    logs_dir: Path | str | None = None,
    results_dir: Path | str | None = None,
    dataset_dir: Path | str | None = None,
    extra_logs_dirs: Sequence[Path | str] | None = None,
) -> dict[str, Any]:
    """Compiles complete replay timeline, messages, diffs, channels, and anomalies for one task group."""
    ld, rd, extra_roots = _resolve_dirs(logs_dir, results_dir, extra_logs_dirs)
    dd = Path(dataset_dir) if dataset_dir else MAIN_REPO_ROOT / "dataset"

    feat_tuple = _parse_features_arg(features)
    task_id_int = int(task_id)
    run_log_dir, root_dir, is_primary = _find_run_log_dir(run_name, ld, extra_roots)
    if run_log_dir is None:
        raise FileNotFoundError(f"Run log directory not found for {run_name}")

    pair_dir = _find_pair_log_dir(run_log_dir, repo, task_id_int, feat_tuple)
    if not _safe_exists(pair_dir):
        feat_str = "_".join(f"f{f}" for f in feat_tuple)
        raise FileNotFoundError(f"Pair log directory not found for {run_name} {repo} {task_id_int} {feat_str}")

    result_data = _load_json(pair_dir / "result.json") or {}
    eval_data = _load_json(pair_dir / "eval.json") or {}
    launch_fallback = _load_json(run_log_dir / "launch.json") or {}
    config_fallback = _load_json(run_log_dir / "config.json") or {}
    summary_fallback = _load_json(run_log_dir / "summary.json") or {}
    results_run_json = _load_json(rd / run_name / "run.json") or {}

    merged_meta = {**config_fallback, **summary_fallback, **launch_fallback, **results_run_json}
    setting = _extract_run_setting(
        run_name,
        results_run_json,
        config_fallback,
        launch_fallback,
        summary_fallback,
        result_data,
        run_path=run_log_dir,
    )
    git_enabled = bool(
        launch_fallback["git_enabled"]
        if "git_enabled" in launch_fallback
        else (
            results_run_json.get("git_enabled")
            if "git_enabled" in results_run_json
            else (launch_fallback.get("git") or config_fallback.get("git_enabled") or ("-git" in run_name))
        )
    )
    model = _extract_model(run_name, config_fallback, launch_fallback, summary_fallback, results_run_json)
    budgets = _extract_budgets(setting, merged_meta)
    config_flags = extract_extended_config_flags(merged_meta, run_log_dir)
    intervention, intervention_label = classify_intervention(run_name, setting, config_flags, merged_meta)
    source_kind, source_label = _classify_run_source(run_log_dir, root_dir, is_primary)

    agent_specs = _resolve_agent_specs(pair_dir, result_data, feat_tuple, setting)
    agent_ids = [aid for aid, _ in agent_specs]

    steps_by_agent: dict[str, list[AgentStep]] = {}
    compactions_by_agent: dict[str, list[CompactionEvent]] = {}
    nudges_by_agent: dict[str, list[NudgeEvent]] = {}
    patches_by_agent: dict[str, str] = {}
    agents_meta: dict[str, dict[str, Any]] = {}

    raw_agents = result_data.get("agents")
    raw_agents_dict = raw_agents if isinstance(raw_agents, dict) else {}

    for agent_id, fid in agent_specs:
        traj_path = _resolve_traj_file(pair_dir, agent_id, fid)
        raw_traj = _load_json(traj_path) or {}
        turns, compactions = _stitch_trajectory(raw_traj, agent_id)
        steps, nudges = _extract_agent_steps(turns, agent_id)
        patch_text = _load_patch(pair_dir, agent_id, fid)

        steps_by_agent[agent_id] = steps
        compactions_by_agent[agent_id] = compactions
        nudges_by_agent[agent_id] = nudges
        patches_by_agent[agent_id] = patch_text

        agent_raw_meta = raw_agents_dict.get(agent_id) if isinstance(raw_agents_dict.get(agent_id), dict) else {}
        agents_meta[agent_id] = {
            "agent_id": agent_id,
            "feature_id": fid,
            "feature_ids": list(feat_tuple) if agent_id == "solo" else ([fid] if fid is not None else []),
            "steps": len(steps),
            "compactions": len(compactions),
            "nudges": len(nudges),
            "cost": float(agent_raw_meta.get("cost") or (steps[-1].cumulative_cost if steps else 0.0)),
            "status": agent_raw_meta.get("status"),
            "patch_lines": len(patch_text.splitlines()) if patch_text else 0,
        }

    messages = _match_and_reconstruct_messages_multi(steps_by_agent, config_flags)
    shared_log_data = parse_shared_log_channel(pair_dir, steps_by_agent)
    delm_data = parse_delm_channel(pair_dir)
    storm_data = parse_storm_channel(pair_dir, result_data)
    anomalies = detect_eval_anomalies(eval_data, steps_by_agent, result_data)
    eval_summary = _normalize_eval_summary(eval_data, feat_tuple, result_data)
    channel_mode = _resolve_channel_mode(
        setting=setting,
        agent_ids=agent_ids,
        config_flags=config_flags,
        intervention=intervention,
        shared_log_data=shared_log_data,
        delm_data=delm_data,
        storm_data=storm_data,
    )

    timeline = _build_chronological_timeline_multi(
        agent_ids=agent_ids,
        steps_by_agent=steps_by_agent,
        messages=messages,
        compactions_by_agent=compactions_by_agent,
        nudges_by_agent=nudges_by_agent,
        shared_log_data=shared_log_data,
        delm_data=delm_data,
        storm_data=storm_data,
    )

    specs_by_feature = {str(fid): _load_feature_spec(dd, repo, task_id_int, fid) for fid in feat_tuple}
    specs_legacy: dict[str, str] = {
        "feature_a": specs_by_feature[str(feat_tuple[0])] if feat_tuple else "",
        "feature_b": specs_by_feature[str(feat_tuple[1])] if len(feat_tuple) >= 2 else "",
    }
    for idx, fid in enumerate(feat_tuple):
        if idx >= 2:
            letter = chr(ord("a") + idx)
            specs_legacy[f"feature_{letter}"] = specs_by_feature[str(fid)]

    return {
        "run_name": run_name,
        "setting": setting,
        "git_enabled": git_enabled,
        "model": model,
        "budgets": budgets,
        "repo": repo,
        "task_id": task_id_int,
        "features": list(feat_tuple),
        "config_flags": config_flags,
        "agent_ids": agent_ids,
        "agents_meta": agents_meta,
        "team_size": len(agent_ids),
        "intervention": intervention,
        "intervention_label": intervention_label,
        "source_kind": source_kind,
        "source_label": source_label,
        "channel_mode": channel_mode,
        "specs_by_feature": specs_by_feature,
        "eval_summary": eval_summary,
        "shared_log": asdict(shared_log_data) if shared_log_data is not None else None,
        "delm": asdict(delm_data) if delm_data is not None else None,
        "storm": asdict(storm_data) if storm_data is not None else None,
        "anomalies": [asdict(a) for a in anomalies],
        "result": result_data,
        "eval": eval_data,
        "specs": specs_legacy,
        "patches": patches_by_agent,
        "messages": [asdict(m) for m in messages],
        "compactions": {aid: [asdict(c) for c in compactions_by_agent[aid]] for aid in agent_ids},
        "nudges": {aid: [asdict(n) for n in nudges_by_agent[aid]] for aid in agent_ids},
        "steps": {aid: [_serialize_step(s) for s in steps_by_agent[aid]] for aid in agent_ids},
        "timeline": timeline,
    }


# Private helper functions.


_MAX_DISPLAY_OUTPUT_CHARS = 12_000


def _serialize_step(step: AgentStep) -> dict[str, Any]:
    """Serializes an AgentStep for frontend display, omitting internal matching buffers."""
    data = asdict(step)
    data.pop("injected_user_messages", None)
    out = data.get("output")
    if isinstance(out, str) and len(out) > _MAX_DISPLAY_OUTPUT_CHARS:
        data["output"] = (
            f"{out[:_MAX_DISPLAY_OUTPUT_CHARS]}\n... [truncated {len(out) - _MAX_DISPLAY_OUTPUT_CHARS} chars]"
        )
    return data


def _resolve_dirs(
    logs_dir: Path | str | None,
    results_dir: Path | str | None,
    extra_logs_dirs: Sequence[Path | str] | None = None,
) -> tuple[Path, Path, tuple[Path, ...]]:
    ld = Path(logs_dir) if logs_dir else MAIN_REPO_ROOT / "logs"
    rd = Path(results_dir) if results_dir else MAIN_REPO_ROOT / "results"
    extra: list[Path] = []
    seen_resolved: set[Path] = {_safe_resolve(ld)}
    for item in extra_logs_dirs or ():
        cand = Path(item)
        cand_res = _safe_resolve(cand)
        if cand_res in seen_resolved:
            continue
        seen_resolved.add(cand_res)
        extra.append(cand)
    return ld, rd, tuple(extra)


def _safe_resolve(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path


def _safe_exists(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return False


def _safe_is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def _safe_is_symlink(path: Path) -> bool:
    try:
        return path.is_symlink()
    except OSError:
        return False


def _safe_iterdir(path: Path) -> tuple[list[Path], int]:
    try:
        return list(path.iterdir()), 0
    except (PermissionError, OSError):
        return [], 1


def _load_json(path: Path) -> Any:
    if not _safe_exists(path):
        return None
    try:
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _as_int_or_none(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _parse_features_arg(features: Sequence[int] | str) -> tuple[int, ...]:
    if isinstance(features, (list, tuple)):
        parsed = tuple(int(f) for f in features)
        if parsed:
            return parsed
    elif isinstance(features, str):
        raw = features.strip()
        f_tokens = re.findall(r"(?:^|[,_\s-]+)f?(\d+)(?=$|[,_\s-]+)", raw)
        if not f_tokens:
            f_tokens = re.findall(r"(\d+)", raw)
        if f_tokens:
            return tuple(int(tok) for tok in f_tokens)
    raise ValueError(f"Cannot parse features from: {features}")


def _extract_run_setting(
    run_name: str,
    *sources: dict[str, Any],
    run_path: Path | None = None,
) -> str:
    for src in sources:
        val = src.get("setting")
        if isinstance(val, str) and val.strip():
            return val.strip().lower()

    if run_path is not None:
        if _safe_is_dir(run_path / "coop"):
            return "coop"
        if _safe_is_dir(run_path / "solo"):
            return "solo"
        if _safe_is_dir(run_path / "team"):
            return "team"

    rlow = run_name.lower()
    if rlow.startswith("solo") or "-solo" in rlow or "_solo" in rlow:
        return "solo"
    if rlow.startswith("coop") or "-coop" in rlow or "_coop" in rlow:
        return "coop"
    if rlow.startswith("team") or "-team" in rlow or "_team" in rlow:
        # "team4" without explicit setting subdir defaults to coop unless top-level "team" dir was found above.
        return "coop" if "team4" in rlow else "team"
    if "delm" in rlow:
        return "coop"
    return "unknown"


def _classify_run_source(
    run_path: Path,
    root_dir: Path,
    is_primary: bool,
) -> tuple[Literal["local", "symlink", "extra"], str]:
    if is_primary:
        if _safe_is_symlink(run_path):
            return ("symlink", "shared")
        return ("local", "local")

    try:
        home_dir = Path.home()
    except Exception:
        home_dir = None

    if root_dir.name == "logs" and root_dir.parent.name:
        if home_dir is not None and root_dir.parent == home_dir:
            return ("extra", "extra")
        return ("extra", root_dir.parent.name)
    return ("extra", root_dir.name or "extra")


def _extract_thinking_level(run_name: str, budgets: dict[str, Any]) -> str | None:
    lvl = budgets.get("thinking_level")
    if isinstance(lvl, str) and lvl.strip():
        return lvl.strip().lower()
    rlow = run_name.lower()
    match = _RUN_THINKING_RE.search(rlow)
    if match:
        return match.group(1)
    if "-ref" in rlow or rlow.endswith("-ref"):
        return "medium"
    return None


def _inspect_run_tree(
    run_path: Path,
    setting: str,
    config: dict[str, Any],
    summary: dict[str, Any],
    launch: dict[str, Any],
) -> tuple[int, int, int]:
    """Safely counts unreadable subdirectories and samples team_size / feature_count."""
    perm_errors = 0
    sample_team_size: int | None = _as_int_or_none(config.get("n_agents") or summary.get("n_agents"))
    sample_feature_count: int | None = None

    top_entries, top_err = _safe_iterdir(run_path)
    perm_errors += top_err
    setting_dirs = [d for d in top_entries if _safe_is_dir(d) and d.name in ("coop", "team", "solo")]
    if not setting_dirs:
        setting_dirs = [run_path]

    found_sample = False
    for sdir in setting_dirs:
        if found_sample:
            break
        repos, repo_err = _safe_iterdir(sdir)
        perm_errors += repo_err
        for repo_dir in sorted(repos):
            if found_sample:
                break
            if not _safe_is_dir(repo_dir) or repo_dir.name == "shared_log":
                continue
            tasks, task_err = _safe_iterdir(repo_dir)
            perm_errors += task_err
            for task_dir in sorted(tasks):
                if found_sample:
                    break
                if not _safe_is_dir(task_dir):
                    continue
                leaf_dirs, leaf_err = _safe_iterdir(task_dir)
                perm_errors += leaf_err
                for leaf in sorted(leaf_dirs):
                    if not _safe_is_dir(leaf) or not _FEATURES_DIR_RE.match(leaf.name):
                        continue
                    feats = re.findall(r"f(\d+)", leaf.name)
                    if feats and sample_feature_count is None:
                        sample_feature_count = len(feats)
                    res_data = _load_json(leaf / "result.json")
                    if isinstance(res_data, dict):
                        res_feats = res_data.get("features")
                        if isinstance(res_feats, list) and res_feats:
                            sample_feature_count = len(res_feats)
                        if sample_team_size is None:
                            if setting == "solo" or res_data.get("setting") == "solo":
                                sample_team_size = 1
                            elif isinstance(res_data.get("agents"), (dict, list)) and res_data.get("agents"):
                                sample_team_size = len(res_data["agents"])
                    found_sample = True
                    break

    if sample_team_size is None:
        if setting == "solo":
            sample_team_size = 1
        elif "team4" in run_path.name.lower():
            sample_team_size = 4
        elif sample_feature_count is not None:
            sample_team_size = sample_feature_count
        else:
            sample_team_size = 2

    if sample_feature_count is None:
        if "team4" in run_path.name.lower() or "team4" in str(launch.get("subset") or "").lower():
            sample_feature_count = 4
        else:
            sample_feature_count = max(sample_team_size, 2)

    return sample_team_size, sample_feature_count, perm_errors


def _build_run_dir_map(ld: Path, extra_roots: Sequence[Path]) -> dict[str, Path]:
    run_dirs: dict[str, Path] = {}
    for root in (ld, *extra_roots):
        if not _safe_exists(root):
            continue
        entries, _ = _safe_iterdir(root)
        for p in sorted(entries):
            if _safe_is_dir(p) and p.name not in run_dirs:
                run_dirs[p.name] = p
    return run_dirs


def _find_run_log_dir(
    run_name: str,
    ld: Path,
    extra_roots: Sequence[Path],
) -> tuple[Path | None, Path, bool]:
    primary_cand = ld / run_name
    if _safe_is_dir(primary_cand):
        return primary_cand, ld, True
    for root in extra_roots:
        cand = root / run_name
        if _safe_is_dir(cand):
            return cand, root, False
    return None, ld, True


def _extract_model(run_name: str, *sources: dict[str, Any]) -> str:
    for src in sources:
        model_val = src.get("model")
        if isinstance(model_val, str) and model_val.strip():
            return model_val.strip()
    for src in sources:
        cmd_val = src.get("command")
        if isinstance(cmd_val, str):
            cmd_match = _CLI_MODEL_RE.search(cmd_val)
            if cmd_match:
                return cmd_match.group("model")
    if "gemini-4-neon" in run_name:
        return "gemini-4-neon"
    if "gemini-3-8-flash" in run_name or "-38-" in run_name:
        return "gemini-3.8-flash"
    if "gemini-3-1-flash-lite" in run_name:
        return "gemini-3.1-flash-lite-preview"
    if "gemini-3-flash" in run_name:
        return "gemini-3-flash-preview"
    return ""


def _extract_budgets(setting: str, source_dict: dict[str, Any]) -> dict[str, Any]:
    raw_budgets = source_dict.get("budgets")
    if isinstance(raw_budgets, dict):
        step_val = raw_budgets.get("step_limit")
        comp_val = raw_budgets.get("compaction_token_trigger")
        think_val = raw_budgets.get("thinking_level")
        return {
            "step_limit": int(step_val) if step_val is not None else None,
            "compaction_token_trigger": int(comp_val) if comp_val is not None else None,
            "thinking_level": str(think_val).lower() if think_val else None,
        }

    default_name = "solo.yaml" if setting == "solo" else "coop.yaml"
    default_path = _HARNESS_CONFIG_DIR / default_name
    defaults_text = default_path.read_text(encoding="utf-8") if _safe_exists(default_path) else ""
    raw_conf = source_dict.get("agent_config")
    conf_text = raw_conf if isinstance(raw_conf, str) else ""

    step_match = _STEP_LIMIT_RE.search(conf_text) or _STEP_LIMIT_RE.search(defaults_text)
    comp_match = _COMPACTION_TRIGGER_RE.search(conf_text) or _COMPACTION_TRIGGER_RE.search(defaults_text)
    think_match = _THINKING_LEVEL_RE.search(conf_text)
    think_val = think_match.group("val").lower() if think_match else None
    if think_val is None and isinstance(source_dict.get("reasoning_effort"), str):
        think_val = source_dict["reasoning_effort"].strip().lower()
    return {
        "step_limit": int(step_match.group("val")) if step_match else None,
        "compaction_token_trigger": int(comp_match.group("val")) if comp_match else None,
        "thinking_level": think_val,
    }


def _extract_config_flags(source_dict: dict[str, Any], run_log_dir: Path | None) -> dict[str, Any]:
    return extract_extended_config_flags(source_dict, run_log_dir)


def _normalize_eval_summary(
    eval_data: dict[str, Any],
    features_tuple: tuple[int, ...],
    result_data: dict[str, Any],
) -> dict[str, Any]:
    """Normalizes 1-, 2-, and n-feature eval.json structures into a uniform summary."""
    raw_fr = eval_data.get("feature_results")
    fr_by_fid: dict[int, dict[str, Any]] = {}
    ordered_raw: list[dict[str, Any]] = []

    if isinstance(raw_fr, list):
        for item in raw_fr:
            if isinstance(item, dict):
                ordered_raw.append(item)
                fid = _as_int_or_none(item.get("feature_id"))
                if fid is not None:
                    fr_by_fid[fid] = item
    elif isinstance(raw_fr, dict):
        for key, item in raw_fr.items():
            if isinstance(item, dict):
                fid = _as_int_or_none(item.get("feature_id")) or _as_int_or_none(re.sub(r"\D", "", str(key)))
                entry = {**item}
                if fid is not None:
                    entry.setdefault("feature_id", fid)
                    fr_by_fid[fid] = entry
                ordered_raw.append(entry)

    # Support legacy feature1/feature2 dicts when feature_results is absent.
    if not ordered_raw:
        for legacy_idx, legacy_key in enumerate(("feature1", "feature2", "feature3", "feature4")):
            sub = eval_data.get(legacy_key)
            if isinstance(sub, dict):
                fid = _as_int_or_none(sub.get("feature_id")) or (
                    features_tuple[legacy_idx] if legacy_idx < len(features_tuple) else None
                )
                entry = {**sub}
                if fid is not None:
                    entry.setdefault("feature_id", fid)
                    fr_by_fid[fid] = entry
                ordered_raw.append(entry)

    normalized_results: list[dict[str, Any]] = []
    for idx, fid in enumerate(features_tuple):
        raw_entry = fr_by_fid.get(fid)
        if raw_entry is None and idx < len(ordered_raw) and _as_int_or_none(ordered_raw[idx].get("feature_id")) is None:
            raw_entry = ordered_raw[idx]
        if raw_entry is not None:
            passed = bool(raw_entry.get("passed"))
            test_out = raw_entry.get("test_output")
            err = raw_entry.get("error")
            normalized_results.append(
                {
                    "feature_id": fid,
                    "passed": passed,
                    "error": str(err) if err else None,
                    "test_output": str(test_out)[:24_000] if isinstance(test_out, str) else "",
                }
            )
        else:
            normalized_results.append(
                {
                    "feature_id": fid,
                    "passed": False,
                    "error": None,
                    "test_output": "",
                }
            )

    has_explicit_fr = bool(ordered_raw)
    n_features = len(features_tuple)
    if has_explicit_fr:
        n_passed = sum(1 for item in normalized_results if item["passed"])
    else:
        n_passed = _as_int_or_none(eval_data.get("n_passed")) or 0

    if "all_passed" in eval_data:
        all_passed = bool(eval_data["all_passed"])
    elif "both_passed" in eval_data:
        all_passed = bool(eval_data["both_passed"])
    elif has_explicit_fr and n_features > 0:
        all_passed = n_passed == n_features
    else:
        all_passed = False

    merge_info = eval_data.get("merge")
    merge_dict = merge_info if isinstance(merge_info, dict) else {}
    merge_status = merge_dict.get("status")
    if not merge_status:
        merge_status = result_data.get("merge_status") or ("clean" if all_passed else "unknown")

    conflict_pairs_raw = merge_dict.get("conflict_pairs") or []
    conflict_pairs = list(conflict_pairs_raw) if isinstance(conflict_pairs_raw, list) else []

    return {
        "feature_results": normalized_results,
        "all_passed": all_passed,
        "n_passed": n_passed,
        "n_features": n_features,
        "merge_status": str(merge_status),
        "merge_strategy": merge_dict.get("strategy"),
        "conflict_pairs": conflict_pairs,
        "conflict_at_agent": merge_dict.get("conflict_at_agent"),
    }


def _load_run_pairs(
    run_name: str,
    run_log_dir: Path,
    results_dir: Path,
    run_setting: str = "coop",
) -> tuple[list[dict[str, Any]], int]:
    """Loads per-task records by scanning run log dirs and reconciling optional pairs.csv rows."""
    csv_by_exact: dict[tuple[str, int, tuple[int, ...]], dict[str, Any]] = {}
    csv_by_prefix: dict[tuple[str, int], list[dict[str, Any]]] = {}

    pairs_csv = results_dir / run_name / "pairs.csv"
    if _safe_exists(pairs_csv):
        try:
            with pairs_csv.open("r", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    repo = str(row.get("repo") or "").strip()
                    task_id = _as_int_or_none(row.get("task_id"))
                    if not repo or task_id is None:
                        continue
                    feats_str = (row.get("features") or "").strip()
                    if feats_str:
                        feats = tuple(int(x) for x in re.findall(r"\d+", feats_str))
                    else:
                        fa = _as_int_or_none(row.get("feature_a"))
                        fb = _as_int_or_none(row.get("feature_b"))
                        if fa is not None and fb is not None:
                            feats = (fa, fb)
                        elif fa is not None:
                            feats = (fa,)
                        else:
                            continue
                    if not feats:
                        continue

                    both_val = str(row.get("both_passed") or row.get("all_passed") or "false").strip().lower() == "true"
                    parsed_row = {
                        "repo": repo,
                        "task_id": task_id,
                        "features": feats,
                        "has_explicit_features_col": bool(feats_str),
                        "both_passed": both_val,
                        "feature_a_passed": row.get("feature_a_passed"),
                        "feature_b_passed": row.get("feature_b_passed"),
                        "features_passed": (row.get("features_passed") or "").strip(),
                        "merge_status": row.get("merge_status") or "unknown",
                        "messages_sent": int(float(row.get("messages_sent") or 0)),
                        "steps_total": int(float(row.get("steps_total") or 0)),
                        "cost_usd": float(row.get("cost_usd") or 0.0),
                        "duration_seconds": float(row.get("duration_s") or 0.0),
                        "n_agents": _as_int_or_none(row.get("n_agents")),
                    }
                    csv_by_exact[(repo, task_id, feats)] = parsed_row
                    csv_by_exact[(repo, task_id, tuple(sorted(feats)))] = parsed_row
                    csv_by_prefix.setdefault((repo, task_id), []).append(parsed_row)
        except Exception:
            pass

    found: dict[tuple[str, int, tuple[int, ...]], dict[str, Any]] = {}
    perm_errors = 0

    top_entries, top_err = _safe_iterdir(run_log_dir)
    perm_errors += top_err
    setting_dirs = [d for d in top_entries if _safe_is_dir(d) and d.name in ("coop", "team", "solo")]
    if not setting_dirs:
        setting_dirs = [run_log_dir]

    for sdir in setting_dirs:
        repos, r_err = _safe_iterdir(sdir)
        perm_errors += r_err
        for repo_dir in repos:
            if not _safe_is_dir(repo_dir):
                continue
            repo_name = repo_dir.name
            if repo_name in ("shared_log",):
                continue
            tasks, t_err = _safe_iterdir(repo_dir)
            perm_errors += t_err
            for task_dir in tasks:
                if not _safe_is_dir(task_dir):
                    continue
                task_num = _as_int_or_none(task_dir.name)
                if task_num is None:
                    continue
                leaves, l_err = _safe_iterdir(task_dir)
                perm_errors += l_err
                for leaf in leaves:
                    if not _safe_is_dir(leaf) or not _FEATURES_DIR_RE.match(leaf.name):
                        continue

                    dir_feats = tuple(int(x) for x in re.findall(r"f(\d+)", leaf.name))
                    if not dir_feats:
                        continue

                    csv_row = csv_by_exact.get((repo_name, task_num, dir_feats)) or csv_by_exact.get(
                        (repo_name, task_num, tuple(sorted(dir_feats)))
                    )
                    if csv_row is None:
                        for cand in csv_by_prefix.get((repo_name, task_num), ()):
                            if not cand["has_explicit_features_col"] and set(cand["features"]).issubset(set(dir_feats)):
                                csv_row = cand
                                break

                    # Fast path when pairs.csv already carries run/eval summaries: avoid redundant JSON reads
                    # unless we need multi-feature partial statuses or need to check clean-merge timeout flakes.
                    if csv_row is not None:
                        feats_tuple = csv_row["features"] if len(csv_row["features"]) >= len(dir_feats) else dir_feats
                        all_passed = bool(csv_row["both_passed"])
                        csv_merge = str(csv_row["merge_status"] or "unknown")
                        fp_str = csv_row["features_passed"]
                        n_passed_csv: int | None = None
                        if "/" in fp_str:
                            n_passed_csv = _as_int_or_none(fp_str.split("/", 1)[0])

                        need_eval = False
                        if not all_passed:
                            if csv_merge in ("clean", "identical", "unknown"):
                                need_eval = True
                            elif len(feats_tuple) > 2 and (
                                n_passed_csv is None or (0 < n_passed_csv < len(feats_tuple))
                            ):
                                need_eval = True

                        ev: dict[str, Any] = {}
                        if need_eval:
                            raw_ev = _load_json(leaf / "eval.json")
                            if isinstance(raw_ev, dict):
                                ev = raw_ev

                        if ev:
                            eval_summary = _normalize_eval_summary(ev, feats_tuple, {})
                            all_passed = bool(eval_summary["all_passed"])
                            n_passed = int(eval_summary["n_passed"])
                            feature_statuses = {
                                str(item["feature_id"]): bool(item["passed"])
                                for item in eval_summary["feature_results"]
                            }
                            merge_status = str(eval_summary["merge_status"])
                            timeout_flake = has_timeout_flake_in_eval(ev)
                        else:
                            if all_passed:
                                n_passed = len(feats_tuple)
                                feature_statuses = {str(fid): True for fid in feats_tuple}
                            elif len(feats_tuple) == 2 and csv_row.get("feature_a_passed") is not None:
                                fa_ok = str(csv_row["feature_a_passed"]).strip().lower() == "true"
                                fb_ok = str(csv_row.get("feature_b_passed") or "false").strip().lower() == "true"
                                n_passed = int(fa_ok) + int(fb_ok)
                                feature_statuses = {str(feats_tuple[0]): fa_ok, str(feats_tuple[1]): fb_ok}
                            elif n_passed_csv == 0:
                                n_passed = 0
                                feature_statuses = {str(fid): False for fid in feats_tuple}
                            else:
                                n_passed = n_passed_csv or 0
                                feature_statuses = {str(fid): False for fid in feats_tuple}
                            merge_status = csv_merge
                            timeout_flake = False

                        is_solo = run_setting == "solo" or sdir.name == "solo"
                        if is_solo:
                            team_size = 1
                        elif csv_row.get("n_agents"):
                            team_size = int(csv_row["n_agents"])
                        else:
                            team_size = len(feats_tuple)

                        found[(repo_name, task_num, feats_tuple)] = {
                            "repo": repo_name,
                            "task_id": task_num,
                            "features": list(feats_tuple),
                            "feature_a": feats_tuple[0],
                            "feature_b": feats_tuple[1] if len(feats_tuple) >= 2 else None,
                            "both_passed": all_passed,
                            "all_passed": all_passed,
                            "n_passed": n_passed,
                            "n_features": len(feats_tuple),
                            "feature_statuses": feature_statuses,
                            "merge_status": merge_status,
                            "messages_sent": int(csv_row["messages_sent"]),
                            "steps_total": int(csv_row["steps_total"]),
                            "cost_usd": float(csv_row["cost_usd"]),
                            "duration_seconds": float(csv_row["duration_seconds"] or 0.0),
                            "team_size": team_size,
                            "has_timeout_flake": timeout_flake,
                        }
                        continue

                    res = _load_json(leaf / "result.json") or {}
                    ev = _load_json(leaf / "eval.json") or {}
                    if not isinstance(res, dict):
                        res = {}
                    if not isinstance(ev, dict):
                        ev = {}

                    res_feats = res.get("features")
                    if isinstance(res_feats, list) and res_feats:
                        feats_tuple = tuple(int(x) for x in res_feats)
                    else:
                        feats_tuple = dir_feats

                    if not feats_tuple:
                        continue

                    has_eval = bool(ev)
                    eval_summary = _normalize_eval_summary(ev, feats_tuple, res) if has_eval else None
                    if eval_summary is not None:
                        all_passed = bool(eval_summary["all_passed"])
                        n_passed = int(eval_summary["n_passed"])
                        feature_statuses = {
                            str(item["feature_id"]): bool(item["passed"]) for item in eval_summary["feature_results"]
                        }
                        merge_status = str(eval_summary["merge_status"])
                    else:
                        all_passed = False
                        n_passed = 0
                        feature_statuses = {str(fid): False for fid in feats_tuple}
                        merge_status = "unknown"

                    is_solo = run_setting == "solo" or res.get("setting") == "solo" or sdir.name == "solo"
                    if is_solo:
                        team_size = 1
                    elif isinstance(res.get("agents"), (dict, list)) and res.get("agents"):
                        team_size = len(res["agents"])
                    else:
                        team_size = len(feats_tuple)

                    duration_val = float(
                        res.get("duration_seconds")
                        or res.get("total_duration_seconds")
                        or res.get("wall_time")
                        or res.get("duration_s")
                        or 0.0
                    )

                    found[(repo_name, task_num, feats_tuple)] = {
                        "repo": repo_name,
                        "task_id": task_num,
                        "features": list(feats_tuple),
                        "feature_a": feats_tuple[0],
                        "feature_b": feats_tuple[1] if len(feats_tuple) >= 2 else None,
                        "both_passed": all_passed,
                        "all_passed": all_passed,
                        "n_passed": n_passed,
                        "n_features": len(feats_tuple),
                        "feature_statuses": feature_statuses,
                        "merge_status": merge_status,
                        "messages_sent": int(res.get("messages_sent") or 0),
                        "steps_total": int(res.get("total_steps") or 0),
                        "cost_usd": float(res.get("total_cost") or 0.0),
                        "duration_seconds": duration_val,
                        "team_size": team_size,
                        "has_timeout_flake": has_timeout_flake_in_eval(ev) if has_eval else False,
                    }

    return list(found.values()), perm_errors


def _find_pair_log_dir(
    run_log_dir: Path,
    repo: str,
    task_id: int,
    features_or_fa: Sequence[int] | int,
    fb: int | None = None,
) -> Path:
    if isinstance(features_or_fa, int):
        feat_tuple = (features_or_fa, fb) if fb is not None else (features_or_fa,)
    else:
        feat_tuple = tuple(int(f) for f in features_or_fa)

    exact_name = "_".join(f"f{f}" for f in feat_tuple)
    sorted_name = "_".join(f"f{f}" for f in sorted(feat_tuple))
    names_to_try = [exact_name] if exact_name == sorted_name else [exact_name, sorted_name]
    if len(feat_tuple) == 2:
        rev_name = f"f{feat_tuple[1]}_f{feat_tuple[0]}"
        if rev_name not in names_to_try:
            names_to_try.append(rev_name)

    base_parents = [
        run_log_dir / "coop" / repo / str(task_id),
        run_log_dir / "team" / repo / str(task_id),
        run_log_dir / "solo" / repo / str(task_id),
        run_log_dir / repo / str(task_id),
    ]
    for parent in base_parents:
        for name in names_to_try:
            cand = parent / name
            if _safe_exists(cand):
                return cand
        if _safe_is_dir(parent):
            target_set = sorted(feat_tuple)
            children, _ = _safe_iterdir(parent)
            for child in sorted(children):
                if _safe_is_dir(child) and _FEATURES_DIR_RE.match(child.name):
                    child_feats = sorted(int(x) for x in re.findall(r"f(\d+)", child.name))
                    if child_feats == target_set:
                        return child
    return base_parents[0] / exact_name


def _resolve_agent_specs(
    pair_dir: Path,
    result_data: dict[str, Any],
    features_tuple: tuple[int, ...],
    setting: str,
) -> list[tuple[str, int | None]]:
    """Resolves ordered (agent_id, feature_id) pairs without conflating agent index and feature ID."""
    raw_agents = result_data.get("agents")
    has_solo_traj = _safe_exists(pair_dir / "solo_full_traj.json") or _safe_exists(pair_dir / "solo_traj.json")

    if setting == "solo" or result_data.get("setting") == "solo" or (not raw_agents and has_solo_traj):
        return [("solo", None)]

    if isinstance(raw_agents, dict) and raw_agents:

        def _agent_sort_key(aid: str) -> tuple[int, str]:
            m = re.match(r"^agent(\d+)$", aid)
            return (int(m.group(1)), aid) if m else (999, aid)

        specs: list[tuple[str, int | None]] = []
        for idx, aid in enumerate(sorted(raw_agents.keys(), key=_agent_sort_key)):
            meta = raw_agents[aid]
            fid = _as_int_or_none(meta.get("feature_id")) if isinstance(meta, dict) else None
            if fid is None and idx < len(features_tuple):
                fid = features_tuple[idx]
            specs.append((aid, fid))
        return specs

    if isinstance(raw_agents, list) and raw_agents:
        specs = []
        for idx, item in enumerate(raw_agents):
            if not isinstance(item, dict):
                continue
            aid = str(item.get("agent_id") or item.get("id") or f"agent{idx + 1}")
            fid = _as_int_or_none(item.get("feature_id"))
            if fid is None and idx < len(features_tuple):
                fid = features_tuple[idx]
            specs.append((aid, fid))
        if specs:
            return specs

    return [(f"agent{idx + 1}", fid) for idx, fid in enumerate(features_tuple)]


def _resolve_channel_mode(
    *,
    setting: str,
    agent_ids: list[str],
    config_flags: dict[str, Any],
    intervention: str,
    shared_log_data: SharedLogChannelData | None,
    delm_data: DelmChannelData | None,
    storm_data: StormChannelData | None,
) -> Literal["chat", "shared_log", "delm", "storm", "solo"]:
    if setting == "solo" or agent_ids == ["solo"]:
        return "solo"
    if shared_log_data is not None or config_flags.get("shared_log") or "shared-log" in intervention:
        return "shared_log"
    if delm_data is not None or config_flags.get("delm") or "delm" in intervention:
        return "delm"
    if storm_data is not None or config_flags.get("storm") or "storm" in intervention:
        return "storm"
    return "chat"


def _resolve_traj_file(pair_dir: Path, agent_id: str, feature_id: int | None) -> Path:
    """Resolves trajectory file carefully respecting positional full-traj vs feature-id uncompacted names."""
    if agent_id == "solo":
        candidates = [
            pair_dir / "solo_full_traj.json",
            pair_dir / "solo_traj.json",
        ]
    else:
        candidates = [pair_dir / f"{agent_id}_full_traj.json"]
        if feature_id is not None:
            candidates.append(pair_dir / f"agent{feature_id}_traj.json")
        candidates.append(pair_dir / f"{agent_id}_traj.json")

    for c in candidates:
        if _safe_exists(c):
            return c
    return candidates[-1]


def _stitch_trajectory(
    raw_data: dict[str, Any],
    agent_id: str,
) -> tuple[list[dict[str, Any]], list[CompactionEvent]]:
    """Deduplicates solver turns across segments and extracts structured compaction events."""
    segments = raw_data.get("segments") or []
    if not segments:
        all_msgs = raw_data.get("messages") or []
        compactions: list[CompactionEvent] = []
        turns: list[dict[str, Any]] = []
        for m in all_msgs:
            extra = m.get("extra") or {}
            if extra.get("summary"):
                content = str(m.get("content") or "")
                summary, board = _split_compaction_content(content)
                compactions.append(
                    CompactionEvent(
                        agent_id=agent_id,
                        step=len(turns),
                        timestamp=float(extra.get("timestamp") or 0.0),
                        summary=summary,
                        pinned_board=board,
                    )
                )
            else:
                turns.append(m)
        return turns, compactions

    seen_ids: set[str] = set()
    turns = []
    compactions = []
    current_step = 0

    for seg in segments:
        kind = seg.get("kind")
        if kind == "summarizer":
            last_m = seg["messages"][-1] if seg.get("messages") else {}
            content = str(last_m.get("content") or "")
            summary, board = _split_compaction_content(content)
            ts = float((last_m.get("extra") or {}).get("timestamp") or 0.0)
            compactions.append(
                CompactionEvent(
                    agent_id=agent_id,
                    step=current_step,
                    timestamp=ts,
                    summary=summary,
                    pinned_board=board,
                    kept_turns_count=2,
                )
            )
            continue

        msgs = seg.get("messages", [])
        # Find the index after the last already-seen assistant turn (and its paired tool output)
        # so kept recent turns (and their user/tool messages) are not duplicated across segments.
        start_idx = 0
        for idx, m in enumerate(msgs):
            extra = m.get("extra") or {}
            if extra.get("summary"):
                if compactions and compactions[-1].pinned_board is None:
                    _, board = _split_compaction_content(str(m.get("content") or ""))
                    if board:
                        old_c = compactions.pop()
                        compactions.append(
                            CompactionEvent(
                                agent_id=old_c.agent_id,
                                step=old_c.step,
                                timestamp=old_c.timestamp,
                                summary=old_c.summary,
                                pinned_board=board,
                                kept_turns_count=old_c.kept_turns_count,
                            )
                        )
                start_idx = max(start_idx, idx + 1)
                continue
            if m.get("role") == "assistant":
                resp = extra.get("response") or {}
                rid = resp.get("id") or str(extra.get("timestamp") or "")
                if rid and rid in seen_ids:
                    next_idx = idx + 2 if (idx + 1 < len(msgs) and msgs[idx + 1].get("role") == "tool") else idx + 1
                    start_idx = max(start_idx, next_idx)

        for idx in range(start_idx, len(msgs)):
            m = msgs[idx]
            role = m.get("role")
            extra = m.get("extra") or {}
            if role == "system" or extra.get("summary"):
                continue
            if role == "user" and idx == 1 and turns:
                # Skip repeated initial task prompt at the start of post-compaction segments.
                continue
            if role == "assistant":
                resp = extra.get("response") or {}
                rid = resp.get("id") or str(extra.get("timestamp") or "")
                if rid:
                    seen_ids.add(rid)
                current_step += 1
            turns.append(m)

    return turns, compactions


def _split_compaction_content(content: str) -> tuple[str, str | None]:
    idx = content.find(COMPACTION_BOARD_HEADING)
    if idx != -1:
        summary = content[:idx].strip()
        board = content[idx:].strip()
        return summary, board
    return content.strip(), None


def _extract_agent_steps(
    messages: list[dict[str, Any]],
    agent_id: str,
) -> tuple[list[AgentStep], list[NudgeEvent]]:
    """Extracts step-by-step actions, returncodes, diffs, footers, and harness nudges."""
    steps: list[AgentStep] = []
    nudges: list[NudgeEvent] = []
    step_num = 0
    pending_user_notes: list[str] = []

    idx = 0
    while idx < len(messages):
        msg = messages[idx]
        role = msg.get("role")
        content = str(msg.get("content") or "")

        if role == "user":
            raw_ts = float((msg.get("extra") or {}).get("timestamp") or 0.0)
            if raw_ts <= 0.0 and steps:
                last_pos_ts = max((s.timestamp for s in steps if s.timestamp > 0.0), default=0.0)
                if last_pos_ts > 0.0:
                    raw_ts = last_pos_ts + 0.01
            nudge = _parse_nudge(content, agent_id, step_num, raw_ts)
            if nudge:
                nudges.append(nudge)
            else:
                pending_user_notes.append(content)
            idx += 1
            continue

        if role == "assistant":
            step_num += 1
            extra = msg.get("extra") or {}
            resp = extra.get("response") or {}
            usage = resp.get("usage") or {}
            thought = resp.get("thought") or (content if not extra.get("actions") else None)
            actions = extra.get("actions") or []
            cmd = actions[0].get("command") if actions and isinstance(actions[0], dict) else None
            ts = float(extra.get("timestamp") or 0.0)
            cost = float(extra.get("cost") or 0.0)

            # Match subsequent tool message if present.
            tool_msg = None
            if idx + 1 < len(messages) and messages[idx + 1].get("role") == "tool":
                tool_msg = messages[idx + 1]
                idx += 1

            tool_extra = (tool_msg.get("extra") or {}) if tool_msg else {}
            rc = tool_extra.get("returncode")
            raw_out = tool_extra.get("raw_output")
            tool_content = str(tool_msg.get("content") or "") if tool_msg else ""
            out = raw_out if raw_out is not None else tool_content

            action_phase = _classify_action(cmd)
            touched = _extract_touched_files(cmd or "")
            diff_snip = _extract_diff_snippet(cmd or "", out)
            footers = _extract_footers(tool_content)

            steps.append(
                AgentStep(
                    agent_id=agent_id,
                    step_number=step_num,
                    timestamp=ts,
                    thought=thought,
                    command=cmd,
                    action_phase=action_phase,
                    touched_files=tuple(touched),
                    returncode=rc,
                    output=out,
                    diff_snippet=diff_snip,
                    prompt_tokens=int(usage.get("prompt_tokens") or 0),
                    completion_tokens=int(usage.get("completion_tokens") or 0),
                    cumulative_cost=cost,
                    footers=tuple(footers),
                    injected_user_messages=tuple(pending_user_notes),
                )
            )
            pending_user_notes.clear()

        idx += 1

    return steps, nudges


def _parse_nudge(content: str, agent_id: str, step: int, ts: float) -> NudgeEvent | None:
    clow = content.lower()
    if "buffered message(s) from your colleague" in clow or "flushed before exit" in clow:
        return NudgeEvent(agent_id=agent_id, kind="held_flush", step=step, timestamp=ts, message=content)
    if "uncommitted changes" in clow or "commits that are not pushed" in clow:
        return NudgeEvent(agent_id=agent_id, kind="uncommitted_submit", step=step, timestamp=ts, message=content)
    if "unanswered coordination items" in clow or "unanswered incoming requests" in clow:
        return NudgeEvent(agent_id=agent_id, kind="obligation_presubmit", step=step, timestamp=ts, message=content)
    if "has completed their work and exited" in clow:
        return NudgeEvent(agent_id=agent_id, kind="peer_exited", step=step, timestamp=ts, message=content)
    return None


def _classify_action(cmd: str | None) -> str:
    if not cmd or not cmd.strip():
        return "none"
    if _SEND_WORD_RE.search(cmd) or _POST_LOG_WORD_RE.search(cmd):
        return "message"
    return classify_command(cmd).value


def _extract_touched_files(cmd: str) -> list[str]:
    files: list[str] = []
    for match in _TOUCHED_FILE_RE.finditer(cmd):
        f = match.group("file1") or match.group("file2")
        if f and f not in files:
            files.append(f)
    return files


def _extract_diff_snippet(cmd: str, output: str) -> str | None:
    if "diff" in cmd or output.startswith("diff --git") or "@@ -" in output:
        diff_lines = [line for line in output.splitlines() if line.startswith(("+", "-", "@@", "diff --git", "index "))]
        if diff_lines:
            return "\n".join(diff_lines[:150])
    return None


def _extract_footers(tool_content: str) -> list[str]:
    footers: list[str] = []
    for m in _FOOTER_OPEN_THREADS_RE.finditer(tool_content):
        footers.append(m.group(0).strip())
    for m in _FOOTER_PENDING_RE.finditer(tool_content):
        footers.append(m.group(0).strip())
    for m in _FOOTER_STEP_COUNTER_RE.finditer(tool_content):
        footers.append(m.group(0).strip())
    return footers


def _match_and_reconstruct_messages(
    steps1: list[AgentStep],
    steps2: list[AgentStep],
    config_flags: dict[str, Any],
) -> list[MessageEvent]:
    """Backward-compatible two-agent wrapper for general multi-agent message matching."""
    return _match_and_reconstruct_messages_multi(
        {"agent1": steps1, "agent2": steps2},
        config_flags,
    )


def _match_and_reconstruct_messages_multi(
    steps_by_agent: dict[str, list[AgentStep]],
    config_flags: dict[str, Any],
) -> list[MessageEvent]:
    """Matches outgoing send_message calls across n agents to recipient delivery steps."""
    raw_sends: list[dict[str, Any]] = []

    for steps in steps_by_agent.values():
        for s in steps:
            if s.command and _SEND_WORD_RE.search(s.command):
                calls = _parse_send_calls(s.command, s.output, s.agent_id, s.step_number, s.timestamp)
                raw_sends.extend(calls)

    raw_sends.sort(key=lambda m: m["sent_at"])

    matched: list[MessageEvent] = []
    for idx, send in enumerate(raw_sends, start=1):
        mid = send["id"] or f"m{idx}"
        recipient = send["recipient"]
        rsteps = steps_by_agent.get(recipient, [])

        # Find receiver step at send timestamp.
        r_step_at_send = 0
        r_action_at_send = "none"
        r_rc_at_send = 0
        for rs in rsteps:
            if rs.timestamp <= send["sent_at"]:
                r_step_at_send = rs.step_number
                r_action_at_send = rs.action_phase
                r_rc_at_send = rs.returncode if rs.returncode is not None else 0
            else:
                break

        # Discover actual delivery step by scanning recipient trajectory.
        deliv_step, deliv_at, deliv_status = _find_delivery_step(
            msg_id=mid,
            sender=send["sender"],
            content=send["content"],
            sent_at=send["sent_at"],
            rsteps=rsteps,
            config_flags=config_flags,
            intent=send["intent"],
            wait=send["wait"],
        )

        held_steps = max(
            (deliv_step - r_step_at_send) if (deliv_status == "held" and deliv_step is not None) else 0,
            0,
        )
        hold_reason, flush_reason = _determine_hold_and_flush_reasons(
            held_steps=held_steps,
            r_action_at_send=r_action_at_send,
            r_rc_at_send=r_rc_at_send,
            deliv_step=deliv_step,
            rsteps=rsteps,
            max_hold=config_flags.get("delivery_max_hold_steps", 4),
        )

        matched.append(
            MessageEvent(
                id=mid,
                sender=send["sender"],
                recipient=recipient,
                content=send["content"],
                intent=send["intent"],
                reply_to=send["reply_to"],
                resolve=send["resolve"],
                wait=send["wait"],
                sent_step=send["sent_step"],
                sent_at=send["sent_at"],
                receiver_step_at_send=r_step_at_send,
                receiver_action_at_send=r_action_at_send,
                receiver_rc_at_send=r_rc_at_send,
                delivered_step=deliv_step,
                delivered_at=deliv_at,
                held_steps=held_steps,
                hold_reason=hold_reason,
                flush_reason=flush_reason,
                delivery_status=deliv_status,
            )
        )

    return matched


def _parse_send_calls(
    cmd: str,
    output: str,
    sender: str,
    step_num: int,
    ts: float,
) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    confirm_meta: dict[str, str] = {}
    confirm_recipients: list[str] = []
    for line in output.splitlines():
        m = _TOOL_CONFIRM_RE.search(line)
        if m:
            if m.group("recipient"):
                confirm_recipients.append(m.group("recipient").strip())
            if m.group("meta"):
                for part in m.group("meta").split(","):
                    part_s = part.strip()
                    if ":" in part_s:
                        k, v = part_s.split(":", 1)
                        confirm_meta[k.strip().lower()] = v.strip()

    # Extract bodies from heredocs or quoted strings.
    bodies: list[tuple[str, str]] = []
    for match in _SEND_HEREDOC_RE.finditer(cmd):
        bodies.append((match.group("header"), match.group("body")))
    if not bodies:
        for match in _SEND_QUOTED_RE.finditer(cmd):
            b = match.group("dq") if match.group("dq") is not None else match.group("sq") or ""
            bodies.append((match.group("header"), b))

    if not bodies:
        bodies.append(("", ""))

    for body_idx, (header, body) in enumerate(bodies):
        wait = "--wait" in header or "--wait" in cmd
        resolve = "--resolve" in header or "--resolve" in cmd or confirm_meta.get("thread", "").endswith("resolved")
        reply_to = None
        m_rt = re.search(r"--reply-to(?:=|\s+)(\w+)", header or cmd)
        if m_rt:
            reply_to = m_rt.group(1).lstrip("#")

        intent = confirm_meta.get("intent")
        if not intent:
            m_it = re.search(r"--intent(?:=|\s+)(\w+)", header or cmd)
            if m_it:
                intent = m_it.group(1).capitalize()

        mid = confirm_meta.get("id")

        recipient: str | None = None
        try:
            tokens = shlex.split(header)
            for t in tokens:
                if _AGENT_TOKEN_RE.match(t):
                    recipient = t
                    break
        except Exception:
            pass
        if recipient is None and body_idx < len(confirm_recipients):
            recipient = confirm_recipients[body_idx]
        if recipient is None and confirm_recipients:
            recipient = confirm_recipients[0]
        if recipient is None:
            recipient = "agent2" if sender == "agent1" else "agent1"

        calls.append(
            {
                "id": mid,
                "sender": sender,
                "recipient": recipient,
                "content": body.strip(),
                "intent": intent,
                "reply_to": reply_to,
                "resolve": resolve,
                "wait": wait,
                "sent_step": step_num,
                "sent_at": ts,
            }
        )

    return calls


def _find_delivery_step(
    msg_id: str,
    sender: str,
    content: str,
    sent_at: float,
    rsteps: list[AgentStep],
    config_flags: dict[str, Any],
    intent: str | None,
    wait: bool,
) -> tuple[int | None, float | None, Literal["immediate", "held", "filtered_fyi", "undelivered_peer_exited"]]:
    """Locates the exact step index where recipient received this message."""
    if config_flags.get("intent_filter_fyi") and intent == "FYI" and not wait:
        return None, None, "filtered_fyi"

    # In chronological order, search for the first recipient step after sent_at
    # that satisfies natural boundary or max hold.
    delivery_timing = config_flags.get("delivery_timing", False)
    urgent = wait or (config_flags.get("message_intents", False) and intent in ("Proposal", "Request"))

    subsequent_steps = [s for s in rsteps if s.timestamp >= sent_at]
    if not subsequent_steps:
        return None, None, "undelivered_peer_exited"

    # First check ground-truth injected user messages in the recipient trajectory.
    norm_snippet = " ".join(content.split())[:48]
    for idx, s in enumerate(subsequent_steps):
        for note in s.injected_user_messages:
            m_inc = _INCOMING_MSG_RE.match(note.strip())
            if not m_inc or m_inc.group("sender") != sender:
                continue
            inc_id = m_inc.group("id")
            inc_body = " ".join((m_inc.group("body") or "").split())
            if (inc_id and inc_id == msg_id) or (norm_snippet and norm_snippet in inc_body):
                status: Literal["immediate", "held"] = (
                    "held" if (delivery_timing and not urgent and idx >= 1) else "immediate"
                )
                return s.step_number, s.timestamp, status

    if not delivery_timing or urgent:
        target = subsequent_steps[0]
        return target.step_number, target.timestamp, "immediate"

    max_hold = config_flags.get("delivery_max_hold_steps", 4)
    boundary_mode = config_flags.get("delivery_boundary_mode", "natural")

    held_count = 0
    for idx, s in enumerate(subsequent_steps):
        held_count += 1
        is_last = idx == len(subsequent_steps) - 1
        hit_ceiling = held_count >= max_hold

        if hit_ceiling or is_last:
            status = "held" if held_count > 1 else "immediate"
            return s.step_number, s.timestamp, status

        if boundary_mode == "natural":
            clean_cmd = s.returncode == 0
            boundary_action = s.action_phase in ("verify_or_git", "message")
            if clean_cmd and boundary_action:
                status = "held" if held_count > 1 else "immediate"
                return s.step_number, s.timestamp, status

    fallback = subsequent_steps[0]
    return fallback.step_number, fallback.timestamp, "immediate"


def _determine_hold_and_flush_reasons(
    held_steps: int,
    r_action_at_send: str,
    r_rc_at_send: int,
    deliv_step: int | None,
    rsteps: list[AgentStep],
    max_hold: int,
) -> tuple[str, str]:
    if held_steps <= 0:
        return "delivered immediately", "immediate delivery"

    if r_rc_at_send != 0:
        hold_reason = "recipient fixing failed command (returncode != 0)"
    elif r_action_at_send == "file_edit":
        hold_reason = "recipient mid-edit (buffering until verify/git boundary)"
    elif r_action_at_send == "read_explore":
        hold_reason = "recipient exploring (buffering until edit or test boundary)"
    else:
        hold_reason = "buffering until opportune workflow boundary"

    if held_steps >= max_hold:
        flush_reason = f"reached max hold limit ({max_hold} steps)"
    else:
        # Check delivery step action
        deliv_step_obj = next((s for s in rsteps if s.step_number == deliv_step), None)
        if deliv_step_obj and deliv_step_obj.action_phase == "verify_or_git":
            flush_reason = (
                f"clean verification boundary ({deliv_step_obj.command[:30] if deliv_step_obj.command else 'test'})"
            )
        elif deliv_step_obj and deliv_step_obj.action_phase == "message":
            flush_reason = "recipient sent message (turn boundary)"
        else:
            flush_reason = "natural turn boundary"

    return hold_reason, flush_reason


_TIMELINE_KIND_ORDER = {
    "step": 0,
    "msg_sent": 1,
    "msg_delivered": 2,
    "compaction": 3,
    "nudge": 4,
    "shared_log_post": 5,
    "shared_log_read": 6,
    "delm_event": 7,
    "storm_event": 8,
}


def _build_chronological_timeline(
    steps1: list[AgentStep],
    steps2: list[AgentStep],
    messages: list[MessageEvent],
    compactions1: list[CompactionEvent],
    compactions2: list[CompactionEvent],
    nudges1: list[NudgeEvent],
    nudges2: list[NudgeEvent],
) -> list[dict[str, Any]]:
    """Backward-compatible two-agent wrapper around incremental multi-agent timeline builder."""
    return _build_chronological_timeline_multi(
        agent_ids=["agent1", "agent2"],
        steps_by_agent={"agent1": steps1, "agent2": steps2},
        messages=messages,
        compactions_by_agent={"agent1": compactions1, "agent2": compactions2},
        nudges_by_agent={"agent1": nudges1, "agent2": nudges2},
        shared_log_data=None,
        delm_data=None,
        storm_data=None,
    )


def _build_chronological_timeline_multi(
    *,
    agent_ids: list[str],
    steps_by_agent: dict[str, list[AgentStep]],
    messages: list[MessageEvent],
    compactions_by_agent: dict[str, list[CompactionEvent]],
    nudges_by_agent: dict[str, list[NudgeEvent]],
    shared_log_data: SharedLogChannelData | None,
    delm_data: DelmChannelData | None,
    storm_data: StormChannelData | None,
) -> list[dict[str, Any]]:
    """Builds discrete timeline frames 0..T-1 in O(T) using incremental cursor state."""
    events: list[dict[str, Any]] = []

    for aid in agent_ids:
        for s in steps_by_agent.get(aid, ()):
            events.append({"ts": s.timestamp, "kind": "step", "agent": aid, "step_num": s.step_number, "data": s})
        for c in compactions_by_agent.get(aid, ()):
            events.append({"ts": c.timestamp, "kind": "compaction", "agent": aid, "data": c})
        for n in nudges_by_agent.get(aid, ()):
            events.append({"ts": n.timestamp, "kind": "nudge", "agent": aid, "data": n})

    for m in messages:
        events.append({"ts": m.sent_at, "kind": "msg_sent", "agent": m.sender, "msg_id": m.id, "data": m})
        if m.delivered_at is not None:
            events.append(
                {"ts": m.delivered_at, "kind": "msg_delivered", "agent": m.recipient, "msg_id": m.id, "data": m}
            )

    if shared_log_data is not None:
        for entry in shared_log_data.entries:
            events.append({"ts": entry.timestamp, "kind": "shared_log_post", "agent": entry.sender, "data": entry})
        for read_ev in shared_log_data.reads:
            events.append(
                {"ts": read_ev.timestamp, "kind": "shared_log_read", "agent": read_ev.agent_id, "data": read_ev}
            )

    if delm_data is not None:
        for delm_ev in delm_data.events:
            events.append({"ts": delm_ev.timestamp, "kind": "delm_event", "agent": delm_ev.actor, "data": delm_ev})

    if storm_data is not None:
        for storm_ev in storm_data.events:
            events.append(
                {"ts": storm_ev.timestamp, "kind": "storm_event", "agent": storm_ev.agent_id, "data": storm_ev}
            )

    events.sort(key=lambda e: (e["ts"], _TIMELINE_KIND_ORDER.get(e["kind"], 9)))

    sorted_steps = {aid: sorted(steps_by_agent.get(aid, ()), key=lambda s: s.timestamp) for aid in agent_ids}
    sorted_comps = {aid: sorted(compactions_by_agent.get(aid, ()), key=lambda c: c.timestamp) for aid in agent_ids}
    step_ptrs = {aid: 0 for aid in agent_ids}
    curr_steps = {aid: 0 for aid in agent_ids}
    comp_ptrs = {aid: 0 for aid in agent_ids}
    comp_counts = {aid: 0 for aid in agent_ids}

    msgs_by_sent = sorted(messages, key=lambda m: m.sent_at)
    msgs_by_deliv = sorted([m for m in messages if m.delivered_at is not None], key=lambda m: float(m.delivered_at))
    sent_ptr = 0
    deliv_ptr = 0
    visible_msg_ids: list[str] = []
    visible_msg_status: dict[str, str] = {}
    held_by_agent: dict[str, list[str]] = {aid: [] for aid in agent_ids}

    threads: dict[str, ThreadEntry] = {}
    shared_log_count = 0
    shared_log_read_counts: dict[str, int] = {}
    shared_log_chars_ingested = 0
    delm_event_count = 0
    delm_waits = 0
    delm_timeouts = 0
    delm_waited_seconds = 0.0
    storm_event_count = 0
    storm_rejects = 0
    storm_would_rejects = 0
    storm_blocked = 0

    frames: list[dict[str, Any]] = []
    for idx, ev in enumerate(events):
        curr_ts = ev["ts"]
        kind = ev["kind"]
        ev_data = ev["data"]

        if kind == "msg_sent":
            _apply_message_to_threads(threads, ev_data)
        elif kind == "shared_log_post":
            shared_log_count += 1
        elif kind == "shared_log_read":
            shared_log_read_counts[ev_data.read_kind] = shared_log_read_counts.get(ev_data.read_kind, 0) + 1
            shared_log_chars_ingested += int(ev_data.chars_ingested)
        elif kind == "delm_event":
            delm_event_count += 1
            if ev_data.kind == "wait":
                delm_waits += 1
                if ev_data.woke_by == "timeout":
                    delm_timeouts += 1
                if ev_data.wait_actual is not None:
                    delm_waited_seconds += float(ev_data.wait_actual)
        elif kind == "storm_event":
            storm_event_count += 1
            if ev_data.kind == "reject":
                storm_rejects += 1
            elif ev_data.kind == "would_reject":
                storm_would_rejects += 1
            elif ev_data.kind == "blocked_command":
                storm_blocked += 1

        for aid in agent_ids:
            s_list = sorted_steps[aid]
            sp = step_ptrs[aid]
            while sp < len(s_list) and s_list[sp].timestamp <= curr_ts:
                curr_steps[aid] = s_list[sp].step_number
                sp += 1
            step_ptrs[aid] = sp

            c_list = sorted_comps[aid]
            cp = comp_ptrs[aid]
            while cp < len(c_list) and c_list[cp].timestamp <= curr_ts:
                comp_counts[aid] += 1
                cp += 1
            comp_ptrs[aid] = cp

        while sent_ptr < len(msgs_by_sent) and msgs_by_sent[sent_ptr].sent_at <= curr_ts:
            m = msgs_by_sent[sent_ptr]
            if m.delivery_status == "filtered_fyi":
                status = "filtered_fyi"
            elif m.delivered_at is not None and m.delivered_at <= curr_ts:
                status = "delivered"
            elif m.delivery_status == "held":
                status = "held"
                held_list = held_by_agent.setdefault(m.recipient, [])
                if m.id not in held_list:
                    held_list.append(m.id)
            elif m.delivery_status == "undelivered_peer_exited":
                status = "undelivered_peer_exited"
            else:
                status = "in_transit"
            visible_msg_ids.append(m.id)
            visible_msg_status[m.id] = status
            sent_ptr += 1

        while deliv_ptr < len(msgs_by_deliv) and float(msgs_by_deliv[deliv_ptr].delivered_at) <= curr_ts:
            m = msgs_by_deliv[deliv_ptr]
            if visible_msg_status.get(m.id) != "filtered_fyi":
                visible_msg_status[m.id] = "delivered"
            held_list = held_by_agent.get(m.recipient)
            if held_list and m.id in held_list:
                held_list.remove(m.id)
            deliv_ptr += 1

        center_msgs = [{"id": mid, "live_status": visible_msg_status[mid]} for mid in visible_msg_ids]
        agents_frame = {
            aid: {
                "step": curr_steps[aid],
                "compactions": comp_counts[aid],
                "held_ids": list(held_by_agent[aid]),
            }
            for aid in agent_ids
        }

        frame_dict: dict[str, Any] = {
            "frame_index": idx,
            "timestamp": curr_ts,
            "kind": kind,
            "agent": ev.get("agent"),
            "delivery_status": ev_data.delivery_status if kind == "msg_delivered" else None,
            "description": _format_event_description(ev),
            "agents": agents_frame,
            "center": {
                "messages": center_msgs,
                "threads": [
                    {
                        "thread_id": t.thread_id,
                        "status": t.status,
                        "last_sender": t.last_sender,
                        "last_summary": t.last_summary,
                    }
                    for t in threads.values()
                ],
                "active_nudge": (
                    {
                        "agent_id": ev.get("agent"),
                        "kind": ev_data.kind,
                        "message": ev_data.message[:120],
                    }
                    if kind == "nudge"
                    else None
                ),
                "active_compaction": (
                    {"agent_id": ev_data.agent_id, "summary": ev_data.summary[:120]} if kind == "compaction" else None
                ),
                "shared_log_count": shared_log_count,
                "shared_log_read_counts": dict(shared_log_read_counts),
                "shared_log_chars_ingested": shared_log_chars_ingested,
                "active_shared_log_read": asdict(ev_data) if kind == "shared_log_read" else None,
                "delm_event_count": delm_event_count,
                "delm_waits": delm_waits,
                "delm_timeouts": delm_timeouts,
                "delm_waited_seconds": round(delm_waited_seconds, 2),
                "active_delm_event": asdict(ev_data) if kind == "delm_event" else None,
                "storm_event_count": storm_event_count,
                "storm_rejects": storm_rejects,
                "storm_would_rejects": storm_would_rejects,
                "storm_blocked": storm_blocked,
                "active_storm_event": asdict(ev_data) if kind == "storm_event" else None,
            },
        }
        if "agent1" in agents_frame:
            frame_dict["agent1"] = agents_frame["agent1"]
        if "agent2" in agents_frame:
            frame_dict["agent2"] = agents_frame["agent2"]
        frames.append(frame_dict)

    return frames


def _apply_message_to_threads(threads: dict[str, ThreadEntry], m: MessageEvent) -> None:
    snip = m.content[:60].replace("\n", " ") + ("..." if len(m.content) > 60 else "")
    if m.reply_to and m.reply_to in threads:
        entry = threads[m.reply_to]
        entry.last_sender = m.sender
        entry.last_message_id = m.id
        entry.last_step = m.sent_step
        entry.last_intent = m.intent
        entry.last_summary = snip
        if m.resolve:
            entry.status = "resolved"
        entry.history.append(f"{m.id} ({m.sender}): {snip}")
    elif m.id not in threads:
        threads[m.id] = ThreadEntry(
            thread_id=m.id,
            opened_by=m.sender,
            opened_step=m.sent_step,
            status="resolved" if m.resolve else "open",
            last_sender=m.sender,
            last_message_id=m.id,
            last_step=m.sent_step,
            last_intent=m.intent,
            root_summary=snip,
            last_summary=snip,
            history=[f"{m.id} ({m.sender}): {snip}"],
        )


def _format_event_description(ev: dict[str, Any]) -> str:
    kind = ev["kind"]
    agent = ev.get("agent", "")
    data = ev.get("data")
    if kind == "step":
        cmd_s = data.command[:40] if data.command else "think"
        return f"{agent} Step {data.step_number}: {cmd_s}"
    if kind == "msg_sent":
        return f"{agent} sent {data.id} to {data.recipient} ({data.intent or 'msg'})"
    if kind == "msg_delivered":
        return f"{data.id} delivered to {agent} ({data.delivery_status})"
    if kind == "compaction":
        return f"{agent} context compaction ({data.summary[:30]}...)"
    if kind == "nudge":
        return f"{agent} harness nudge: {data.kind}"
    if kind == "shared_log_post":
        return f"{agent} posted #{data.seq_str} [{data.tag}]: {data.message[:50]}"
    if kind == "shared_log_read":
        return f"{agent} {data.read_kind} comms.log ({data.chars_ingested} chars)"
    if kind == "delm_event":
        return f"{agent} DeLM {data.kind}: {data.summary[:60]}"
    if kind == "storm_event":
        return f"{agent} STORM {data.kind}: {data.summary[:60]}"
    return f"{agent} {kind}"


def _load_feature_spec(dataset_dir: Path, repo: str, task_id: int, feature_id: int) -> str:
    candidates = [
        dataset_dir / repo / f"task{task_id}" / f"feature{feature_id}" / "feature.md",
        dataset_dir / repo / str(task_id) / f"feature{feature_id}" / "feature.md",
        dataset_dir / repo / f"task{task_id}" / f"feature_{feature_id}.md",
    ]
    for c in candidates:
        if _safe_exists(c):
            return c.read_text(encoding="utf-8")
    return f"# Feature {feature_id}\n(Specification file not found in {dataset_dir})"


def _load_patch(pair_dir: Path, agent_id: str, feature_id: int | None) -> str:
    if agent_id == "solo":
        candidates = [pair_dir / "solo.patch"]
    else:
        candidates = []
        if feature_id is not None:
            candidates.append(pair_dir / f"agent{feature_id}.patch")
        candidates.append(pair_dir / f"{agent_id}.patch")
        candidates.append(pair_dir / f"agent{agent_id}.patch")
    for c in candidates:
        if _safe_exists(c):
            return c.read_text(encoding="utf-8")
    return ""
