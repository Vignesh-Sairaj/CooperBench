"""The opt-in STORM shared workspace: strace parsing, STORM's write rule, rollback, and agent wiring.

The state manager is tested against an in-memory stand-in for the container, so no Docker is needed.
"""

from __future__ import annotations

import hashlib

import pytest

from cooperbench.agents.mini_swe_agent_v2 import storm
from cooperbench.agents.mini_swe_agent_v2.agents.default import AgentConfig, DefaultAgent
from cooperbench.agents.mini_swe_agent_v2.storm import (
    StormSettings,
    StormStateManager,
    TraceSummary,
    blocked_command_message,
    parse_strace_logs,
)

# ---------------------------------------------------------------------------------------------
# strace parsing (lines copied from real `strace -ff -yy` output inside a task container)
# ---------------------------------------------------------------------------------------------

SED_LOG = """\
openat(AT_FDCWD</workspace/repo/src/click>, "/workspace/repo/src", O_RDONLY|O_NONBLOCK|O_CLOEXEC|O_DIRECTORY) = 3</workspace/repo/src>
openat(AT_FDCWD</workspace/repo/src/click>, "termui.py", O_RDONLY) = 3</workspace/repo/src/click/termui.py>
openat(AT_FDCWD</workspace/repo/src/click>, "./sed4hYzcn", O_RDWR|O_CREAT|O_EXCL, 0600) = 4</workspace/repo/src/click/sed4hYzcn>
rename("./sed4hYzcn", "termui.py")      = 0
openat(AT_FDCWD</workspace/repo/src/click>, "_compat.py", O_RDONLY) = 3</workspace/repo/src/click/_compat.py>
openat(AT_FDCWD</usr/lib>, "/usr/lib/locale/locale-archive", O_RDONLY|O_CLOEXEC) = 3</usr/lib/locale/locale-archive>
openat(AT_FDCWD</workspace/repo>, "missing.py", O_RDONLY) = -1 ENOENT (No such file or directory)
openat(AT_FDCWD</workspace/repo>, ".git/HEAD", O_RDONLY) = 3</workspace/repo/.git/HEAD>
+++ exited with 0 +++
"""


def test_parse_sed_in_subdirectory_resolves_relative_rename():
    trace = parse_strace_logs([SED_LOG])
    assert "src/click/termui.py" in trace.writes
    assert "src/click/sed4hYzcn" in trace.writes  # temp file, never a real change
    assert trace.reads == {"src/click/termui.py", "src/click/_compat.py"}
    assert not trace.unresolved_writes


def test_parse_ignores_paths_outside_repo_git_dir_and_failures():
    trace = parse_strace_logs([SED_LOG])
    assert not any(p.startswith(".git") or p.startswith("/") for p in trace.reads | trace.writes)
    assert "missing.py" not in trace.reads


def test_parse_heredoc_write_and_unlink_and_renameat():
    log = (
        'openat(AT_FDCWD</workspace/repo>, "new.py", O_WRONLY|O_CREAT|O_TRUNC, 0666) = 3</workspace/repo/new.py>\n'
        'unlinkat(AT_FDCWD</workspace/repo>, "old.py", 0) = 0\n'
        'renameat2(AT_FDCWD</workspace/repo>, "a.tmp", AT_FDCWD</workspace/repo/pkg>, "b.py", 0) = 0\n'
    )
    trace = parse_strace_logs([log])
    assert {"new.py", "old.py", "a.tmp", "pkg/b.py"} <= trace.writes


def test_parse_unresolved_relative_rename_matches_by_suffix():
    trace = parse_strace_logs(['rename("x.tmp", "termui.py") = 0\n'])
    assert trace.unresolved_writes == {"x.tmp", "termui.py"}
    assert trace.claims("src/click/termui.py")
    assert not trace.claims("src/click/xtermui.py")


def test_parse_decodes_escaped_paths():
    log = 'openat(AT_FDCWD</workspace/repo>, "caf\\303\\251.py", O_RDONLY) = 3</workspace/repo/caf\\303\\251.py>\n'
    assert parse_strace_logs([log]).reads == {"café.py"}


def test_watchdog_flags_only_processes_stuck_in_tracing_stop():
    previous = {"10": ["t", 5], "11": ["t", 5], "12": ["S", 3], "13": ["t", 1]}
    current = {"10": ["t", 5], "11": ["t", 7], "12": ["t", 3], "14": ["t", 0]}
    # 10: stopped across both samples with no CPU used -> stuck. 11 ran in between, 12 was not
    # stopped before, 13 is gone, 14 is new.
    assert storm.find_stuck_tracees(previous, current) == ["10"]


