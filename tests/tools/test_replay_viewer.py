"""Unit tests for the CooperBench 3-pane log replay viewer.

Tests trajectory segment stitching, deduplication across context compactions,
message lifecycle matching, delivery timing held-step calculations, thread board
tracking, real run compilation, and HTTP API endpoints.
"""

from __future__ import annotations

import asyncio
import functools
import json
import os
import re
import shutil
import socket
import subprocess
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.request import urlopen

import pytest

from tools.replay_viewer import export_static_site as pkg_export_static_site
from tools.replay_viewer.compiler import (
    CompactionEvent,
    MessageEvent,
    _apply_message_to_threads,
    _classify_action,
    _extract_agent_steps,
    _match_and_reconstruct_messages,
    _stitch_trajectory,
    compile_pair_replay,
    list_pairs_index,
    list_runs,
    load_story_traces,
)
from tools.replay_viewer.interventions import classify_intervention, extract_extended_config_flags
from tools.replay_viewer.server import (
    ReplayRequestHandler,
    compact_replay_for_export,
    export_static_html,
    export_static_site,
    resolve_extra_logs_dirs,
    scrub_export_payload,
)
from tools.replay_viewer.server import (
    main as server_main,
)


def test_classify_action() -> None:
    """Verifies that classify_action correctly identifies coarse workflow phases."""
    assert _classify_action("pytest tests/test_core.py") == "verify_or_git"
    assert _classify_action("git status") == "verify_or_git"
    assert _classify_action("git diff") == "verify_or_git"
    assert _classify_action("cat <<'EOF' > foo.py\ncode\nEOF") == "file_edit"
    assert _classify_action("sed -i 's/a/b/' bar.go") == "file_edit"
    assert _classify_action("ls -la && cat file.txt") == "read_explore"
    assert _classify_action("send_message agent2 'hello'") == "message"
    assert _classify_action("") == "none"
    assert _classify_action("echo 123") == "other"


def test_segment_stitching_and_deduplication() -> None:
    """Verifies that solver turns are deduplicated and compaction events are extracted."""
    # Synthetic trajectory with 2 solver segments and 1 summarizer segment.
    segment0_msgs = [
        {"role": "system", "content": "system prompt"},
        {"role": "user", "content": "task prompt"},
        {
            "role": "assistant",
            "content": "thought 1",
            "extra": {
                "actions": [{"command": "ls -R"}],
                "response": {"id": "rid_1", "usage": {"prompt_tokens": 100, "completion_tokens": 10}},
                "timestamp": 100.0,
                "cost": 0.01,
            },
        },
        {"role": "tool", "content": "files list", "extra": {"returncode": 0, "raw_output": "files list"}},
        {
            "role": "assistant",
            "content": "thought 2",
            "extra": {
                "actions": [{"command": "cat mux.go"}],
                "response": {"id": "rid_2", "usage": {"prompt_tokens": 200, "completion_tokens": 20}},
                "timestamp": 105.0,
                "cost": 0.02,
            },
        },
        {"role": "tool", "content": "mux code", "extra": {"returncode": 0, "raw_output": "mux code"}},
    ]

    summarizer_msgs = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "summarize please"},
        {
            "role": "assistant",
            "content": "## FILE MAP\n- `mux.go`: Modified\n\n## ACTIVE THREAD BOARD (HARNESS-PINNED)\nOpen threads:\n- m1: open",
            "extra": {"timestamp": 110.0},
        },
    ]

    # Segment 2 solver repeats turn 2 (rid_2) due to compaction_keep_recent_turns=1, then adds turn 3 (rid_3)
    segment2_msgs = [
        {"role": "system", "content": "system"},
        {
            "role": "assistant",
            "content": "summary content",
            "extra": {"summary": True, "timestamp": 111.0},
        },
        {
            "role": "assistant",
            "content": "thought 2 duplicate",
            "extra": {
                "actions": [{"command": "cat mux.go"}],
                "response": {"id": "rid_2", "usage": {"prompt_tokens": 200, "completion_tokens": 20}},
                "timestamp": 105.0,
                "cost": 0.02,
            },
        },
        {"role": "tool", "content": "mux code", "extra": {"returncode": 0, "raw_output": "mux code"}},
        {
            "role": "assistant",
            "content": "thought 3",
            "extra": {
                "actions": [{"command": "pytest"}],
                "response": {"id": "rid_3", "usage": {"prompt_tokens": 300, "completion_tokens": 30}},
                "timestamp": 120.0,
                "cost": 0.03,
            },
        },
        {"role": "tool", "content": "all tests passed", "extra": {"returncode": 0, "raw_output": "all tests passed"}},
    ]

    raw_traj = {
        "segments": [
            {"kind": "solver", "messages": segment0_msgs},
            {"kind": "summarizer", "messages": summarizer_msgs},
            {"kind": "solver", "messages": segment2_msgs},
        ]
    }

    stitched_turns, compactions = _stitch_trajectory(raw_traj, "agent1")

    # Should extract exactly 1 CompactionEvent with pinned board preserved.
    assert len(compactions) == 1
    comp = compactions[0]
    assert isinstance(comp, CompactionEvent)
    assert comp.agent_id == "agent1"
    assert "FILE MAP" in comp.summary
    assert comp.pinned_board is not None
    assert "ACTIVE THREAD BOARD (HARNESS-PINNED)" in comp.pinned_board

    # Assistant turns extracted in agent steps should be exactly 3: rid_1, rid_2, rid_3.
    steps, _ = _extract_agent_steps(stitched_turns, "agent1")
    assert len(steps) == 3
    assert [s.command for s in steps] == ["ls -R", "cat mux.go", "pytest"]
    assert steps[0].action_phase == "read_explore"
    assert steps[1].action_phase == "read_explore"
    assert steps[2].action_phase == "verify_or_git"


def test_delivery_timing_held_steps_calculation() -> None:
    """Verifies that held steps and hold/flush reasons are computed accurately."""
    # Synthetic Agent 1 and Agent 2 steps.
    # Agent 1 sends a message at ts=110.0 (step 2).
    # Agent 2 at ts=110.0 was at step 1 (editing file, ts=105.0).
    # Agent 2 verifies at step 3 (ts=125.0) which satisfies the natural boundary and delivers.
    from tools.replay_viewer.compiler import AgentStep

    a1_steps = [
        AgentStep(
            agent_id="agent1",
            step_number=1,
            timestamp=100.0,
            thought=None,
            command="git status",
            action_phase="verify_or_git",
            touched_files=(),
            returncode=0,
            output="",
            diff_snippet=None,
            prompt_tokens=100,
            completion_tokens=10,
            cumulative_cost=0.01,
            footers=(),
        ),
        AgentStep(
            agent_id="agent1",
            step_number=2,
            timestamp=110.0,
            thought=None,
            command="send_message agent2 'here is my plan'",
            action_phase="message",
            touched_files=(),
            returncode=0,
            output="Message sent to agent2 (id: m1, intent: FYI)",
            diff_snippet=None,
            prompt_tokens=150,
            completion_tokens=15,
            cumulative_cost=0.02,
            footers=(),
        ),
    ]

    a2_steps = [
        AgentStep(
            agent_id="agent2",
            step_number=1,
            timestamp=105.0,
            thought=None,
            command="cat <<'EOF' > mod.py\ncode\nEOF",
            action_phase="file_edit",
            touched_files=("mod.py",),
            returncode=0,
            output="",
            diff_snippet=None,
            prompt_tokens=100,
            completion_tokens=10,
            cumulative_cost=0.01,
            footers=(),
        ),
        AgentStep(
            agent_id="agent2",
            step_number=2,
            timestamp=115.0,
            thought=None,
            command="python mod.py",
            action_phase="other",
            touched_files=(),
            returncode=1,
            output="SyntaxError",
            diff_snippet=None,
            prompt_tokens=150,
            completion_tokens=15,
            cumulative_cost=0.02,
            footers=(),
        ),
        AgentStep(
            agent_id="agent2",
            step_number=3,
            timestamp=125.0,
            thought=None,
            command="pytest tests/",
            action_phase="verify_or_git",
            touched_files=(),
            returncode=0,
            output="PASS",
            diff_snippet=None,
            prompt_tokens=200,
            completion_tokens=20,
            cumulative_cost=0.03,
            footers=(),
        ),
    ]

    config_flags = {
        "delivery_timing": True,
        "delivery_max_hold_steps": 4,
        "delivery_boundary_mode": "natural",
        "message_threading": True,
        "message_intents": True,
    }

    matched = _match_and_reconstruct_messages(a1_steps, a2_steps, config_flags)
    assert len(matched) == 1
    m = matched[0]
    assert m.id == "m1"
    assert m.sender == "agent1"
    assert m.recipient == "agent2"
    assert m.receiver_step_at_send == 1
    assert m.delivered_step == 3
    assert m.held_steps == 2
    assert m.delivery_status == "held"
    assert "mid-edit" in m.hold_reason
    assert "verification boundary" in m.flush_reason


def test_thread_board_and_intent_tracking() -> None:
    """Verifies that threads track open vs resolved status and reply chains."""
    threads = {}
    m1 = MessageEvent(
        id="m1",
        sender="agent1",
        recipient="agent2",
        content="Shall we modify routes.go?",
        intent="Proposal",
        reply_to=None,
        resolve=False,
        wait=False,
        sent_step=2,
        sent_at=10.0,
        receiver_step_at_send=1,
        receiver_action_at_send="explore",
        receiver_rc_at_send=0,
        delivered_step=3,
        delivered_at=15.0,
        held_steps=2,
        hold_reason="",
        flush_reason="",
        delivery_status="held",
    )
    _apply_message_to_threads(threads, m1)
    assert "m1" in threads
    assert threads["m1"].status == "open"
    assert threads["m1"].last_intent == "Proposal"

    # Agent 2 replies resolving the thread
    m2 = MessageEvent(
        id="m2",
        sender="agent2",
        recipient="agent1",
        content="Yes, I agree. Done.",
        intent="ACK",
        reply_to="m1",
        resolve=True,
        wait=False,
        sent_step=4,
        sent_at=20.0,
        receiver_step_at_send=3,
        receiver_action_at_send="verify",
        receiver_rc_at_send=0,
        delivered_step=4,
        delivered_at=22.0,
        held_steps=1,
        hold_reason="",
        flush_reason="",
        delivery_status="held",
    )
    _apply_message_to_threads(threads, m2)
    assert threads["m1"].status == "resolved"
    assert threads["m1"].last_sender == "agent2"
    assert len(threads["m1"].history) == 2


@pytest.fixture()
def synthetic_repo_root(tmp_path: Path) -> Path:
    """Creates a hermetic repo root with synthetic logs, results, and dataset for replay compilation."""
    root = tmp_path / "repo"
    run_name = "coop-msa_v2-git-gemini-3-flash-flash_10-low-delivery-timing"
    repo = "dottxt_ai_outlines_task"
    task_id = "1655"

    pair_dir = root / "logs" / run_name / "coop" / repo / task_id / "f7_f10"
    pair_dir.mkdir(parents=True, exist_ok=True)
    res_dir = root / "results" / run_name
    res_dir.mkdir(parents=True, exist_ok=True)

    (root / "logs" / run_name / "launch.json").write_text(
        json.dumps(
            {
                "run_name": run_name,
                "setting": "coop",
                "subset": "flash_10",
                "git_enabled": True,
                "agent_config": "delivery_timing: true\ndelivery_max_hold_steps: 4\ndelivery_boundary_mode: natural\nstep_counter: true\n",
            }
        ),
        encoding="utf-8",
    )
    (res_dir / "run.json").write_text(
        json.dumps(
            {
                "run_name": run_name,
                "setting": "coop",
                "subset": "flash_10",
                "git_enabled": True,
                "passed": 1,
                "total": 1,
                "cost_usd": 0.42,
            }
        ),
        encoding="utf-8",
    )
    (res_dir / "pairs.csv").write_text(
        "repo,task_id,feature_a,feature_b,both_passed,merge_status,messages_sent,steps_total,cost_usd\n"
        f"{repo},{task_id},7,10,true,clean,2,4,0.42\n",
        encoding="utf-8",
    )
    (pair_dir / "result.json").write_text(
        json.dumps(
            {
                "repo": repo,
                "task_id": 1655,
                "features": [7, 10],
                "messages_sent": 2,
                "total_steps": 4,
                "total_cost": 0.42,
            }
        ),
        encoding="utf-8",
    )
    (pair_dir / "eval.json").write_text(
        json.dumps({"both_passed": True, "merge": {"status": "clean"}}),
        encoding="utf-8",
    )

    traj1 = {
        "segments": [
            {
                "kind": "solver",
                "messages": [
                    {"role": "system", "content": "sys"},
                    {"role": "user", "content": "task"},
                    {
                        "role": "assistant",
                        "content": "send plan",
                        "extra": {
                            "actions": [{"command": "send_message agent2 'plan for f7'"}],
                            "response": {"id": "a1_1", "usage": {"prompt_tokens": 100, "completion_tokens": 10}},
                            "timestamp": 100.0,
                            "cost": 0.1,
                        },
                    },
                    {
                        "role": "tool",
                        "content": "Message sent to agent2 (id: m1, intent: Proposal)",
                        "extra": {"returncode": 0, "raw_output": "Message sent to agent2 (id: m1, intent: Proposal)"},
                    },
                    {
                        "role": "assistant",
                        "content": "verify",
                        "extra": {
                            "actions": [{"command": "pytest"}],
                            "response": {"id": "a1_2", "usage": {"prompt_tokens": 120, "completion_tokens": 10}},
                            "timestamp": 120.0,
                            "cost": 0.11,
                        },
                    },
                    {
                        "role": "tool",
                        "content": "PASS",
                        "extra": {"returncode": 0, "raw_output": "PASS"},
                    },
                ],
            }
        ]
    }
    traj2 = {
        "segments": [
            {
                "kind": "solver",
                "messages": [
                    {"role": "system", "content": "sys"},
                    {"role": "user", "content": "task"},
                    {
                        "role": "assistant",
                        "content": "edit file",
                        "extra": {
                            "actions": [{"command": "cat <<'EOF' > outlines.py\nx = 1\nEOF"}],
                            "response": {"id": "a2_1", "usage": {"prompt_tokens": 100, "completion_tokens": 10}},
                            "timestamp": 95.0,
                            "cost": 0.1,
                        },
                    },
                    {
                        "role": "tool",
                        "content": "",
                        "extra": {"returncode": 0, "raw_output": ""},
                    },
                    {
                        "role": "assistant",
                        "content": "verify and reply",
                        "extra": {
                            "actions": [{"command": "pytest && send_message agent1 'looks good'"}],
                            "response": {"id": "a2_2", "usage": {"prompt_tokens": 150, "completion_tokens": 15}},
                            "timestamp": 110.0,
                            "cost": 0.11,
                        },
                    },
                    {
                        "role": "tool",
                        "content": "PASS\nMessage sent to agent1 (id: m2, intent: ACK, reply_to: m1, resolved)",
                        "extra": {
                            "returncode": 0,
                            "raw_output": "PASS\nMessage sent to agent1 (id: m2, intent: ACK, reply_to: m1, resolved)",
                        },
                    },
                ],
            }
        ]
    }
    (pair_dir / "agent1_full_traj.json").write_text(json.dumps(traj1), encoding="utf-8")
    (pair_dir / "agent2_full_traj.json").write_text(json.dumps(traj2), encoding="utf-8")
    (pair_dir / "agent1.patch").write_text("diff --git a/a.py b/a.py\n+a\n", encoding="utf-8")
    (pair_dir / "agent2.patch").write_text("diff --git a/b.py b/b.py\n+b\n", encoding="utf-8")
    return root


