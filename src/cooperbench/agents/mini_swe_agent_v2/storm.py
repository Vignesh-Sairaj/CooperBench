"""Opt-in STORM-style state management for two peer agents sharing one working tree.

Adapts the core of STORM ("Multi-agent Collaboration with State Management", Liu et al.,
NeurIPS 2026, arXiv:2605.20563) to CooperBench's bash-only ``mini_swe_agent_v2`` harness.
Active only when the agent config sets ``storm_state_mgmt: true``; nothing here runs otherwise.

How it works:

- Both agents of a pair run their bash commands in ONE container, so every file change is
  immediately visible to the other agent. There are no branches and no merge step; after both
  agents exit, the runner diffs the shared tree once and grades that single patch.
- Every agent command runs under ``strace``. The trace tells the harness which repository files
  the command read and which it wrote, whatever tool did it (``sed -i``, heredocs, Python).
- The harness keeps a version number per file and, per agent, the version of each file the agent
  last read (its read snapshot). STORM's rule: a command's writes are accepted only if, for every
  file it wrote and every other file in the agent's snapshot, the version the agent saw is still
  the current one. Otherwise all files the command wrote are rolled back, the agent sees a diff of
  what changed, and it gets a short reservation on the file it was changing.

Differences from STORM, by design:

- Edits come from bash, so a conflicting edit is rolled back after its command finishes instead of
  being refused mid-write. STORM routes only its ``file_editor`` tool through the state manager and
  does not version terminal writes at all (its Appendix E).
- A command that reads more than ``read_cap`` repository files (a recursive search, a test run)
  does not count as reading them; STORM only counts explicit file views.
- Reads made by the same command that writes a file do not refresh the agent's view of it, because
  the agent composed the whole command before it saw any output.
"""

from __future__ import annotations

import base64
import codecs
import difflib
import json
import logging
import os
import posixpath
import re
import shlex
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import yaml

from cooperbench.agents.mini_swe_agent_v2.exceptions import Submitted

logger = logging.getLogger("cooperbench.agents.mini_swe_agent_v2.storm")

REPO = "/workspace/repo"
STORM_DIR = "/tmp/storm"
HELPER_PATH = f"{STORM_DIR}/helper.py"
SUBMIT_SENTINEL = "COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"

# Sentinel content hashes. BASE: the file is as in the base commit (or absent, if the base commit
# does not have it). DELETED: a file the base commit has was deleted.
BASE = "base"
DELETED = "deleted"

TRACE_SYSCALLS = (
    "open,openat,openat2,creat,rename,renameat,renameat2,unlink,unlinkat,truncate,link,linkat,symlink,symlinkat"
)

# Generated files that must never be versioned or end up in the graded patch. Added to
# .git/info/exclude, which `git status` and `git add -A` both honour, so they need no extra filter.
INFO_EXCLUDES = [
    "__pycache__/",
    "*.py[cod]",
    ".pytest_cache/",
    "*.egg-info/",
    ".mypy_cache/",
    ".ruff_cache/",
    "node_modules/",
]

# Git commands that would discard or rewrite the colleague's live work in the shared tree. Matched
# only in command position, so `grep "git push" notes.md` is not refused.
_CMD_START = r"(?:^|[;&|(`\n]|\bthen\b|\bdo\b|\belse\b)\s*(?:sudo\s+)?"
_BLOCKED_GIT_RE = re.compile(
    _CMD_START + r"git\b(?:\s+-[cC]\s+\S+|\s+--?[\w-]+(?:=\S+)?)*\s+"
    r"(reset|checkout|restore|stash|clean|switch|rebase|merge|pull|push|commit|am|cherry-pick|revert|worktree)\b"
)
_BLOCKED_GH_RE = re.compile(_CMD_START + r"gh\s")

# Content larger than this is not kept for rollback (a rollback of such a file is reported, not done).
_MAX_STORED_BYTES = 2_000_000
_MAX_DIFF_CHARS = 5000
_MAX_CONTENT_CHARS = 4000


def blocked_command_message(command: str) -> str | None:
    """Return a refusal message if the command would rewrite the shared tree, else None."""
    match = _BLOCKED_GIT_RE.search(command)
    if match:
        return (
            f"`git {match.group(1)}` is disabled in this shared workspace: you and your colleague work in "
            "one working copy, and this command could discard or rewrite their changes. Nothing was run. "
            "`git diff`, `git status`, `git log`, and `git show` still work. Finish with "
            f"`echo {SUBMIT_SENTINEL}`; the shared working tree is graded, so there is nothing to commit or push."
        )
    if _BLOCKED_GH_RE.search(command):
        return (
            "`gh` is not available in this shared workspace: there are no branches or pull requests. "
            f"Nothing was run. Finish with `echo {SUBMIT_SENTINEL}`; the shared working tree is graded."
        )
    return None


# ---------------------------------------------------------------------------------------------
# strace parsing
# ---------------------------------------------------------------------------------------------

_SYSCALL_RE = re.compile(r"^(?:\d+\s+)?(?P<name>[a-z0-9_]+)\((?P<args>.*)\)\s+=\s+(?P<ret>-?\d+)(?P<rest>.*)$")
_STRING_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')
_FD_PATH_RE = re.compile(r"(AT_FDCWD|-?\d+)<((?:[^>\\]|\\.)*)>")
_RET_PATH_RE = re.compile(r"^<((?:[^>\\]|\\.)*)>")
_WRITE_FLAGS = ("O_WRONLY", "O_RDWR", "O_CREAT", "O_TRUNC", "O_APPEND")


def _decode(text: str) -> str:
    """Undo strace's C-style escaping of a path."""
    if "\\" not in text:
        return text
    try:
        return codecs.escape_decode(text.encode("latin-1", "backslashreplace"))[0].decode("utf-8", "replace")
    except Exception:
        return text


@dataclass
class TraceSummary:
    """Repository files one command read and wrote, according to its strace logs."""

    reads: set[str] = field(default_factory=set)
    """Repository-relative paths opened read-only."""
    writes: set[str] = field(default_factory=set)
    """Repository-relative paths opened for writing, renamed onto, created, truncated, or deleted."""
    unresolved_writes: set[str] = field(default_factory=set)
    """Relative write targets whose working directory was unknown; matched by path suffix."""
    lines: int = 0

    def claims(self, path: str) -> bool:
        """Whether this command wrote ``path`` (repository-relative)."""
        if path in self.writes:
            return True
        return any(path == rel or path.endswith("/" + rel) for rel in self.unresolved_writes)