# ---------------------------------------------------------------------------------------------
# Refused git commands
# ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "git checkout -- src/a.py",
        "cd /workspace/repo && git stash",
        "git -c user.name=x commit -m wip",
        "git reset --hard HEAD",
        "ls; git push origin agent1",
        'gh pr create --title "x"',
    ],
)
def test_destructive_git_commands_are_refused(command):
    assert blocked_command_message(command)


@pytest.mark.parametrize(
    "command",
    [
        "git diff",
        "git status --porcelain",
        "git log --oneline -5",
        "git diff -- checkout.py",
        'grep -rn "git push" notes.md',
        "git show HEAD:src/a.py",
    ],
)
def test_read_only_git_and_mentions_are_allowed(command):
    assert blocked_command_message(command) is None


# ---------------------------------------------------------------------------------------------
# State manager against an in-memory workspace
# ---------------------------------------------------------------------------------------------


class FakeWorkspace:
    """Stands in for the container: a base commit, the live tree, and `git status`."""

    def __init__(self, base: dict[str, bytes]):
        self.base = dict(base)
        self.disk = dict(base)

    def status(self) -> dict[str, str | None]:
        out: dict[str, str | None] = {}
        for path in set(self.base) | set(self.disk):
            if path not in self.disk:
                out[path] = None
            elif self.base.get(path) != self.disk[path]:
                out[path] = hashlib.sha256(self.disk[path]).hexdigest()
        return out

    def read_files(self, paths):
        return {p: self.disk.get(p) for p in paths}

    def base_files(self, paths):
        return {p: self.base.get(p) for p in paths}

    def write_files(self, contents):
        for p, data in contents.items():
            if data is None:
                self.disk.pop(p, None)
            else:
                self.disk[p] = data
        return {}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


BASE_TREE = {"src/a.py": b"x = 1\n", "src/b.py": b"y = 1\n", "src/c.py": b"z = 1\n"}


@pytest.fixture
def ws():
    return FakeWorkspace(BASE_TREE)


def _manager(ws, clock=None, **settings):
    return StormStateManager(
        ws, ["agent1", "agent2"], StormSettings(**settings), tracked=set(BASE_TREE), clock=clock or Clock()
    )


def _run(mgr, ws, agent, *, reads=(), writes=(), edit=None):
    """Simulate one traced command: apply `edit` to the tree, then report it to the manager."""
    token = mgr.begin(agent)
    if edit:
        edit(ws.disk)
    return mgr.finish(token, TraceSummary(reads=set(reads), writes=set(writes)), ws.status())


def _set(path, content):
    def edit(disk):
        disk[path] = content

    return edit


def test_stale_target_write_is_rolled_back_and_retry_succeeds(ws):
    mgr = _manager(ws)
    _run(mgr, ws, "agent1", reads=["src/a.py"])
    _run(mgr, ws, "agent2", reads=["src/a.py"])
    assert _run(mgr, ws, "agent1", writes=["src/a.py"], edit=_set("src/a.py", b"x = 2\n")) == ""
    assert mgr.files["src/a.py"].version == 2

    note = _run(mgr, ws, "agent2", writes=["src/a.py"], edit=_set("src/a.py", b"x = 3\n"))
    assert "ROLLED BACK" in note
    assert "you last read v1; agent1 changed it since (now v2)" in note
    assert "-x = 1" in note and "+x = 2" in note
    assert ws.disk["src/a.py"] == b"x = 2\n"  # agent1's edit survives
    assert mgr.reservations["src/a.py"][0] == "agent2"
    assert mgr.snapshots["agent2"]["src/a.py"] == 2  # agent2 has now seen v2

    assert _run(mgr, ws, "agent2", writes=["src/a.py"], edit=_set("src/a.py", b"x = 2\nw = 1\n")) == ""
    assert mgr.files["src/a.py"].version == 3
    assert "src/a.py" not in mgr.reservations


