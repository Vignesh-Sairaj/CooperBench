# Reproducing the Final Report

How to rerun the experiments in our CS 329Z final report, and where the reported numbers are stored in this repository. To run a single task first, follow the quick start in the [README](../README.md#quick-start-run-and-grade-one-task).

## Names in the Report and in This Repository

A **task** is a set of features that are all specified against one repository commit. A run gives two features (a **pair**) or four features (a **group**) of one task to the agents.

| Task set in the report | Subset name | Size |
| :--- | :--- | :--- |
| Two-agent set | `flash` | 50 pairs from 20 tasks in 11 repositories |
| Four-agent set | `team4_flash` | 50 groups from 28 tasks in 12 repositories |

| Model in the report | `MODEL` value | Name used in run names |
| :--- | :--- | :--- |
| Gemini 3 Flash | `vertex_ai/gemini-3-flash-preview` | `gemini-3-flash` |
| Gemini 3.8 Flash | `vertex_ai/gemini-3.8-flash` (default) | `gemini-3-8-flash` |
| Gemini 4 Neon | `vertex_ai/gemini-4-neon` | `gemini-4-neon` |

Every protocol uses the reference settings (500 steps per agent, history summarized at 128K tokens, a step counter, `medium` thinking). A protocol is selected by the setting and the agent config file:

| Protocol in the report | Setting | Agent config | Run name ends in |
| :--- | :--- | :--- | :--- |
| Solo | `solo` | `configs/reference/medium.yaml` (default) | `-ref` |
| Coop (Chat Base) | `coop --git` | `configs/reference/medium.yaml` (default) | `-ref` |
| Intent Tags | `coop --git` | `configs/variants/message_intents_medium.yaml` | `-ref-intents` |
| Early Task Announcement | `coop --git` | `configs/variants/announce_task_medium.yaml` | `-ref-announce-task` |
| Shared-Code Co-Ownership | `coop --git` | `configs/variants/allow_shared_code_medium.yaml` | `-ref-allow-shared-code` |
| Combined Prompts | `coop --git` | `configs/variants/collab_prompt_medium.yaml` | `-ref-collab-prompt` |
| Append-Only Shared Log | `coop --git` | `configs/variants/shared_log_intents_medium.yaml` | `-ref-shared-log-intents` |

## Run One Protocol on a Full Task Set

Finish the one-time setup in [workflow.md](workflow.md#one-time-setup) first (Docker, Redis, `uv sync --frozen`, and credentials in `.env`).

**Use Vertex AI to compare with the report.** Every run in the report used Vertex AI. The same model behind a Gemini API key (`gemini/` instead of `vertex_ai/` in `MODEL`) runs, but it does not behave the same. When we ran one pair both ways on December 11, 2026, the model reasoned far less per step with the API key (never more than about 600 reasoning tokens in a step, against up to about 14,000 on Vertex AI), and the Solo agent ended without opening its pull request in 2 of 2 runs, which is graded as a failure. Solo passed on Vertex AI. Coop is less exposed, because the harness reminds a Coop agent that tries to finish without submitting.

1. **Pull the task images** once per task set (about 47 GB for `flash` and 66 GB for `team4_flash`):

   ```bash
   tools/pull_images.sh flash 4
   ```

2. **Run.** [`tools/run.sh`](../tools/run.sh) takes the setting, the subset, and how many pairs to run at once. It fills in the reference config and names the run:

   ```bash
   tools/run.sh solo flash 8                    # Solo
   tools/run.sh coop flash 4 --git              # Coop (Chat Base)

   # Any other protocol: add its config and name suffix from the table above
   AGENT_CONFIG=configs/variants/shared_log_intents_medium.yaml RUN_SUFFIX=ref-shared-log-intents \
     tools/run.sh coop flash 4 --git

   # Another model, or the four-agent set (run 2 groups at once)
   MODEL=vertex_ai/gemini-4-neon tools/run.sh coop flash 4 --git
   tools/run.sh coop team4_flash 2 --git
   ```

   Grading runs automatically at the end. Run at most 8 pairs at once for Solo and 4 for Coop per Google Cloud project ([concurrency.md](concurrency.md)). To run a single four-agent group instead of the whole set, pass four features to `cooperbench run` ([team_size.md](team_size.md#how-to-run)).

3. **Export and read the result:**

   ```bash
   uv run --frozen python tools/export_results.py <run_name>
   ```

   This writes `results/<run_name>/` ([results_format.md](results_format.md)). `summary.md` shows the pass rate, cost, and each pair's outcome.

**Cost and time.** One run of one protocol on one model and task set cost us between \$11 and \$110 on the two-agent set and between \$13 and \$287 on the four-agent set, and took from under an hour to 14 hours. The 47 runs behind the main comparison cost about \$4,200 in total, so rerun single protocols rather than the whole comparison.

## Check the Reported Numbers Without Rerunning

Every combination of model, team size, and protocol in the report has at least one exported run in [`results/`](../results/), and [runs.md](runs.md) lists the exported runs.

- **Run names** follow `<setting>-msa_v2[-git]-<model>-<subset><ending>`. For example, Append-Only Shared Log on Gemini 4 Neon with four agents is `results/coop-msa_v2-git-gemini-4-neon-team4_flash-ref-shared-log-intents/`.
- **December reruns.** On the two-agent set, the Gemini 3.8 Flash runs for Solo, Coop (Chat Base), and Intent Tags that the report uses end in `-ref-dec` and `-ref-dec-intents`. A repeat of a run ends in `-r2`.
- **Task pass** in the report is `passed / pairs` in the `headline` of `run.json`. **Feature pass** comes from the per-feature columns of `pairs.csv`. **Cost** is `cost_usd`.
- **Text exchanged and speedup** are computed from the raw logs in `logs/<run_name>/` ([logs_archive.md](logs_archive.md)). The raw logs stay on the machine that ran them and are not in this repository; any rerun writes its own.

The exported summaries give the report's Task pass exactly for 30 of the 42 combinations of model, team size, and protocol in the main comparison. The other 12 differ for two reasons:

- **Repeats.** For 6 combinations on Gemini 3.8 Flash, the report averages two or three runs, and only one of them is exported here.
- **One regraded group.** For 6 four-agent combinations on Gemini 4 Neon, the report is one group higher. Grading of `dspy_task` 8587 (features 1, 2, 3, 5) timed out in the original run, so the exported summary counts it as failed; the report uses the later regrade.

## Appendix Experiments

| Experiment | How to run it | Exported results |
| :--- | :--- | :--- |
| Default budgets (100 steps, history summarized at 28K tokens) | `AGENT_CONFIG=configs/variants/thinking_medium_stepcounter_cap40.yaml RUN_SUFFIX=med-stepcounter tools/run.sh coop flash 4 --git` | `results/coop-msa_v2-git-gemini-3-8-flash-flash-med-stepcounter/`, and the same name with `gemini-3-flash` for Gemini 3 Flash (add `MODEL=vertex_ai/gemini-3-flash-preview`) |
| STORM shared workspace ([storm_shared_workspace.md](storm_shared_workspace.md)) | `AGENT_CONFIG=configs/variants/storm_medium.yaml RUN_SUFFIX=ref-storm tools/run.sh coop flash 4` (no `--git`) | `results/coop-msa_v2-gemini-3-8-flash-flash-ref-storm/` |
| Shared tree without rollback | Same command with `configs/variants/storm_soft_isolation_medium.yaml` and `RUN_SUFFIX=ref-storm-soft` | `results/coop-msa_v2-gemini-3-8-flash-flash-ref-storm-soft/` |
| DeLM shared task board | Not runnable from this repository: these runs used a separate DeLM implementation. | `results/flash-ref-delm/`, `results/flash-ref-delm-no-queue/`, `results/team4-flash-ref-delm/` |
