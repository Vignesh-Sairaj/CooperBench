# Multi-Agent Log Replay Viewer

An interactive visual studio to inspect and scrub `solo` (`n=1`), `n=2`, and `n=4` (`team4`) CooperBench trajectories side-by-side across communication channels (`send_message` chat, append-only `shared_log`, DeLM context boards, STORM OCC workspaces, and prompt-norm arms), inspect per-feature evaluation outcomes and anomalies, and jump directly to curated Story Highlights.

## Quick Start

Launch the viewer web server from the repository root:

```bash
uv run --frozen python -m tools.replay_viewer.server --port 8765
```

To also include runs from external log directories (such as DeLM experiment outputs stored outside `logs/`), pass `--extra-logs-dir` (repeatable) or set `COOPERBENCH_EXTRA_LOGS_DIRS` (colon-separated paths):

```bash
uv run --frozen python -m tools.replay_viewer.server --port 8765 --extra-logs-dir /path/to/external/logs
```

Open [http://127.0.0.1:8765](http://127.0.0.1:8765) in any modern browser.

### Command-Line Options

| Flag | Default | Description |
| :--- | :--- | :--- |
| `--port <int>` | `8765` | Port to bind the local HTTP server. |
| `--host <ip>` | `127.0.0.1` | Network interface to bind. |
| `--repo-root <path>` | Auto-detected | Repository root directory holding `logs/`, `results/`, and `dataset/`. Works automatically in both standard checkouts and git worktrees. |
| `--extra-logs-dir <path>` | _None_ | Repeatable path to an external logs root to scan alongside `logs/`. Also reads `COOPERBENCH_EXTRA_LOGS_DIRS`. |
| `--export-html <file.html>` | _None_ | Compiles a standalone, self-contained HTML bundle with delta-compressed trajectories and story traces, exiting without starting the server. |
| `--export-site <dir>` | _None_ | Exports a static GitHub Pages bundle (`index.html`, `.nojekyll`, `data/{index,runs,story_traces}.json`, and lazy-loaded `data/replays/*.json`). |
| `--story-traces-only` | `false` | Limits `--export-html` or `--export-site` to the curated primary and compare runs listed in `story_traces.json`. |
| `--runs <patterns...>` | _All_ | Optional run-name filters for static export (for example, `--runs delivery-timing stepcounter`). |
| `--pairs <patterns...>` | _All_ | Optional task-pair filters for static export (for example, `--pairs outlines 1655`). |

## Story Highlights & Multi-Facet Browser

- **Story Highlights (`/api/story-traces` + `tools/replay_viewer/story_traces.json`)**: Lists 11 curated story traces covering compaction budget starvation, weak- and strong-model prompt-norm rescues, `n=4` shared-log polling vs. `FACT`/`FAIL` tag collapse, DeLM board pre-seeding and wait spirals, STORM OCC rollbacks vs. soft isolation, and 10-second host startup timeout flakes. Clicking **Open Trace** jumps straight to the trace with clickable recommended step chips and one-click comparison against its paired baseline/counterpart run.
- **Browse & Filter Drawer**: Multi-facet filtering across Model (`3-flash`, `3.8-flash`, `4-neon`), Team Size (`n=1`, `n=2`, `n=4`), Intervention arm, Outcome (`All Passed`, `Failed`, `Merge Conflicts`, `Identical Merge`, `Timeout Flake`), Source (`Local`, `Shared Symlink`, `External`), text search, and an opt-in **Show shard runs** toggle (unchecked by default).

## Standalone HTML & Static Site Export

Both `--export-html` and `--export-site` apply `delta_v1` timeline compression (emitting incremental `messages_delta` and `threads_delta` updates instead of repeating full channel lists on every frame) and scrub host-specific machine paths before writing files.

### Static Site Bundle for GitHub Pages (`--export-site`)

To build a lightweight hosted site with lazy-loaded replay JSON files and Story Trace #1 auto-loaded on startup:

```bash
uv run --frozen python -m tools.replay_viewer.server \
  --export-site docs_site \
  --story-traces-only \
  --extra-logs-dir path/to/external/logs
```

This writes `index.html`, `.nojekyll`, `data/runs.json`, `data/index.json`, `data/story_traces.json`, and `data/replays/*.json`, filtering `runs`, `pairs`, and `story_traces` to only exported replays so there are no dead links.

### Self-Contained HTML File (`--export-html`)

To generate a portable, self-contained report that runs in any browser without needing Python or network access:

```bash
# Export all runs for a specific showcase task pair:
uv run --frozen python -m tools.replay_viewer.server \
  --export-html replay_outlines_1655.html \
  --pairs outlines 1655

# Export a comparison across baseline and delivery-timing:
uv run --frozen python -m tools.replay_viewer.server \
  --export-html replay_delivery_vs_baseline.html \
  --runs delivery-timing stepcounter \
  --pairs jinja 1559
```

The exported HTML file contains all pre-compiled timeline events, channel streams, story traces, and diffs, so it can be emailed or opened locally by double-clicking.

### Pre-Built Midpoint Showcase (`demos/midpoint_showcase.html`)

[`demos/midpoint_showcase.html`](../demos/midpoint_showcase.html) bundles 12 pre-compiled replays (`3` task pairs x `4` runs spanning both the constrained `3-flash · 28K · 100 steps · low` regime and the frozen `3.8-flash · 128K · 500 steps · medium` reference regime) so teammates and course staff can open it directly in a browser without local `logs/`:

| Task Pair | Highlighted Comparison | Takeaway |
| :--- | :--- | :--- |
| `pallets_click_task` (`#2068 f6_f7`) | `Combined Arms` (`PASS`) vs. `Intents` (`FAIL`, `clean`) at `3.8-flash · 128K · 500 steps · medium` | `Combined Arms` (Frame 33) demonstrates live inbox buffering (`Held`), pinned threads across compaction, and speech-act tags; `Intents` (`m19` + `Final Patch` tab) shows why single-line shared-call-site conflict avoidance (`ed = Editor(...)`) still causes `0`-conflict test failures under symmetric branch isolation. |
| `openai_tiktoken_task` (`#0 f3_f6`) | `Baseline` (`FAIL`) vs. `Delivery Timing` (`PASS`) at `3-flash · 28K · 100 steps · low` | Unbuffered mid-edit arrivals in `Baseline` trigger `5` mid-repair compactions (`152` steps, merge conflict), whereas holding messages until `rc=0` verification passes cleanly in `70` steps (`16` msgs). |
| `dottxt_ai_outlines_task` (`#1655 f7_f10`) | `Baseline` (`FAIL`) vs. `Delivery Timing` (`PASS`) at `3-flash · 28K · 100 steps · low` | Buffering mid-edit arrivals cuts reactive chatter (`16` -> `6` messages) and flips a merge conflict into a clean pass. |

## Local & External Log Discovery (`logs/`)

Raw logs (`logs/<run_name>/`) are gitignored and kept on local disk (see [logs_archive.md](logs_archive.md)). When `logs/<run_name>/` or `--extra-logs-dir` entries are present locally, the viewer discovers `solo`, `coop`, and `team` runs automatically on startup (skipping unreadable subdirectories without crashing); pass `?refresh=1` on `/api/runs`, `/api/index`, or `/api/story-traces` to invalidate the in-memory index cache. To share a visual trace without copying raw `logs/`, use `--export-html` above.

## Multi-Agent Studio Layout Overview

### Top Header, Anomalies & Cross-Run Comparison
- **Active Run Badges**: Displays the setting (`coop --git`, `coop (no git)`, `solo`, `team`), team size (`n=1`, `n=2`, `n=4`), model, budget regime (`128K · 500 steps · medium` vs. `28K · 100 steps · low`), intervention arm, source label, merge status, wall duration, total cost, and compaction count.
- **Per-Feature Pills & Anomaly Banners**: Click any feature pill (`f3 PASS`, `f9 FAIL`) to inspect its test counts and tail output inline. When detected, evaluation anomalies (such as 10-second server startup timeout flakes or runaway command hangs) render an alert banner with a direct **Jump to Step** action.
- **`COMPARE RUNS:` Bar & Side-by-Side Delta**: Lists every run sharing the exact `(repo, task_id, features)` tuple, with `vs` comparison buttons that render a side-by-side metric delta strip (`Outcome`, `Merge`, `Steps`, `Duration`, `Cost`, `Messages`).

### 1. Synchronized Team Swimlanes (`n >= 3`) & Agent Panes
- **Swimlane Bar (`n=4`)**: Displays one synchronized timeline lane per agent with tick markers for compactions, messages/log posts/board writes, reads/waits, and STORM rollbacks. Switch between **`2 Pinned + Center`** (pin any 2 agents to Left/Right panes) and **`All 4 + Center`** (stacked left/right pairs).
- **Agent Pane Header & Tabs**: Shows assigned feature ID (`agent{idx}_full_traj.json` vs. `agent{feature_id}_traj.json` / `.patch` resolved transparently), pass/fail status, collapsible specification (`feature.md`), live action phase, exit code, tokens, held inbox tray, inline compaction boundary callouts, and three tabs: **Live Steps & Feed**, **Final Patch**, and **Compactions**.

### 2. Adaptive Center Pane
- **`chat` Mode**: Sticky active thread board and speech-act conversation feed across 2 to 4 agents with intent tags (`Proposal`, `Request`, `Response`, `ACK`, `FYI`), reply links, delivery timing badges, and shared-code coordination chips.
- **`shared_log` Mode**: Live read-pattern counters (`cat`, `tail`, `grep`, `wc`, `sed`, `head`), characters ingested, tag distribution chips (`FYI`/`REQUEST`/`RESPONSE`/`PROPOSAL`/`ACK` vs. `FACT`/`FAIL`), and append-only log posts interleaved with read polls.
- **`delm` Mode**: Pre-seeded vs. blind-queue indicator, live wait/timeout telemetry (`Waits`, `Timeouts`, `Waited` seconds), reconstructed task queue and agent statuses, and collapsible consecutive `read --wait` timeouts.
- **`storm` Mode**: OCC rollback vs. soft-isolation indicator, live `Writes`/`Rollbacks`/`Would-Reject`/`Blocked Cmds` counters, rollback stale-dependency details, and interleaved chat messages.
- **`solo` Mode**: Single-agent execution paired with per-feature evaluation breakdown and test output tails.

### 3. Bottom Scrubber & Transport Controls
- **Scrubber Track**: Clickable progress bar spanning frames `0` to `T-1` with color-coded markers for messages/posts, held flushes, compactions, nudges, STORM rejections, and DeLM wait timeouts.
- **Transport Controls**: Play/Pause (`Space`), Step Previous (`Left Arrow`), Step Next (`Right Arrow`), `Home`/`End`, playback speeds (`0.5x` to `10x`), and context-aware jump moments tailored to the active channel mode.
