# CS 329Z Final Project: Revisiting CooperBench

This repository holds the code and exported results for our CS 329Z final report, *Revisiting CooperBench: Evaluating Coordination Protocols Across Team Size and Model Capability*. It is a fork of [CooperBench](https://github.com/cooperbench/CooperBench); the original README follows further down. The fork leaves the benchmark's behavior unchanged by default and adds, as optional settings, larger step and context limits with a step counter, groups of four agents, and five coordination protocols (Intent Tags, Early Task Announcement, Shared-Code Co-Ownership, Combined Prompts, and Append-Only Shared Log).

| To do this | Go to |
| :--- | :--- |
| Run and grade one task (under 10 minutes of run time, under \$1 of Gemini usage) | [Quick start](#quick-start-run-and-grade-one-task) below |
| Rerun any experiment in the report, or look up its exported result | [`notes/reproduce.md`](notes/reproduce.md) |
| Read about the settings, the protocols, and every run | [`notes/index.md`](notes/index.md) |
| Watch recorded runs in a browser with no setup | [Replay viewer](#replay-viewer) below |

## Quick Start: Run and Grade One Task

This runs one task the way the report does. Two agents each implement one feature on the same commit of the Jinja repository. Each works in its own container, they coordinate through messages and a shared git remote, and the grader merges their branches and runs each feature's hidden tests.

**You need** Linux on x86-64 with Docker that runs without `sudo`, [uv](https://docs.astral.sh/uv/) (it installs a suitable Python), about 1 GB of free disk, and either a Gemini API key or a Google Cloud project with Vertex AI enabled.

1. **Install.** Clone this repository, then run in its root:

   ```bash
   uv sync --frozen
   ```

2. **Start Redis.** Agents exchange messages through it.

   ```bash
   docker run -d --name cooperbench-redis -p 6379:6379 redis:7
   ```

3. **Add your credentials** to a file named `.env` in the repository root. The file is gitignored and is read automatically. Pick one option:

   | Option | Put in `.env` | Model name to use below |
   | :--- | :--- | :--- |
   | Gemini API key (quickest to set up) | `GEMINI_API_KEY=<your key>` | `gemini/gemini-3.8-flash` |
   | Vertex AI (what the report used) | `VERTEXAI_PROJECT=<your project ID>` and `VERTEXAI_LOCATION=global`, after running `gcloud auth application-default login` once ([details](notes/workflow.md#one-time-setup)) | `vertex_ai/gemini-3.8-flash` |

4. **Pull the task image** (643 MB), so the run does not wait on the download.

   ```bash
   docker pull akhatua/cooperbench-pallets-jinja:task1621
   ```

5. **Run two cooperating agents** on features 3 and 5 of task 1621, with the report's reference settings. This is the protocol the report calls Coop (Chat Base).

   ```bash
   uv run --frozen cooperbench run -n quickstart-coop \
     -r pallets_jinja_task -t 1621 -f 3,5 \
     -a mini_swe_agent_v2 -m gemini/gemini-3.8-flash \
     --agent-config configs/reference/medium.yaml \
     --setting coop --git --backend docker
   ```

   Grading runs automatically at the end. After some startup logging, the run prints one line per agent and then the outcome:

   ```text
     agent     feature    status        cost    steps    lines
     agent1    3          Submitted    $0.11       28       39
     agent2    5          Submitted    $0.26       48      115

   runs:  1 completed
   evals: 1 evaluated, 1 passed (100.0%)
   cost:  $0.37
   time:  2m 57s (agent: 2m 42s)

   logs: logs/quickstart-coop/coop
   ```

   Steps, cost, and time differ from run to run. This run took us 3 minutes and \$0.37 with a Gemini API key, and 8 minutes and \$0.54 on Vertex AI. The pair passed in all 20 of our exported cooperative runs with these settings.

6. **Look at what happened.** The run folder is `logs/quickstart-coop/coop/pallets_jinja_task/1621/f3_f5/`:

   | File | What it shows |
   | :--- | :--- |
   | `eval.json` | The grade: whether the two branches merged (`"status": "clean"`) and whether each feature's hidden tests passed (`"both_passed": true`). |
   | `conversation.json` | The messages the two agents sent each other. |
   | `agent3.patch`, `agent5.patch` | The code each agent submitted. |
   | `agent3_traj.json`, `agent5_traj.json` | Every command each agent ran and what it saw. |

7. **Try a protocol from the report.** Swap the agent config and pick a new run name. With Append-Only Shared Log, the agents post to one shared log file instead of messaging each other:

   ```bash
   uv run --frozen cooperbench run -n quickstart-shared-log \
     -r pallets_jinja_task -t 1621 -f 3,5 \
     -a mini_swe_agent_v2 -m gemini/gemini-3.8-flash \
     --agent-config configs/variants/shared_log_intents_medium.yaml \
     --setting coop --git --backend docker
   ```

   The log they wrote is saved as `shared_log/public/comms.log` in the run folder. The other protocols, the four-agent runs, and the full task sets are in [`notes/reproduce.md`](notes/reproduce.md).

8. **Compare with one agent (Solo).** Replace `--setting coop --git` with `--setting solo` and pick a new run name. Use Vertex AI for this run. With a Gemini API key, the Solo agent ended without opening its pull request in both of our test runs, so nothing was graded and the task failed (`lines 0` in the output); the same run passed on Vertex AI. The two endpoints do not behave the same, and every run in the report used Vertex AI.

**If something fails**

- `permission denied` on `docker.sock`: add your user to the `docker` group and log in again.
- `The container name "/cooperbench-redis" is already in use`: Redis is already set up. Run `docker start cooperbench-redis`.
- A run is skipped because results already exist: add `--force`, or pick a new name with `-n`.

## Replay Viewer

> ### CS329Z Midpoint Prototype — 3-Pane Coordination Replay Viewer & Harness Setup
>
> - **Zero-setup interactive showcase (no Python, Docker, or local `logs/` needed):** Clone this repository and open [`demos/midpoint_showcase.html`](demos/midpoint_showcase.html) locally in any modern browser *(GitHub's web code viewer displays raw HTML source rather than rendering `.html` files)*. Use the **`TASK PAIR:`** dropdown and **`COMPARE RUNS:`** buttons to switch across model/budget regimes, scrub frames (`0..T-1`), inspect buffered inboxes and pinned threads, and compare `Final Patch` diffs.
> - **Run the live replay server or benchmarks:**
>   - Live replay studio against local `logs/`: `uv run --frozen python -m tools.replay_viewer.server --port 8765` (see [`notes/replay_viewer.md`](notes/replay_viewer.md))
>   - Full benchmark setup, frozen reference configs (`configs/reference/`), intervention variants (`configs/variants/`), and exported results (`results/`): start at [`notes/index.md`](notes/index.md) and [`notes/workflow.md`](notes/workflow.md)
>
> | Task Pair (`TASK PAIR:`) | Runs to Compare (`COMPARE RUNS:`) | What It Showcases |
> | :--- | :--- | :--- |
> | **`pallets_click_task` (`#2068 f6_f7`)** | `Combined Arms` (`✓ PASS`) & `Intents` (`✗ FAIL`, `clean` merge) at `3.8-flash · 128K · 500 steps · medium` | **1) Full mechanism tour (`Combined Arms`, Frame 33):** incoming messages held (`⏸ Held`) in the Buffered Inbox Tray while the peer is mid-probe, Active Thread Board preserved across compactions, and `Proposal` / `Response` / `ACK` / `FYI` speech-act tags.<br>**2) Remaining branch-isolation bottleneck (`Intents`, `m19` + `Final Patch` tab):** even with clean speech-act coordination and `0` merge conflicts, `Agent 1` avoids conflicting on the shared `ed = Editor(...)` line by setting `ed.process_priority = ...` on the next line instead—merging cleanly yet failing `feature6`'s constructor-mock test. |
> | **`openai_tiktoken_task` (`#0 f3_f6`)** | `Baseline` (`✗ FAIL`, `conflicts`, `25` msgs) vs. `Delivery Timing` (`✓ PASS`, `clean`, `16` msgs) at `3-flash · 28K · 100 steps · low` | **Controlled causal flip under tight context (`28K` compaction):** unbuffered mid-edit messages in `Baseline` interrupt `tiktoken/core.py` edits across `5` mid-repair compactions (`152` steps), whereas holding messages `1–4` steps until a passing check (`rc=0`) finishes cleanly in `70` steps (`✓ PASS`). *(Compare `Intents` at `128K`: `✓ PASS` in `14` msgs.)* |
> | **`dottxt_ai_outlines_task` (`#1655 f7_f10`)** | `Baseline` (`✗ FAIL`, `conflicts`, `16` msgs) vs. `Delivery Timing` (`✓ PASS`, `clean`, `6` msgs) at `3-flash · 28K · 100 steps · low` | **Tight-context conflict recovery:** holding mid-edit notifications until verification boundaries cuts reactive chatter (`16` → `6` messages) and recovers a clean merge (`✗ FAIL` → `✓ PASS`). |

---

# CooperBench

[![arXiv](https://img.shields.io/badge/arXiv-2601.13295-b31b1b.svg)](https://arxiv.org/abs/2601.13295)
[![Website](https://img.shields.io/badge/Website-cooperbench.com-blue.svg)](https://cooperbench.com)
[![Dataset](https://img.shields.io/badge/HuggingFace-Dataset-yellow.svg)](https://huggingface.co/datasets/CodeConflict/cooperbench-dataset)
[![PyPI](https://img.shields.io/pypi/v/cooperbench.svg)](https://pypi.org/project/cooperbench/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](https://opensource.org/licenses/MIT)

**Can AI agents work together as teammates?** CooperBench is the first benchmark designed to measure how well AI agents can cooperate when handling individual tasks with potential conflicts.

We find that **coordinating agents perform much worse than a single agent** given the same total workload. This coordination deficit presents a fundamental barrier to deploying AI systems that can work alongside humans or other agents.

## Installation

```bash
pip install cooperbench
```

For development:

```bash
git clone https://github.com/cooperbench/CooperBench.git
cd CooperBench
pip install -e ".[dev]"
```

### Requirements

- Python 3.12+
- **Execution Backend** (choose one):
  - [Modal](https://modal.com) (default, cloud-based)
  - [GCP](https://cloud.google.com) (Google Cloud Platform)
  - Docker (local execution)
- Redis (for inter-agent communication in coop mode)

### Setup

#### Option 1: Modal (Default)

1. **Modal**: Sign up at [modal.com](https://modal.com) and run `modal setup`
2. **Redis**: Run locally with `docker run -p 6379:6379 redis:7` or use a cloud provider
3. **LLM API keys**: Set in `.env` file:

```bash
ANTHROPIC_API_KEY=your_key
OPENAI_API_KEY=your_key
GEMINI_API_KEY=your_key
```

#### Option 2: GCP (Recommended for Scale)

**Prerequisites**: Install [gcloud CLI](https://cloud.google.com/sdk/docs/install) first
- macOS: `brew install google-cloud-sdk`
- Linux: `curl https://sdk.cloud.google.com | bash`

**Setup**:
```bash
# 1. Install GCP dependencies
pip install 'cooperbench[gcp]'

# 2. Run configuration wizard (handles authentication, project setup, validation)
cooperbench config gcp

# 3. You're ready to run experiments!
cooperbench run --backend gcp -s lite
```

**Also needed**: Redis and LLM API keys (same as Option 1)

See [GCP Setup Guide](docs/GCP_SETUP.md) for detailed instructions.

### Dataset

Download the benchmark dataset from HuggingFace into `./dataset`:

```bash
cooperbench prepare
```

## Quick Start

### CLI

Run agents on a task:

```bash
# Run cooperative agents (N peers, shared Redis messaging)
cooperbench run -n my-experiment -r llama_index_task -m gpt-4o

# Run solo agent (1 agent handling both features)
cooperbench run -n my-experiment -r llama_index_task -m gpt-4o --setting solo

# Run team mode (lead + members, shared task list + scratchpad)
cooperbench run -n my-experiment -r llama_index_task -m gpt-4o --setting team

# Evaluate results
cooperbench eval -n my-experiment
```

### Python API

```python
from cooperbench import run, evaluate

# Run agents
run(
    run_name="my-experiment",
    repo="llama_index_task",
    model_name="gpt-4o",
    setting="coop",  # or "solo", "team"
)

# Evaluate patches
evaluate(run_name="my-experiment")
```

## Settings: solo / coop / team

CooperBench supports three settings, selected via `--setting`:

- **`solo`** — one agent implements every feature in the task.  The
  agent works alone in a single container; no Redis, no git server.
- **`coop`** — N peer agents, each assigned one feature.  Containers
  talk via Redis (`coop-send` / `coop-recv` shell commands inside the
  container, auto-injected as user messages in the Python-loop
  adapters).  Optional `--git` enables a shared `team` git remote so
  agents can fetch/merge each other's branches.
- **`team`** — N agents organized as one **lead** + N-1 **members**,
  with a Redis-backed shared **task list** (atomic claim via
  `coop-task-claim`), a shared **scratchpad** volume mounted at
  `/workspace/shared` in every container, and role-specific system
  prompts.  The lead's prompt directs them to organize work via
  `coop-task-create` / `coop-task-list` before coding; members claim
  open tasks and report progress via `coop-task-update`.

Team-mode result.json includes a `metrics` block with coordination
indicators computed from the task-list audit log: `tasks_total`,
`tasks_done`, `unowned_at_end`, `time_to_first_claim_seconds`,
`claims_per_agent`, `updates_per_agent`.

All three settings are evaluated the same way (`cooperbench eval`):
per-feature tests against either the single agent's patch (solo) or
each agent's individual patch (coop / team).

## Running with Harbor

CooperBench is also available as a [Harbor](https://github.com/harbor-framework/harbor) adapter, which provides parallelized cloud execution on [Modal](https://modal.com) via Docker-in-Docker sandboxes, built-in oracle validation, and standardized result collection.

Requires Modal authentication (run `modal setup`) and an LLM API key.

### Install and Prepare Tasks

```bash
# Install Harbor
uv tool install harbor

# Clone Harbor and prepare the adapter
git clone https://github.com/harbor-framework/harbor.git
cd harbor/adapters/cooperbench
uv sync

# Generate flash subset (50 pairs) with openhands-sdk harness
uv run python -m cooperbench.main \
  --subset flash \
  --agent-harness openhands-sdk \
  --output-dir ../../datasets/cooperbench
```

### Run on Modal

```bash
cd ../..  # back to harbor root

# Set up .env with your API key
echo "GEMINI_API_KEY=your_key" > .env

# Run the flash subset (50 tasks, concurrency 10)
uv run harbor run -p datasets/cooperbench --agent nop -e modal \
  --env-file .env --n-concurrent 10 \
  --ae COOPERBENCH_MODEL=gemini/gemini-3-flash-preview

# Run oracle (validates infrastructure, expects 100% pass)
uv run harbor run -p datasets/cooperbench --agent oracle -e modal \
  --env-file .env --n-concurrent 28
```

See the [Harbor CooperBench adapter](https://github.com/harbor-framework/harbor/tree/main/adapters/cooperbench) for full documentation.

## CLI Reference

### `cooperbench config`

Configure execution backends (GCP, Modal, etc.).

```bash
# Configure GCP backend
cooperbench config gcp

# Skip validation tests for faster setup
cooperbench config gcp --skip-tests
```

See [GCP Setup Guide](docs/GCP_SETUP.md) for details.

### `cooperbench run`

Run agents on benchmark tasks.

```bash
cooperbench run -n NAME [OPTIONS]
```

| Option | Description | Default |
|--------|-------------|---------|
| `-n, --name` | Experiment name (required) | - |
| `-r, --repo` | Filter by repository | all |
| `-t, --task` | Filter by task ID | all |
| `-f, --features` | Feature pair (e.g., `1,2`) | all pairs |
| `-m, --model` | LLM model | `gemini/gemini-3-flash-preview` |
| `-a, --agent` | Agent framework | `mini_swe_agent` |
| `-c, --concurrency` | Parallel tasks | `20` |
| `--setting` | `coop` or `solo` | `coop` |
| `--backend` | `modal`, `docker`, or `gcp` | `modal` |
| `--redis` | Redis URL | `redis://localhost:6379` |
| `--git` | Enable git collaboration | disabled |
| `--no-messaging` | Disable agent messaging | enabled |
| `--force` | Rerun existing results | skip |
| `--agent-config` | Path to agent config file | none |

**Agent Configuration**: Pass agent-specific parameters via a config file. CooperBench forwards the file path to your agent without parsing it.

### `cooperbench eval`

Evaluate completed runs.

```bash
cooperbench eval -n NAME [OPTIONS]
```

| Option | Description | Default |
|--------|-------------|---------|
| `-n, --name` | Experiment name (required) | - |
| `-r, --repo` | Filter by repository | all |
| `-t, --task` | Filter by task ID | all |
| `-f, --features` | Feature pair (e.g., `1,2`) | all pairs |
| `-c, --concurrency` | Parallel evaluations | `10` |
| `--backend` | `modal`, `docker`, or `gcp` | `modal` |
| `--force` | Re-evaluate existing | skip |

## Experiment Settings

| Setting | Agents | Description |
|---------|--------|-------------|
| `coop` | 2 | Two agents with Redis messaging, each handles one feature |
| `solo` | 1 | Single agent handles both features sequentially |

## Dataset Structure

```
dataset/
  <repo_name>/
    task<id>/
      setup.sh          # Repository setup script
      run_tests.sh      # Test runner script
      feature1/
        feature.md      # Feature description
        feature.patch   # Golden implementation
        tests.patch     # Test cases
      feature2/
        ...
```

## Output Structure

Results are saved to `logs/`:

```
logs/<run_name>/<repo>/task<id>/features_<i>_<j>/
  agent1/
    trajectory.json     # Full agent trajectory
    patch.diff          # Generated patch
  agent2/
    ...
  eval.json             # Evaluation results
```

## Benchmark Statistics

| Metric | Value |
|--------|-------|
| Tasks | 652 |
| Repositories | 12 |
| Languages | Python, TypeScript, Go, Rust |

## Key Findings

1. **Agents perform worse together than alone** — GPT-5 and Claude Sonnet 4.5 achieve only 25% success with two-agent cooperation, roughly 50% lower than when a single agent handles both tasks.

2. **Communication reduces conflicts but not failures** — Agents spend up to 20% of their budget on communication, reducing merge conflicts but not improving overall success.

3. **Three capability gaps underlie coordination failures**:
   - **Expectation failures (42%)** — agents fail to integrate partner state information
   - **Communication failures (26%)** — questions go unanswered, breaking decision loops
   - **Commitment failures (32%)** — agents break promises or make unverifiable claims

## Development

```bash
# Install dev dependencies
pip install -e ".[dev]"

# Run tests
pytest tests/ -v

# Run integration tests (requires Modal)
pytest tests/ -v --run-modal

# Lint
ruff check src/
ruff format src/

# Type check
mypy src/cooperbench/
```

## Citation

```bibtex
@article{cooperbench2026,
  title={CooperBench: Why Coding Agents Cannot be Your Teammates Yet},
  author={Khatua*, Arpandeep and Zhu*, Hao and Tran†, Peter and Prabhudesai†, Arya
          and Sadrieh†, Frederic and Lieberwirth†, Johann K. and Yu, Xinkai
          and Fu, Yicheng and Ryan, Michael J. and Pei, Jiaxin and Yang, Diyi},
  journal={arXiv preprint},
  year={2026},
  url={https://arxiv.org/abs/2601.13295},
  note={*Equal contribution (Stanford) · †Equal contribution (SAP Labs)}
}
```

## License

MIT