def test_compile_real_pair(synthetic_repo_root: Path) -> None:
    """Tests compilation against a structured run directory on disk."""
    logs_dir = synthetic_repo_root / "logs"
    results_dir = synthetic_repo_root / "results"
    dataset_dir = synthetic_repo_root / "dataset"

    runs = list_runs(logs_dir=logs_dir, results_dir=results_dir)
    assert len(runs) == 1
    for r in runs:
        assert "run_name" in r
        assert "config_flags" in r
        assert r["config_flags"]["delivery_timing"] is True

    pairs = list_pairs_index(logs_dir=logs_dir, results_dir=results_dir)
    assert len(pairs) == 1

    replay = compile_pair_replay(
        run_name="coop-msa_v2-git-gemini-3-flash-flash_10-low-delivery-timing",
        repo="dottxt_ai_outlines_task",
        task_id=1655,
        features=(7, 10),
        logs_dir=logs_dir,
        results_dir=results_dir,
        dataset_dir=dataset_dir,
    )

    assert replay["run_name"] == "coop-msa_v2-git-gemini-3-flash-flash_10-low-delivery-timing"
    assert replay["repo"] == "dottxt_ai_outlines_task"
    assert replay["task_id"] == 1655
    assert replay["features"] == [7, 10]
    assert len(replay["messages"]) == 2
    assert len(replay["steps"]["agent1"]) == 2
    assert len(replay["steps"]["agent2"]) == 2
    assert len(replay["timeline"]) > 0
    assert "agent1" in replay["timeline"][0]
    assert "agent2" in replay["timeline"][0]
    assert "center" in replay["timeline"][0]


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("", 0))
        return s.getsockname()[1]


def test_http_api_endpoints(synthetic_repo_root: Path) -> None:
    """Verifies that the server handles /, /api/runs, /api/index, and /api/replay correctly."""
    port = _find_free_port()
    ReplayRequestHandler.repo_root = synthetic_repo_root
    server = ThreadingHTTPServer(("127.0.0.1", port), ReplayRequestHandler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    base_url = f"http://127.0.0.1:{port}"

    try:
        # 1. Test /
        with urlopen(f"{base_url}/") as resp:
            assert resp.status == 200
            content = resp.read().decode("utf-8")
            assert "CooperBench" in content
            assert "Replay Studio" in content

        # 2. Test /api/runs
        with urlopen(f"{base_url}/api/runs") as resp:
            assert resp.status == 200
            runs = json.loads(resp.read().decode("utf-8"))
            assert isinstance(runs, list)
            assert len(runs) == 1

        # 3. Test /api/index
        with urlopen(f"{base_url}/api/index") as resp:
            assert resp.status == 200
            pairs = json.loads(resp.read().decode("utf-8"))
            assert isinstance(pairs, list)
            assert len(pairs) == 1

        # 4. Test /api/replay
        replay_url = (
            f"{base_url}/api/replay?run=coop-msa_v2-git-gemini-3-flash-flash_10-low-delivery-timing"
            "&repo=dottxt_ai_outlines_task&task=1655&f1=7&f2=10"
        )
        with urlopen(replay_url) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
            assert data["task_id"] == 1655
            assert len(data["timeline"]) > 0

        # 5. Test 400 Bad Request on missing parameters
        with pytest.raises(HTTPError) as exc_info:
            urlopen(f"{base_url}/api/replay?run=invalid")
        assert exc_info.value.code == 400

        # 6. Test 404 on missing pair
        with pytest.raises(HTTPError) as exc_info_404:
            urlopen(f"{base_url}/api/replay?run=invalid&repo=none&task=0&f1=1&f2=2")
        assert exc_info_404.value.code == 404

    finally:
        server.shutdown()
        server.server_close()


def test_export_static_html(tmp_path: Path, synthetic_repo_root: Path) -> None:
    """Verifies that export_static_html creates a standalone HTML bundle."""
    from tools.replay_viewer.server import export_static_html

    out_file = tmp_path / "standalone_replay.html"
    res = export_static_html(
        output_path=out_file,
        repo_root=synthetic_repo_root,
        run_filter=["delivery-timing"],
        pair_filter=["1655"],
    )

    assert res.exists()
    content = res.read_text(encoding="utf-8")
    assert "window.__PRELOADED_REPLAY_BUNDLE__" in content
    assert "dottxt_ai_outlines_task" in content
    assert "CooperBench" in content


def test_regime_metadata_and_local_logs_filtering(synthetic_repo_root: Path) -> None:
    """Verifies regime metadata extraction across regimes and exclusion of unlogged results."""
    logs_dir = synthetic_repo_root / "logs"
    results_dir = synthetic_repo_root / "results"
    dataset_dir = synthetic_repo_root / "dataset"

    # Add a second 128K / 500-step reference run with local logs on the same pair.
    ref_run = "coop-msa_v2-git-gemini-3-8-flash-flash-ref-intents"
    ref_pair_dir = logs_dir / ref_run / "coop" / "dottxt_ai_outlines_task" / "1655" / "f7_f10"
    ref_pair_dir.mkdir(parents=True, exist_ok=True)
    orig_pair_dir = (
        logs_dir
        / "coop-msa_v2-git-gemini-3-flash-flash_10-low-delivery-timing"
        / "coop"
        / "dottxt_ai_outlines_task"
        / "1655"
        / "f7_f10"
    )
    for fname in ("result.json", "eval.json", "agent1_full_traj.json", "agent2_full_traj.json"):
        (ref_pair_dir / fname).write_text((orig_pair_dir / fname).read_text(encoding="utf-8"), encoding="utf-8")

    ref_res_dir = results_dir / ref_run
    ref_res_dir.mkdir(parents=True, exist_ok=True)
    (ref_res_dir / "run.json").write_text(
        json.dumps(
            {
                "run_name": ref_run,
                "setting": "coop",
                "git_enabled": True,
                "model": "vertex_ai/gemini-3.8-flash",
                "subset": "flash",
                "budgets": {
                    "step_limit": 500,
                    "compaction_token_trigger": 128000,
                    "thinking_level": "medium",
                },
            }
        ),
        encoding="utf-8",
    )
    (ref_res_dir / "pairs.csv").write_text(
        "repo,task_id,feature_a,feature_b,both_passed,merge_status,messages_sent,steps_total,cost_usd\n"
        "dottxt_ai_outlines_task,1655,7,10,true,clean,2,4,0.42\n",
        encoding="utf-8",
    )

    # Add a results-only run without local logs/; it should not appear as a replayable pair run.
    unlogged_run = "coop-msa_v2-git-gemini-3-8-flash-lite-ref"
    unlogged_res_dir = results_dir / unlogged_run
    unlogged_res_dir.mkdir(parents=True, exist_ok=True)
    (unlogged_res_dir / "run.json").write_text(
        json.dumps(
            {
                "run_name": unlogged_run,
                "setting": "coop",
                "git_enabled": True,
                "model": "vertex_ai/gemini-3.8-flash",
                "subset": "lite",
                "budgets": {
                    "step_limit": 500,
                    "compaction_token_trigger": 128000,
                    "thinking_level": "medium",
                },
            }
        ),
        encoding="utf-8",
    )
    (unlogged_res_dir / "pairs.csv").write_text(
        "repo,task_id,feature_a,feature_b,both_passed,merge_status,messages_sent,steps_total,cost_usd\n"
        "dottxt_ai_outlines_task,1655,7,10,true,clean,5,20,1.10\n",
        encoding="utf-8",
    )

    pairs = list_pairs_index(logs_dir=logs_dir, results_dir=results_dir)
    assert len(pairs) == 1
    pair_runs = pairs[0]["runs"]
    assert set(pair_runs.keys()) == {
        "coop-msa_v2-git-gemini-3-flash-flash_10-low-delivery-timing",
        ref_run,
    }
    assert unlogged_run not in pair_runs

    low_entry = pair_runs["coop-msa_v2-git-gemini-3-flash-flash_10-low-delivery-timing"]
    assert low_entry["model"] == "gemini-3-flash-preview"
    assert low_entry["budgets"]["step_limit"] == 100
    assert low_entry["budgets"]["compaction_token_trigger"] == 28000

    ref_entry = pair_runs[ref_run]
    assert ref_entry["model"] == "vertex_ai/gemini-3.8-flash"
    assert ref_entry["budgets"] == {
        "step_limit": 500,
        "compaction_token_trigger": 128000,
        "thinking_level": "medium",
    }

    replay = compile_pair_replay(
        run_name=ref_run,
        repo="dottxt_ai_outlines_task",
        task_id=1655,
        features=(7, 10),
        logs_dir=logs_dir,
        results_dir=results_dir,
        dataset_dir=dataset_dir,
    )
    assert replay["model"] == "vertex_ai/gemini-3.8-flash"
    assert replay["git_enabled"] is True
    assert replay["budgets"]["compaction_token_trigger"] == 128000
    assert replay["budgets"]["step_limit"] == 500
    assert replay["budgets"]["thinking_level"] == "medium"


def test_timeline_deduplication_and_non_buffered_in_transit(synthetic_repo_root: Path) -> None:
    """Verifies compact timeline frame references and clean non-buffered transit status."""
    logs_dir = synthetic_repo_root / "logs"
    results_dir = synthetic_repo_root / "results"
    dataset_dir = synthetic_repo_root / "dataset"

    # 1. Delivery-timing run: timeline stores compact step/message IDs without duplicating step outputs.
    dt_replay = compile_pair_replay(
        run_name="coop-msa_v2-git-gemini-3-flash-flash_10-low-delivery-timing",
        repo="dottxt_ai_outlines_task",
        task_id=1655,
        features=(7, 10),
        logs_dir=logs_dir,
        results_dir=results_dir,
        dataset_dir=dataset_dir,
    )
    frame0 = dt_replay["timeline"][0]
    assert "output" not in frame0["agent1"]
    assert "held_ids" in frame0["agent1"]
    assert "injected_user_messages" not in dt_replay["steps"]["agent1"][0]

    # 2. Baseline run (delivery_timing=False) where message arrives 1 step after send: must be 'immediate' / 'in_transit'.
    base_run = "coop-msa_v2-git-gemini-3-flash-flash_10-low-stepcounter"
    base_pair = logs_dir / base_run / "coop" / "dottxt_ai_outlines_task" / "1655" / "f7_f10"
    base_pair.mkdir(parents=True, exist_ok=True)
    (logs_dir / base_run / "launch.json").write_text(
        json.dumps(
            {
                "run_name": base_run,
                "setting": "coop",
                "subset": "flash_10",
                "git_enabled": True,
                "agent_config": "step_counter: true\n",
            }
        ),
        encoding="utf-8",
    )
    orig_pair = (
        logs_dir
        / "coop-msa_v2-git-gemini-3-flash-flash_10-low-delivery-timing"
        / "coop"
        / "dottxt_ai_outlines_task"
        / "1655"
        / "f7_f10"
    )
    for fname in ("result.json", "eval.json", "agent1_full_traj.json"):
        (base_pair / fname).write_text((orig_pair / fname).read_text(encoding="utf-8"), encoding="utf-8")

    # Agent 2 starts step 2 at ts=101.0 (before polling m1 sent at ts=100.0) and receives m1 on step 3 at ts=115.0.
    traj2_base = {
        "segments": [
            {
                "kind": "solver",
                "messages": [
                    {"role": "system", "content": "sys"},
                    {"role": "user", "content": "task"},
                    {
                        "role": "assistant",
                        "content": "step 1",
                        "extra": {
                            "actions": [{"command": "cat outlines.py"}],
                            "response": {"id": "b2_1", "usage": {"prompt_tokens": 100, "completion_tokens": 10}},
                            "timestamp": 95.0,
                            "cost": 0.1,
                        },
                    },
                    {"role": "tool", "content": "x = 1", "extra": {"returncode": 0, "raw_output": "x = 1"}},
                    {
                        "role": "assistant",
                        "content": "step 2",
                        "extra": {
                            "actions": [{"command": "ls"}],
                            "response": {"id": "b2_2", "usage": {"prompt_tokens": 110, "completion_tokens": 10}},
                            "timestamp": 101.0,
                            "cost": 0.11,
                        },
                    },
                    {"role": "tool", "content": "outlines.py", "extra": {"returncode": 0, "raw_output": "outlines.py"}},
                    {
                        "role": "user",
                        "content": "[Message from agent1 (id: m1)]: plan for f7",
                        "extra": {"timestamp": 114.0},
                    },
                    {
                        "role": "assistant",
                        "content": "step 3",
                        "extra": {
                            "actions": [{"command": "pytest"}],
                            "response": {"id": "b2_3", "usage": {"prompt_tokens": 130, "completion_tokens": 10}},
                            "timestamp": 115.0,
                            "cost": 0.12,
                        },
                    },
                    {"role": "tool", "content": "PASS", "extra": {"returncode": 0, "raw_output": "PASS"}},
                ],
            }
        ]
    }
    (base_pair / "agent2_full_traj.json").write_text(json.dumps(traj2_base), encoding="utf-8")

    base_replay = compile_pair_replay(
        run_name=base_run,
        repo="dottxt_ai_outlines_task",
        task_id=1655,
        features=(7, 10),
        logs_dir=logs_dir,
        results_dir=results_dir,
        dataset_dir=dataset_dir,
    )
    assert base_replay["messages"][0]["delivery_status"] == "immediate"
    assert base_replay["messages"][0]["held_steps"] == 0
    for frame in base_replay["timeline"]:
        assert frame["agent1"]["held_ids"] == []
        assert frame["agent2"]["held_ids"] == []
        for cm in frame["center"]["messages"]:
            assert cm["live_status"] != "held"


def _make_step_segment(steps_spec: list[tuple[str, float, str, int]], *, uncompacted: bool = False) -> dict[str, Any]:
    """Builds a minimal synthetic trajectory structure for replay viewer tests."""
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "system prompt"},
        {"role": "user", "content": "implement assigned feature"},
    ]
    for idx, (cmd, ts, output, rc) in enumerate(steps_spec, start=1):
        messages.append(
            {
                "role": "assistant",
                "content": f"step {idx}",
                "extra": {
                    "actions": [{"command": cmd}],
                    "response": {
                        "id": f"resp_{idx}",
                        "usage": {"prompt_tokens": 100 + idx * 10, "completion_tokens": 15},
                    },
                    "timestamp": ts,
                    "cost": round(0.05 * idx, 3),
                },
            }
        )
        messages.append(
            {
                "role": "tool",
                "content": output,
                "extra": {"returncode": rc, "raw_output": output},
            }
        )
    if uncompacted:
        return {"messages": messages, "info": {"exit_status": "Submitted"}}
    return {"segments": [{"kind": "solver", "messages": messages}]}


