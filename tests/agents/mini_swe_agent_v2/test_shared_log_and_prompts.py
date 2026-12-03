"""Unit tests for opt-in shared_log, task announcement, and shared code prompts."""

from __future__ import annotations

import concurrent.futures
import os
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from cooperbench.agents.mini_swe_agent_v2.adapter import MiniSweAgentV2Runner
from cooperbench.agents.mini_swe_agent_v2.agents.default import DefaultAgent
from cooperbench.agents.mini_swe_agent_v2.agents.shared_log import (
    is_shared_log_enabled,
    parse_shared_log_events,
    prepare_shared_log_dirs,
    render_post_log_script,
)
from cooperbench.agents.mini_swe_agent_v2.config import get_config_path
from cooperbench.agents.mini_swe_agent_v2.utils.serialize import recursive_merge
from cooperbench.runner.coop import execute_coop


class _StubModel:
    def format_message(self, role: str, content: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        return {"role": role, "content": content, "extra": extra or {}}

    def get_template_vars(self) -> dict[str, Any]:
        return {}

    def serialize(self) -> dict[str, Any]:
        return {}


class _StubEnv:
    def __init__(self, *, pr_open: bool = False, dirty: bool = False, ahead: str = "0") -> None:
        self.pr_open = pr_open
        self.dirty = dirty
        self.ahead = ahead

    def execute(self, action: dict[str, Any]) -> dict[str, Any]:
        cmd = action["command"]
        if cmd.startswith("git ls-remote --tags"):
            return {"output": "abc123\trefs/tags/pr/agent1\n" if self.pr_open else "", "returncode": 0}
        if cmd.startswith("git status --porcelain"):
            return {"output": " M app.py\n" if self.dirty else "", "returncode": 0}
        if cmd.startswith("git rev-list --count"):
            return {"output": f"{self.ahead}\n", "returncode": 0}
        return {"output": "", "returncode": 0}

    def get_template_vars(self) -> dict[str, Any]:
        return {
            "system": "Linux",
            "release": "6.6",
            "version": "#1",
            "machine": "x86_64",
        }

    def serialize(self) -> dict[str, Any]:
        return {}


def _render_coop(**overrides: Any) -> tuple[str, str]:
    with open(get_config_path("coop"), encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    agent = DefaultAgent(_StubModel(), _StubEnv(), comm=None, agent_id="agent1", **cfg["agent"])
    agent.extra_template_vars.update(
        {
            "task": "Implement feature X.",
            "agent_id": "agent1",
            "agents": ["agent1", "agent2"],
            "git_enabled": True,
            "messaging_enabled": True,
            **overrides,
        }
    )
    return (
        agent._render_template(agent.config.system_template),
        agent._render_template(agent.config.instance_template),
    )


class TestCoopPromptFlags:
    def test_default_flags_off_match_legacy_baseline_text(self) -> None:
        _sys, inst = _render_coop()
        _sys_explicit, inst_explicit = _render_coop(
            shared_log=False,
            announce_task_prompt=False,
            allow_shared_code_prompt=False,
        )
        assert inst == inst_explicit
        assert "## Messaging" in inst
        assert "Shared Append-Only Log" not in inst
        assert "Announce your task early" not in inst
        assert "your PR must contain only your own work — do not commit your colleague's" in inst

    def test_shared_log_intents_and_delm_and_none_prompts(self) -> None:
        _, inst_intents = _render_coop(
            messaging_enabled=False,
            shared_log=True,
            shared_log_taxonomy="intents",
            shared_log_path="/shared/comms.log",
        )
        assert "## Messaging" not in inst_intents
        assert "send_message" not in inst_intents
        assert "## Shared Append-Only Log" in inst_intents
        assert "PROPOSAL" in inst_intents
        assert "REQUEST" in inst_intents
        assert "post_log" in inst_intents
        assert "settle it via /shared/comms.log" in inst_intents

        _, inst_delm = _render_coop(
            messaging_enabled=False,
            shared_log=True,
            shared_log_taxonomy="delm",
            shared_log_path="/shared/comms.log",
        )
        assert "FACT" in inst_delm
        assert "FAIL" in inst_delm
        assert "PROPOSAL" not in inst_delm

        _, inst_none = _render_coop(
            messaging_enabled=False,
            shared_log=True,
            shared_log_taxonomy="none",
            shared_log_path="/shared/comms.log",
        )
        assert "## Shared Append-Only Log" in inst_none
        assert 'post_log "your message"' in inst_none
        assert "PROPOSAL" not in inst_none
        assert "FACT" not in inst_none

    def test_announce_and_shared_code_prompts(self) -> None:
        _, inst = _render_coop(
            announce_task_prompt=True,
            allow_shared_code_prompt=True,
        )
        assert "Announce your task early:" in inst
        assert "collaborate on shared utilities, helper functions, and shared signatures/call sites" in inst
        assert "do **not** use post-construction attribute hacks" in inst
        assert "do not commit your colleague's\nchanges into your branch" not in inst

    @pytest.mark.parametrize(
        ("variant_name", "expected_flags"),
        [
            ("shared_log_intents_medium.yaml", {"shared_log": True, "shared_log_taxonomy": "intents"}),
            ("shared_log_factfail_medium.yaml", {"shared_log": True, "shared_log_taxonomy": "delm"}),
            ("collab_prompt_medium.yaml", {"announce_task_prompt": True, "allow_shared_code_prompt": True}),
            ("announce_task_medium.yaml", {"announce_task_prompt": True}),
            ("allow_shared_code_medium.yaml", {"allow_shared_code_prompt": True}),
        ],
    )
    def test_new_variant_configs_merge_and_render(self, variant_name: str, expected_flags: dict[str, Any]) -> None:
        repo_root = Path(__file__).resolve().parents[3]
        variant_path = repo_root / "configs" / "variants" / variant_name
        assert variant_path.is_file()

        with open(get_config_path("coop"), encoding="utf-8") as f:
            base_cfg = yaml.safe_load(f)
        with open(variant_path, encoding="utf-8") as f:
            overrides = yaml.safe_load(f)
        merged = recursive_merge(base_cfg, overrides)

        for key, value in expected_flags.items():
            assert merged["agent"][key] == value
        assert merged["agent"]["step_limit"] == 500
        assert merged["agent"]["compaction_token_trigger"] == 128000
        assert merged["agent"]["step_counter"] is True
        assert merged["agent"]["cost_limit"] == 40.0
        assert merged["environment"]["container_timeout"] == "10h"
        assert merged["model"]["model_kwargs"]["thinkingConfig"]["thinkingLevel"] == "medium"

        agent = DefaultAgent(_StubModel(), _StubEnv(), comm=None, agent_id="agent1", **merged["agent"])
        agent.extra_template_vars.update(
            {
                "task": "Implement feature Y.",
                "agent_id": "agent1",
                "agents": ["agent1", "agent2"],
                "git_enabled": True,
                "messaging_enabled": not bool(merged["agent"].get("shared_log", False)),
            }
        )
        rendered = agent._render_template(agent.config.instance_template)
        assert "Implement feature Y." in rendered
        assert is_shared_log_enabled(variant_path) is bool(expected_flags.get("shared_log", False))

    def test_n4_default_and_shared_log_prompts(self) -> None:
        n4_agents = ["agent1", "agent2", "agent3", "agent4"]
        _, inst_default = _render_coop(agents=n4_agents)
        assert "All 4 PRs are merged" in inst_default
        assert "Shared Append-Only Log" not in inst_default
        assert "Announce your task early" not in inst_default
        assert "collaborate on shared utilities" not in inst_default

        _, inst_intents = _render_coop(
            agents=n4_agents,
            messaging_enabled=False,
            shared_log=True,
            shared_log_taxonomy="intents",
            shared_log_path="/shared/comms.log",
        )
        assert "## Messaging" not in inst_intents
        assert "send_message" not in inst_intents
        assert "mounted into all 4 containers" in inst_intents
        assert "mounted into both containers" not in inst_intents
        assert "grep -E 'agent2|agent3|agent4' /shared/comms.log" in inst_intents
        assert "settle it via /shared/comms.log" in inst_intents
        assert "post_log" in inst_intents
        assert "shared log command" in inst_intents
        assert "PROPOSAL" in inst_intents
        assert "REQUEST" in inst_intents
        assert "All 4 PRs are merged" in inst_intents
        assert "coordinate via /shared/comms.log and agree who changes what." in inst_intents

        _, inst_delm = _render_coop(
            agents=n4_agents,
            messaging_enabled=False,
            shared_log=True,
            shared_log_taxonomy="delm",
            shared_log_path="/shared/comms.log",
        )
        assert "mounted into all 4 containers" in inst_delm
        assert "grep -E 'agent2|agent3|agent4' /shared/comms.log" in inst_delm
        assert "FACT" in inst_delm
        assert "FAIL" in inst_delm

    def test_n4_announce_and_shared_code_prompts(self) -> None:
        n4_agents = ["agent1", "agent2", "agent3", "agent4"]
        _, inst = _render_coop(
            agents=n4_agents,
            announce_task_prompt=True,
            allow_shared_code_prompt=True,
        )
        assert "Announce your task early:" in inst
        assert "ask your colleagues for theirs" in inst
        assert "All 4 PRs are merged using 3-way `git merge`" in inst
        assert "for b in agent2 agent3 agent4; do if git merge --no-commit --no-ff origin/$b;" in inst
        assert "message the colleague involved and align the shared edit." in inst


class TestSharedLogRuntimeAndPostLog:
    def _write_post_log(self, tmp_path: Path) -> Path:
        script = tmp_path / "post_log"
        script.write_text(render_post_log_script(), encoding="utf-8")
        script.chmod(0o755)
        return script

    def _run_post_log(
        self,
        script: Path,
        paths_root: Path,
        args: list[str],
        *,
        stdin_text: str | None = None,
        agent_id: str = "agent1",
        taxonomy: str = "intents",
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env.update(
            {
                "CB_AGENT_ID": agent_id,
                "CB_SHARED_LOG_PATH": str(paths_root / "public" / "comms.log"),
                "CB_SHARED_LOG_META_DIR": str(paths_root / "meta"),
                "CB_SHARED_LOG_TAXONOMY": taxonomy,
            }
        )
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [str(script), *args],
            input=stdin_text,
            capture_output=True,
            text=True,
            env=env,
        )

    def test_prepare_dirs_only_exposes_comms_log_in_public_and_clears_stale(self, tmp_path: Path) -> None:
        paths = prepare_shared_log_dirs(tmp_path)
        assert [p.name for p in paths.public_dir.iterdir()] == ["comms.log"]
        assert stat.S_IMODE(paths.log_file.stat().st_mode) == 0o666
        paths.log_file.write_text("stale\n", encoding="utf-8")
        paths.events_file.write_text('{"seq": 99}\n', encoding="utf-8")

        refreshed = prepare_shared_log_dirs(tmp_path)
        assert refreshed.log_file.read_text(encoding="utf-8") == ""
        assert refreshed.events_file.read_text(encoding="utf-8") == ""

    def test_post_log_formats_validates_and_escapes(self, tmp_path: Path) -> None:
        paths = prepare_shared_log_dirs(tmp_path)
        script = self._write_post_log(tmp_path)

        r1 = self._run_post_log(script, paths.root, ["proposal", 'Editing "cli.py" \\ line 1'])
        assert r1.returncode == 0
        assert "Posted #001 [PROPOSAL]" in r1.stdout

        r2 = self._run_post_log(
            script,
            paths.root,
            ["--tag", "ack"],
            stdin_text="Line 1 $UNEXPANDED\n\nLine 3 with 'quotes'",
            agent_id="agent2",
        )
        assert r2.returncode == 0
        assert "Posted #002 [ACK]" in r2.stdout

        bad = self._run_post_log(script, paths.root, ["FACT", "wrong taxonomy"])
        assert bad.returncode == 2
        assert "Allowed tags (intents)" in bad.stderr

        empty = self._run_post_log(script, paths.root, ["FYI", "   \n  "])
        assert empty.returncode == 2

        log_lines = paths.log_file.read_text(encoding="utf-8").splitlines()
        assert len(log_lines) == 4
        assert 'agent1 PROPOSAL] Editing "cli.py" \\ line 1' in log_lines[0]
        assert all("agent2 ACK]" in ln for ln in log_lines[1:4])
        assert "$UNEXPANDED" in log_lines[1]

        events = parse_shared_log_events(paths.root)
        assert [e["seq"] for e in events] == [1, 2]
        assert [e["tag"] for e in events] == ["PROPOSAL", "ACK"]
        assert events[1]["message"] == "Line 1 $UNEXPANDED\n\nLine 3 with 'quotes'"

    def test_post_log_delm_none_and_pure_bash_fallback(self, tmp_path: Path) -> None:
        paths = prepare_shared_log_dirs(tmp_path)
        script = self._write_post_log(tmp_path)

        r_delm = self._run_post_log(
            script,
            paths.root,
            ["-t", "fact", 'Checked "a\\b"\nnext line\tindented'],
            taxonomy="delm",
            extra_env={"CB_SHARED_LOG_NO_PYTHON": "1", "CB_SHARED_LOG_FORCE_MKDIR_LOCK": "1"},
        )
        assert r_delm.returncode == 0
        assert "Posted #001 [FACT]" in r_delm.stdout

        r_bad_delm = self._run_post_log(script, paths.root, ["PROPOSAL", "nope"], taxonomy="delm")
        assert r_bad_delm.returncode == 2

        r_none = self._run_post_log(
            script,
            paths.root,
            ["Untagged status note"],
            taxonomy="none",
            extra_env={"CB_SHARED_LOG_NO_PYTHON": "1"},
        )
        assert r_none.returncode == 0
        assert "Posted #002 to " in r_none.stdout

        r_bad_none = self._run_post_log(script, paths.root, ["--tag", "FYI", "nope"], taxonomy="none")
        assert r_bad_none.returncode == 2

        events = parse_shared_log_events(paths.root)
        assert len(events) == 2
        assert events[0]["tag"] == "FACT"
        assert events[0]["message"] == 'Checked "a\\b"\nnext line\tindented'
        assert events[1]["tag"] is None
        assert events[1]["message"] == "Untagged status note"

    def test_post_log_concurrent_appends(self, tmp_path: Path) -> None:
        paths = prepare_shared_log_dirs(tmp_path)
        script = self._write_post_log(tmp_path)

        def _post(idx: int) -> int:
            res = self._run_post_log(
                script,
                paths.root,
                ["FYI", f"concurrent message {idx}"],
                agent_id=f"agent{(idx % 2) + 1}",
                extra_env={"CB_SHARED_LOG_FORCE_MKDIR_LOCK": "1"},
            )
            return res.returncode

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            rcs = list(pool.map(_post, range(10)))
        assert all(rc == 0 for rc in rcs)

        events = parse_shared_log_events(paths.root)
        assert sorted(e["seq"] for e in events) == list(range(1, 11))

    def test_parse_shared_log_raw_append_fallback(self, tmp_path: Path) -> None:
        paths = prepare_shared_log_dirs(tmp_path)
        script = self._write_post_log(tmp_path)
        assert self._run_post_log(script, paths.root, ["FYI", "via post_log"]).returncode == 0

        with paths.log_file.open("a", encoding="utf-8") as f:
            f.write("[#099 10:00:00Z agent2 FACT] direct formatted line\n")
            f.write("raw appended line\n")

        events = parse_shared_log_events(paths.root)
        assert len(events) == 3
        assert events[0]["message"] == "via post_log"
        assert events[1]["seq"] == 99
        assert events[1]["from"] == "agent2"
        assert events[1]["tag"] == "FACT"
        assert events[2]["from"] == "unknown"
        assert events[2]["message"] == "raw appended line"

    def test_shared_log_submit_nudge_without_comm(self) -> None:
        agent = DefaultAgent(
            _StubModel(),
            _StubEnv(pr_open=False, dirty=True),
            comm=None,
            agent_id="agent1",
            system_template="sys",
            instance_template="{{task}}",
            shared_log=True,
        )
        agent.messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "task"},
            {"role": "exit", "content": "", "extra": {"exit_status": "Submitted", "submission": ""}},
        ]
        assert agent._opened_pr() is False
        assert agent._continue_after_exit() is True
        assert "git push origin HEAD:agent1" in agent.messages[-1]["content"]

        agent_with_pr = DefaultAgent(
            _StubModel(),
            _StubEnv(pr_open=True, dirty=True),
            comm=None,
            agent_id="agent1",
            system_template="sys",
            instance_template="{{task}}",
            shared_log=True,
        )
        assert agent_with_pr._opened_pr() is True
        assert agent_with_pr._nudge_unsubmitted() is False

        solo_agent = DefaultAgent(
            _StubModel(),
            _StubEnv(pr_open=False, dirty=True),
            comm=None,
            agent_id="agent1",
            system_template="sys",
            instance_template="{{task}}",
            shared_log=False,
        )
        assert solo_agent._opened_pr() is False
        assert solo_agent._nudge_unsubmitted() is False

    def test_shared_log_and_storm_mutually_exclusive(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="shared_log and storm_state_mgmt cannot both be enabled"):
            MiniSweAgentV2Runner().run(
                "Implement feature X.",
                "unused-image:latest",
                agent_id="agent1",
                agents=["agent1", "agent2"],
                config={"agent": {"shared_log": True, "storm_state_mgmt": True}},
            )

        cfg_path = tmp_path / "both.yaml"
        cfg_path.write_text(
            yaml.safe_dump({"agent": {"shared_log": True, "storm_state_mgmt": True}}),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="shared_log and storm_state_mgmt cannot both be enabled"):
            execute_coop(
                repo_name="demo_task",
                task_id=1,
                features=[1, 2],
                run_name="mutex-check",
                git_enabled=True,
                agent_config=str(cfg_path),
                logs_dir=tmp_path / "logs",
                quiet=True,
            )
