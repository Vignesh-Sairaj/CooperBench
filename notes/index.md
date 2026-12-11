# Project Notes

A map of the notes in this folder.

## Setup and Running

| Note | What it covers |
| :--- | :--- |
| [workflow.md](workflow.md) | Start here: setup, running a benchmark (including parallel runs), and exporting results. |
| [reproduce.md](reproduce.md) | Rerunning the final report: report names mapped to configs and commands, what a run costs, and where each reported number is exported. |
| [model_config.md](model_config.md) | The frozen reference settings every run uses, and how to run them. Kept short. |
| [concurrency.md](concurrency.md) | How many pairs to run at once per GCP project, rate limits, and why `coop` stays low. |
| [harness_limits.md](harness_limits.md) | How the harness's step limit, compaction, and grading differ from real coding agents, and harness bugs we hit. |
| [logs_archive.md](logs_archive.md) | Local `logs/<run_name>/` directory layout and files per task pair. |
| [results_format.md](results_format.md) | Run naming and the files in `results/<run_name>/`. |
| [replay_viewer.md](replay_viewer.md) | 3-pane log replay viewer for scrubbing multi-agent trajectories and coordination. |
| [tasks.md](tasks.md) | Open and finished tasks. |

## Experiments and Results

| Note | What it covers |
| :--- | :--- |
| [runs.md](runs.md) | Every benchmark run: settings, the question it answers, result, and a link to its summary. |
| [baseline_ablation_flash10.md](baseline_ablation_flash10.md) | Step limit and compaction experiments on `flash_10`: why we ran them and what we concluded. |
| [model_thinking_stepcounter_flash10.md](model_thinking_stepcounter_flash10.md) | Two Gemini models at different thinking levels, the per-turn step counter, and the `team` baseline on `flash_10`. |
| [saturation_flash.md](saturation_flash.md) | 50-pair `flash` saturation runs (`solo` vs. `coop --git` at `low` and `high`, plus `team` at `low`). |
| [pallets_click_2068.md](pallets_click_2068.md) | Why `pallets_click_task/2068` accounts for 4 of the 5 `solo`-only wins over `coop --git` on `lite` (single-line `Editor(...)` conflict-avoidance workarounds). |

## Coordination Interventions

| Note | What it covers |
| :--- | :--- |
| [communication_interventions.md](communication_interventions.md) | Opt-in message delivery timing, thread tracking across compactions, and speech-act intent tags: design, lineage, flags, and variant configs. |
| [communication_ablations.md](communication_ablations.md) | Communication ablation and 50-pair `flash` results across `gemini-3-flash-preview` and `gemini-3.8-flash`: what helped each model and why. |
| [storm_shared_workspace.md](storm_shared_workspace.md) | Opt-in STORM-style shared workspace: both agents in one tree, traced bash commands, and rollback of edits based on an outdated view. |
| [team_size.md](team_size.md) | Three- and four-agent groups (`team3_*`, `team4_flash`, `team4_core`): how groups are sampled, the every-feature-must-pass rule, and how to run them against `solo`. |
