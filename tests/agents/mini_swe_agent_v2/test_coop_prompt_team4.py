"""The coop prompt's 4-agent wording must not change what 2-agent runs see.

The 4-agent text lives in ``{% if many %}...{% else %}<2-agent text>{% endif %}`` branches, plain
``{% if many %}...{% endif %}`` additions, and one ``agents | length > 2`` branch in the system prompt. Rendering for 2 agents must equal rendering
the template with those branches stripped down to their 2-agent text.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml
from jinja2 import StrictUndefined, Template

COOP_YAML = Path(__file__).resolve().parents[3] / "src/cooperbench/agents/mini_swe_agent_v2/config/coop.yaml"
NO_TAG = r"(?:(?!\{%).)*?"  # text containing no other {% ... %} tag
BRANCH = re.compile(r"\{% if (?:many|agents \| length > 2) %\}" + NO_TAG + r"\{% else %\}(.*?)\{% endif %\}", re.DOTALL)
ONLY_MANY = re.compile(r"\{% if many %\}" + NO_TAG + r"\{% endif %\}", re.DOTALL)  # 4-agent-only additions
SET_MANY = "{% set many = agents | length > 2 %}"


def _render(template: str, n_agents: int, messaging: bool, git: bool) -> str:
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