def _to_repo_relative(abs_path: str) -> str | None:
    norm = posixpath.normpath(abs_path)
    if not norm.startswith(REPO + "/"):
        return None
    rel = norm[len(REPO) + 1 :]
    if rel == ".git" or rel.startswith(".git/"):
        return None
    return rel


def parse_strace_logs(logs: list[str]) -> TraceSummary:
    """Parse ``strace -ff -yy`` per-process logs into repository reads and writes.

    ``-yy`` prints the resolved path of every returned file descriptor and of every directory file
    descriptor argument (``AT_FDCWD</cwd>``), so opens always resolve to absolute paths. Plain
    ``rename``/``unlink`` calls carry no directory argument; they are resolved against the last
    working directory seen in the same process, and otherwise kept for suffix matching.
    """
    summary = TraceSummary()
    for log in logs:
        cwd: str | None = None
        for raw in log.splitlines():
            line = raw.strip()
            if not line or line.startswith(("+++", "---")):
                continue
            match = _SYSCALL_RE.match(line)
            if not match:
                continue
            summary.lines += 1
            name, args, ret, rest = (
                match.group("name"),
                match.group("args"),
                int(match.group("ret")),
                match.group("rest"),
            )
            fd_paths = [(fd, _decode(p)) for fd, p in _FD_PATH_RE.findall(args)]
            for fd, path in fd_paths:
                if fd == "AT_FDCWD":
                    cwd = path
            if ret < 0:
                continue
            strings = [_decode(s) for s in _STRING_RE.findall(args)]

            if name in ("open", "openat", "openat2", "creat"):
                ret_path = _RET_PATH_RE.match(rest.strip())
                if not ret_path or "O_DIRECTORY" in args:
                    continue
                rel = _to_repo_relative(_decode(ret_path.group(1)))
                if rel is None:
                    continue
                if name == "creat" or any(flag in args for flag in _WRITE_FLAGS):
                    summary.writes.add(rel)
                else:
                    summary.reads.add(rel)
                continue

            targets: list[tuple[str, str | None]] = []  # (path string, directory it is relative to)
            if name in ("rename", "link"):
                targets = [(s, None) for s in strings[:2]]
            elif name in ("renameat", "renameat2", "linkat"):
                dirs = [p for _, p in fd_paths]
                targets = [(s, dirs[i] if i < len(dirs) else None) for i, s in enumerate(strings[:2])]
            elif name == "symlink":
                targets = [(strings[1], None)] if len(strings) > 1 else []
            elif name == "symlinkat":
                dirs = [p for _, p in fd_paths]
                targets = [(strings[1], dirs[0] if dirs else None)] if len(strings) > 1 else []
            elif name in ("unlink", "truncate"):
                targets = [(strings[0], None)] if strings else []
            elif name == "unlinkat":
                dirs = [p for _, p in fd_paths]
                targets = [(strings[0], dirs[0] if dirs else None)] if strings else []

            for path, base_dir in targets:
                if path.startswith("/"):
                    rel = _to_repo_relative(path)
                elif base_dir or cwd:
                    rel = _to_repo_relative(posixpath.join(base_dir or cwd or "", path))
                else:
                    stripped = posixpath.normpath(path)
                    if stripped not in (".", "") and not stripped.startswith(".."):
                        summary.unresolved_writes.add(stripped)
                    continue
                if rel is not None:
                    summary.writes.add(rel)
    return summary


# ---------------------------------------------------------------------------------------------
# State manager
# ---------------------------------------------------------------------------------------------


class ContentBackend(Protocol):
    """File access the state manager needs; the session implements it over `docker exec`."""

    def read_files(self, paths: list[str]) -> dict[str, bytes | None]: ...

    def base_files(self, paths: list[str]) -> dict[str, bytes | None]: ...

    def write_files(self, contents: dict[str, bytes | None]) -> dict[str, str]: ...


@dataclass
class StormSettings:
    occ: bool = True
    """False: control arm. Every write lands; would-be rejections are only logged."""
    rollback: bool = True
    """False: stale writes stay and the agent only gets a warning."""
    check_stale_deps: bool = True
    read_cap: int = 5
    reservation_timeout: float = 30.0

    @classmethod
    def from_agent_config(cls, agent_cfg: dict[str, Any]) -> StormSettings:
        return cls(
            occ=bool(agent_cfg.get("storm_occ", True)),
            rollback=bool(agent_cfg.get("storm_bash_rollback", True)),
            check_stale_deps=bool(agent_cfg.get("storm_check_stale_deps", True)),
            read_cap=int(agent_cfg.get("storm_read_cap", 5)),
            reservation_timeout=float(agent_cfg.get("storm_reservation_timeout", 30.0)),
        )


@dataclass
class FileState:
    version: int = 1
    sha: str = BASE
    last_modified_by: str = "system"
    history: dict[int, bytes | None] = field(default_factory=dict)
    """Content of each version (None = file absent). Version 1 is the base commit unless stored."""
    unstorable: set[int] = field(default_factory=set)


@dataclass
class CommandToken:
    agent: str
    started_at: float
    versions: dict[str, int]
    step: int = 0


