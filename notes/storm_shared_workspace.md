# STORM Shared Workspace (opt-in)

An adaptation of STORM ("Multi-agent Collaboration with State Management", NeurIPS 2026, arXiv:2605.20563) for `coop` with `mini_swe_agent_v2`. It is off by default; the reference setup is unchanged.

## What It Changes

- **One shared tree.** Both agents of a pair run their commands in one container, so every file change is visible to the other agent at once. There are no branches, pull requests, or merge step. After both agents exit, the runner diffs the shared tree once and gives both agents that same patch, which the grader treats as identical submissions.
- **Every bash command is traced.** Commands run under `strace`, so the harness knows which repository files each command read and wrote, whatever tool did it (`sed -i`, heredocs, Python).
- **STORM's rule.** The harness keeps a version number per file and, per agent, the version of each file the agent last read. A command's file changes are kept only if every file it changed, and every other file the agent read earlier, is still at the version the agent saw. Otherwise all files that command changed are restored, the agent sees a diff of what changed, and it holds a 30-second reservation on the file it was changing.
- **What counts as a read.** A command that reads at most 5 repository files records them as read. Commands that read more (a recursive search, a test run) do not count. A file the same command also writes does not count as read, because the agent wrote the command before seeing its output.
- **Disabled commands.** Git commands that could discard the colleague's work (`git checkout`, `reset`, `stash`, `clean`, `commit`, `push`, and similar) and `gh` are refused with an explanation.
- **Prompt.** Agents are told about the shared tree, the rollback rule, and how to recover; nothing about which lines to share. Before finishing they delete scratch files they created (new code files are fine); the harness lists the files each agent created once at submit time.

## How It Differs From STORM

| STORM | This version |
| :--- | :--- |
| A Manager splits one task across engineers | Two peers, each with its own feature (CooperBench pairs) |
| Engineers cannot message each other | Messaging stays on |
| Only the `file_editor` tool is checked; terminal writes are not versioned | All bash reads and writes are traced and checked |
| A conflicting edit is refused mid-write | A conflicting command is rolled back when it finishes |
| Intent comments (`# engineer: intent`) on every edit | Off by default (`storm_intent_annotations`) |

## Configs and Flags

| Config | What it runs |
| :--- | :--- |
| `configs/variants/storm_medium.yaml` | Reference settings plus `storm_state_mgmt: true` |
| `configs/variants/storm_soft_isolation_medium.yaml` | Control arm: same shared tree, tracing, and prompt, but every write lands; writes STORM would reject are only logged |

Other flags (all in the `agent:` block): `storm_bash_rollback` (false keeps stale writes and only warns), `storm_check_stale_deps` (false checks only the files being written), `storm_read_cap` (default 5), `storm_reservation_timeout` (default 30 s), `storm_intent_annotations`.

Run without `--git` (the shared tree replaces the git remote):

```bash
KEY_SLOT=1 AGENT_CONFIG=configs/variants/storm_medium.yaml RUN_SUFFIX=ref-storm tools/run.sh coop click_2068_lite 4
```

`dataset/subsets/click_2068_lite.json` holds the 11 `pallets_click_task/2068` pairs from `lite` (see [pallets_click_2068.md](pallets_click_2068.md)).

## Outputs

Each pair folder gets `storm_events.json` (every read, write, rollback, reservation, refused command, and would-be rollback, with agent, step, and time), and `result.json` gets a `storm` summary with event counts. Both agents' patch files hold the same shared patch, so `patch_lines_total` in `pairs.csv` counts it twice.

## Known Limits

- A pattern-based `sed` from an outdated view usually just fails to match, so nothing is written and nothing is rolled back; the rule matters for whole-line or whole-file rewrites.
- When both agents' commands run at the same time and change the same file, the harness cannot always tell whose write came first; it logs `concurrent_bash_write`.
- While a command that will be rolled back is running, the other agent's tests can briefly see its edit.
- Under tracing, a process that stops itself (SIGSTOP) shows as `t` instead of `T` in `/proc`, so code that waits for a child to appear stopped would hang. The harness resumes such a process after about 60 s and tells the agent. Tracing cannot simply be switched off mid-command, because `strace` kills a command it started when it is interrupted.