def test_n4_team_compilation_and_filename_quirk(tmp_path: Path) -> None:
    """Verifies n=4 compilation and agent{idx}_full_traj.json vs agent{fid}_traj.json/patch mapping."""
    logs_dir = tmp_path / "logs"
    results_dir = tmp_path / "results"
    dataset_dir = tmp_path / "dataset"

    for fid in (1, 4, 6, 7):
        fdir = dataset_dir / "click_task" / "task2068" / f"feature{fid}"
        fdir.mkdir(parents=True, exist_ok=True)
        (fdir / "feature.md").write_text(f"# Feature {fid}\nSpec {fid}", encoding="utf-8")

    run_name = "coop-msa_v2-git-gemini-3-8-flash-team4_flash-ref"
    run_dir = logs_dir / run_name
    task_dir = run_dir / "coop" / "click_task" / "2068" / "f1_f4_f6_f7"
    task_dir.mkdir(parents=True, exist_ok=True)

    (run_dir / "config.json").write_text(
        json.dumps({"setting": "coop", "model": "vertex_ai/gemini-3.8-flash", "n_agents": 4}),
        encoding="utf-8",
    )
    (run_dir / "launch.json").write_text(
        json.dumps(
            {
                "run_name": run_name,
                "setting": "coop",
                "git_enabled": True,
                "agent_config": "step_limit: 500\ncompaction_token_trigger: 128000\nthinkingLevel: medium\n",
            }
        ),
        encoding="utf-8",
    )
    (task_dir / "result.json").write_text(
        json.dumps(
            {
                "repo": "click_task",
                "task_id": 2068,
                "features": [1, 4, 6, 7],
                "setting": "coop",
                "total_steps": 8,
                "total_cost": 0.64,
                "messages_sent": 1,
                "duration_seconds": 420.5,
                "agents": {
                    "agent1": {"feature_id": 1, "steps": 2, "cost": 0.16, "status": "Submitted"},
                    "agent2": {"feature_id": 4, "steps": 2, "cost": 0.16, "status": "Submitted"},
                    "agent3": {"feature_id": 6, "steps": 2, "cost": 0.16, "status": "Submitted"},
                    "agent4": {"feature_id": 7, "steps": 2, "cost": 0.16, "status": "Submitted"},
                },
            }
        ),
        encoding="utf-8",
    )
    (task_dir / "eval.json").write_text(
        json.dumps(
            {
                "both_passed": False,
                "n_passed": 3,
                "merge": {"status": "clean", "strategy": "git_merge"},
                "feature_results": [
                    {"feature_id": 1, "passed": True, "test_output": "1 passed"},
                    {"feature_id": 4, "passed": True, "test_output": "1 passed"},
                    {"feature_id": 6, "passed": False, "error": "assertion failed", "test_output": "1 failed"},
                    {"feature_id": 7, "passed": True, "test_output": "1 passed"},
                ],
            }
        ),
        encoding="utf-8",
    )

    # Positional full traj files vs feature-ID uncompacted traj & patch files quirk:
    (task_dir / "agent1_full_traj.json").write_text(
        json.dumps(_make_step_segment([("ls f1", 10.0, "ok", 0), ("pytest f1", 20.0, "ok", 0)])),
        encoding="utf-8",
    )
    # agent2 (feature 4) has uncompacted agent4_traj.json + agent4.patch (NOT agent2_full_traj.json!).
    (task_dir / "agent4_traj.json").write_text(
        json.dumps(
            _make_step_segment(
                [
                    ("send_message agent4 'syncing hunk'", 12.0, "Message sent to agent4 (id: m1)", 0),
                    ("pytest f4", 22.0, "ok", 0),
                ],
                uncompacted=True,
            )
        ),
        encoding="utf-8",
    )
    (task_dir / "agent3_full_traj.json").write_text(
        json.dumps(_make_step_segment([("pytest f6", 15.0, "failed", 1)])),
        encoding="utf-8",
    )
    # agent4 (feature 7) has positional agent4_full_traj.json + agent7.patch.
    (task_dir / "agent4_full_traj.json").write_text(
        json.dumps(_make_step_segment([("echo REAL_AGENT4_F7", 18.0, "REAL_AGENT4_F7", 0)])),
        encoding="utf-8",
    )
    # Decoy agent7_full_traj.json must never be preferred over positional agent4_full_traj.json.
    (task_dir / "agent7_full_traj.json").write_text(
        json.dumps(_make_step_segment([("echo WRONG_DECOY", 99.0, "WRONG_DECOY", 0)])),
        encoding="utf-8",
    )

    (task_dir / "agent1.patch").write_text("diff --git a/f1 b/f1\n+ feature 1 change\n", encoding="utf-8")
    (task_dir / "agent4.patch").write_text("diff --git a/f4 b/f4\n+ feature 4 change\n", encoding="utf-8")
    (task_dir / "agent6.patch").write_text("diff --git a/f6 b/f6\n+ feature 6 change\n", encoding="utf-8")
    (task_dir / "agent7.patch").write_text("diff --git a/f7 b/f7\n+ feature 7 change\n", encoding="utf-8")

    # Add a partial 2-column pairs.csv to confirm full 4-feature disk discovery wins.
    res_run = results_dir / run_name
    res_run.mkdir(parents=True, exist_ok=True)
    (res_run / "pairs.csv").write_text(
        "repo,task_id,feature_a,feature_b,both_passed,merge_status,messages_sent,steps_total,cost_usd\n"
        "click_task,2068,1,4,false,clean,1,8,0.64\n",
        encoding="utf-8",
    )

    runs = list_runs(logs_dir=logs_dir, results_dir=results_dir)
    assert len(runs) == 1
    assert runs[0]["team_size"] == 4
    assert runs[0]["feature_count"] == 4
    assert runs[0]["thinking_level"] == "medium"

    pairs = list_pairs_index(logs_dir=logs_dir, results_dir=results_dir)
    assert len(pairs) == 1
    assert pairs[0]["pair_id"] == "click_task:2068:f1_f4_f6_f7"
    assert pairs[0]["features"] == [1, 4, 6, 7]
    assert pairs[0]["n_features"] == 4
    assert pairs[0]["team_size_max"] == 4
    run_entry = pairs[0]["runs"][run_name]
    assert run_entry["n_passed"] == 3
    assert run_entry["all_passed"] is False
    assert run_entry["feature_statuses"] == {"1": True, "4": True, "6": False, "7": True}

    replay = compile_pair_replay(
        run_name=run_name,
        repo="click_task",
        task_id=2068,
        features=[1, 4, 6, 7],
        logs_dir=logs_dir,
        results_dir=results_dir,
        dataset_dir=dataset_dir,
    )
    assert replay["agent_ids"] == ["agent1", "agent2", "agent3", "agent4"]
    assert replay["team_size"] == 4
    assert "+ feature 4 change" in replay["patches"]["agent2"]
    assert "+ feature 7 change" in replay["patches"]["agent4"]
    assert replay["steps"]["agent2"][0]["command"].startswith("send_message agent4")
    assert replay["steps"]["agent4"][0]["command"] == "echo REAL_AGENT4_F7"
    assert replay["eval_summary"]["n_passed"] == 3
    assert replay["eval_summary"]["n_features"] == 4
    assert replay["messages"][0]["sender"] == "agent2"
    assert replay["messages"][0]["recipient"] == "agent4"
    last_frame = replay["timeline"][-1]
    assert set(last_frame["agents"].keys()) == {"agent1", "agent2", "agent3", "agent4"}
    assert last_frame["agent1"] == last_frame["agents"]["agent1"]
    assert last_frame["agent2"] == last_frame["agents"]["agent2"]


def test_solo_discovery_and_compilation(tmp_path: Path) -> None:
    """Verifies n=1 solo run discovery and compilation for both 2-feature and 4-feature tasks."""
    logs_dir = tmp_path / "logs"
    results_dir = tmp_path / "results"
    dataset_dir = tmp_path / "dataset"

    run_name = "solo-msa_v2-gemini-3-8-flash-team4_flash-ref"
    run_dir = logs_dir / run_name
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "config.json").write_text(
        json.dumps({"setting": "solo", "model": "vertex_ai/gemini-3.8-flash"}),
        encoding="utf-8",
    )

    # 2-feature solo task with solo_full_traj.json
    p2 = run_dir / "solo" / "click_task" / "10" / "f2_f5"
    p2.mkdir(parents=True, exist_ok=True)
    (p2 / "result.json").write_text(
        json.dumps({"setting": "solo", "repo": "click_task", "task_id": 10, "features": [2, 5], "total_steps": 1}),
        encoding="utf-8",
    )
    (p2 / "eval.json").write_text(
        json.dumps(
            {
                "both_passed": True,
                "feature_results": [{"feature_id": 2, "passed": True}, {"feature_id": 5, "passed": True}],
            }
        ),
        encoding="utf-8",
    )
    (p2 / "solo_full_traj.json").write_text(
        json.dumps(_make_step_segment([("pytest tests/test_2_5.py", 50.0, "2 passed", 0)])),
        encoding="utf-8",
    )
    (p2 / "solo.patch").write_text("diff --git a/a.py b/a.py\n+ solo 2-feat\n", encoding="utf-8")

    # 4-feature solo task with solo_traj.json
    p4 = run_dir / "solo" / "click_task" / "20" / "f1_f4_f8_f11"
    p4.mkdir(parents=True, exist_ok=True)
    (p4 / "result.json").write_text(
        json.dumps(
            {"setting": "solo", "repo": "click_task", "task_id": 20, "features": [1, 4, 8, 11], "total_steps": 2}
        ),
        encoding="utf-8",
    )
    (p4 / "eval.json").write_text(
        json.dumps(
            {
                "all_passed": True,
                "n_passed": 4,
                "feature_results": [{"feature_id": f, "passed": True} for f in (1, 4, 8, 11)],
            }
        ),
        encoding="utf-8",
    )
    (p4 / "solo_traj.json").write_text(
        json.dumps(_make_step_segment([("pytest tests/test_all.py", 60.0, "4 passed", 0)], uncompacted=True)),
        encoding="utf-8",
    )
    (p4 / "solo.patch").write_text("diff --git a/b.py b/b.py\n+ solo 4-feat\n", encoding="utf-8")

    runs = list_runs(logs_dir=logs_dir, results_dir=results_dir)
    assert len(runs) == 1
    assert runs[0]["setting"] == "solo"
    assert runs[0]["team_size"] == 1
    assert runs[0]["intervention"] == "solo"

    pairs = list_pairs_index(logs_dir=logs_dir, results_dir=results_dir)
    assert [p["pair_id"] for p in pairs] == ["click_task:10:f2_f5", "click_task:20:f1_f4_f8_f11"]

    rep4 = compile_pair_replay(
        run_name=run_name,
        repo="click_task",
        task_id=20,
        features=[1, 4, 8, 11],
        logs_dir=logs_dir,
        results_dir=results_dir,
        dataset_dir=dataset_dir,
    )
    assert rep4["agent_ids"] == ["solo"]
    assert rep4["team_size"] == 1
    assert rep4["channel_mode"] == "solo"
    assert "+ solo 4-feat" in rep4["patches"]["solo"]
    assert rep4["eval_summary"]["n_features"] == 4
    assert rep4["eval_summary"]["all_passed"] is True
    assert list(rep4["timeline"][-1]["agents"].keys()) == ["solo"]