def test_reservation_rolls_back_the_other_agents_write(ws):
    clock = Clock()
    mgr = _manager(ws, clock)
    _run(mgr, ws, "agent1", reads=["src/a.py"])
    _run(mgr, ws, "agent2", reads=["src/a.py"])
    _run(mgr, ws, "agent1", writes=["src/a.py"], edit=_set("src/a.py", b"x = 2\n"))
    _run(mgr, ws, "agent2", writes=["src/a.py"], edit=_set("src/a.py", b"x = 3\n"))  # rejected, reserves

    note = _run(mgr, ws, "agent1", writes=["src/a.py"], edit=_set("src/a.py", b"x = 4\n"))
    assert "agent2 holds a reservation" in note
    assert ws.disk["src/a.py"] == b"x = 2\n"

    clock.now += 31  # reservation expired
    assert _run(mgr, ws, "agent1", writes=["src/a.py"], edit=_set("src/a.py", b"x = 4\n")) == ""


def test_stale_dependency_rejects_then_is_dropped_from_snapshot(ws):
    mgr = _manager(ws)
    _run(mgr, ws, "agent1", reads=["src/a.py", "src/b.py"])
    _run(mgr, ws, "agent2", reads=["src/b.py"])
    _run(mgr, ws, "agent2", writes=["src/b.py"], edit=_set("src/b.py", b"y = 2\n"))

    note = _run(mgr, ws, "agent1", writes=["src/a.py"], edit=_set("src/a.py", b"x = 9\n"))
    assert "Files you read earlier changed since: src/b.py" in note
    assert ws.disk["src/a.py"] == b"x = 1\n"
    assert "src/b.py" not in mgr.snapshots["agent1"]
    assert _run(mgr, ws, "agent1", writes=["src/a.py"], edit=_set("src/a.py", b"x = 9\n")) == ""


def test_stale_dependency_check_can_be_disabled(ws):
    mgr = _manager(ws, check_stale_deps=False)
    _run(mgr, ws, "agent1", reads=["src/a.py", "src/b.py"])
    _run(mgr, ws, "agent2", writes=["src/b.py"], edit=_set("src/b.py", b"y = 2\n"))
    assert _run(mgr, ws, "agent1", writes=["src/a.py"], edit=_set("src/a.py", b"x = 9\n")) == ""


def test_overwriting_a_file_never_read_after_a_peer_changed_it_is_stale(ws):
    mgr = _manager(ws)
    _run(mgr, ws, "agent2", writes=["src/a.py"], edit=_set("src/a.py", b"x = 2\n"))
    note = _run(mgr, ws, "agent1", writes=["src/a.py"], edit=_set("src/a.py", b"x = 7\n"))
    assert "you have not read it since agent2 changed it" in note
    assert ws.disk["src/a.py"] == b"x = 2\n"


def test_writing_an_unread_untouched_file_is_accepted(ws):
    mgr = _manager(ws)
    assert _run(mgr, ws, "agent1", writes=["src/c.py"], edit=_set("src/c.py", b"z = 2\n")) == ""


def test_read_cap_treats_wide_reads_as_search(ws):
    mgr = _manager(ws, read_cap=2)
    _run(mgr, ws, "agent1", reads=["src/a.py", "src/b.py", "src/c.py"])
    assert mgr.snapshots["agent1"] == {}
    _run(mgr, ws, "agent1", reads=["src/a.py", "src/b.py"])
    assert mgr.snapshots["agent1"] == {"src/a.py": 1, "src/b.py": 1}


def test_reads_in_the_writing_command_do_not_refresh_the_view(ws):
    mgr = _manager(ws)
    _run(mgr, ws, "agent1", reads=["src/a.py"])
    _run(mgr, ws, "agent2", writes=["src/a.py"], edit=_set("src/a.py", b"x = 2\n"))
    # `cat src/a.py && sed -i ... src/a.py`: the read happened, but the edit was written blind.
    note = _run(mgr, ws, "agent1", reads=["src/a.py"], writes=["src/a.py"], edit=_set("src/a.py", b"x = 3\n"))
    assert "ROLLED BACK" in note


def test_a_no_op_edit_does_not_count_as_reading_the_file(ws):
    """`sed -i 's/old/new/'` whose pattern no longer matches still reads and rewrites the file."""
    mgr = _manager(ws)
    _run(mgr, ws, "agent1", reads=["src/a.py"])
    _run(mgr, ws, "agent2", writes=["src/a.py"], edit=_set("src/a.py", b"x = 2\n"))
    assert _run(mgr, ws, "agent1", reads=["src/a.py"], writes=["src/a.py"]) == ""  # content unchanged
    assert mgr.snapshots["agent1"]["src/a.py"] == 1
    note = _run(mgr, ws, "agent1", writes=["src/a.py"], edit=_set("src/a.py", b"x = 3\n"))
    assert "ROLLED BACK" in note


