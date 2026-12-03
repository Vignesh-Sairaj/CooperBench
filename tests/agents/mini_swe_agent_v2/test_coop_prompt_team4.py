"""The coop prompt's 4-agent wording must not change what 2-agent runs see.

The 4-agent text lives in ``{% if many %}...{% else %}<2-agent text>{% endif %}`` branches, plain
``{% if many %}...{% endif %}`` additions, and one ``agents | length > 2`` branch in the system prompt. Rendering for 2 agents must equal rendering
the template with those branches stripped down to their 2-agent text.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml
from jinja2 import StrictUndefined, Template

COOP_YAML = Path(__file__).resolve().parents[3] / "src/cooperbench/agents/mini_swe_agent_v2/config/coop.yaml"
NO_TAG = r"(?:(?!\{%).)*?"  # text containing no other {% ... %} tag
BRANCH = re.compile(r"\{% if (?:many|agents \| length > 2) %\}" + NO_TAG + r"\{% else %\}(.*?)\{% endif %\}", re.DOTALL)
ONLY_MANY = re.compile(r"\{% if many %\}" + NO_TAG + r"\{% endif %\}", re.DOTALL)  # 4-agent-only additions
SET_MANY = "{% set many = agents | length > 2 %}"


def _render(template: str, n_agents: int, messaging: bool, git: bool, **extra) -> str:
    agents = [f"agent{i + 1}" for i in range(n_agents)]
    return Template(template, undefined=StrictUndefined).render(
        task="TASK",
        agent_id="agent2",
        agents=agents,
        messaging_enabled=messaging,
        git_enabled=git,
        system="Linux",
        release="6",
        version="1",
        machine="x86_64",
        **extra,
    )


def _templates() -> dict[str, str]:
    agent = yaml.safe_load(COOP_YAML.read_text())["agent"]
    return {k: agent[k] for k in ("system_template", "instance_template")}


@pytest.mark.parametrize("messaging", [True, False])
@pytest.mark.parametrize("git", [True, False])
@pytest.mark.parametrize("key", ["system_template", "instance_template"])
def test_two_agent_prompt_unchanged(key, messaging, git):
    template = _templates()[key]
    stripped = BRANCH.sub(lambda m: m.group(1), ONLY_MANY.sub("", template)).replace(SET_MANY, "")
    assert "many" not in stripped
    assert _render(template, 2, messaging, git) == _render(stripped, 2, messaging, git)


def test_four_agent_prompt_names_every_colleague():
    t = _templates()
    system = _render(t["system_template"], 4, True, True)
    inst = _render(t["instance_template"], 4, True, True)
    assert "alongside 3 colleagues" in system
    assert "Your colleagues are agent1, agent3, agent4." in inst
    assert "All 4 features pass their tests" in inst
    assert "for b in agent1 agent3 agent4; do" in inst
    assert "Your colleague is" not in inst


def test_four_agent_merge_check_handles_up_to_date_clean_and_conflict(tmp_path: Path):
    """Both 4-agent merge-check loops must not falsely flag a colleague still at base."""
    inst = _render(_templates()["instance_template"], 4, True, True, allow_shared_code_prompt=True)

    block_match = re.search(r"```bash\n(for b in agent1 agent3 agent4; do\n.*?\ndone)\n```", inst, re.DOTALL)
    inline_match = re.search(r"`(for b in agent1 agent3 agent4; do .*?; done)`", inst)
    assert block_match and inline_match
    snippets = [block_match.group(1), inline_match.group(1)]

    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    remote = tmp_path / "remote.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], env=env, check=True)
    subprocess.run(["git", "clone", "-q", str(remote), str(work)], env=env, check=True)

    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=work, env=env, capture_output=True, text=True, check=True).stdout

    (work / "shared.txt").write_text("line1\nline2\nline3\n")
    git("add", "shared.txt")
    git("commit", "-qm", "base")
    git("branch", "-M", "main")
    git("push", "-q", "origin", "main")

    # agent1: clean non-conflicting change; agent3: conflicting edit; agent4: pushed at base only.
    git("checkout", "-q", "-b", "agent1", "main")
    (work / "other.txt").write_text("clean\n")
    git("add", "other.txt")
    git("commit", "-qm", "agent1")
    git("push", "-q", "origin", "agent1")

    git("checkout", "-q", "-b", "agent3", "main")
    (work / "shared.txt").write_text("line1\nagent3\nline3\n")
    git("commit", "-qam", "agent3")
    git("push", "-q", "origin", "agent3")

    git("checkout", "-q", "-b", "agent4", "main")
    git("push", "-q", "origin", "agent4")

    git("checkout", "-q", "-b", "agent2", "main")
    (work / "shared.txt").write_text("line1\nagent2\nline3\n")
    git("commit", "-qam", "agent2")
    git("fetch", "-q", "origin")

    for snippet in snippets:
        proc = subprocess.run(["bash", "-c", snippet], cwd=work, env=env, capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr
        assert "CLEAN with agent1" in proc.stdout
        assert "CONFLICT with agent3" in proc.stdout
        assert "CLEAN with agent4" in proc.stdout
        assert "CONFLICT with agent1" not in proc.stdout
        assert "CONFLICT with agent4" not in proc.stdout
        assert git("status", "--porcelain") == ""


@pytest.mark.parametrize(
    ("variant_name", "expected_thinking"),
    [
        ("message_intents_medium.yaml", "medium"),
        ("message_intents_ref_low.yaml", "low"),
    ],
)
def test_message_intents_variants_render_for_two_and_four_agents(variant_name: str, expected_thinking: str):
    """Reference message_intents configs inherit coop.yaml so 4-agent prompts stay intact."""
    from cooperbench.agents.mini_swe_agent_v2.utils.serialize import recursive_merge

    repo_root = Path(__file__).resolve().parents[3]
    base_cfg = yaml.safe_load(COOP_YAML.read_text())
    overrides = yaml.safe_load((repo_root / "configs" / "variants" / variant_name).read_text())
    assert "instance_template" not in overrides.get("agent", {})
    merged = recursive_merge(base_cfg, overrides)
    assert merged["model"]["model_kwargs"]["thinkingConfig"]["thinkingLevel"] == expected_thinking

    agent_cfg = merged["agent"]
    inst2 = _render(agent_cfg["instance_template"], 2, True, True, message_intents=agent_cfg["message_intents"])
    assert "Your colleague is agent1." in inst2
    assert "Both features pass their tests" in inst2
    assert "--intent <Proposal|Request|Response|ACK|FYI>" in inst2

    inst4 = _render(agent_cfg["instance_template"], 4, True, True, message_intents=agent_cfg["message_intents"])
    assert "Your colleagues are agent1, agent3, agent4." in inst4
    assert "All 4 features pass their tests" in inst4
    assert "All 4 PRs are merged" in inst4
    assert "To tell all of them something, send it to each one." in inst4
    assert "--intent <Proposal|Request|Response|ACK|FYI>" in inst4
    assert "if git merge --no-commit --no-ff origin/$b;" in inst4
    assert "Your colleague is" not in inst4