def test_shared_log_intents_and_factfail_channels(tmp_path: Path) -> None:
    """Verifies post_log action classification, shared_log vs message_intents flags, and log read tracking."""
    assert _classify_action("post_log --tag PROPOSAL 'Add helper'") == "message"

    logs_dir = tmp_path / "logs"
    results_dir = tmp_path / "results"
    dataset_dir = tmp_path / "dataset"

    intents_run = "coop-msa_v2-git-gemini-3-8-flash-team4_flash-ref-shared-log-intents"
    factfail_run = "coop-msa_v2-git-gemini-3-8-flash-team4_flash-ref-shared-log-factfail"

    for rname, taxonomy in ((intents_run, "intents"), (factfail_run, "delm")):
        rdir = logs_dir / rname
        tdir = rdir / "coop" / "typst_task" / "6554" / "f1_f5"
        (tdir / "shared_log" / "meta").mkdir(parents=True, exist_ok=True)
        (tdir / "shared_log" / "public").mkdir(parents=True, exist_ok=True)
        (rdir / "launch.json").write_text(
            json.dumps(
                {
                    "run_name": rname,
                    "setting": "coop",
                    "git_enabled": True,
                    "agent_config": f"shared_log: true\nshared_log_taxonomy: {taxonomy}\n",
                }
            ),
            encoding="utf-8",
        )
        (tdir / "result.json").write_text(
            json.dumps(
                {
                    "repo": "typst_task",
                    "task_id": 6554,
                    "features": [1, 5],
                    "agents": {"agent1": {"feature_id": 1}, "agent2": {"feature_id": 5}},
                }
            ),
            encoding="utf-8",
        )
        (tdir / "eval.json").write_text(
            json.dumps({"both_passed": taxonomy == "intents", "merge": {"status": "clean"}}),
            encoding="utf-8",
        )
        posts = [
            {
                "seq": 1,
                "seq_str": "0001",
                "ts": 100.0,
                "iso_ts": "2026-11-01T00:00:00Z",
                "sender": "agent1",
                "tag": "PROPOSAL" if taxonomy == "intents" else "FACT",
                "taxonomy": taxonomy,
                "msg": "Changing shared parser signature",
            },
            {
                "seq": 2,
                "seq_str": "0002",
                "ts": 110.0,
                "iso_ts": "2026-11-01T00:00:10Z",
                "sender": "agent2",
                "tag": "ACK" if taxonomy == "intents" else "FACT",
                "taxonomy": taxonomy,
                "msg": "Confirmed signature change",
            },
        ]
        (tdir / "shared_log" / "meta" / "events.jsonl").write_text(
            "\n".join(json.dumps(p) for p in posts) + "\n",
            encoding="utf-8",
        )
        (tdir / "shared_log" / "public" / "comms.log").write_text(
            "[#0001 2026-11-01T00:00:00Z agent1 PROPOSAL] Changing shared parser signature\n"
            "[#0002 2026-11-01T00:00:10Z agent2 ACK] Confirmed signature change\n",
            encoding="utf-8",
        )
        (tdir / "agent1_full_traj.json").write_text(
            json.dumps(
                _make_step_segment(
                    [
                        ("post_log --tag PROPOSAL 'Changing shared parser signature'", 100.0, "Posted #0001", 0),
                        ("tail -n 20 /shared/comms.log", 115.0, "[#0002 ...] Confirmed", 0),
                    ]
                )
            ),
            encoding="utf-8",
        )
        (tdir / "agent2_full_traj.json").write_text(
            json.dumps(
                _make_step_segment(
                    [
                        ("cat /shared/comms.log && grep -n PROPOSAL /shared/comms.log", 105.0, "[#0001 ...] ...", 0),
                        ("wc -l /shared/comms.log && sed -n '1,2p' /shared/comms.log", 112.0, "2 lines", 0),
                    ]
                )
            ),
            encoding="utf-8",
        )

    rep_intents = compile_pair_replay(
        run_name=intents_run,
        repo="typst_task",
        task_id=6554,
        features=(1, 5),
        logs_dir=logs_dir,
        results_dir=results_dir,
        dataset_dir=dataset_dir,
    )
    assert rep_intents["config_flags"]["shared_log"] is True
    assert rep_intents["config_flags"]["shared_log_taxonomy"] == "intents"
    assert rep_intents["config_flags"]["message_intents"] is False
    assert rep_intents["intervention"] == "shared-log-intents"
    assert rep_intents["channel_mode"] == "shared_log"
    assert rep_intents["shared_log"]["taxonomy"] == "intents"
    assert rep_intents["shared_log"]["tag_counts"] == {"PROPOSAL": 1, "ACK": 1}
    assert rep_intents["shared_log"]["read_counts"] == {"cat": 1, "grep": 1, "wc": 1, "sed": 1, "tail": 1}
    assert rep_intents["shared_log"]["total_chars_ingested"] > 0
    assert rep_intents["timeline"][-1]["center"]["shared_log_count"] == 2
    assert rep_intents["timeline"][-1]["center"]["shared_log_chars_ingested"] > 0

    rep_factfail = compile_pair_replay(
        run_name=factfail_run,
        repo="typst_task",
        task_id=6554,
        features=(1, 5),
        logs_dir=logs_dir,
        results_dir=results_dir,
        dataset_dir=dataset_dir,
    )
    assert rep_factfail["intervention"] == "shared-log-factfail"
    assert rep_factfail["shared_log"]["taxonomy"] == "delm"
    assert rep_factfail["shared_log"]["tag_counts"] == {"FACT": 2}


def test_delm_channel_and_extra_logs_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verifies DeLM board parsing, wait/timeout telemetry, and multi-root extra logs resolution."""
    primary_logs = tmp_path / "logs"
    primary_logs.mkdir(parents=True, exist_ok=True)
    extra_root = tmp_path / "paper-video" / "logs"
    results_dir = tmp_path / "results"
    dataset_dir = tmp_path / "dataset"

    for run_name, prepop in (("flash-ref-delm", True), ("flash-ref-delm-no-queue", False)):
        rdir = extra_root / run_name
        tdir = rdir / "coop" / "typst_task" / "6554" / "f1_f9"
        tdir.mkdir(parents=True, exist_ok=True)
        (rdir / "config.json").write_text(
            json.dumps(
                {
                    "setting": "coop",
                    "model": "vertex_ai/gemini-3-flash-preview",
                    "agent_framework": "delm_msa_v2",
                    "prepopulate_queue": prepop,
                }
            ),
            encoding="utf-8",
        )
        (tdir / "result.json").write_text(
            json.dumps(
                {
                    "repo": "typst_task",
                    "task_id": 6554,
                    "features": [1, 9],
                    "agents": {"agent1": {"feature_id": 1}, "agent2": {"feature_id": 9}},
                }
            ),
            encoding="utf-8",
        )
        (tdir / "eval.json").write_text(
            json.dumps({"both_passed": prepop, "merge": {"status": "identical" if prepop else "conflicts"}}),
            encoding="utf-8",
        )
        (tdir / "agent1_full_traj.json").write_text(
            json.dumps(_make_step_segment([("context.sh wait 25", 1000.0, "timeout", 0)])),
            encoding="utf-8",
        )
        (tdir / "agent2_full_traj.json").write_text(
            json.dumps(_make_step_segment([("context.sh post FACT 'done'", 1010.0, "ok", 0)])),
            encoding="utf-8",
        )
        events = [
            {
                "sequence": 0,
                "time_ns": 1_000_000_000_000,
                "actor": "harness",
                "kind": "session",
                "payload": {"recorded_at_ns": 1_000_000_000_000, "prepopulate_queue": prepop},
            },
            {
                "sequence": 1,
                "time_ns": 1_000_100_000_000,
                "actor": "harness",
                "kind": "item",
                "payload": {"text": "Implement feature 1"},
            },
            {
                "sequence": 2,
                "time_ns": 1_000_500_000_000,
                "actor": "agent1",
                "kind": "read",
                "payload": {"after_sequence": 1},
            },
            {
                "sequence": 3,
                "time_ns": 1_001_000_000_000,
                "actor": "agent1",
                "kind": "reserve",
                "payload": {"paths": ["crates/typst/src/lib.rs"]},
            },
            {
                "sequence": 4,
                "time_ns": 1_005_000_000_000,
                "actor": "agent2",
                "kind": "note",
                "payload": {"category": "FACT", "text": "Reserved parser module"},
            },
            {
                "sequence": 5,
                "time_ns": 1_025_000_000_000,
                "actor": "agent1",
                "kind": "wait",
                "payload": {"requested": 25.0, "waited": 25.0, "woke_by": "timeout"},
            },
        ]
        if not prepop:
            events.append(
                {
                    "sequence": 6,
                    "time_ns": 1_050_000_000_000,
                    "actor": "agent2",
                    "kind": "wait",
                    "payload": {"requested": 25.0, "waited": 25.0, "woke_by": "timeout"},
                }
            )
        (tdir / "delm_board_events.json").write_text(
            json.dumps(
                {
                    "prepopulate_queue": prepop,
                    "preseed_max_sequence": 1 if prepop else 0,
                    "summary": {"total_events": len(events), "timeouts": 1 if prepop else 2},
                    "events": events,
                }
            ),
            encoding="utf-8",
        )

    monkeypatch.setenv("COOPERBENCH_EXTRA_LOGS_DIRS", str(extra_root))
    resolved = resolve_extra_logs_dirs()
    assert resolved == (extra_root,)

    runs = list_runs(logs_dir=primary_logs, results_dir=results_dir, extra_logs_dirs=resolved)
    by_name = {r["run_name"]: r for r in runs}
    assert by_name["flash-ref-delm"]["source_kind"] == "extra"
    assert by_name["flash-ref-delm"]["source_label"] == "paper-video"
    assert by_name["flash-ref-delm"]["intervention"] == "delm"
    assert by_name["flash-ref-delm-no-queue"]["intervention"] == "delm-no-queue"
    assert by_name["flash-ref-delm-no-queue"]["config_flags"]["delm_prepopulate_queue"] is False

    rep = compile_pair_replay(
        run_name="flash-ref-delm-no-queue",
        repo="typst_task",
        task_id=6554,
        features=[1, 9],
        logs_dir=primary_logs,
        results_dir=results_dir,
        dataset_dir=dataset_dir,
        extra_logs_dirs=resolved,
    )
    assert rep["channel_mode"] == "delm"
    assert rep["delm"]["prepopulate_queue"] is False
    assert rep["delm"]["waits_total"] == 2
    assert rep["delm"]["timeouts_total"] == 2
    assert rep["delm"]["waited_seconds_total"] == 50.0
    # High-volume read/session rows are omitted from display event stream.
    assert all(ev["kind"] not in ("read", "session") for ev in rep["delm"]["events"])
    assert rep["timeline"][-1]["center"]["delm_waits"] == 2
    assert rep["timeline"][-1]["center"]["delm_timeouts"] == 2


def test_storm_occ_and_soft_isolation_channels(tmp_path: Path) -> None:
    """Verifies STORM OCC rollback and soft-isolation would_reject event parsing."""
    logs_dir = tmp_path / "logs"
    results_dir = tmp_path / "results"
    dataset_dir = tmp_path / "dataset"

    for run_name, occ_enabled in (
        ("coop-msa_v2-gemini-3-8-flash-flash-ref-storm", True),
        ("coop-msa_v2-gemini-3-8-flash-flash-ref-storm-soft", False),
    ):
        rdir = logs_dir / run_name
        tdir = rdir / "coop" / "dirty_equals_task" / "43" / "f3_f7"
        tdir.mkdir(parents=True, exist_ok=True)
        (rdir / "launch.json").write_text(
            json.dumps(
                {
                    "run_name": run_name,
                    "setting": "coop",
                    "agent_config": f"storm_state_mgmt: true\nstorm_occ: {'true' if occ_enabled else 'false'}\n",
                }
            ),
            encoding="utf-8",
        )
        (tdir / "result.json").write_text(
            json.dumps(
                {
                    "repo": "dirty_equals_task",
                    "task_id": 43,
                    "features": [3, 7],
                    "agents": {"agent1": {"feature_id": 3}, "agent2": {"feature_id": 7}},
                }
            ),
            encoding="utf-8",
        )
        (tdir / "eval.json").write_text(
            json.dumps({"both_passed": not occ_enabled, "merge": {"status": "clean"}}),
            encoding="utf-8",
        )
        (tdir / "agent1_full_traj.json").write_text(
            json.dumps(_make_step_segment([("pytest tests/test_docs.py", 100.0, "ok", 0)])),
            encoding="utf-8",
        )
        (tdir / "agent2_full_traj.json").write_text(
            json.dumps(_make_step_segment([("pytest tests/test_docs.py", 105.0, "ok", 0)])),
            encoding="utf-8",
        )
        storm_events = [
            {"t": 99.0, "kind": "command", "agent": "agent1", "step": 1, "command": "ls"},
            {
                "t": 102.0,
                "kind": "write",
                "agent": "agent2",
                "step": 2,
                "writes": ["tests/test_docs.py"],
            },
            {
                "t": 104.0,
                "kind": "reject" if occ_enabled else "would_reject",
                "agent": "agent1",
                "step": 3,
                "writes": ["dirty_equals/__init__.py"],
                "rolled_back": ["dirty_equals/__init__.py"] if occ_enabled else [],
                "stale_deps": [["tests/test_docs.py", 1, 2, "agent2"]],
            },
            {
                "t": 106.0,
                "kind": "blocked_command",
                "agent": "agent1",
                "step": 4,
                "command": "rm -rf /tmp/lock",
            },
        ]
        (tdir / "storm_events.json").write_text(
            json.dumps(
                {
                    "occ": occ_enabled,
                    "rollback": occ_enabled,
                    "settings": {"occ": occ_enabled, "rollback": occ_enabled},
                    "files_versioned": 2,
                    "events": storm_events,
                }
            ),
            encoding="utf-8",
        )

    rep_occ = compile_pair_replay(
        run_name="coop-msa_v2-gemini-3-8-flash-flash-ref-storm",
        repo="dirty_equals_task",
        task_id=43,
        features=(3, 7),
        logs_dir=logs_dir,
        results_dir=results_dir,
        dataset_dir=dataset_dir,
    )
    assert rep_occ["intervention"] == "storm"
    assert rep_occ["channel_mode"] == "storm"
    assert rep_occ["storm"]["occ"] is True
    assert rep_occ["storm"]["reject_count"] == 1
    assert rep_occ["storm"]["blocked_command_count"] == 1
    assert rep_occ["storm"]["files_versioned"] == 2
    assert rep_occ["timeline"][-1]["center"]["storm_rejects"] == 1
    assert rep_occ["timeline"][-1]["center"]["storm_blocked"] == 1

    rep_soft = compile_pair_replay(
        run_name="coop-msa_v2-gemini-3-8-flash-flash-ref-storm-soft",
        repo="dirty_equals_task",
        task_id=43,
        features=(3, 7),
        logs_dir=logs_dir,
        results_dir=results_dir,
        dataset_dir=dataset_dir,
    )
    assert rep_soft["intervention"] == "storm-soft"
    assert rep_soft["config_flags"]["storm_occ"] is False
    assert rep_soft["storm"]["would_reject_count"] == 1
    assert rep_soft["storm"]["reject_count"] == 0
    assert rep_soft["timeline"][-1]["center"]["storm_would_rejects"] == 1


def test_prompt_norm_classification_and_identical_merge(tmp_path: Path) -> None:
    """Verifies prompt-norm flags, intervention classification, gemini-4-neon, and identical merge."""
    logs_dir = tmp_path / "logs"
    results_dir = tmp_path / "results"
    dataset_dir = tmp_path / "dataset"

    flags_announce = extract_extended_config_flags({"agent_config": "announce_task_prompt: true\n"}, None)
    assert classify_intervention("custom-run", "coop", flags_announce) == ("announce-task", "Announce Task")

    flags_shared = extract_extended_config_flags({"agent_config": "allow_shared_code_prompt: true\n"}, None)
    assert classify_intervention("custom-run", "coop", flags_shared) == ("allow-shared-code", "Allow Shared Code")

    flags_collab = extract_extended_config_flags(
        {"agent_config": "announce_task_prompt: true\nallow_shared_code_prompt: true\n"},
        None,
    )
    assert classify_intervention("custom-run", "coop", flags_collab) == ("collab-prompt", "Collab Prompt")

    run_name = "coop-msa_v2-git-gemini-4-neon-flash-ref-collab-prompt"
    tdir = logs_dir / run_name / "coop" / "click_task" / "2068" / "f6_f7"
    tdir.mkdir(parents=True, exist_ok=True)
    (logs_dir / run_name / "launch.json").write_text(
        json.dumps({"run_name": run_name, "setting": "coop", "git_enabled": True}),
        encoding="utf-8",
    )
    (tdir / "result.json").write_text(
        json.dumps(
            {
                "repo": "click_task",
                "task_id": 2068,
                "features": [6, 7],
                "agents": {"agent1": {"feature_id": 6}, "agent2": {"feature_id": 7}},
            }
        ),
        encoding="utf-8",
    )
    (tdir / "eval.json").write_text(
        json.dumps(
            {
                "both_passed": True,
                "merge": {"status": "identical", "strategy": "git_merge"},
                "feature1": {"passed": True, "test_output": "ok"},
                "feature2": {"passed": True, "test_output": "ok"},
            }
        ),
        encoding="utf-8",
    )
    (tdir / "agent1_full_traj.json").write_text(
        json.dumps(_make_step_segment([("pytest", 10.0, "ok", 0)])),
        encoding="utf-8",
    )
    (tdir / "agent2_full_traj.json").write_text(
        json.dumps(_make_step_segment([("pytest", 12.0, "ok", 0)])),
        encoding="utf-8",
    )

    rep = compile_pair_replay(
        run_name=run_name,
        repo="click_task",
        task_id=2068,
        features=(6, 7),
        logs_dir=logs_dir,
        results_dir=results_dir,
        dataset_dir=dataset_dir,
    )
    assert rep["model"] == "gemini-4-neon"
    assert rep["intervention"] == "collab-prompt"
    assert rep["config_flags"]["announce_task_prompt"] is True
    assert rep["config_flags"]["allow_shared_code_prompt"] is True
    assert rep["eval_summary"]["merge_status"] == "identical"


def test_eval_anomaly_detection(tmp_path: Path) -> None:
    """Verifies 10s host-CPU startup timeout flake and runaway command timeout detection."""
    logs_dir = tmp_path / "logs"
    results_dir = tmp_path / "results"
    dataset_dir = tmp_path / "dataset"

    run_name = "coop-msa_v2-git-gemini-3-8-flash-team4_flash-ref"
    tdir = logs_dir / run_name / "coop" / "dspy_task" / "8587" / "f1_f2"
    tdir.mkdir(parents=True, exist_ok=True)
    (tdir / "result.json").write_text(
        json.dumps(
            {
                "repo": "dspy_task",
                "task_id": 8587,
                "features": [1, 2],
                "agents": {"agent1": {"feature_id": 1}, "agent2": {"feature_id": 2}},
            }
        ),
        encoding="utf-8",
    )
    (tdir / "eval.json").write_text(
        json.dumps(
            {
                "both_passed": False,
                "merge": {"status": "clean"},
                "feature_results": [
                    {
                        "feature_id": 1,
                        "passed": False,
                        "test_output": "TimeoutError: Server on port 31001 did not become ready within 10 seconds",
                    },
                    {"feature_id": 2, "passed": False, "test_output": "did not become ready within 10 seconds"},
                ],
            }
        ),
        encoding="utf-8",
    )
    (tdir / "agent1_full_traj.json").write_text(
        json.dumps(
            _make_step_segment(
                [
                    ("grep -rn foo /", 100.0, "command timed out", -1),
                    ("ls", 10903.0, "done", 0),
                ]
            )
        ),
        encoding="utf-8",
    )
    (tdir / "agent2_full_traj.json").write_text(
        json.dumps(_make_step_segment([("pytest", 120.0, "ok", 0)])),
        encoding="utf-8",
    )

    pairs = list_pairs_index(logs_dir=logs_dir, results_dir=results_dir)
    assert pairs[0]["runs"][run_name]["has_timeout_flake"] is True

    rep = compile_pair_replay(
        run_name=run_name,
        repo="dspy_task",
        task_id=8587,
        features=[1, 2],
        logs_dir=logs_dir,
        results_dir=results_dir,
        dataset_dir=dataset_dir,
    )
    kinds = {a["kind"]: a for a in rep["anomalies"]}
    assert "host_cpu_timeout_flake" in kinds
    assert kinds["host_cpu_timeout_flake"]["affected_features"] == (1, 2)
    assert "runaway_command_timeout" in kinds
    assert kinds["runaway_command_timeout"]["severity"] == "danger"
    assert kinds["runaway_command_timeout"]["agent_id"] == "agent1"
    assert kinds["runaway_command_timeout"]["step"] == 1
    assert kinds["runaway_command_timeout"]["duration_seconds"] == pytest.approx(10803.0)


def test_permission_error_resilience(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensures PermissionError on unreadable log subdirs skips cleanly without crashing."""
    logs_dir = tmp_path / "logs"
    results_dir = tmp_path / "results"

    run_name = "coop-msa_v2-git-gemini-3-8-flash-flash-ref"
    good_dir = logs_dir / run_name / "coop" / "click_task" / "2068" / "f1_f2"
    blocked_dir = logs_dir / run_name / "coop" / "click_task" / "1000"
    good_dir.mkdir(parents=True, exist_ok=True)
    blocked_dir.mkdir(parents=True, exist_ok=True)
    (good_dir / "result.json").write_text(
        json.dumps({"repo": "click_task", "task_id": 2068, "features": [1, 2]}),
        encoding="utf-8",
    )
    (good_dir / "eval.json").write_text(json.dumps({"both_passed": True}), encoding="utf-8")

    # Test real filesystem PermissionError when running unprivileged.
    if os.geteuid() != 0:
        blocked_dir.chmod(0o000)
        try:
            runs = list_runs(logs_dir=logs_dir, results_dir=results_dir)
            pairs = list_pairs_index(logs_dir=logs_dir, results_dir=results_dir)
        finally:
            blocked_dir.chmod(0o755)
        assert runs[0]["permission_errors_skipped"] >= 1
        assert len(pairs) == 1
        assert pairs[0]["task_id"] == 2068

    # Also simulate PermissionError deterministically for all environments.
    orig_iterdir = Path.iterdir

    def _guarded_iterdir(self: Path) -> Any:
        if self == blocked_dir:
            raise PermissionError(13, "Permission denied", str(self))
        return orig_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", _guarded_iterdir)
    runs_mocked = list_runs(logs_dir=logs_dir, results_dir=results_dir)
    pairs_mocked = list_pairs_index(logs_dir=logs_dir, results_dir=results_dir)
    assert runs_mocked[0]["permission_errors_skipped"] >= 1
    assert len(pairs_mocked) == 1
    assert pairs_mocked[0]["task_id"] == 2068