def test_reads_are_recorded_at_the_version_when_the_command_started(ws):
    mgr = _manager(ws)
    token = mgr.begin("agent1")
    _run(mgr, ws, "agent2", writes=["src/a.py"], edit=_set("src/a.py", b"x = 2\n"))
    mgr.finish(token, TraceSummary(reads={"src/a.py"}), ws.status())
    assert mgr.snapshots["agent1"]["src/a.py"] == 1  # conservative: may cost a retry, never hides a change


def test_created_file_is_tracked_and_rollback_deletes_it(ws):
    mgr = _manager(ws)
    _run(mgr, ws, "agent1", writes=["repro.py"], edit=_set("repro.py", b"print(1)\n"))
    assert mgr.created_files("agent1") == ["repro.py"]

    _run(mgr, ws, "agent1", reads=["src/a.py"])
    _run(mgr, ws, "agent2", writes=["src/a.py"], edit=_set("src/a.py", b"x = 2\n"))

    def edit(disk):
        disk["src/a.py"] = b"x = 5\n"
        disk["helper.py"] = b"pass\n"

    note = _run(mgr, ws, "agent1", writes=["src/a.py", "helper.py"], edit=edit)
    assert "ROLLED BACK" in note
    assert "helper.py" not in ws.disk  # the whole command was undone, including the new file
    assert ws.disk["src/a.py"] == b"x = 2\n"

    _run(mgr, ws, "agent1", writes=["repro.py"], edit=lambda d: d.pop("repro.py"))
    assert mgr.created_files("agent1") == []


def test_control_arm_lets_every_write_land_and_logs_would_reject(ws):
    mgr = _manager(ws, occ=False)
    _run(mgr, ws, "agent1", reads=["src/a.py"])
    _run(mgr, ws, "agent2", writes=["src/a.py"], edit=_set("src/a.py", b"x = 2\n"))
    assert _run(mgr, ws, "agent1", writes=["src/a.py"], edit=_set("src/a.py", b"x = 3\n")) == ""
    assert ws.disk["src/a.py"] == b"x = 3\n"
    assert [e["kind"] for e in mgr.events].count("would_reject") == 1
    assert not mgr.reservations


def test_detect_only_mode_keeps_the_write_and_warns(ws):
    mgr = _manager(ws, rollback=False)
    _run(mgr, ws, "agent1", reads=["src/a.py"])
    _run(mgr, ws, "agent2", writes=["src/a.py"], edit=_set("src/a.py", b"x = 2\n"))
    note = _run(mgr, ws, "agent1", writes=["src/a.py"], edit=_set("src/a.py", b"x = 3\n"))
    assert "The changes were kept" in note
    assert ws.disk["src/a.py"] == b"x = 3\n"


def test_unclaimed_change_waits_for_the_running_peer(ws):
    mgr = _manager(ws)
    peer = mgr.begin("agent2")
    ws.disk["src/b.py"] = b"y = 5\n"  # written by agent2's still-running command
    mgr.finish(mgr.begin("agent1"), TraceSummary(), ws.status())
    assert mgr._state("src/b.py").version == 1
    mgr.finish(peer, TraceSummary(writes={"src/b.py"}), ws.status())
    assert mgr.files["src/b.py"].version == 2
    assert mgr.files["src/b.py"].last_modified_by == "agent2"


def test_no_op_write_does_not_bump_the_version(ws):
    mgr = _manager(ws)
    _run(mgr, ws, "agent1", writes=["src/a.py"], edit=_set("src/a.py", b"x = 1\n"))
    assert "src/a.py" not in mgr.files or mgr.files["src/a.py"].version == 1


# ---------------------------------------------------------------------------------------------
# Agent wiring
# ---------------------------------------------------------------------------------------------


class _StubModel:
    def format_message(self, role, content, extra=None):
        return {"role": role, "content": content, "extra": extra or {}}

    def format_observation_messages(self, message, outputs, template_vars):
        return [{"role": "tool", "content": o["output"], "extra": {}} for o in outputs]

    def get_template_vars(self):
        return {}

    def serialize(self):
        return {}


class _StubEnv:
    def __init__(self, created=()):
        self._created = list(created)
        self.step = 0

    def execute(self, action):
        return {"output": f"ran {action['command']}", "returncode": 0}

    def created_files(self):
        return self._created

    def get_template_vars(self):
        return {}

    def serialize(self):
        return {}