class StormStateManager:
    """Versions, read snapshots, STORM's write rule, rollback, and reservations for one pair."""

    def __init__(
        self,
        backend: ContentBackend,
        agents: list[str],
        settings: StormSettings | None = None,
        *,
        tracked: set[str] | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.backend = backend
        self.agents = list(agents)
        self.settings = settings or StormSettings()
        self.tracked = set(tracked or ())
        self.clock = clock
        self.files: dict[str, FileState] = {}
        self.snapshots: dict[str, dict[str, int]] = {a: {} for a in self.agents}
        self.created: dict[str, set[str]] = {a: set() for a in self.agents}
        self.reservations: dict[str, tuple[str, float]] = {}
        self.running: dict[str, CommandToken] = {}
        self.events: list[dict[str, Any]] = []
        self._lock = threading.RLock()

    # -- bookkeeping ---------------------------------------------------------------------------

    def seed(self, path: str, sha: str, content: bytes | None) -> None:
        """Record a file that already differs from the base commit when the pair starts."""
        with self._lock:
            self.files[path] = FileState(version=1, sha=sha, history={1: content})

    def _state(self, path: str) -> FileState:
        return self.files.get(path) or FileState()

    def _log(self, kind: str, agent: str, **data: Any) -> None:
        self.events.append({"t": round(self.clock(), 3), "kind": kind, "agent": agent, **data})

    def _active_reservation(self, path: str) -> tuple[str, float] | None:
        res = self.reservations.get(path)
        if res and res[1] > self.clock():
            return res
        if res:
            self.reservations.pop(path, None)
        return None

    def created_files(self, agent: str) -> list[str]:
        with self._lock:
            return sorted(self.created.get(agent, ()))

    def summary(self) -> dict[str, Any]:
        with self._lock:
            counts: dict[str, dict[str, int]] = {}
            for ev in self.events:
                per_agent = counts.setdefault(ev["agent"], {})
                per_agent[ev["kind"]] = per_agent.get(ev["kind"], 0) + 1
            return {
                "settings": self.settings.__dict__,
                "event_counts": counts,
                "files_versioned": sum(1 for s in self.files.values() if s.version > 1),
            }

    # -- command lifecycle ---------------------------------------------------------------------

    def begin(self, agent: str, step: int = 0) -> CommandToken:
        with self._lock:
            token = CommandToken(
                agent=agent,
                started_at=self.clock(),
                versions={p: s.version for p, s in self.files.items()},
                step=step,
            )
            self.running[agent] = token
            return token

    def abort(self, token: CommandToken) -> None:
        with self._lock:
            if self.running.get(token.agent) is token:
                self.running.pop(token.agent, None)

    def finish(
        self,
        token: CommandToken,
        trace: TraceSummary,
        status: dict[str, str | None],
        *,
        command: str = "",
        returncode: int | None = None,
    ) -> str:
        """Apply one finished command's reads and writes. Returns text to append to its output."""
        with self._lock:
            agent = token.agent
            self.running.pop(agent, None)
            others_running = any(a != agent for a in self.running)

            # 1. Which files changed since the harness last looked, and were they this command's?
            current = {p: (DELETED if sha is None else sha) for p, sha in status.items()}
            candidates = set(current) | {p for p, s in self.files.items() if s.sha != BASE}
            writes: list[str] = []
            for path in sorted(candidates):
                new_sha = current.get(path, BASE)
                if new_sha == self._state(path).sha:
                    continue
                if trace.claims(path):
                    writes.append(path)
                elif others_running:
                    self._log("deferred_change", agent, path=path, step=token.step)
                else:
                    writes.append(path)
                    self._log("unclaimed_write", agent, path=path, step=token.step)

            # A file this command wrote that the peer also changed while it ran: the peer's
            # command finished first and was recorded; whichever write landed last is on disk.
            for path in sorted(trace.writes - set(writes)):
                state = self._state(path)
                if state.last_modified_by not in (agent, "system") and state.version > token.versions.get(path, 1):
                    self._log("concurrent_bash_write", agent, path=path, other=state.last_modified_by, step=token.step)

            # 2. Reads, applied after the write check: the agent wrote this command before seeing it.
            # A file the command also wrote (even without changing it, like a `sed -i` whose pattern
            # did not match) was read by the editing tool, not by the agent, so it does not count.
            reads = {
                p
                for p in trace.reads
                if p not in writes and not trace.claims(p) and (p in self.tracked or p in self.files or p in current)
            }
            counted_reads = reads if len(reads) <= self.settings.read_cap else set()

            message = ""
            if writes:
                message = self._check_writes(token, writes, current)

            snapshot = self.snapshots.setdefault(agent, {})
            for path in counted_reads:
                snapshot[path] = token.versions.get(path, 1)

            self._log(
                "command",
                agent,
                step=token.step,
                command=command[:300],
                returncode=returncode,
                reads=sorted(counted_reads),
                search_reads=len(reads) if not counted_reads and reads else 0,
                writes=writes,
            )
            return message

    # -- STORM's write rule --------------------------------------------------------------------

    def _check_writes(self, token: CommandToken, writes: list[str], current: dict[str, str]) -> str:
        agent = token.agent
        snapshot = self.snapshots.setdefault(agent, {})
        stale_targets: list[tuple[str, int | None, int, str]] = []  # path, seen, current, changed_by
        reserved: list[tuple[str, str, float]] = []
        for path in writes:
            state = self._state(path)
            res = self._active_reservation(path)
            if res and res[0] != agent:
                reserved.append((path, res[0], res[1] - self.clock()))
            seen = snapshot.get(path)
            if seen is None:
                if state.version > 1 and state.last_modified_by != agent:
                    stale_targets.append((path, None, state.version, state.last_modified_by))
            elif seen != state.version:
                stale_targets.append((path, seen, state.version, state.last_modified_by))

        stale_deps: list[tuple[str, int, int, str]] = []
        if self.settings.check_stale_deps:
            for path, seen_v in sorted(snapshot.items()):
                if path in writes:
                    continue
                state = self._state(path)
                if state.version != seen_v:
                    stale_deps.append((path, seen_v, state.version, state.last_modified_by))

        conflict = bool(stale_targets or stale_deps or reserved)
        reasons = {
            "stale_targets": [list(t) for t in stale_targets],
            "stale_deps": [list(d) for d in stale_deps],
            "reserved": [[p, holder] for p, holder, _ in reserved],
        }

        if conflict and self.settings.occ and self.settings.rollback:
            return self._reject(token, writes, stale_targets, stale_deps, reserved, reasons)

        if conflict and not self.settings.occ:
            self._log("would_reject", agent, step=token.step, writes=writes, **reasons)
        elif conflict:
            self._log("stale_write_kept", agent, step=token.step, writes=writes, **reasons)

        self._accept(token, writes, current)
        if conflict and self.settings.occ:
            # Detect-only mode: tell the agent, keep the edit.
            return "\n\n" + self._conflict_text(stale_targets, stale_deps, reserved, rolled_back=[], reservation=None)
        return ""

    def _accept(self, token: CommandToken, writes: list[str], current: dict[str, str]) -> None:
        agent = token.agent
        contents = self.backend.read_files(writes)
        snapshot = self.snapshots.setdefault(agent, {})
        for path in writes:
            state = self.files.setdefault(path, FileState())
            was_absent_at_base = state.version == 1 and state.sha == BASE and path not in self.tracked
            state.version += 1
            state.sha = current.get(path, BASE)
            state.last_modified_by = agent
            content = contents.get(path)
            if content is not None and len(content) > _MAX_STORED_BYTES:
                state.unstorable.add(state.version)
            else:
                state.history[state.version] = content
            snapshot[path] = state.version
            res = self.reservations.get(path)
            if res and res[0] == agent:
                self.reservations.pop(path, None)
            exists_now = content is not None
            if was_absent_at_base and exists_now:
                self.created.setdefault(agent, set()).add(path)
            elif not exists_now:
                self.created.setdefault(agent, set()).discard(path)
        self._log(
            "write",
            agent,
            step=token.step,
            files={p: self.files[p].version for p in writes},
        )

    def _content_at(self, path: str, version: int | None) -> bytes | None:
        """Content of ``path`` at ``version`` (None version = base commit)."""
        state = self._state(path)
        if version is not None and version in state.history:
            return state.history[version]
        if version is None or version == 1:
            return self.backend.base_files([path]).get(path)
        raise KeyError(f"content of {path} v{version} was not kept")

    def _reject(
        self,
        token: CommandToken,
        writes: list[str],
        stale_targets: list[tuple[str, int | None, int, str]],
        stale_deps: list[tuple[str, int, int, str]],
        reserved: list[tuple[str, str, float]],
        reasons: dict[str, Any],
    ) -> str:
        agent = token.agent
        restore: dict[str, bytes | None] = {}
        unrestorable: list[str] = []
        for path in writes:
            state = self._state(path)
            if state.version in state.unstorable:
                unrestorable.append(path)
                continue
            try:
                restore[path] = self._content_at(path, state.version)
            except KeyError:
                unrestorable.append(path)
        errors = self.backend.write_files(restore) if restore else {}
        rolled_back = [p for p in restore if p not in errors]
        unrestorable.extend(errors)

        # Files the harness could not restore keep the agent's change: record them as writes.
        if unrestorable:
            self._accept(token, unrestorable, {p: s for p, s in self._rescan(unrestorable).items()})

        # STORM: the rejected agent gets a reservation on the file it was changing.
        reservation: str | None = None
        for path in [t[0] for t in stale_targets] + writes:
            if path in unrestorable:
                continue
            res = self._active_reservation(path)
            if res is None:
                self.reservations[path] = (agent, self.clock() + self.settings.reservation_timeout)
                reservation = path
                break
            if res[0] == agent:
                reservation = path
                break

        # STORM: the agent now holds the current content of the target, and stale dependencies
        # are dropped from its snapshot so it re-reads them.
        snapshot = self.snapshots.setdefault(agent, {})
        for path, _seen, cur, _by in stale_targets:
            snapshot[path] = cur
        for path, *_ in stale_deps:
            snapshot.pop(path, None)

        self._log(
            "reject",
            agent,
            step=token.step,
            writes=writes,
            rolled_back=rolled_back,
            unrestorable=unrestorable,
            reservation=reservation,
            **reasons,
        )
        return "\n\n" + self._conflict_text(
            stale_targets,
            stale_deps,
            reserved,
            rolled_back=rolled_back,
            reservation=reservation,
            unrestorable=unrestorable,
        )

    def _rescan(self, paths: list[str]) -> dict[str, str]:
        contents = self.backend.read_files(paths)
        out: dict[str, str] = {}
        for p in paths:
            data = contents.get(p)
            out[p] = DELETED if data is None and p in self.tracked else (BASE if data is None else _sha(data))
        return out

    # -- messages ------------------------------------------------------------------------------

    def _diff(self, path: str, seen: int | None, cur: int) -> str:
        try:
            old = self._content_at(path, seen)
            new = self._content_at(path, cur)
        except KeyError:
            return ""
        old_text = (old or b"").decode("utf-8", "replace").splitlines()
        new_text = (new or b"").decode("utf-8", "replace").splitlines()
        label_old = f"{path} (version you last read: {'base' if seen is None else f'v{seen}'})"
        diff = "\n".join(
            difflib.unified_diff(
                old_text, new_text, fromfile=label_old, tofile=f"{path} (current: v{cur})", lineterm=""
            )
        )
        if len(diff) > _MAX_DIFF_CHARS:
            diff = diff[:_MAX_DIFF_CHARS] + "\n... (diff truncated; view the file to see the rest)"
        return diff

    def _conflict_text(
        self,
        stale_targets: list[tuple[str, int | None, int, str]],
        stale_deps: list[tuple[str, int, int, str]],
        reserved: list[tuple[str, str, float]],
        *,
        rolled_back: list[str],
        reservation: str | None,
        unrestorable: list[str] | None = None,
    ) -> str:
        lines: list[str] = []
        if rolled_back:
            lines.append(
                "[Shared workspace] Your command's file changes were ROLLED BACK because they were based on "
                "an outdated view of the shared workspace."
            )
            lines.append("Rolled back: " + ", ".join(rolled_back) + ".")
        else:
            lines.append(
                "[Shared workspace] Warning: your command changed files based on an outdated view of the shared "
                "workspace. The changes were kept."
            )
        for path, seen, cur, by in stale_targets:
            if seen is None:
                lines.append(f"- {path}: you have not read it since {by} changed it (now v{cur}).")
            else:
                lines.append(f"- {path}: you last read v{seen}; {by} changed it since (now v{cur}).")
        for path, holder, left in reserved:
            lines.append(
                f"- {path}: {holder} holds a reservation on it while resolving a conflict "
                f"(about {max(left, 0):.0f} s left)."
            )
        if stale_deps:
            deps = ", ".join(f"{p} (you read v{s}; now v{c}, changed by {by})" for p, s, c, by in stale_deps)
            lines.append(f"- Files you read earlier changed since: {deps}. Read them again before relying on them.")
        if unrestorable:
            lines.append("Could not roll back (kept as is): " + ", ".join(unrestorable) + ".")
        if reservation:
            lines.append(
                f"You now hold a reservation on {reservation} for up to {self.settings.reservation_timeout:.0f} s: "
                "re-read what changed and redo your edit on top of the current version. Do not repeat the same "
                "command verbatim."
            )
        for path, seen, cur, _by in stale_targets:
            diff = self._diff(path, seen, cur)
            if diff:
                lines.append(f"\nWhat changed in {path} since the version you last read:\n```diff\n{diff}\n```")
            try:
                content = self._content_at(path, cur)
            except KeyError:
                content = None
            if content is not None:
                text = content.decode("utf-8", "replace")
                if len(text) <= _MAX_CONTENT_CHARS:
                    lines.append(f"\nCurrent content of {path} (v{cur}):\n```\n{text}\n```")
                else:
                    lines.append(
                        f"\n{path} is too long to show here ({len(text.splitlines())} lines); view the changed region."
                    )
        return "\n".join(lines)


def _sha(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def find_stuck_tracees(previous: dict[str, list], current: dict[str, list]) -> list[str]:
    """Tracees that sat in tracing-stop ('t') across two samples without using any CPU.

    With `--seccomp-bpf`, strace only stops a process at the file syscalls it traces and resumes it at
    once, so a process still in 't' a watchdog interval later is in a group-stop (for example a
    program that sent itself SIGSTOP). Under ptrace such a process shows as 't' instead of 'T', which
    code that polls /proc for stopped children never recognises, so the command would hang.
    """
    return sorted(
        pid
        for pid, (state, cpu) in current.items()
        if state == "t" and pid in previous and previous[pid][0] == "t" and previous[pid][1] == cpu
    )


# ---------------------------------------------------------------------------------------------
# In-container helper (runs with the container's python3, outside strace)
# ---------------------------------------------------------------------------------------------

HELPER_SOURCE = r"""
import base64, glob, hashlib, json, os, subprocess, sys, time

REPO = "/workspace/repo"
MAX_HASH = 50_000_000
ENV = dict(os.environ, GIT_OPTIONAL_LOCKS="0")


def _git(*args):
    return subprocess.run(["git", "-c", "core.quotepath=off", *args], cwd=REPO, capture_output=True, env=ENV)


def _digest(full):
    try:
        if os.path.islink(full):
            return "link:" + os.readlink(full)
        st = os.stat(full)
        if st.st_size > MAX_HASH:
            return "size:%d:%d" % (st.st_size, st.st_mtime_ns)
        h = hashlib.sha256()
        with open(full, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except FileNotFoundError:
        return None
    except IsADirectoryError:
        return None


def status():
    out = _git("status", "--porcelain=v1", "-z", "-uall", "--no-renames", "--ignore-submodules").stdout
    result = {}
    for entry in out.split(b"\0"):
        if len(entry) < 4:
            continue
        path = os.fsdecode(entry[3:])
        full = os.path.join(REPO, path)
        if os.path.isdir(full) and not os.path.islink(full):
            continue
        result[path] = _digest(full)
    return result


def _tracers(prefix):
    # PIDs of strace processes writing logs with this prefix.
    found = []
    for d in glob.glob("/proc/[0-9]*"):
        try:
            with open(d + "/cmdline", "rb") as f:
                args = f.read().split(b"\0")
        except OSError:
            continue
        if args and os.path.basename(args[0]) == b"strace" and prefix.encode() in args:
            found.append(d.rsplit("/", 1)[1])
    return found


def _safe(path):
    full = os.path.realpath(os.path.join(REPO, path))
    if not (full + "/").startswith(REPO + "/") or full.startswith(REPO + "/.git/"):
        raise ValueError("outside repository: " + path)
    return os.path.join(REPO, path)


def main():
    cmd = sys.argv[1]
    if cmd == "post":
        # strace runs daemonized (-D), so it may still be flushing its logs when the command ends.
        for _ in range(100):
            if not _tracers(sys.argv[2]):
                break
            time.sleep(0.1)
        traces = []
        for p in sorted(glob.glob(sys.argv[2] + ".*")):
            try:
                with open(p, errors="replace") as f:
                    traces.append(f.read())
            finally:
                try:
                    os.unlink(p)
                except OSError:
                    pass
        print(json.dumps({"traces": traces, "status": status()}))
    elif cmd == "status":
        print(json.dumps({"status": status()}))
    elif cmd == "read":
        out = {}
        for path in json.load(sys.stdin):
            full = os.path.join(REPO, path)
            try:
                with open(full, "rb") as f:
                    out[path] = base64.b64encode(f.read()).decode()
            except (FileNotFoundError, IsADirectoryError):
                out[path] = None
        print(json.dumps(out))
    elif cmd == "base":
        out = {}
        for path in json.load(sys.stdin):
            r = _git("show", "%s:%s" % (sys.argv[2], path))
            out[path] = base64.b64encode(r.stdout).decode() if r.returncode == 0 else None
        print(json.dumps(out))
    elif cmd == "tracees":
        # Processes traced by the strace whose log prefix is argv[2]: pid -> [state, cpu ticks].
        tracers = _tracers(sys.argv[2])
        tracees = {}
        for d in glob.glob("/proc/[0-9]*"):
            try:
                with open(d + "/status") as f:
                    proc_status = dict(line.split(":", 1) for line in f if ":" in line)
                if proc_status.get("TracerPid", "").strip() not in tracers:
                    continue
                with open(d + "/stat") as f:
                    fields = f.read().rsplit(")", 1)[1].split()
                tracees[d.rsplit("/", 1)[1]] = [fields[0], int(fields[11]) + int(fields[12])]
            except (OSError, ValueError, IndexError):
                continue
        print(json.dumps({"tracers": tracers, "tracees": tracees}))
    elif cmd == "cont":
        import signal
        for pid in sys.argv[2:]:
            try:
                os.kill(int(pid), signal.SIGCONT)
            except (OSError, ValueError):
                pass
        print(json.dumps({"ok": True}))
    elif cmd == "write":
        errors = {}
        for path, data in json.load(sys.stdin).items():
            try:
                full = _safe(path)
                if data is None:
                    if os.path.lexists(full):
                        os.unlink(full)
                    continue
                d = os.path.dirname(full)
                os.makedirs(d, exist_ok=True)
                mode = os.stat(full).st_mode if os.path.exists(full) else None
                tmp = os.path.join(d, ".storm-restore-%d" % os.getpid())
                with open(tmp, "wb") as f:
                    f.write(base64.b64decode(data))
                if mode is not None:
                    os.chmod(tmp, mode & 0o7777)
                os.replace(tmp, full)
            except Exception as e:
                errors[path] = repr(e)
        print(json.dumps({"errors": errors}))


main()
"""


# ---------------------------------------------------------------------------------------------
# Session: one shared container per pair
# ---------------------------------------------------------------------------------------------

_SESSIONS: dict[str, StormSession] = {}
_SESSIONS_LOCK = threading.Lock()


def register_session(session_id: str, session: StormSession) -> None:
    with _SESSIONS_LOCK:
        _SESSIONS[session_id] = session


def get_session(session_id: str | None) -> StormSession | None:
    if not session_id:
        return None
    with _SESSIONS_LOCK:
        return _SESSIONS.get(session_id)


def unregister_session(session_id: str) -> None:
    with _SESSIONS_LOCK:
        _SESSIONS.pop(session_id, None)


def load_storm_config(agent_config: str | None) -> dict[str, Any] | None:
    """The merged coop config (harness defaults plus overrides) if it enables STORM, else None."""
    if not agent_config:
        return None
    from cooperbench.agents.mini_swe_agent_v2.config import get_config_path
    from cooperbench.agents.mini_swe_agent_v2.utils.serialize import recursive_merge

    with open(agent_config) as f:
        overrides = yaml.safe_load(f) or {}
    overrides = overrides.get("config", overrides)
    if not (overrides.get("agent") or {}).get("storm_state_mgmt"):
        return None
    with open(get_config_path("coop")) as f:
        defaults = yaml.safe_load(f)
    return recursive_merge(defaults, overrides)


class StormSession:
    """The shared container, the tracer, and the state manager for one task pair."""

    WATCHDOG_INTERVAL = 30.0
    """Seconds between checks for processes stuck in a stop under tracing."""

    def __init__(self, env: Any, agents: list[str], settings: StormSettings):
        self.env = env
        self.agents = list(agents)
        self.settings = settings
        self.base_sha = ""
        self.manager: StormStateManager | None = None
        self._counter = 0
        self._counter_lock = threading.Lock()
        self.started_at = time.time()

    # -- setup ---------------------------------------------------------------------------------

    @classmethod
    def create(cls, image: str, agents: list[str], merged_config: dict[str, Any]) -> StormSession:
        from cooperbench.agents.mini_swe_agent_v2.environments.docker import DockerEnvironment

        env_cfg = merged_config.get("environment", {}) or {}
        kwargs: dict[str, Any] = {"image": image, "cwd": REPO, "timeout": 10800}
        if env_cfg.get("container_timeout"):
            kwargs["container_timeout"] = str(env_cfg["container_timeout"])
        if env_cfg.get("env"):
            kwargs["env"] = dict(env_cfg["env"])
        env = DockerEnvironment(**kwargs)
        session = cls(env, agents, StormSettings.from_agent_config(merged_config.get("agent", {}) or {}))
        try:
            session.setup()
        except Exception:
            env.cleanup()
            raise
        return session

    def _sh(self, command: str, timeout: int = 120) -> dict[str, Any]:
        return self.env.execute({"command": command}, timeout=timeout)

    def _docker_exec(
        self, argv: list[str], stdin: bytes | None = None, timeout: int = 300
    ) -> subprocess.CompletedProcess:
        cmd = [
            self.env.config.executable,
            "exec",
            "-i",
            "-w",
            REPO,
            "-e",
            "GIT_OPTIONAL_LOCKS=0",
            self.env.container_id,
            *argv,
        ]
        return subprocess.run(cmd, input=stdin or b"", capture_output=True, timeout=timeout)

    def _helper(self, *args: str, payload: Any = None, timeout: int = 300) -> Any:
        stdin = json.dumps(payload).encode() if payload is not None else None
        result = self._docker_exec(["python3", HELPER_PATH, *args], stdin=stdin, timeout=timeout)
        if result.returncode != 0:
            raise RuntimeError(f"storm helper {args[0]} failed: {result.stderr.decode(errors='replace')[-500:]}")
        return json.loads(result.stdout.decode())

    def setup(self) -> None:
        from cooperbench.agents.mini_swe_agent_v2.connectors.git import GitConnector

        tools = self._sh("command -v python3 >/dev/null && command -v git >/dev/null && echo ok")
        if not (tools.get("output") or "").strip().endswith("ok"):
            raise RuntimeError("storm_state_mgmt needs python3 and git in the task image")
        install = self._sh(
            "command -v strace >/dev/null 2>&1 || { "
            "(apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq strace) "
            ">/tmp/storm-install.log 2>&1 || apk add --no-cache strace >>/tmp/storm-install.log 2>&1; }; "
            "strace -V 2>/dev/null | head -1",
            timeout=600,
        )
        if "strace" not in (install.get("output") or ""):
            raise RuntimeError(f"could not install strace in the task image: {install.get('output', '')[-500:]}")

        GitConnector(agent_id="storm", agents=self.agents, server_url="")._detach_upstream(self.env)
        self.base_sha = (self._sh("git rev-parse HEAD").get("output") or "").strip()
        excludes = "\\n".join(INFO_EXCLUDES)
        self._sh(f"mkdir -p .git/info && printf '{excludes}\\n' >> .git/info/exclude && mkdir -p {STORM_DIR}")
        for agent in self.agents:
            self._sh(f"mkdir -p {STORM_DIR}/{agent} /tmp/{agent}-tmp")
        write = self._docker_exec(["sh", "-c", f"cat > {HELPER_PATH}"], stdin=HELPER_SOURCE.encode())
        if write.returncode != 0:
            raise RuntimeError(f"could not install the storm helper: {write.stderr.decode(errors='replace')}")
        tracked_out = self._docker_exec(["git", "ls-files", "-z"]).stdout
        tracked = {os.fsdecode(p) for p in tracked_out.split(b"\0") if p}

        self.manager = StormStateManager(self, self.agents, self.settings, tracked=tracked)
        initial = self._helper("status")["status"]
        if initial:
            contents = self.read_files(list(initial))
            for path, sha in initial.items():
                self.manager.seed(path, DELETED if sha is None else sha, contents.get(path))

    # -- ContentBackend ------------------------------------------------------------------------

    def read_files(self, paths: list[str]) -> dict[str, bytes | None]:
        if not paths:
            return {}
        raw = self._helper("read", payload=paths)
        return {p: (base64.b64decode(v) if v is not None else None) for p, v in raw.items()}

    def base_files(self, paths: list[str]) -> dict[str, bytes | None]:
        if not paths:
            return {}
        raw = self._helper("base", self.base_sha, payload=paths)
        return {p: (base64.b64decode(v) if v is not None else None) for p, v in raw.items()}

    def write_files(self, contents: dict[str, bytes | None]) -> dict[str, str]:
        payload = {p: (base64.b64encode(v).decode() if v is not None else None) for p, v in contents.items()}
        return self._helper("write", payload=payload).get("errors", {})

    # -- agent commands ------------------------------------------------------------------------

    def agent_env(self, agent_id: str) -> StormAgentEnv:
        return StormAgentEnv(self, agent_id)

    def run_agent_command(
        self, agent_id: str, action: dict, cwd: str = "", *, timeout: int | None = None, step: int = 0
    ) -> dict[str, Any]:
        assert self.manager is not None, "session not set up"
        command = action.get("command", "")
        refusal = blocked_command_message(command)
        if refusal:
            self.manager._log("blocked_command", agent_id, step=step, command=command[:300])
            return {"output": refusal, "returncode": 1, "exception_info": ""}

        with self._counter_lock:
            self._counter += 1
            prefix = f"{STORM_DIR}/{agent_id}/t{self._counter}"
        wrapped = (
            f"strace -f -ff -qq --seccomp-bpf -yy -e trace={TRACE_SYSCALLS} -e signal=none "
            f"-o {prefix} -- bash -c {shlex.quote(command)}"
        )
        token = self.manager.begin(agent_id, step=step)
        done = threading.Event()
        resumed: list[str] = []
        watchdog = threading.Thread(target=self._watch_trace, args=(prefix, done, agent_id, step, resumed), daemon=True)
        watchdog.start()
        try:
            try:
                output = self._exec_as(agent_id, wrapped, cwd=cwd or REPO, timeout=timeout)
            finally:
                done.set()
            try:
                post = self._helper("post", prefix)
                trace = parse_strace_logs(post.get("traces", []))
                status = post.get("status", {})
            except Exception as e:  # noqa: BLE001 -- never crash the agent loop
                logger.warning("storm post-processing failed for %s: %s", agent_id, e)
                self.manager._log("trace_error", agent_id, step=step, error=str(e)[:300])
                trace, status = TraceSummary(), self._helper_status_or_empty()
            note = self.manager.finish(token, trace, status, command=command, returncode=output.get("returncode"))
        except BaseException:
            self.manager.abort(token)
            raise
        if resumed:
            note = (
                "\n\n[Shared workspace] A process of this command stopped itself (SIGSTOP) and was resumed by "
                f"the harness after about {2 * self.WATCHDOG_INTERVAL:.0f} s. The harness traces commands, and "
                "a traced process that is stopped shows as 't' in /proc instead of 'T', so code that waits "
                "for a child to appear stopped never sees it. This is an artifact of the harness, not of "
                "your code." + note
            )
        if note:
            output["output"] = (output.get("output") or "") + note
        _check_finished(output, original=output.get("_raw_output", ""))
        output.pop("_raw_output", None)
        return output

    def _watch_trace(self, prefix: str, done: threading.Event, agent_id: str, step: int, resumed: list[str]) -> None:
        """Resume a process of this command that is stuck in a stop (see find_stuck_tracees).

        Detaching strace is not an option: strace kills a command it started when it is interrupted.
        A process that stopped itself is therefore sent SIGCONT after about two watchdog intervals,
        and the agent is told, because under tracing such a process never shows as stopped ('T').
        """
        previous: dict[str, list] = {}
        while not done.wait(self.WATCHDOG_INTERVAL):
            try:
                current = self._helper("tracees", prefix, timeout=60).get("tracees", {})
                stuck = find_stuck_tracees(previous, current)
                if stuck:
                    self._helper("cont", *stuck, timeout=60)
                    resumed.extend(stuck)
                    if self.manager is not None:
                        with self.manager._lock:
                            self.manager._log("resumed_stopped_process", agent_id, step=step, pids=stuck)
                    current = {}
            except Exception:  # noqa: BLE001 -- the watchdog must never break the command
                current = {}
            previous = current

    def _helper_status_or_empty(self) -> dict[str, str | None]:
        try:
            return self._helper("status")["status"]
        except Exception:  # noqa: BLE001
            return {}

    def _exec_as(self, agent_id: str, command: str, *, cwd: str, timeout: int | None) -> dict[str, Any]:
        cfg = self.env.config
        cmd = [cfg.executable, "exec", "-w", cwd]
        for key in cfg.forward_env:
            if (value := os.getenv(key)) is not None:
                cmd.extend(["-e", f"{key}={value}"])
        for key, value in cfg.env.items():
            cmd.extend(["-e", f"{key}={value}"])
        cmd.extend(
            [
                "-e", f"TMPDIR=/tmp/{agent_id}-tmp",
                "-e", "GIT_OPTIONAL_LOCKS=0",
                "-e", f"COOPERBENCH_AGENT_ID={agent_id}",
                self.env.container_id,
                *cfg.interpreter,
                command,
            ]
        )  # fmt: skip
        try:
            result = subprocess.run(
                cmd,
                text=True,
                timeout=timeout or cfg.timeout,
                encoding="utf-8",
                errors="replace",
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
            out = {"output": result.stdout, "returncode": result.returncode, "exception_info": ""}
        except Exception as e:  # noqa: BLE001 -- mirror DockerEnvironment.execute
            raw = getattr(e, "output", None)
            raw = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else (raw or "")
            out = {
                "output": raw,
                "returncode": -1,
                "exception_info": f"An error occurred while executing the command: {e}",
                "extra": {"exception_type": type(e).__name__, "exception": str(e)},
            }
        out["_raw_output"] = out["output"]
        return out

    # -- end of pair ---------------------------------------------------------------------------

    def extract_final_patch(self) -> str:
        from cooperbench.agents._coop.runtime import normalize_patch

        result = self._sh(f"git add -A && git --no-pager diff --cached {self.base_sha}", timeout=300)
        return normalize_patch(result.get("output") or "") if result.get("returncode") == 0 else ""

    def export(self) -> dict[str, Any]:
        assert self.manager is not None
        return {
            "base_sha": self.base_sha,
            "agents": self.agents,
            "summary": self.manager.summary(),
            "created_files": {a: self.manager.created_files(a) for a in self.agents},
            "events": list(self.manager.events),
        }

    def close(self) -> None:
        self.env.cleanup()


def _check_finished(output: dict, original: str) -> None:
    """Raise Submitted like DockerEnvironment does, judged on the command's own output."""
    lines = (original or "").lstrip().splitlines(keepends=True)
    if lines and lines[0].strip() == SUBMIT_SENTINEL and output.get("returncode") == 0:
        submission = "".join(lines[1:])
        raise Submitted(
            {
                "role": "exit",
                "content": submission,
                "extra": {"exit_status": "Submitted", "submission": submission},
            }
        )


class StormAgentEnv:
    """What one agent sees as its environment: commands run in the shared container, traced."""

    def __init__(self, session: StormSession, agent_id: str):
        self.session = session
        self.agent_id = agent_id
        self.config = session.env.config
        self.step = 0

    def execute(self, action: dict, cwd: str = "", *, timeout: int | None = None) -> dict[str, Any]:
        return self.session.run_agent_command(self.agent_id, action, cwd, timeout=timeout, step=self.step)

    def created_files(self) -> list[str]:
        if self.session.manager is None:
            return []
        return self.session.manager.created_files(self.agent_id)

    def get_template_vars(self, **kwargs: Any) -> dict[str, Any]:
        return self.session.env.get_template_vars(**kwargs)

    def serialize(self) -> dict:
        return self.session.env.serialize()

    def cleanup(self) -> None:
        """The runner owns the shared container; nothing to do per agent."""


def write_events(path: Path, data: dict[str, Any]) -> None:
    path.write_text(json.dumps(data, indent=2, default=str))


# ---------------------------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------------------------

STORM_SYSTEM_TEMPLATE = (
    "You are a software engineer working alongside a colleague on a shared codebase. You share one working "
    "copy of the repository and are implementing different features in parallel. You communicate naturally, "
    "like engineers on the same team, to make sure your combined work integrates cleanly.\n"
)

STORM_INSTANCE_TEMPLATE = """\
## Your Task

{{task}}

## Your Situation

You are **{{ agent_id }}**. Your colleague is {{ agents | reject('equalto', agent_id) | join(', ') }}.

You are both implementing different features in the same codebase, right now, at the same time. You share one working copy of the repository at `/workspace/repo`: every file change either of you makes is immediately visible to the other. There are no branches and no merge step. After you have both finished, the shared working tree is graded: both features' tests must pass on it.

**This is a team effort.** Your work is only successful if both features pass their tests on the shared codebase.

Your first priority is writing a correct implementation of your feature that passes the tests. Your second priority is coordinating with your colleague so that the shared code works for both features.

## Workflow

If you were working solo, a good workflow would be:

1. Analyze the codebase by finding and reading relevant files
2. Create a script to reproduce the issue
3. Edit the source code to resolve the issue
4. Verify your fix works by running your script again
5. Test edge cases to ensure your fix is robust
6. Finish: see the **Finishing** section below.

But you are not working solo but rather as a team, so follow the workflow above for your individual tasks but you have complete freedom to communicate with your colleague in whatever way, whenever, and however often you see fit. Think about how experienced software engineers coordinate when working on the same codebase, and do that.

## How the Shared Workspace Works

The harness records which version of each file you have read and which files each of your commands changes:

- Reading a file (for example `nl -ba path | sed -n '10,40p'`, `cat path`, or `grep -n pattern path`) records the version you saw. A command that reads more than {{ storm_read_cap }} files of the repository, such as a recursive search or a test run, does not count as reading them.
- When one of your commands changes files, the harness checks your view. If a file you are changing, or another file you read earlier, has been changed by your colleague since you last read it, **all file changes made by that command are rolled back**. You then see what changed. Re-read what you need and redo your edit on top of the current version; do not repeat the same command verbatim.
- After a rollback you hold a short reservation (up to {{ storm_reservation_timeout | int }} seconds) on the file you were changing. While it lasts, your colleague's changes to that file are rolled back too.
- Git commands that would discard or rewrite the shared working tree (for example `git checkout`, `git reset`, `git stash`, `git clean`, `git commit`) are disabled. `git diff` and `git status` work and show both of your changes.
{% if storm_intent_annotations %}
## Intent Comments

Whenever you add, modify, or extend a block of code, put a one-line intent comment in the file's comment syntax on the line immediately before the block:

    # {{ agent_id }}: <one-line description of what this block accomplishes>

Use `#` for Python, shell, YAML, and Ruby, and `//` for C, JS, TS, Go, Java, and Rust. One comment per logical change; keep it accurate if you edit the block again. When you see a block annotated with your colleague's id, it belongs to their feature: preserve it unless your own task requires changing it, and if you must change it, update their comment instead of deleting it.
{% endif %}
{% if messaging_enabled %}
## Messaging

Use `send_message` in bash to talk to your colleague. Use a heredoc so your message can contain any characters:

```bash
send_message {{ agents | reject('equalto', agent_id) | first }} <<'MSG'
Your message here
MSG
```

**When you need a reply before continuing**, use `--wait` to block until your colleague responds (up to 60 seconds):

```bash
send_message --wait {{ agents | reject('equalto', agent_id) | first }} <<'MSG'
What files are you planning to edit?
MSG
```

`--wait` returns as soon as they reply, or immediately if they have already finished; it does not always burn the full 60 seconds.

Tips:
- A `send_message` by itself is a valid tool call. You do not need to combine it with other commands.
- You can freely choose `--wait` or regular `send_message` based on what the situation requires.
- Messages from your colleague appear as: [Message from ...]: ... If they have asked you
  something, answer when you can; they may be waiting on your reply before continuing.
- IMPORTANT: Only the system delivers messages from your colleague. Never write `[Message from ...]` yourself.
- Your colleague may finish and exit before you do. When that happens you are told so explicitly, and any further `send_message` to them fails with a non-zero exit code instead of being silently discarded. Do not keep messaging or waiting after that; their changes are already in the shared working tree.
{% endif %}

## Command Execution Rules

You are operating in an environment where

1. You issue at least one command
2. The system executes the command(s) in a subshell
3. You see the result(s)
4. You write your next command(s)

Each response should include:

1. **Reasoning text** where you explain your analysis and plan
2. At least one tool call with your command

**CRITICAL REQUIREMENTS:**

- Your response SHOULD include reasoning text explaining what you're doing
- Your response MUST include AT LEAST ONE bash tool call: this can be a coding command, a `send_message` to your colleague, or both
- Directory or environment variable changes are not persistent. Every action is executed in a new subshell.
- However, you can prefix any action with `MY_ENV_VAR=MY_VALUE cd /path/to/working/dir && ...` or write/load environment variables from files
- To finish, follow the **Finishing** section below (`echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT`).

Example of a CORRECT response:
<example_response>
I need to understand the structure of the repository first. Let me check what files are in the current directory to get a better understanding of the codebase.

[Makes bash tool call with {"command": "ls -la"} as arguments]
</example_response>

<system_information>
{{system}} {{release}} {{version}} {{machine}}
</system_information>

## Useful command examples

### Create a new file:

```bash
cat <<'EOF' > newfile.py
import numpy as np
hello = "world"
print(hello)
EOF
```

### Edit files with sed:

```bash
# Replace all occurrences
sed -i 's/old_string/new_string/g' filename.py

# Replace only first occurrence
sed -i 's/old_string/new_string/' filename.py

# Replace first occurrence on line 1
sed -i '1s/old_string/new_string/' filename.py

# Replace all occurrences in lines 1-10
sed -i '1,10s/old_string/new_string/g' filename.py
```

### View file content:

```bash
# View specific lines with numbers
nl -ba filename.py | sed -n '10,20p'
```

### Any other command you want to run

```bash
anything
```

## Finishing

When your feature is implemented and tested:

1. Clean up: delete scratch files you created that do not belong in the codebase (reproduction scripts, logs, temporary test files). New source or test files your feature needs are fine; keep them.
2. Do not revert or remove your colleague's changes.
3. End the task (EXACT command required):

```bash
echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT
```

There is no pull request: the shared working tree is graded after both of you have finished.

<CRITICAL>
Do NOT run `rm -rf .git`, `git init`, or `git rm -rf .` inside `/workspace/repo`: these corrupt `.git/` and your work could not be graded.
</CRITICAL>
"""