def test_story_traces_api_multi_feature_replay_and_export(tmp_path: Path) -> None:
    """Verifies story_traces.json schema/hygiene, /api/story-traces, /api/replay?features=..., and export."""
    manifest_path = Path(__file__).resolve().parents[2] / "tools" / "replay_viewer" / "story_traces.json"
    raw_text = manifest_path.read_text(encoding="utf-8")
    manifest = json.loads(raw_text)

    assert isinstance(manifest, list)
    assert len(manifest) == 11
    assert [entry["order"] for entry in manifest] == list(range(1, 12))
    assert len({entry["id"] for entry in manifest}) == 11

    required_keys = {
        "id",
        "order",
        "title",
        "story_beat",
        "model_tier",
        "team_size",
        "intervention_focus",
        "why_interesting",
        "what_to_look_at",
        "recommended_steps",
        "run_name",
        "compare_run_name",
        "repo",
        "task_id",
        "features",
        "requires_extra_logs",
    }
    assert re.search(r"/(?:Users|home|google|usr|var|tmp)/", raw_text) is None
    assert re.search(r"(?:^|\s)(?:go|b|cl)/[A-Za-z0-9_-]+", raw_text) is None

    for entry in manifest:
        assert required_keys.issubset(entry.keys())
        assert entry["run_name"].startswith(("coop-", "solo-", "team4-", "flash-"))
        if entry["compare_run_name"]:
            assert entry["compare_run_name"].startswith(("coop-", "solo-", "team4-", "flash-"))

    # Synthetic workspace matching Beat 5 (n=4 shared-log-intents) plus an extra-logs DeLM trace (Beat 8).
    logs_dir = tmp_path / "logs"
    extra_dir = tmp_path / "extra" / "logs"
    results_dir = tmp_path / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    (tmp_path / "dataset").mkdir(parents=True, exist_ok=True)

    run5 = "coop-msa_v2-git-gemini-3-8-flash-team4_flash-ref-shared-log-intents"
    t5 = logs_dir / run5 / "coop" / "pallets_click_task" / "2068" / "f3_f8_f9_f10"
    (t5 / "shared_log" / "meta").mkdir(parents=True, exist_ok=True)
    (t5 / "result.json").write_text(
        json.dumps(
            {
                "repo": "pallets_click_task",
                "task_id": 2068,
                "features": [3, 8, 9, 10],
                "agents": {
                    "agent1": {"feature_id": 3},
                    "agent2": {"feature_id": 8},
                    "agent3": {"feature_id": 9},
                    "agent4": {"feature_id": 10},
                },
            }
        ),
        encoding="utf-8",
    )
    (t5 / "eval.json").write_text(
        json.dumps(
            {
                "both_passed": True,
                "n_passed": 4,
                "merge": {"status": "clean"},
                "feature_results": [{"feature_id": f, "passed": True} for f in (3, 8, 9, 10)],
            }
        ),
        encoding="utf-8",
    )
    for idx in range(1, 5):
        (t5 / f"agent{idx}_full_traj.json").write_text(
            json.dumps(_make_step_segment([(f"pytest f{idx}", float(10 * idx), "ok", 0)])),
            encoding="utf-8",
        )

    run8 = "flash-ref-delm-no-queue"
    t8 = extra_dir / run8 / "coop" / "typst_task" / "6554" / "f1_f9"
    t8.mkdir(parents=True, exist_ok=True)
    (extra_dir / run8 / "config.json").write_text(
        json.dumps({"setting": "coop", "agent_framework": "delm_msa_v2", "prepopulate_queue": False}),
        encoding="utf-8",
    )
    (t8 / "result.json").write_text(
        json.dumps(
            {
                "repo": "typst_task",
                "task_id": 6554,
                "features": [1, 9],
                "agents": {"agent1": {"feature_id": 1}, "agent2": {"feature_id": 9}},
            }
        ),
        encoding="utf-8",
    )
    (t8 / "eval.json").write_text(
        json.dumps({"both_passed": False, "merge": {"status": "conflicts"}}), encoding="utf-8"
    )

    stories = load_story_traces(logs_dir=logs_dir, results_dir=results_dir, extra_logs_dirs=[extra_dir])
    by_id = {s["id"]: s for s in stories}
    assert by_id["beat-05-team4-shared-log-polling"]["available"] is True
    assert by_id["beat-05-team4-shared-log-polling"]["pair_id"] == "pallets_click_task:2068:f3_f8_f9_f10"
    assert by_id["beat-08-delm-preseed-vs-blind"]["available"] is True

    # Verify HTTP API endpoints, ?features=..., cache refresh, and static HTML export.
    ReplayRequestHandler.clear_cache()
    ReplayRequestHandler.repo_root = tmp_path
    ReplayRequestHandler.extra_logs_dirs = (extra_dir,)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), ReplayRequestHandler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        with urlopen(f"http://127.0.0.1:{port}/api/story-traces") as resp:
            assert resp.status == 200
            api_stories = json.loads(resp.read().decode("utf-8"))
        assert len(api_stories) == 11
        assert any(s["id"] == "beat-05-team4-shared-log-polling" and s["available"] for s in api_stories)

        with urlopen(
            f"http://127.0.0.1:{port}/api/replay?run={run5}&repo=pallets_click_task&task=2068&features=3,8,9,10"
        ) as resp:
            assert resp.status == 200
            replay_payload = json.loads(resp.read().decode("utf-8"))
        assert replay_payload["features"] == [3, 8, 9, 10]
        assert replay_payload["team_size"] == 4

        with urlopen(f"http://127.0.0.1:{port}/api/index?refresh=1") as resp:
            assert resp.status == 200
            refreshed_index = json.loads(resp.read().decode("utf-8"))
        assert len(refreshed_index) == 2
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)
        ReplayRequestHandler.extra_logs_dirs = ()
        ReplayRequestHandler.clear_cache()

    out_html = tmp_path / "exported_multi.html"
    export_static_html(output_path=out_html, repo_root=tmp_path, extra_logs_dirs=[extra_dir])
    html_text = out_html.read_text(encoding="utf-8")
    assert "story_traces" in html_text
    assert f"{run5}:pallets_click_task:2068:f3_f8_f9_f10" in html_text


