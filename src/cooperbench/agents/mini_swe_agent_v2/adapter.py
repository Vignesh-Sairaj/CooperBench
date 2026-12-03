"""Mini-SWE-Agent v2 adapter for CooperBench.

This adapter wraps the mini-swe-agent v2 framework (tool-calling version)
to conform to the AgentRunner interface used by CooperBench.
"""

import logging
from pathlib import Path

import yaml

from cooperbench.agents import AgentResult
from cooperbench.agents.mini_swe_agent_v2.agents.default import DefaultAgent
from cooperbench.agents.mini_swe_agent_v2.agents.shared_log import (
    CONTAINER_META_DIR,
    CONTAINER_POST_LOG_PATH,
    allowed_tags_for_taxonomy,
    render_post_log_script,
)
from cooperbench.agents.mini_swe_agent_v2.config import get_config_path
from cooperbench.agents.mini_swe_agent_v2.connectors import GitConnector
from cooperbench.agents.mini_swe_agent_v2.connectors.messaging import MessagingConnector
from cooperbench.agents.mini_swe_agent_v2.models.litellm_model import LitellmModel
from cooperbench.agents.mini_swe_agent_v2.utils.serialize import recursive_merge
from cooperbench.agents.registry import register
from cooperbench.team_harness import (
    COOP_TASK_SCRIPT_PATH,
    INSTALL_SNIPPET_PATH,
    TeamHarnessConfig,
    TeamSession,
)

logger = logging.getLogger(__name__)


def _install_shared_log_cli_in_container(env) -> None:
    """Install the pure-bash ``post_log`` helper at ``/usr/local/bin/post_log``."""
    from cooperbench.agents._coop.runtime import write_file_in_container

    write_res = write_file_in_container(env, CONTAINER_POST_LOG_PATH, render_post_log_script())
    if write_res.get("returncode", 0) != 0:
        raise RuntimeError(f"Failed to write {CONTAINER_POST_LOG_PATH}: {write_res.get('output', '')}")
    chmod_res = env.execute({"command": f"chmod 755 {CONTAINER_POST_LOG_PATH}"})
    if chmod_res.get("returncode", 0) != 0:
        raise RuntimeError(f"Failed to chmod {CONTAINER_POST_LOG_PATH}: {chmod_res.get('output', '')}")


def _install_team_cli_in_container(env) -> None:
    """Drop the team CLI scripts into the v2 agent's container and
    create the ``coop-task-*`` shell wrappers.

    Mirrors what the Claude Code adapter does at setup time, but
    inlined here because v2 doesn't have a templated setup.sh — it
    just `sleep 2h`s an arbitrary image.  Best-effort: any step that
    fails just logs a warning, so a broken team-CLI install doesn't
    block the run.  Env vars (``CB_TEAM_*``) are pushed onto the
    DockerEnvironment's container env at start-time, so this helper
    only needs to install the binaries — not configure the shell.
    """
    from cooperbench.agents._coop.runtime import write_file_in_container

    try:
        write_file_in_container(env, "/tmp/cb-coop-task.py", COOP_TASK_SCRIPT_PATH.read_text())
        write_file_in_container(env, "/tmp/cb-team-install.sh", INSTALL_SNIPPET_PATH.read_text())
        env.execute(
            {
                "command": (
                    "pip install --quiet --disable-pip-version-check redis >/dev/null 2>&1 "
                    "|| pip3 install --quiet --disable-pip-version-check redis >/dev/null 2>&1 "
                    "|| true; "
                    "bash /tmp/cb-team-install.sh"
                )
            },
            timeout=120,
        )
    except Exception as e:  # noqa: BLE001 -- best-effort
        logger.warning("team CLI install in v2 container failed: %s", e)