def _agent(env=None, **config):
    agent = DefaultAgent(_StubModel(), env or _StubEnv(), system_template="s", instance_template="i", **config)
    agent.messages = []
    return agent


def test_all_storm_flags_are_off_by_default():
    cfg = AgentConfig(system_template="s", instance_template="i")
    assert cfg.storm_state_mgmt is False
    assert cfg.storm_intent_annotations is False


def test_step_counter_wording_changes_only_with_storm():
    off = _agent(step_limit=10, step_counter=True)
    off.n_calls = 1
    assert (
        "only work you have pushed and submitted is graded"
        in off.execute_actions({"extra": {"actions": [{"command": "ls"}]}})[-1]["content"]
    )

    on = _agent(step_limit=10, step_counter=True, storm_state_mgmt=True)
    on.n_calls = 1
    text = on.execute_actions({"extra": {"actions": [{"command": "ls"}]}})[-1]["content"]
    assert "shared working tree, which is graded" in text
    assert on.env.step == 1


def test_cleanup_nudge_lists_created_files_once():
    agent = _agent(_StubEnv(created=["repro.py"]), storm_state_mgmt=True, step_limit=100)
    assert agent._nudge_unsubmitted() is True
    assert "repro.py" in agent.messages[-1]["content"]
    assert agent._nudge_unsubmitted() is False


def test_no_cleanup_nudge_without_created_files_or_without_storm():
    assert _agent(_StubEnv(), storm_state_mgmt=True)._nudge_unsubmitted() is False
    assert _agent(_StubEnv(created=["repro.py"]))._nudge_unsubmitted() is False


def test_storm_agents_count_as_published_and_point_to_the_shared_tree():
    class _Comm:
        agent_id = "agent1"

        def has_published(self, peer):
            raise AssertionError("not consulted in storm mode")

    agent = _agent(storm_state_mgmt=True)
    agent.comm = _Comm()
    assert agent._opened_pr() is True
    assert "shared working tree" in agent._peer_work_pointer("agent2")


def test_load_storm_config_only_for_storm_variants(tmp_path):
    ref = tmp_path / "ref.yaml"
    ref.write_text("agent:\n  step_limit: 500\n")
    assert storm.load_storm_config(str(ref)) is None
    assert storm.load_storm_config(None) is None

    variant = tmp_path / "storm.yaml"
    variant.write_text("agent:\n  storm_state_mgmt: true\n  storm_occ: false\nenvironment:\n  container_timeout: 10h\n")
    merged = storm.load_storm_config(str(variant))
    assert merged is not None
    assert merged["agent"]["storm_state_mgmt"] is True
    assert "instance_template" in merged["agent"]  # harness defaults merged in
    settings = StormSettings.from_agent_config(merged["agent"])
    assert settings.occ is False and settings.rollback is True


def _render_storm_prompt(**overrides):
    from jinja2 import StrictUndefined, Template

    values = dict(
        task="T",
        agent_id="agent1",
        agents=["agent1", "agent2"],
        messaging_enabled=True,
        storm_read_cap=5,
        storm_reservation_timeout=30.0,
        storm_intent_annotations=False,
        system="Linux",
        release="r",
        version="v",
        machine="x86_64",
    )
    values.update(overrides)
    return Template(storm.STORM_INSTANCE_TEMPLATE, undefined=StrictUndefined).render(**values)


def test_storm_prompt_renders_without_git_or_pr_instructions():
    text = _render_storm_prompt()
    assert "rolled back" in text
    assert "gh pr create" not in text
    assert "only your own work" not in text
    assert "Editor" not in text
    assert "Intent Comments" not in text


def test_intent_annotations_appear_only_when_the_flag_is_on():
    text = _render_storm_prompt(storm_intent_annotations=True)
    assert "## Intent Comments" in text
    assert "# agent1: <one-line description" in text
    assert "preserve it unless your own task requires changing it" in text
    # Off by default in the agent config and in the STORM variant; on only in storm_intents_medium.yaml.
    assert AgentConfig(system_template="s", instance_template="i").storm_intent_annotations is False
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parents[3]
    assert "storm_intent_annotations" not in (root / "configs/variants/storm_medium.yaml").read_text()
    intents = yaml.safe_load((root / "configs/variants/storm_intents_medium.yaml").read_text())
    assert intents["agent"]["storm_state_mgmt"] is True
    assert intents["agent"]["storm_intent_annotations"] is True