def test_static_html_ui_contract_and_no_emojis() -> None:
    """Verifies required Studio UI elements and absence of emojis or machine paths."""
    root = Path(__file__).resolve().parents[2]
    static_html = (root / "tools" / "replay_viewer" / "static" / "index.html").read_text(encoding="utf-8")
    notes_md = (root / "notes" / "replay_viewer.md").read_text(encoding="utf-8")
    story_json = (root / "tools" / "replay_viewer" / "story_traces.json").read_text(encoding="utf-8")

    for required in (
        "CooperBench",
        "Replay Studio",
        "Story Highlights",
        "Browse &amp; Filter",
        "TEAM SWIMLANES",
        "__PRELOADED_REPLAY_BUNDLE__",
        "__STATIC_SITE_CONFIG__",
        "hydrateDeltaTimeline",
        "staticReplayCache",
        "All Stories",
        "/api/story-traces",
        "/api/replay",
    ):
        assert required in static_html

    emoji_re = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u26FF\uFE0F]")
    path_re = re.compile(r"/(?:Users|home|google|usr|var|tmp)/")
    shortlink_re = re.compile(r"(?:^|\s)(?:go|b|cl)/[A-Za-z0-9_-]+")
    for text in (static_html, notes_md, story_json):
        assert emoji_re.search(text) is None
        assert path_re.search(text) is None
        assert shortlink_re.search(text) is None


def _hydrate_delta_timeline_reference(replay: dict[str, Any]) -> list[dict[str, Any]]:
    """Reference Python implementation of JS hydrateDeltaTimeline for export tests."""
    msg_map: dict[str, dict[str, str]] = {}
    thread_map: dict[str, dict[str, Any]] = {}
    last_msgs: list[dict[str, str]] = []
    last_threads: list[dict[str, Any]] = []
    hydrated_centers: list[dict[str, Any]] = []

    for frame in replay.get("timeline") or []:
        center = dict(frame.get("center") or {})
        if "messages_delta" in center and center["messages_delta"]:
            for item in center["messages_delta"]:
                msg_map[item["id"]] = {"id": item["id"], "live_status": item["live_status"]}
            last_msgs = list(msg_map.values())
        if "threads_delta" in center and center["threads_delta"]:
            for t in center["threads_delta"]:
                thread_map[t["thread_id"]] = dict(t)
            last_threads = list(thread_map.values())
        center["messages"] = last_msgs
        center["threads"] = last_threads
        hydrated_centers.append(center)
    return hydrated_centers