@register("mini_swe_agent_v2")
class MiniSweAgentV2Runner:
    """Adapter for mini-swe-agent v2 framework (tool-calling)."""

    def run(
        self,
        task: str,
        image: str,
        *,
        agent_id: str = "agent",
        model_name: str = "gpt-4o",
        agents: list[str] | None = None,
        comm_url: str | None = None,
        git_server_url: str | None = None,
        git_enabled: bool = False,
        messaging_enabled: bool = True,
        config: dict | None = None,
        agent_config: str | None = None,
        log_dir: str | None = None,
        team_role: str | None = None,
        team_id: str | None = None,
        task_list_url: str | None = None,
        team_features: TeamHarnessConfig | None = None,
        **kwargs,
    ) -> AgentResult:
        """Run mini-swe-agent v2 on a task.

        When team-mode kwargs (``team_role``, ``team_id``,
        ``task_list_url``) are set, the adapter attaches a
        ``TeamPoller`` to the agent so each ``step()`` injects a fresh
        team-task-list summary as a user message before the LLM call —
        the same shape as the existing inbox-poll hook.
        """
        is_team = bool(team_role and team_id and task_list_url and agents and len(agents) > 1)

        team_session: TeamSession | None = None
        if is_team:
            team_session = TeamSession(
                run_id=team_id or "",
                redis_url=task_list_url or "",  # host-side URL; env_for() rewrites
                agents=list(agents or []),
                team_volume=str((config or {}).get("team_volume") or ""),
                config=team_features or TeamHarnessConfig(),
            )
            # Append the team-specific task-list section to the task
            # so the LLM sees the coop-task-* CLI + role-specific
            # workflow in its first user turn.  v2's existing coop
            # template already covers messaging / git / submission;
            # we add ONLY the task-list piece.
            section = team_session.prompt_section(agent_id=agent_id)
            if section:
                task = task + "\n\n---\n\n" + section

        # auto_refresh poller (None when feature disabled).
        team_poller = team_session.loop_poller(agent_id=agent_id) if team_session else None
        # Load coop config when multiple agents, otherwise solo config.
        is_coop = bool(agents) and len(agents) > 1
        config_name = "coop" if is_coop else "solo"
        config_path = get_config_path(config_name)
        with open(config_path) as f:
            default_config = yaml.safe_load(f)

        # If the caller passed an agent_config YAML path, deep-merge its
        # `config:` block into the defaults.  This is what CooperBench's
        # ``--agent-config`` flag forwards to the adapter.
        if agent_config:
            try:
                with open(agent_config) as f:
                    overrides = yaml.safe_load(f) or {}
                default_config = recursive_merge(default_config, overrides.get("config", overrides))
            except FileNotFoundError:
                logger.error(f"agent_config file not found: {agent_config}")
            except Exception as e:
                logger.error(f"Error loading agent_config {agent_config}: {e}")

        # Deep-merge passed config overrides into default config so that partial
        # overrides (e.g. only agent.compaction_enabled) don't clobber sibling keys.
        if config is not None:
            default_config = recursive_merge(default_config, config)

        agent_cfg = default_config.get("agent", {})
        model_cfg = default_config.get("model", {})
        env_cfg = default_config.get("environment", {})
        backend = default_config.get("backend", "docker")

        shared_log_enabled = bool(agent_cfg.get("shared_log")) and is_coop
        shared_log_taxonomy = str(agent_cfg.get("shared_log_taxonomy", "intents"))
        shared_log_path = str(agent_cfg.get("shared_log_path", "/shared/comms.log"))
        if shared_log_enabled:
            allowed_tags_for_taxonomy(shared_log_taxonomy)
            if agent_cfg.get("storm_state_mgmt"):
                raise ValueError("shared_log and storm_state_mgmt cannot both be enabled")
            if backend != "docker":
                raise RuntimeError(f"shared_log supports docker backend only, got {backend!r}")

        # Opt-in STORM shared workspace (coop only): the runner owns one container per pair and the
        # agent runs its commands there through a tracing wrapper. See storm.py.
        storm_session = None
        if agent_cfg.get("storm_state_mgmt"):
            if not is_coop:
                agent_cfg = {**agent_cfg, "storm_state_mgmt": False}
            elif is_team:
                raise ValueError("storm_state_mgmt supports the coop setting only, not team")
            else:
                from cooperbench.agents.mini_swe_agent_v2 import storm

                storm_session = storm.get_session(default_config.get("storm_session_id"))
                if storm_session is None:
                    raise RuntimeError(
                        "storm_state_mgmt is on but no shared session was registered for this pair; "
                        "STORM runs must go through the coop runner (cooperbench run --setting coop)"
                    )
                agent_cfg = {
                    **agent_cfg,
                    "system_template": storm.STORM_SYSTEM_TEMPLATE,
                    "instance_template": storm.STORM_INSTANCE_TEMPLATE,
                }

        # Create environment based on backend
        env_kwargs = {
            "image": image,
            "cwd": "/workspace/repo",
            "timeout": 10800,
        }
        # Opt-in: let a config keep containers alive longer than the 2h default, for long runs
        # (for example 500 steps). Without this, `environment.container_timeout` was ignored.
        if env_cfg.get("container_timeout"):
            env_kwargs["container_timeout"] = str(env_cfg["container_timeout"])
        container_env = dict(env_cfg.get("env") or {})
        # In team mode, propagate the CB_TEAM_* env vars into every
        # docker-exec the agent does so ``coop-task-*`` works without
        # needing the agent to remember to set them.
        if team_session is not None:
            container_env.update(team_session.env_for(agent_id))
        if shared_log_enabled:
            container_env.update(
                {
                    "CB_AGENT_ID": agent_id,
                    "CB_SHARED_LOG_PATH": shared_log_path,
                    "CB_SHARED_LOG_TAXONOMY": shared_log_taxonomy,
                    "CB_SHARED_LOG_META_DIR": CONTAINER_META_DIR,
                }
            )
        if container_env:
            env_kwargs["env"] = container_env

        if storm_session is not None:
            env = storm_session.agent_env(agent_id)
        elif backend == "docker":
            from cooperbench.agents.mini_swe_agent_v2.environments.docker import DockerEnvironment

            if config and config.get("git_network"):
                env_kwargs["network"] = config["git_network"]
            # Need host.docker.internal mapping so the in-container
            # coop-task-* CLI can reach Redis on the host (same as
            # claude_code / codex adapters).  Also mount the shared
            # team scratchpad if the feature is enabled.
            if team_session is not None:
                run_args = list(env_kwargs.get("run_args") or ["--rm"])
                if "--add-host=host.docker.internal:host-gateway" not in run_args:
                    run_args.append("--add-host=host.docker.internal:host-gateway")
                run_args.extend(team_session.scratchpad_mount_args())
                env_kwargs["run_args"] = run_args
            if shared_log_enabled:
                shared_log_dir_raw = str((config or {}).get("shared_log_dir") or "").strip()
                if not shared_log_dir_raw:
                    raise RuntimeError("shared_log requires shared_log_dir in config")
                shared_log_dir = Path(shared_log_dir_raw)
                shared_mount_dir = str(Path(shared_log_path).parent)
                run_args = list(env_kwargs.get("run_args") or ["--rm"])
                run_args.extend(
                    [
                        "-v",
                        f"{shared_log_dir / 'public'}:{shared_mount_dir}:rw",
                        "-v",
                        f"{shared_log_dir / 'meta'}:{CONTAINER_META_DIR}:rw",
                    ]
                )
                env_kwargs["run_args"] = run_args
            env = DockerEnvironment(**env_kwargs)
        else:
            from cooperbench.agents.mini_swe_agent_v2.environments.modal import ModalEnvironment

            env = ModalEnvironment(**env_kwargs)

        # Setup messaging connector if enabled
        comm = None
        use_messaging = messaging_enabled and comm_url and agents and len(agents) > 1 and not shared_log_enabled
        if use_messaging:
            comm = MessagingConnector(agent_id=agent_id, agents=agents, url=comm_url)

        # Register only the bash tool with the model.  send_message is
        # intercepted by DefaultAgent.execute_actions from inside the bash
        # command string (``send_message <recipient> <<'MSG' ... MSG``).
        # Exposing a separate send_message tool confuses smaller models
        # into alternating between tools unreliably.
        #
        # Azure OpenAI: when AZURE_OPENAI_* is set, point litellm at the
        # Azure deployment via the openai-compatible provider (model
        # openai/<deployment> + api_base + api_key folded into model_kwargs).
        from cooperbench.agents._azure import azure_litellm_model, resolve_azure_config

        azure = resolve_azure_config()
        if azure:
            model_name = azure_litellm_model(model_name)
            model_kwargs = dict(model_cfg.get("model_kwargs") or {})
            model_kwargs.update({"api_base": azure["endpoint"], "api_key": azure["api_key"]})
            model_cfg = {**model_cfg, "model_kwargs": model_kwargs}
        model = LitellmModel(model_name=model_name, **model_cfg)

        # Always set up a git connector. Coop points it at the shared server; solo gets a
        # bare repo in its own sandbox. Both then submit by opening a PR, so there is one
        # submission path rather than two that can drift apart. The STORM shared workspace is
        # the exception: there are no branches, and the runner grades the shared tree.
        git_connector = None
        if storm_session is None:
            git_connector = GitConnector(
                agent_id=agent_id,
                agents=agents or [agent_id],
                server_url=git_server_url if (git_enabled and git_server_url) else "",
            )
            git_connector.setup(env)

        if shared_log_enabled:
            _install_shared_log_cli_in_container(env)

        # Setup team CLI in the container if either of its consumers
        # (the task_list or the typed protocol verbs) is active.  Both
        # share the same helper.
        if team_session is not None and (team_session.config.task_list or team_session.config.protocol):
            _install_team_cli_in_container(env)

        # Create agent with template variables for collaboration
        extra_vars = {
            "agent_id": agent_id if (agents and len(agents) > 1) else None,
            "agents": agents if agents else [],
            "git_enabled": git_enabled,
            "messaging_enabled": messaging_enabled and not shared_log_enabled,
            "shared_log": shared_log_enabled,
            "shared_log_taxonomy": shared_log_taxonomy,
            "shared_log_path": shared_log_path,
            "announce_task_prompt": bool(agent_cfg.get("announce_task_prompt", False)),
            "allow_shared_code_prompt": bool(agent_cfg.get("allow_shared_code_prompt", False)),
        }

        agent = DefaultAgent(
            model=model,
            env=env,
            comm=comm,
            agent_id=agent_id,
            **agent_cfg,
        )
        agent.extra_template_vars.update(extra_vars)
        # Auto-refresh of the shared task list between LLM calls when
        # team mode is active.  step() picks this up as ``agent.team_poller``.
        if team_poller is not None:
            agent.team_poller = team_poller

        # Run agent
        error_msg = None
        result = {}
        try:
            result = agent.run(task=task)
            status = result.get("exit_status", "Submitted")
        except Exception as e:
            status = "Error"
            error_msg = str(e)

        # The submitted artifact is the agent's PR, not a local file. Reading a local
        # patch.txt let an agent submit work it had never shared, so its colleague could not
        # see what was coming and the shared remote had nothing to show. The PR is pushed, so
        # what gets graded is exactly what the other agent could read.
        patch = ""
        try:
            from cooperbench.agents._coop.runtime import normalize_patch

            if git_connector is not None:
                raw = git_connector.submitted_patch(env)
                patch = normalize_patch(raw)
        except Exception:
            pass

        # Save full trajectory (includes segments when compaction occurred)
        if log_dir and agent._compaction_count > 0:
            traj_path = Path(log_dir) / f"{agent_id}_full_traj.json"
            agent.save(traj_path)
            logger.info(
                f"[{agent_id}] Full trajectory with segments saved to {traj_path} "
                f"({agent._compaction_count} compaction(s))"
            )

        # Cleanup
        env.cleanup()

        # Tool-calling assistant turns leave content=None (the body lives in
        # tool_calls).  CooperBench's downstream conversation extractor does
        # ``"send_message" in content`` which raises TypeError on None — coerce
        # to "" before returning.
        sanitized_messages = []
        for msg in agent.messages:
            if msg.get("content") is None:
                msg = {**msg, "content": ""}
            sanitized_messages.append(msg)

        return AgentResult(
            status=status,
            patch=patch,
            cost=agent.cost,
            steps=agent.n_calls,
            messages=sanitized_messages,
            sent_messages=agent.sent_messages,
            error=error_msg,
        )