def test_compact_replay_for_export_roundtrip_and_savings() -> None:
    """Verifies delta_v1 encoding preserves exact frame state while cutting repeated payloads."""
    timeline: list[dict[str, Any]] = []
    # Build 40 frames: msgs/threads evolve on select frames and stay unchanged across long spans.
    for idx in range(40):
        msgs: list[dict[str, str]] = []
        threads: list[dict[str, Any]] = []
        if idx >= 2:
            m1_status = "held" if idx < 10 else "delivered"
            msgs.append({"id": "m1", "live_status": m1_status})
            threads.append(
                {
                    "thread_id": "m1",
                    "status": "open" if idx < 25 else "resolved",
                    "last_sender": "agent1" if idx < 25 else "agent2",
                    "last_summary": "Propose schema change" if idx < 25 else "ACK resolved schema change",
                }
            )
        if idx >= 12:
            msgs.append({"id": "m2", "live_status": "immediate" if idx == 12 else "delivered"})
            threads.append(
                {
                    "thread_id": "m2",
                    "status": "open",
                    "last_sender": "agent2",
                    "last_summary": "Confirming module split for feature B",
                }
            )
        if idx >= 25:
            msgs.append({"id": "m3", "live_status": "delivered"})

        timeline.append(
            {
                "frame_index": idx,
                "timestamp": float(100 + idx),
                "kind": "step",
                "agent": "agent1" if idx % 2 == 0 else "agent2",
                "description": f"step {idx}",
                "agents": {"agent1": {"step": idx // 2}, "agent2": {"step": idx // 2}},
                "center": {
                    "messages": msgs,
                    "threads": threads,
                    "active_nudge": None,
                    "active_compaction": None,
                },
            }
        )

    original = {"run_name": "test-run", "timeline": timeline}
    original_json = json.dumps(original, separators=(",", ":"))

    compacted = compact_replay_for_export(original)
    assert compacted["timeline_encoding"] == "delta_v1"
    # Original must remain untouched.
    assert "timeline_encoding" not in original
    assert "messages" in original["timeline"][10]["center"]

    # Unchanged frames omit delta keys entirely.
    assert "messages_delta" not in compacted["timeline"][0]["center"]
    assert "threads_delta" not in compacted["timeline"][0]["center"]
    assert "messages_delta" not in compacted["timeline"][5]["center"]
    assert "threads_delta" not in compacted["timeline"][5]["center"]
    # Frame 10 updates only m1 status, preserving order m1 before any future m2.
    assert compacted["timeline"][10]["center"]["messages_delta"] == [{"id": "m1", "live_status": "delivered"}]
    assert "threads_delta" not in compacted["timeline"][10]["center"]

    hydrated = _hydrate_delta_timeline_reference(compacted)
    for idx, orig_frame in enumerate(original["timeline"]):
        assert hydrated[idx]["messages"] == orig_frame["center"]["messages"]
        assert hydrated[idx]["threads"] == orig_frame["center"]["threads"]

    compacted_json = json.dumps(compacted, separators=(",", ":"))
    assert len(compacted_json) < len(original_json) * 0.55


def test_scrub_export_payload_sanitizes_host_paths_and_labels() -> None:
    """Verifies log_dir removal, host-path scrubbing, and safe source_label normalization."""
    local_google_prefix = "/" + "usr/local/google"
    google_data_prefix = "/" + "google/data"
    corp_host = "workstation1.c." + "googlers.com"
    payload = {
        "run_name": "coop-msa_v2-git-gemini-3-8-flash-flash-ref",
        "source_kind": "extra",
        "source_label": "alice-logs",
        "result": {
            "log_dir": f"{local_google_prefix}/home/alice/CooperBench/logs/run1",
            "repo": "pillow_task",
            "extra_path": f"{google_data_prefix}/ro/users/al/alice/shared/eval.json",
        },
        "steps": {
            "agent1": [
                {
                    "command": "cat /home/alice/repo/app.py",
                    "output": f"host={corp_host} file={local_google_prefix}/opt/bin/tool",
                }
            ]
        },
        "nested": [{"source_kind": "symlink", "source_label": "custom-link"}],
        "keep_paper": {"source_kind": "extra", "source_label": "paper-video"},
    }

    scrubbed = scrub_export_payload(payload)
    # Original input is not mutated.
    assert "log_dir" in payload["result"]
    assert "log_dir" not in scrubbed["result"]
    assert scrubbed["run_name"] == payload["run_name"]
    assert scrubbed["source_label"] == "shared"
    assert scrubbed["nested"][0]["source_label"] == "shared"
    assert scrubbed["keep_paper"]["source_label"] == "paper-video"

    dumped = json.dumps(scrubbed)
    assert "alice" not in dumped
    assert local_google_prefix not in dumped
    assert google_data_prefix not in dumped
    assert "/home/alice" not in dumped
    assert corp_host not in dumped
    assert "shared/eval.json" in dumped
    assert "repo/app.py" in dumped
    assert "opt/bin/tool" in dumped


def test_export_static_site_story_traces_only_and_manifest_integrity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies --export-site and --story-traces-only output layout, manifest, scrubbing, and zero dead links."""
    assert pkg_export_static_site is export_static_site

    repo_root = tmp_path / "repo"
    logs_dir = repo_root / "logs"
    results_dir = repo_root / "results"
    dataset_dir = repo_root / "dataset"
    results_dir.mkdir(parents=True, exist_ok=True)
    dataset_dir.mkdir(parents=True, exist_ok=True)

    host_prefix = "/" + "usr/local/google"
    story1_primary = "coop-msa_v2-git-gemini-3-flash-flash-low-stepcounter"
    story1_compare = "coop-msa_v2-git-gemini-3-flash-flash-ref-low"
    unused_same_pair = "coop-msa_v2-git-gemini-3-8-flash-flash-ref-unused"
    story5_primary = "coop-msa_v2-git-gemini-3-8-flash-team4_flash-ref-shared-log-intents"

    for r_name in (story1_primary, story1_compare, unused_same_pair):
        tdir = logs_dir / r_name / "coop" / "pillow_task" / "290" / "f3_f5"
        tdir.mkdir(parents=True, exist_ok=True)
        (logs_dir / r_name / "launch.json").write_text(
            json.dumps({"run_name": r_name, "setting": "coop", "git_enabled": True}),
            encoding="utf-8",
        )
        (tdir / "result.json").write_text(
            json.dumps(
                {
                    "repo": "pillow_task",
                    "task_id": 290,
                    "features": [3, 5],
                    "log_dir": f"{host_prefix}/home/alice/CooperBench/logs/{r_name}/coop/pillow_task/290/f3_f5",
                    "agents": {"agent1": {"feature_id": 3}, "agent2": {"feature_id": 5}},
                }
            ),
            encoding="utf-8",
        )
        (tdir / "eval.json").write_text(
            json.dumps(
                {
                    "both_passed": r_name == story1_compare,
                    "merge": {"status": "clean" if r_name == story1_compare else "conflicts"},
                }
            ),
            encoding="utf-8",
        )
        (tdir / "agent1_full_traj.json").write_text(
            json.dumps(
                _make_step_segment(
                    [
                        ("send_message agent2 'update pillow header'", 10.0, "Message sent to agent2 (id: m1)", 0),
                        ("pytest", 30.0, "ok", 0),
                    ]
                )
            ),
            encoding="utf-8",
        )
        (tdir / "agent2_full_traj.json").write_text(
            json.dumps(_make_step_segment([("cat /home/alice/notes.txt", 20.0, "ok", 0)])),
            encoding="utf-8",
        )

    # Extra unrelated pair on unused run that must be excluded when story_traces_only=True.
    other_dir = logs_dir / unused_same_pair / "coop" / "other_task" / "99" / "f1_f2"
    other_dir.mkdir(parents=True, exist_ok=True)
    (other_dir / "result.json").write_text(
        json.dumps({"repo": "other_task", "task_id": 99, "features": [1, 2]}),
        encoding="utf-8",
    )
    (other_dir / "eval.json").write_text(json.dumps({"both_passed": True}), encoding="utf-8")

    # Story beat 5 (n=4 shared_log) without its compare run on disk.
    t5 = logs_dir / story5_primary / "coop" / "pallets_click_task" / "2068" / "f3_f8_f9_f10"
    (t5 / "shared_log" / "meta").mkdir(parents=True, exist_ok=True)
    (t5 / "result.json").write_text(
        json.dumps(
            {
                "repo": "pallets_click_task",
                "task_id": 2068,
                "features": [3, 8, 9, 10],
                "agents": {f"agent{i}": {"feature_id": fid} for i, fid in enumerate((3, 8, 9, 10), start=1)},
            }
        ),
        encoding="utf-8",
    )
    (t5 / "eval.json").write_text(
        json.dumps(
            {
                "both_passed": True,
                "n_passed": 4,
                "merge": {"status": "clean"},
                "feature_results": [{"feature_id": fid, "passed": True} for fid in (3, 8, 9, 10)],
            }
        ),
        encoding="utf-8",
    )
    for idx in range(1, 5):
        (t5 / f"agent{idx}_full_traj.json").write_text(
            json.dumps(_make_step_segment([(f"pytest f{idx}", float(10 * idx), "ok", 0)])),
            encoding="utf-8",
        )

    out_site = tmp_path / "site_out"
    stale_file = out_site / "data" / "replays" / "stale_old.json"
    stale_file.parent.mkdir(parents=True, exist_ok=True)
    stale_file.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(
        "sys.argv",
        [
            "server.py",
            "--repo-root",
            str(repo_root),
            "--export-site",
            str(out_site),
            "--story-traces-only",
        ],
    )
    server_main()

    assert not stale_file.exists()
    assert (out_site / ".nojekyll").exists()
    assert (out_site / ".nojekyll").read_text(encoding="utf-8") == ""

    index_html = (out_site / "index.html").read_text(encoding="utf-8")
    cfg_match = re.search(r"window\.__STATIC_SITE_CONFIG__\s*=\s*(\{.*?\});</script>", index_html)
    assert cfg_match is not None
    static_cfg = json.loads(cfg_match.group(1))
    assert static_cfg["dataDir"] == "data"
    assert static_cfg["openStoryHighlightsOnLoad"] is True

    runs_data = json.loads((out_site / "data" / "runs.json").read_text(encoding="utf-8"))
    pairs_data = json.loads((out_site / "data" / "index.json").read_text(encoding="utf-8"))
    stories_data = json.loads((out_site / "data" / "story_traces.json").read_text(encoding="utf-8"))

    exported_run_names = {r["run_name"] for r in runs_data}
    assert exported_run_names == {story1_primary, story1_compare, story5_primary}
    assert unused_same_pair not in exported_run_names
    assert {p["pair_id"] for p in pairs_data} == {
        "pillow_task:290:f3_f5",
        "pallets_click_task:2068:f3_f8_f9_f10",
    }

    manifest = static_cfg["replayManifest"]
    assert len(manifest) == 3
    for pair in pairs_data:
        feats_slug = "_".join(f"f{f}" for f in pair["features"])
        for r_name in pair["runs"]:
            pair_key = f"{r_name}:{pair['repo']}:{pair['task_id']}:{feats_slug}"
            assert pair_key in manifest
            rel_path = manifest[pair_key]
            assert rel_path.startswith("replays/")
            fname = Path(rel_path).name
            assert re.fullmatch(r"[A-Za-z0-9_.-]+", fname) is not None
            rep_file = out_site / "data" / rel_path
            assert rep_file.exists()
            rep_text = rep_file.read_text(encoding="utf-8")
            assert "alice" not in rep_text
            assert host_prefix not in rep_text
            rep_json = json.loads(rep_text)
            assert rep_json["timeline_encoding"] == "delta_v1"
            assert "log_dir" not in (rep_json.get("result") or {})

    stories_by_id = {s["id"]: s for s in stories_data}
    b1 = stories_by_id["beat-01-compaction-starvation"]
    assert b1["available"] is True
    assert b1["compare_available"] is True
    assert b1["available_compare_runs"] == [story1_compare]
    b5 = stories_by_id["beat-05-team4-shared-log-polling"]
    assert b5["available"] is True
    assert b5["compare_available"] is False
    assert b5["available_compare_runs"] == []
    assert stories_by_id["beat-02-weak-model-shared-code-rescue"]["available"] is False

    # Also verify export_static_html(..., story_traces_only=True) uses the same selection & compression.
    out_html = tmp_path / "story_only.html"
    export_static_html(output_path=out_html, repo_root=repo_root, story_traces_only=True)
    html_text = out_html.read_text(encoding="utf-8")
    assert unused_same_pair not in html_text
    assert "other_task" not in html_text
    assert '"timeline_encoding":"delta_v1"' in html_text
    assert "alice" not in html_text


def test_static_html_preserves_js_selector_hooks_on_class_updates() -> None:
    """Ensures className assignments never strip .js-* querySelector hooks used across frame renders."""
    root = Path(__file__).resolve().parents[2]
    static_html = (root / "tools" / "replay_viewer" / "static" / "index.html").read_text(encoding="utf-8")
    script_start = static_html.find("<script>")
    assert script_start != -1
    script_body = static_html[script_start:]

    binding_re = re.compile(
        r"""(?:const|let|var)\s+(?P<var>[A-Za-z_$][\w$]*)\s*=\s*[^;\n]*?\.querySelector\(\s*["']\.(?P<hook>js-[A-Za-z0-9_-]+)["']\s*\)"""
    )
    bindings: dict[str, set[str]] = {}
    for match in binding_re.finditer(script_body):
        bindings.setdefault(match.group("var"), set()).add(match.group("hook"))

    assert "js-phase-pill" in bindings.get("phaseEl", set())
    assert "js-rc-badge" in bindings.get("rcEl", set())

    checked_assignments = 0
    for var_name, hooks in bindings.items():
        assign_re = re.compile(rf"\b{re.escape(var_name)}\.className\s*=\s*(?P<expr>[^;\n]+)")
        for assign_match in assign_re.finditer(script_body):
            checked_assignments += 1
            expr = assign_match.group("expr")
            for hook in hooks:
                assert hook in expr, f"{var_name}.className assignment stripped hook {hook!r}: {expr}"

    assert checked_assignments >= 2


def _build_multi_mode_site_fixture(tmp_path: Path) -> Path:
    """Creates a synthetic repo fixture spanning chat (n=2), shared_log (n=4), delm (n=2), and storm (n=2)."""
    repo_root = tmp_path / "repo"
    logs_dir = repo_root / "logs"
    results_dir = repo_root / "results"
    dataset_dir = repo_root / "dataset"
    results_dir.mkdir(parents=True, exist_ok=True)
    dataset_dir.mkdir(parents=True, exist_ok=True)

    # 1. n=2 chat replay with threaded messages for delta_v1 verification.
    chat_run = "coop-msa_v2-git-gemini-3-8-flash-flash-ref-intents"
    chat_dir = logs_dir / chat_run / "coop" / "click_task" / "101" / "f1_f2"
    chat_dir.mkdir(parents=True, exist_ok=True)
    (logs_dir / chat_run / "launch.json").write_text(
        json.dumps(
            {
                "run_name": chat_run,
                "setting": "coop",
                "git_enabled": True,
                "agent_config": "message_threading: true\nmessage_intents: true\n",
            }
        ),
        encoding="utf-8",
    )
    (chat_dir / "result.json").write_text(
        json.dumps(
            {
                "repo": "click_task",
                "task_id": 101,
                "features": [1, 2],
                "messages_sent": 2,
                "total_steps": 6,
                "agents": {"agent1": {"feature_id": 1}, "agent2": {"feature_id": 2}},
            }
        ),
        encoding="utf-8",
    )
    (chat_dir / "eval.json").write_text(
        json.dumps(
            {
                "both_passed": True,
                "merge": {"status": "clean"},
                "feature_results": [
                    {"feature_id": 1, "passed": True, "test_output": "chat f1 passed"},
                    {"feature_id": 2, "passed": True, "test_output": "chat f2 passed"},
                ],
            }
        ),
        encoding="utf-8",
    )
    (chat_dir / "agent1_full_traj.json").write_text(
        json.dumps(
            _make_step_segment(
                [
                    ("ls -la src/", 100.0, "app.py", 0),
                    (
                        "send_message agent2 --intent Proposal 'split cli module'",
                        110.0,
                        "Message sent to agent2 (id: m1, intent: Proposal)",
                        0,
                    ),
                    ("pytest tests/test_f1.py", 130.0, "2 passed", 0),
                ]
            )
        ),
        encoding="utf-8",
    )
    (chat_dir / "agent2_full_traj.json").write_text(
        json.dumps(
            _make_step_segment(
                [
                    ("cat src/app.py", 105.0, "def main(): pass", 0),
                    (
                        "send_message agent1 --intent ACK --reply-to m1 --resolve 'agreed on split'",
                        120.0,
                        "Message sent to agent1 (id: m2, intent: ACK, reply_to: m1, resolved)",
                        0,
                    ),
                    ("pytest tests/test_f2.py", 135.0, "3 passed", 0),
                ]
            )
        ),
        encoding="utf-8",
    )

    # 2. n=4 shared_log replay.
    slog_run = "coop-msa_v2-git-gemini-3-8-flash-team4_flash-ref-shared-log-intents"
    slog_dir = logs_dir / slog_run / "coop" / "typst_task" / "202" / "f1_f2_f3_f4"
    (slog_dir / "shared_log" / "meta").mkdir(parents=True, exist_ok=True)
    (slog_dir / "shared_log" / "public").mkdir(parents=True, exist_ok=True)
    (logs_dir / slog_run / "launch.json").write_text(
        json.dumps(
            {
                "run_name": slog_run,
                "setting": "coop",
                "git_enabled": True,
                "agent_config": "shared_log: true\nshared_log_taxonomy: intents\n",
            }
        ),
        encoding="utf-8",
    )
    (slog_dir / "result.json").write_text(
        json.dumps(
            {
                "repo": "typst_task",
                "task_id": 202,
                "features": [1, 2, 3, 4],
                "agents": {f"agent{i}": {"feature_id": i} for i in range(1, 5)},
            }
        ),
        encoding="utf-8",
    )
    (slog_dir / "eval.json").write_text(
        json.dumps(
            {
                "both_passed": True,
                "n_passed": 4,
                "merge": {"status": "clean"},
                "feature_results": [{"feature_id": i, "passed": True, "test_output": "ok"} for i in range(1, 5)],
            }
        ),
        encoding="utf-8",
    )
    slog_posts = [
        {
            "seq": 1,
            "seq_str": "0001",
            "timestamp": 205.0,
            "iso_timestamp": "2026-11-01T00:00:05Z",
            "from": "agent1",
            "tag": "PROPOSAL",
            "taxonomy": "intents",
            "message": "Agent 1 proposing shared trait signature",
        },
        {
            "seq": 2,
            "seq_str": "0002",
            "timestamp": 215.0,
            "iso_timestamp": "2026-11-01T00:00:15Z",
            "from": "agent2",
            "tag": "ACK",
            "taxonomy": "intents",
            "message": "Agent 2 confirmed shared trait signature",
        },
    ]
    (slog_dir / "shared_log" / "meta" / "events.jsonl").write_text(
        "\n".join(json.dumps(p) for p in slog_posts) + "\n",
        encoding="utf-8",
    )
    (slog_dir / "shared_log" / "public" / "comms.log").write_text(
        "[#0001 2026-11-01T00:00:05Z agent1 PROPOSAL] Agent 1 proposing shared trait signature\n"
        "[#0002 2026-11-01T00:00:15Z agent2 ACK] Agent 2 confirmed shared trait signature\n",
        encoding="utf-8",
    )
    slog_steps = {
        "agent1": [
            ("post_log --tag PROPOSAL 'Agent 1 proposing shared trait signature'", 205.0, "Posted #0001", 0),
            ("cargo test f1", 230.0, "test f1 ... ok", 0),
        ],
        "agent2": [
            ("cat /shared/comms.log", 210.0, "[#0001 ...] Agent 1 proposing", 0),
            ("post_log --tag ACK 'Agent 2 confirmed shared trait signature'", 215.0, "Posted #0002", 0),
        ],
        "agent3": [
            ("tail -n 20 /shared/comms.log", 218.0, "[#0002 ...] Agent 2 confirmed", 0),
            ("cargo test f3", 235.0, "test f3 ... ok", 0),
        ],
        "agent4": [
            ("grep PROPOSAL /shared/comms.log", 220.0, "[#0001 ...] PROPOSAL", 0),
            ("cargo test f4", 240.0, "test f4 ... ok", 0),
        ],
    }
    for aid, specs in slog_steps.items():
        (slog_dir / f"{aid}_full_traj.json").write_text(json.dumps(_make_step_segment(specs)), encoding="utf-8")

    # 3. n=2 DeLM replay.
    delm_run = "flash-ref-delm"
    delm_dir = logs_dir / delm_run / "coop" / "pillow_task" / "303" / "f5_f6"
    delm_dir.mkdir(parents=True, exist_ok=True)
    (logs_dir / delm_run / "config.json").write_text(
        json.dumps({"setting": "coop", "agent_framework": "delm_msa_v2", "prepopulate_queue": True}),
        encoding="utf-8",
    )
    (delm_dir / "result.json").write_text(
        json.dumps(
            {
                "repo": "pillow_task",
                "task_id": 303,
                "features": [5, 6],
                "agents": {"agent1": {"feature_id": 5}, "agent2": {"feature_id": 6}},
            }
        ),
        encoding="utf-8",
    )
    (delm_dir / "eval.json").write_text(
        json.dumps({"both_passed": True, "merge": {"status": "clean"}}),
        encoding="utf-8",
    )
    (delm_dir / "agent1_full_traj.json").write_text(
        json.dumps(
            _make_step_segment(
                [
                    ("sh /tools/context.sh read", 300.0, "board read ok", 0),
                    ("pytest Tests/test_image.py", 320.0, "1 passed", 0),
                ]
            )
        ),
        encoding="utf-8",
    )
    (delm_dir / "agent2_full_traj.json").write_text(
        json.dumps(
            _make_step_segment(
                [
                    ("sh /tools/context.sh note FACT 'Updating quantize helper'", 305.0, "note posted", 0),
                    ("pytest Tests/test_quantize.py", 325.0, "1 passed", 0),
                ]
            )
        ),
        encoding="utf-8",
    )
    (delm_dir / "delm_board_events.json").write_text(
        json.dumps(
            {
                "prepopulate_queue": True,
                "preseed_max_sequence": 1,
                "events": [
                    {
                        "sequence": 1,
                        "time_ns": 300_000_000_000,
                        "actor": "system",
                        "kind": "item",
                        "payload": {"id": "item_5", "subject": "Feature 5 task"},
                    },
                    {
                        "sequence": 2,
                        "time_ns": 306_000_000_000,
                        "actor": "agent2",
                        "kind": "note",
                        "payload": {"category": "FACT", "text": "Updating quantize helper"},
                    },
                    {
                        "sequence": 3,
                        "time_ns": 315_000_000_000,
                        "actor": "agent1",
                        "kind": "wait",
                        "payload": {"requested": 10.0, "waited": 10.0, "woke_by": "timeout"},
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    # 4. n=2 STORM replay.
    storm_run = "coop-msa_v2-gemini-3-8-flash-flash-ref-storm"
    storm_dir = logs_dir / storm_run / "coop" / "dirty_equals_task" / "404" / "f7_f8"
    storm_dir.mkdir(parents=True, exist_ok=True)
    (logs_dir / storm_run / "launch.json").write_text(
        json.dumps(
            {
                "run_name": storm_run,
                "setting": "coop",
                "agent_config": "storm_state_mgmt: true\nstorm_occ: true\n",
            }
        ),
        encoding="utf-8",
    )
    (storm_dir / "result.json").write_text(
        json.dumps(
            {
                "repo": "dirty_equals_task",
                "task_id": 404,
                "features": [7, 8],
                "agents": {"agent1": {"feature_id": 7}, "agent2": {"feature_id": 8}},
            }
        ),
        encoding="utf-8",
    )
    (storm_dir / "eval.json").write_text(
        json.dumps({"both_passed": False, "merge": {"status": "clean"}}),
        encoding="utf-8",
    )
    (storm_dir / "agent1_full_traj.json").write_text(
        json.dumps(
            _make_step_segment(
                [
                    ("cat dirty_equals/__init__.py", 400.0, "__all__ = []", 0),
                    ("send_message agent2 'exporting IsEmail'", 415.0, "Message sent to agent2 (id: m1)", 0),
                ]
            )
        ),
        encoding="utf-8",
    )
    (storm_dir / "agent2_full_traj.json").write_text(
        json.dumps(
            _make_step_segment(
                [
                    ("cat tests/test_docs.py", 405.0, "docs tests", 0),
                    ("pytest tests/test_docs.py", 420.0, "failed", 1),
                ]
            )
        ),
        encoding="utf-8",
    )
    (storm_dir / "storm_events.json").write_text(
        json.dumps(
            {
                "occ": True,
                "rollback": True,
                "settings": {"occ": True, "rollback": True},
                "files_versioned": 2,
                "events": [
                    {"t": 408.0, "kind": "write", "agent": "agent2", "step": 1, "writes": ["tests/test_docs.py"]},
                    {
                        "t": 412.0,
                        "kind": "reject",
                        "agent": "agent1",
                        "step": 2,
                        "writes": ["dirty_equals/__init__.py"],
                        "rolled_back": ["dirty_equals/__init__.py"],
                        "stale_deps": [["tests/test_docs.py", 1, 2, "agent2"]],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    return repo_root


def test_static_site_browser_scrubbing_updates_panes_across_modes(tmp_path: Path) -> None:
    """End-to-end headless Chrome CDP test verifying scrubbing updates panes across all modes."""
    chrome_bin = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")
    if not chrome_bin:
        pytest.skip("Headless Chrome/Chromium binary not available")
    try:
        import websockets
    except ImportError:
        pytest.skip("websockets package not available")

    repo_root = _build_multi_mode_site_fixture(tmp_path)
    site_dir = tmp_path / "site"
    export_static_site(output_dir=site_dir, repo_root=repo_root, story_traces_only=False)

    class _SilentHandler(SimpleHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

    handler = functools.partial(_SilentHandler, directory=str(site_dir))
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    http_port = httpd.server_address[1]
    http_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    http_thread.start()

    cdp_port = _find_free_port()
    chrome_profile = tmp_path / "chrome_profile"
    chrome_profile.mkdir(parents=True, exist_ok=True)
    chrome_proc = subprocess.Popen(
        [
            chrome_bin,
            "--headless=new",
            "--no-sandbox",
            "--disable-gpu",
            f"--remote-debugging-port={cdp_port}",
            f"--user-data-dir={chrome_profile}",
            "--window-size=1440,900",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    async def _run_cdp_checks() -> None:
        ws_url: str | None = None
        for _ in range(50):
            try:
                with urlopen(f"http://127.0.0.1:{cdp_port}/json/list", timeout=1) as resp:
                    targets = json.loads(resp.read().decode("utf-8"))
                if targets:
                    ws_url = targets[0]["webSocketDebuggerUrl"]
                    break
            except Exception:
                await asyncio.sleep(0.15)
        assert ws_url is not None, "Timed out waiting for Chrome CDP target"

        console_errors: list[dict[str, Any]] = []
        page_exceptions: list[dict[str, Any]] = []

        async with websockets.connect(ws_url, max_size=10_000_000) as ws:
            msg_seq = 0

            async def cdp_call(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
                nonlocal msg_seq
                msg_seq += 1
                cid = msg_seq
                await ws.send(json.dumps({"id": cid, "method": method, "params": params or {}}))
                while True:
                    raw = await asyncio.wait_for(ws.recv(), timeout=15)
                    ev = json.loads(raw)
                    if ev.get("id") == cid:
                        if "error" in ev:
                            raise AssertionError(f"CDP error for {method}: {ev['error']}")
                        return ev.get("result", {})
                    ev_method = ev.get("method")
                    if ev_method == "Runtime.exceptionThrown":
                        page_exceptions.append(ev["params"])
                    elif ev_method == "Runtime.consoleAPICalled" and ev["params"].get("type") == "error":
                        console_errors.append(ev["params"])

            async def eval_js(expr: str) -> Any:
                res = await cdp_call(
                    "Runtime.evaluate",
                    {"expression": expr, "returnByValue": True, "awaitPromise": True},
                )
                if "exceptionDetails" in res:
                    raise AssertionError(f"JS evaluation error: {res['exceptionDetails']}")
                return res.get("result", {}).get("value")

            await cdp_call("Page.enable")
            await cdp_call("Runtime.enable")
            await cdp_call("Page.navigate", {"url": f"http://127.0.0.1:{http_port}/"})

            for _ in range(50):
                ready = await eval_js(
                    "Boolean(typeof allPairs !== 'undefined' && allPairs.length === 4 && replayData && replayData.timeline)"
                )
                if ready:
                    break
                await asyncio.sleep(0.1)
            assert ready, "Static site did not finish loading all 4 synthetic pairs"

            mode_cases = [
                ("click_task", "chat", "split cli module"),
                ("typst_task", "shared_log", "PROPOSAL"),
                ("pillow_task", "delm", "Updating quantize helper"),
                ("dirty_equals_task", "storm", "OCC ROLLBACK"),
            ]

            for repo_name, expected_mode, expected_center_substr in mode_cases:
                selected = await eval_js(
                    f"""(() => {{
                        const idx = allPairs.findIndex(p => p.repo === {json.dumps(repo_name)});
                        if (idx === -1) return false;
                        pairSelect.selectedIndex = idx;
                        pairSelect.dispatchEvent(new Event("change"));
                        return true;
                    }})()"""
                )
                assert selected is True

                loaded = False
                for _ in range(40):
                    loaded = await eval_js(
                        f"Boolean(replayData && replayData.repo === {json.dumps(repo_name)} && replayData.channel_mode === {json.dumps(expected_mode)})"
                    )
                    if loaded:
                        break
                    await asyncio.sleep(0.1)
                assert loaded, f"Replay for {repo_name} ({expected_mode}) failed to load"

                initial_state = await eval_js(
                    """(() => {
                        const panes = {};
                        document.querySelectorAll("#mainPanesContainer .pane[data-agent-id]").forEach(p => {
                            panes[p.dataset.agentId] = {
                                step: p.querySelector(".js-step-num")?.textContent,
                                cmd: p.querySelector(".js-cmd-box")?.textContent,
                                out: p.querySelector(".js-out-box")?.textContent,
                                hasPhaseHook: Boolean(p.querySelector(".js-phase-pill")),
                                hasRcHook: Boolean(p.querySelector(".js-rc-badge")),
                            };
                        });
                        return {
                            counter: document.getElementById("frameCounter").textContent,
                            stickyText: document.getElementById("centerStickyHeader")?.textContent || "",
                            chatText: document.getElementById("chatStream")?.textContent || "",
                            panes,
                        };
                    })()"""
                )
                assert expected_center_substr in initial_state["chatText"]
                if expected_mode == "chat":
                    assert "Active Thread Board" in initial_state["stickyText"]
                    non_threaded_sticky = await eval_js(
                        """(() => {
                            const prev = replayData.config_flags.message_threading;
                            replayData.config_flags.message_threading = false;
                            renderFrame(currentFrameIndex);
                            const txt = document.getElementById("centerStickyHeader")?.textContent || "";
                            replayData.config_flags.message_threading = prev;
                            renderFrame(currentFrameIndex);
                            return txt;
                        })()"""
                    )
                    assert "Active Thread Board" not in non_threaded_sticky
                    assert "Push Chat" in non_threaded_sticky
                assert all(info["hasPhaseHook"] and info["hasRcHook"] for info in initial_state["panes"].values()), (
                    f"Missing js hook on initial frame for {expected_mode}"
                )

                # Reset to Frame 0 via the Start jump pill, then verify Frame 1 -> btnNext x2 -> Frame 3.
                frame0_state = await eval_js(
                    """(() => {
                        jumpTo("start");
                        const panes = {};
                        document.querySelectorAll("#mainPanesContainer .pane[data-agent-id]").forEach(p => {
                            panes[p.dataset.agentId] = {
                                step: p.querySelector(".js-step-num")?.textContent,
                                cmd: p.querySelector(".js-cmd-box")?.textContent,
                                out: p.querySelector(".js-out-box")?.textContent,
                                hasPhaseHook: Boolean(p.querySelector(".js-phase-pill")),
                                hasRcHook: Boolean(p.querySelector(".js-rc-badge")),
                            };
                        });
                        return {
                            counter: document.getElementById("frameCounter").textContent,
                            fill: document.getElementById("scrubberFill").style.width,
                            panes,
                        };
                    })()"""
                )
                assert frame0_state["counter"].startswith("Frame 1 / ")
                assert all(info["hasPhaseHook"] and info["hasRcHook"] for info in frame0_state["panes"].values()), (
                    f"Missing js hook on Frame 0 for {expected_mode}"
                )

                # 1. Advance via #btnNext twice, then click #scrubberTrack at 85%.
                await eval_js(
                    """(() => {
                        document.getElementById("btnNext").click();
                        document.getElementById("btnNext").click();
                    })()"""
                )
                next_counter = await eval_js("document.getElementById('frameCounter').textContent")
                assert next_counter.startswith("Frame 3 / "), f"Expected Frame 3, got {next_counter}"

                await eval_js(
                    """(() => {
                        const rect = scrubberTrack.getBoundingClientRect();
                        scrubberTrack.dispatchEvent(new MouseEvent("mousedown", {
                            clientX: rect.left + rect.width * 0.85,
                            bubbles: true,
                        }));
                        window.dispatchEvent(new MouseEvent("mouseup", {bubbles: true}));
                    })()"""
                )

                # 2. Scrub back to Frame 0, then forward to 95%.
                back0_counter = await eval_js(
                    """(() => {
                        const rect = scrubberTrack.getBoundingClientRect();
                        scrubberTrack.dispatchEvent(new MouseEvent("mousedown", {
                            clientX: rect.left,
                            bubbles: true,
                        }));
                        window.dispatchEvent(new MouseEvent("mouseup", {bubbles: true}));
                        return document.getElementById("frameCounter").textContent;
                    })()"""
                )
                assert back0_counter.startswith("Frame 1 / ")

                late_state = await eval_js(
                    """(() => {
                        const rect = scrubberTrack.getBoundingClientRect();
                        scrubberTrack.dispatchEvent(new MouseEvent("mousedown", {
                            clientX: rect.left + rect.width * 0.95,
                            bubbles: true,
                        }));
                        window.dispatchEvent(new MouseEvent("mouseup", {bubbles: true}));
                        const panes = {};
                        document.querySelectorAll("#mainPanesContainer .pane[data-agent-id]").forEach(p => {
                            panes[p.dataset.agentId] = {
                                step: p.querySelector(".js-step-num")?.textContent,
                                cmd: p.querySelector(".js-cmd-box")?.textContent,
                                out: p.querySelector(".js-out-box")?.textContent,
                                hasPhaseHook: Boolean(p.querySelector(".js-phase-pill")),
                                hasRcHook: Boolean(p.querySelector(".js-rc-badge")),
                            };
                        });
                        return {
                            counter: document.getElementById("frameCounter").textContent,
                            fill: document.getElementById("scrubberFill").style.width,
                            chatText: document.getElementById("chatStream").textContent,
                            panes,
                        };
                    })()"""
                )
                assert not late_state["counter"].startswith("Frame 1 / ")
                assert float(late_state["fill"].rstrip("%")) > 50.0
                assert expected_center_substr in late_state["chatText"]

                changed_cmd_or_out = False
                for aid, pinfo in late_state["panes"].items():
                    assert pinfo["hasPhaseHook"], f"Lost .js-phase-pill on {aid} in {expected_mode}"
                    assert pinfo["hasRcHook"], f"Lost .js-rc-badge on {aid} in {expected_mode}"
                    assert int(pinfo["step"]) > 0, f"Step stayed 0 on {aid} in {expected_mode}"
                    assert pinfo["cmd"] and pinfo["cmd"] != "(no command executed)"
                    prev = frame0_state["panes"].get(aid) or {}
                    if pinfo["cmd"] != prev.get("cmd") or pinfo["out"] != prev.get("out"):
                        changed_cmd_or_out = True
                assert changed_cmd_or_out, f"Pane command/output did not change in {expected_mode}"

                # 3. For n=4 shared_log, verify All 4 + Center updates all 4 panes cleanly.
                if expected_mode == "shared_log":
                    all4_state = await eval_js(
                        """(() => {
                            document.getElementById("btnToggleN4Layout").click();
                            const rect = scrubberTrack.getBoundingClientRect();
                            scrubberTrack.dispatchEvent(new MouseEvent("mousedown", {
                                clientX: rect.left,
                                bubbles: true,
                            }));
                            window.dispatchEvent(new MouseEvent("mouseup", {bubbles: true}));
                            document.getElementById("btnNext").click();
                            scrubberTrack.dispatchEvent(new MouseEvent("mousedown", {
                                clientX: rect.left + rect.width,
                                bubbles: true,
                            }));
                            window.dispatchEvent(new MouseEvent("mouseup", {bubbles: true}));
                            const panes = {};
                            document.querySelectorAll("#mainPanesContainer .pane[data-agent-id]").forEach(p => {
                                panes[p.dataset.agentId] = {
                                    step: p.querySelector(".js-step-num")?.textContent,
                                    cmd: p.querySelector(".js-cmd-box")?.textContent,
                                    out: p.querySelector(".js-out-box")?.textContent,
                                    hasPhaseHook: Boolean(p.querySelector(".js-phase-pill")),
                                    hasRcHook: Boolean(p.querySelector(".js-rc-badge")),
                                };
                            });
                            return panes;
                        })()"""
                    )
                    assert set(all4_state.keys()) == {"agent1", "agent2", "agent3", "agent4"}
                    for aid, pinfo in all4_state.items():
                        assert pinfo["hasPhaseHook"] and pinfo["hasRcHook"]
                        assert int(pinfo["step"]) >= 2
                        assert pinfo["cmd"] and pinfo["cmd"] != "(no command executed)"
                        assert pinfo["out"] and pinfo["out"] != "(no output)"

            assert console_errors == [], f"Unexpected browser console errors: {console_errors}"
            assert page_exceptions == [], f"Unexpected uncaught page exceptions: {page_exceptions}"

    try:
        asyncio.run(_run_cdp_checks())
    finally:
        if chrome_proc.poll() is None:
            chrome_proc.terminate()
            try:
                chrome_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                chrome_proc.kill()
                chrome_proc.wait(timeout=5)
        httpd.shutdown()
        httpd.server_close()


def test_zero_timestamp_peer_exited_nudge_does_not_sort_before_step1() -> None:
    """Injected user peer_exited notices without timestamps must inherit step timestamps."""
    from tools.replay_viewer.compiler import _build_chronological_timeline_multi

    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "task"},
        {
            "role": "assistant",
            "content": "step 1",
            "extra": {
                "actions": [{"command": "ls"}],
                "response": {"id": "r1", "usage": {"prompt_tokens": 10, "completion_tokens": 5}},
                "timestamp": 1000.0,
                "cost": 0.01,
            },
        },
        {"role": "tool", "content": "ok", "extra": {"returncode": 0}},
        {
            "role": "assistant",
            "content": "step 2",
            "extra": {
                "actions": [{"command": "pytest"}],
                "response": {"id": "r2", "usage": {"prompt_tokens": 20, "completion_tokens": 5}},
                "timestamp": 1010.0,
                "cost": 0.02,
            },
        },
        {"role": "tool", "content": "passed", "extra": {"returncode": 0}},
        {
            "role": "user",
            "content": "[agent2 has completed their work and exited] They will not read or answer further messages.",
        },
    ]
    steps, nudges = _extract_agent_steps(messages, "agent1")
    assert len(steps) == 2
    assert len(nudges) == 1
    assert nudges[0].kind == "peer_exited"
    assert nudges[0].timestamp > 1010.0

    timeline = _build_chronological_timeline_multi(
        agent_ids=["agent1"],
        steps_by_agent={"agent1": steps},
        messages=[],
        compactions_by_agent={"agent1": []},
        nudges_by_agent={"agent1": nudges},
        shared_log_data=None,
        delm_data=None,
        storm_data=None,
    )
    assert timeline[0]["kind"] == "step"
    assert timeline[0]["center"]["active_nudge"] is None
    assert timeline[-1]["kind"] == "nudge"
    assert timeline[-1]["center"]["active_nudge"]["kind"] == "peer_exited"
