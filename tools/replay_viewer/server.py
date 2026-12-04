"""Lightweight HTTP server for the CooperBench log replay viewer.

Serves static UI assets, provides JSON API endpoints for run discovery,
cross-run pair comparison, and compiled trajectory replays, or exports
a self-contained standalone HTML bundle.
"""

from __future__ import annotations

import argparse
import getpass
import json
import mimetypes
import os
import re
import shutil
import threading
from collections.abc import Sequence
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .compiler import (
    MAIN_REPO_ROOT,
    _parse_features_arg,
    compile_pair_replay,
    list_pairs_index,
    list_runs,
    load_story_traces,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"

_HOST_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])"
    r"(?:"
    r"/?usr/local/google(?:/home/[A-Za-z0-9_.-]+)?"
    r"|/?google/data(?:/(?:ro|rw)/users/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?"
    r"|/?google/src"
    r"|/home/[A-Za-z0-9_.-]+"
    r")"
    r"(?:/(?P<rest>[^\s\"'`<>\\)\]}]*))?"
)
_CORP_HOST_RE = re.compile(r"\b[A-Za-z0-9_.-]+\.c\." + r"googlers\.com\b")
_SAFE_SOURCE_LABELS = frozenset({"local", "shared", "extra", "paper-video"})
_USER_PREFIXED_SOURCE_RE = re.compile(r"^[a-z0-9_]+-(?:coop|solo|team|shared|logs|eval|run|extra)\b")
_UNSAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def resolve_extra_logs_dirs(cli_dirs: Sequence[Path | str] | None = None) -> tuple[Path, ...]:
    """Combines explicit extra log directories with COOPERBENCH_EXTRA_LOGS_DIRS in order."""
    candidates: list[Path] = [Path(d) for d in (cli_dirs or ())]
    env_raw = os.environ.get("COOPERBENCH_EXTRA_LOGS_DIRS", "").strip()
    if env_raw:
        for chunk in env_raw.split(os.pathsep):
            cleaned = chunk.strip()
            if cleaned:
                candidates.append(Path(cleaned))

    deduped: list[Path] = []
    seen: set[Path] = set()
    for cand in candidates:
        try:
            key = cand.resolve()
        except OSError:
            key = cand
        if key in seen:
            continue
        seen.add(key)
        deduped.append(cand)
    return tuple(deduped)


class ReplayRequestHandler(SimpleHTTPRequestHandler):
    """HTTP request handler for replay viewer API and frontend static assets."""

    repo_root: Path = MAIN_REPO_ROOT
    extra_logs_dirs: tuple[Path, ...] = ()
    _cache_lock: threading.Lock = threading.Lock()
    _runs_cache: dict[tuple[Path, tuple[Path, ...]], list[dict[str, Any]]] = {}
    _index_cache: dict[tuple[Path, tuple[Path, ...]], list[dict[str, Any]]] = {}

    @classmethod
    def clear_cache(cls) -> None:
        """Clears cached runs and pair index payloads."""
        with cls._cache_lock:
            cls._runs_cache.clear()
            cls._index_cache.clear()

    def do_GET(self) -> None:
        """Route incoming GET requests to API handlers or static files."""
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if path == "/api/runs":
            self._handle_api_runs(query)
        elif path == "/api/index":
            self._handle_api_index(query)
        elif path == "/api/story-traces":
            self._handle_api_story_traces(query)
        elif path == "/api/replay":
            self._handle_api_replay(query)
        elif path in ("/", "/index.html"):
            self._serve_file(STATIC_DIR / "index.html", "text/html")
        else:
            rel_path = path.lstrip("/")
            file_path = STATIC_DIR / rel_path
            if file_path.exists() and file_path.is_file():
                mime, _ = mimetypes.guess_type(str(file_path))
                self._serve_file(file_path, mime or "application/octet-stream")
            else:
                self._send_json({"error": "Not Found"}, status=HTTPStatus.NOT_FOUND)

    def _cache_key(self) -> tuple[Path, tuple[Path, ...]]:
        return (self.repo_root, tuple(self.extra_logs_dirs))

    @staticmethod
    def _wants_refresh(query: dict[str, list[str]]) -> bool:
        return query.get("refresh", [""])[0].strip().lower() in ("1", "true", "yes")

    def _get_cached_runs(self, refresh: bool = False) -> list[dict[str, Any]]:
        key = self._cache_key()
        if not refresh:
            with self._cache_lock:
                cached = self._runs_cache.get(key)
                if cached is not None:
                    return cached

        logs_dir = self.repo_root / "logs"
        results_dir = self.repo_root / "results"
        data = list_runs(
            logs_dir=logs_dir,
            results_dir=results_dir,
            extra_logs_dirs=self.extra_logs_dirs,
        )
        with self._cache_lock:
            self._runs_cache[key] = data
        return data

    def _get_cached_index(self, refresh: bool = False) -> list[dict[str, Any]]:
        key = self._cache_key()
        if not refresh:
            with self._cache_lock:
                cached = self._index_cache.get(key)
                if cached is not None:
                    return cached

        logs_dir = self.repo_root / "logs"
        results_dir = self.repo_root / "results"
        data = list_pairs_index(
            logs_dir=logs_dir,
            results_dir=results_dir,
            extra_logs_dirs=self.extra_logs_dirs,
        )
        with self._cache_lock:
            self._index_cache[key] = data
        return data

    def _handle_api_runs(self, query: dict[str, list[str]]) -> None:
        try:
            data = self._get_cached_runs(refresh=self._wants_refresh(query))
            self._send_json(data)
        except Exception as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

    def _handle_api_index(self, query: dict[str, list[str]]) -> None:
        try:
            data = self._get_cached_index(refresh=self._wants_refresh(query))
            self._send_json(data)
        except Exception as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

    def _handle_api_story_traces(self, query: dict[str, list[str]]) -> None:
        try:
            refresh = self._wants_refresh(query)
            index_items = self._get_cached_index(refresh=refresh)
            data = load_story_traces(
                logs_dir=self.repo_root / "logs",
                results_dir=self.repo_root / "results",
                extra_logs_dirs=self.extra_logs_dirs,
                pairs_index=index_items,
            )
            self._send_json(data)
        except Exception as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

    def _handle_api_replay(self, query: dict[str, list[str]]) -> None:
        run_name = query.get("run", [""])[0]
        repo = query.get("repo", [""])[0]
        task_id = query.get("task", [""])[0]
        features_tuple = _parse_query_features(query)

        if not (run_name and repo and task_id and features_tuple):
            self._send_json(
                {"error": "Missing required query parameters: run, repo, task, and features (or f1, f2, ...)"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return

        try:
            logs_dir = self.repo_root / "logs"
            results_dir = self.repo_root / "results"
            dataset_dir = self.repo_root / "dataset"
            data = compile_pair_replay(
                run_name=run_name,
                repo=repo,
                task_id=task_id,
                features=features_tuple,
                logs_dir=logs_dir,
                results_dir=results_dir,
                dataset_dir=dataset_dir,
                extra_logs_dirs=self.extra_logs_dirs,
            )
            self._send_json(data)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
        except FileNotFoundError as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.NOT_FOUND)
        except Exception as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

    def _send_json(self, data: Any, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(data, indent=2).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _serve_file(self, path: Path, content_type: str) -> None:
        try:
            body = path.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", f"{content_type}; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            self._send_json({"error": "Failed to read file"}, status=HTTPStatus.INTERNAL_SERVER_ERROR)


def scrub_export_payload(obj: Any) -> Any:
    """Recursively strips host-specific paths and personal prefixes from exported payloads."""
    if isinstance(obj, str):
        return _scrub_string(obj)
    if isinstance(obj, list):
        return [scrub_export_payload(item) for item in obj]
    if isinstance(obj, tuple):
        return tuple(scrub_export_payload(item) for item in obj)
    if isinstance(obj, dict):
        cleaned: dict[Any, Any] = {}
        source_kind = obj.get("source_kind")
        for key, val in obj.items():
            if key == "log_dir":
                continue
            if key == "source_label" and isinstance(val, str):
                cleaned[key] = _normalize_source_label(val, source_kind=source_kind)
                continue
            if key == "touched_files" and isinstance(val, (list, tuple)):
                scrubbed_files = [_scrub_touched_file(str(item)) for item in val]
                cleaned[key] = tuple(scrubbed_files) if isinstance(val, tuple) else scrubbed_files
                continue
            scrubbed_key = _scrub_string(key) if isinstance(key, str) else key
            cleaned[scrubbed_key] = scrub_export_payload(val)
        return cleaned
    return obj


def compact_replay_for_export(replay: dict[str, Any]) -> dict[str, Any]:
    """Returns a copy of a compiled replay with delta-encoded timeline center state."""
    replay_out = dict(replay)
    if replay_out.get("timeline_encoding") == "delta_v1":
        replay_out["timeline"] = [dict(frame) for frame in (replay_out.get("timeline") or ())]
        return replay_out

    replay_out["timeline_encoding"] = "delta_v1"
    raw_timeline = replay.get("timeline") or ()

    prev_msgs: dict[str, str] = {}
    prev_threads: dict[str, dict[str, Any]] = {}
    compacted_timeline: list[dict[str, Any]] = []

    for frame in raw_timeline:
        frame_out = dict(frame)
        raw_center = frame.get("center")
        if isinstance(raw_center, dict):
            center_out = dict(raw_center)
            raw_msgs = center_out.pop("messages", None) or ()
            raw_threads = center_out.pop("threads", None) or ()

            messages_delta: list[dict[str, str]] = []
            for msg in raw_msgs:
                if not isinstance(msg, dict) or "id" not in msg:
                    continue
                mid = str(msg["id"])
                status = str(msg.get("live_status") or "")
                if mid not in prev_msgs or prev_msgs[mid] != status:
                    prev_msgs[mid] = status
                    messages_delta.append({"id": mid, "live_status": status})
            if messages_delta:
                center_out["messages_delta"] = messages_delta

            threads_delta: list[dict[str, Any]] = []
            for thread in raw_threads:
                if not isinstance(thread, dict) or "thread_id" not in thread:
                    continue
                tid = str(thread["thread_id"])
                prev_t = prev_threads.get(tid)
                if (
                    prev_t is None
                    or prev_t.get("status") != thread.get("status")
                    or prev_t.get("last_sender") != thread.get("last_sender")
                    or prev_t.get("last_summary") != thread.get("last_summary")
                    or prev_t != thread
                ):
                    t_copy = dict(thread)
                    prev_threads[tid] = t_copy
                    threads_delta.append(t_copy)
            if threads_delta:
                center_out["threads_delta"] = threads_delta

            frame_out["center"] = center_out
        compacted_timeline.append(frame_out)

    replay_out["timeline"] = compacted_timeline
    return replay_out


def export_static_html(
    output_path: Path | str,
    *,
    repo_root: Path | str = MAIN_REPO_ROOT,
    extra_logs_dirs: Sequence[Path | str] | None = None,
    story_traces_only: bool = False,
    run_filter: list[str] | None = None,
    pair_filter: list[str] | None = None,
) -> Path:
    """Exports a self-contained HTML file containing preloaded delta-compressed replay data."""
    out_file = Path(output_path)
    runs, filtered_pairs, story_traces, replays = _build_export_dataset(
        repo_root=repo_root,
        extra_logs_dirs=extra_logs_dirs,
        story_traces_only=story_traces_only,
        run_filter=run_filter,
        pair_filter=pair_filter,
    )

    bundle = {
        "runs": runs,
        "pairs": filtered_pairs,
        "story_traces": story_traces,
        "replays": replays,
    }

    bundle_json = json.dumps(bundle, separators=(",", ":"))
    safe_bundle_json = _escape_inline_script_json(bundle_json)

    template_html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    script_tag = f"<script>window.__PRELOADED_REPLAY_BUNDLE__ = {safe_bundle_json};</script>"
    bundled_html = template_html.replace("</head>", f"  {script_tag}\n</head>")

    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(bundled_html, encoding="utf-8")
    print(f"Exported self-contained replay viewer ({len(replays)} replays) to {out_file}")
    return out_file


def export_static_site(
    output_dir: Path | str,
    *,
    repo_root: Path | str = MAIN_REPO_ROOT,
    extra_logs_dirs: Sequence[Path | str] | None = None,
    story_traces_only: bool = False,
    run_filter: list[str] | None = None,
    pair_filter: list[str] | None = None,
) -> Path:
    """Exports a static multi-file GitHub Pages bundle with lazy-loaded delta replays."""
    out_dir = Path(output_dir)
    data_dir = out_dir / "data"
    replays_dir = data_dir / "replays"
    if replays_dir.exists():
        shutil.rmtree(replays_dir)
    replays_dir.mkdir(parents=True, exist_ok=True)

    runs, filtered_pairs, story_traces, replays = _build_export_dataset(
        repo_root=repo_root,
        extra_logs_dirs=extra_logs_dirs,
        story_traces_only=story_traces_only,
        run_filter=run_filter,
        pair_filter=pair_filter,
    )

    replay_manifest: dict[str, str] = {}
    for idx, (pair_key, rep) in enumerate(replays.items(), start=1):
        safe_slug = _safe_export_slug(pair_key)
        filename = f"{idx:03d}_{safe_slug}.json"
        (replays_dir / filename).write_text(
            json.dumps(rep, separators=(",", ":")),
            encoding="utf-8",
        )
        replay_manifest[pair_key] = f"replays/{filename}"

    (data_dir / "runs.json").write_text(json.dumps(runs, separators=(",", ":")), encoding="utf-8")
    (data_dir / "index.json").write_text(json.dumps(filtered_pairs, separators=(",", ":")), encoding="utf-8")
    (data_dir / "story_traces.json").write_text(json.dumps(story_traces, separators=(",", ":")), encoding="utf-8")

    static_config = {
        "dataDir": "data",
        "replayManifest": replay_manifest,
        "openStoryHighlightsOnLoad": True,
    }
    safe_config_json = _escape_inline_script_json(json.dumps(static_config, separators=(",", ":")))
    template_html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    script_tag = f"<script>window.__STATIC_SITE_CONFIG__ = {safe_config_json};</script>"
    site_html = template_html.replace("</head>", f"  {script_tag}\n</head>")

    (out_dir / "index.html").write_text(site_html, encoding="utf-8")
    (out_dir / ".nojekyll").write_text("", encoding="utf-8")
    print(f"Exported static replay site ({len(replays)} replays) to {out_dir}")
    return out_dir


def run_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    repo_root: Path | str = MAIN_REPO_ROOT,
    extra_logs_dirs: Sequence[Path | str] | None = None,
) -> None:
    """Starts the replay viewer server and serves requests until interrupted."""
    root_path = Path(repo_root)
    resolved_extra = resolve_extra_logs_dirs(extra_logs_dirs)
    ReplayRequestHandler.clear_cache()
    ReplayRequestHandler.repo_root = root_path
    ReplayRequestHandler.extra_logs_dirs = resolved_extra
    server_address = (host, port)
    httpd = ThreadingHTTPServer(server_address, ReplayRequestHandler)
    print(f"CooperBench Replay Viewer listening on http://{host}:{port}")
    print(f"Reading logs, results, and dataset from: {root_path}")
    if resolved_extra:
        print(f"Extra logs dirs: {', '.join(str(p) for p in resolved_extra)}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down server.")
    finally:
        httpd.server_close()


def main() -> None:
    """CLI entrypoint for running the replay viewer server or exporting static artifacts."""
    parser = argparse.ArgumentParser(description="CooperBench 3-Pane Replay Viewer Server")
    parser.add_argument("--host", default="127.0.0.1", help="Host interface to bind (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="Port to listen on (default: 8765)")
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=MAIN_REPO_ROOT,
        help="Path to CooperBench repository root (default: auto-detected)",
    )
    parser.add_argument(
        "--extra-logs-dir",
        action="append",
        type=Path,
        default=[],
        help="Additional logs directory to scan (repeatable; also reads COOPERBENCH_EXTRA_LOGS_DIRS)",
    )
    parser.add_argument(
        "--export-html",
        type=Path,
        metavar="PATH",
        help="Compile and export a standalone self-contained HTML file without starting the server",
    )
    parser.add_argument(
        "--export-site",
        type=Path,
        metavar="DIR",
        help="Compile and export a static GitHub Pages site directory with lazy-loaded replays",
    )
    parser.add_argument(
        "--story-traces-only",
        action="store_true",
        help="Restrict static export to the curated primary and compare runs in story_traces.json",
    )
    parser.add_argument(
        "--runs",
        nargs="*",
        metavar="RUN",
        help="Optional run name substring filters for static export (e.g. delivery-timing, stepcounter)",
    )
    parser.add_argument(
        "--pairs",
        nargs="*",
        metavar="PAIR",
        help="Optional pair substring filters for static export (e.g. outlines, 1655)",
    )
    args = parser.parse_args()
    if args.export_html and args.export_site:
        parser.error("--export-html and --export-site cannot be used together")

    extra_dirs = resolve_extra_logs_dirs(args.extra_logs_dir)

    if args.export_site:
        export_static_site(
            output_dir=args.export_site,
            repo_root=args.repo_root,
            extra_logs_dirs=extra_dirs,
            story_traces_only=args.story_traces_only,
            run_filter=args.runs,
            pair_filter=args.pairs,
        )
    elif args.export_html:
        export_static_html(
            output_path=args.export_html,
            repo_root=args.repo_root,
            extra_logs_dirs=extra_dirs,
            story_traces_only=args.story_traces_only,
            run_filter=args.runs,
            pair_filter=args.pairs,
        )
    else:
        run_server(
            host=args.host,
            port=args.port,
            repo_root=args.repo_root,
            extra_logs_dirs=extra_dirs,
        )


def _parse_query_features(query: dict[str, list[str]]) -> tuple[int, ...] | None:
    """Extracts 1..n feature IDs from ?features=... or ?f1=...&f2=... query parameters."""
    features_raw = query.get("features", [""])[0].strip()
    if features_raw:
        try:
            return _parse_features_arg(features_raw)
        except ValueError:
            return None

    numbered: list[tuple[int, int]] = []
    for key, vals in query.items():
        if len(key) >= 2 and key.startswith("f") and key[1:].isdigit() and vals and vals[0].strip():
            try:
                numbered.append((int(key[1:]), int(vals[0].strip())))
            except ValueError:
                return None

    if not numbered:
        return None
    numbered.sort(key=lambda item: item[0])
    return tuple(val for _, val in numbered)


def _get_local_username() -> str:
    try:
        return getpass.getuser()
    except Exception:
        return ""


def _replace_host_path(match: re.Match[str]) -> str:
    full = match.group(0).lstrip("/")
    rest = (match.group("rest") or "").lstrip("/")
    if full.startswith("google/data"):
        return f"shared_data/{rest}" if rest else "shared_data"
    if full.startswith("google/src"):
        return f"depot/{rest}" if rest else "depot"
    return f"workspace/{rest}" if rest else "workspace"


def _scrub_touched_file(path_str: str) -> str:
    scrubbed = _scrub_string(path_str)
    return re.sub(
        r"^home/[A-Za-z0-9_.-]+(?:/(?P<rest>.*))?$",
        lambda m: f"workspace/{m.group('rest')}" if m.group("rest") else "workspace",
        scrubbed,
    )


def _scrub_string(value: str) -> str:
    if not value:
        return value
    scrubbed = _HOST_PATH_RE.sub(_replace_host_path, value)
    scrubbed = _CORP_HOST_RE.sub("host.local", scrubbed)
    local_user = _get_local_username()
    if local_user and len(local_user) >= 4:
        escaped_user = re.escape(local_user)
        scrubbed = re.sub(
            r"(?<![A-Za-z0-9_./-])/(?:tmp|var/tmp)/(?:pytest-of-)?" + escaped_user + r"(?=/|[^\w]|$)",
            "tmp_user",
            scrubbed,
        )
        scrubbed = re.sub(
            r"(?<![A-Za-z0-9_./-])home/" + escaped_user + r"(?:/(?P<rest>[^\s\"'`<>\\)\]}]*))?",
            lambda m: f"workspace/{m.group('rest')}" if m.group("rest") else "workspace",
            scrubbed,
        )
    return scrubbed


def _normalize_source_label(label: str, *, source_kind: Any = None) -> str:
    scrubbed = _scrub_string(label)
    if source_kind == "symlink":
        return "shared"
    if scrubbed in _SAFE_SOURCE_LABELS:
        return scrubbed
    local_user = _get_local_username()
    if local_user and (scrubbed == local_user or scrubbed.startswith(f"{local_user}-")):
        return "shared"
    if _USER_PREFIXED_SOURCE_RE.match(scrubbed):
        return "shared"
    return scrubbed


def _safe_export_slug(pair_key: str) -> str:
    slug = _UNSAFE_SLUG_RE.sub("_", pair_key).strip("._")
    slug = re.sub(r"_+", "_", slug)
    return slug[:140].rstrip("._") if slug else "replay"


def _escape_inline_script_json(raw_json: str) -> str:
    return raw_json.replace("</script>", "<\\/script>").replace("<!--", "<\\!--")


def _collect_export_targets(
    *,
    all_runs: list[dict[str, Any]],
    all_pairs: list[dict[str, Any]],
    all_stories: list[dict[str, Any]],
    story_traces_only: bool,
    run_filter: list[str] | None,
    pair_filter: list[str] | None,
) -> list[tuple[str, str, int, tuple[int, ...]]]:
    targets: list[tuple[str, str, int, tuple[int, ...]]] = []
    seen: set[tuple[str, str, int, tuple[int, ...]]] = set()

    if story_traces_only:
        by_pair_id = {p["pair_id"]: p for p in all_pairs}
        by_feature_set: dict[tuple[str, int, frozenset[int]], dict[str, Any]] = {
            (p["repo"], int(p["task_id"]), frozenset(int(f) for f in p["features"])): p for p in all_pairs
        }
        for story in all_stories:
            repo = str(story.get("repo") or "")
            task_id = int(story.get("task_id") or 0)
            story_feats = tuple(int(f) for f in (story.get("features") or ()))
            canonical_pair_id = f"{repo}:{task_id}:{'_'.join(f'f{f}' for f in story_feats)}"
            pair_entry = by_pair_id.get(canonical_pair_id) or by_feature_set.get(
                (repo, task_id, frozenset(story_feats))
            )
            if pair_entry is None:
                continue
            pair_id = str(pair_entry.get("pair_id") or canonical_pair_id)
            if pair_filter and not any(pf in pair_id or pf in repo for pf in pair_filter):
                continue
            feats = tuple(int(f) for f in pair_entry["features"])
            pair_runs = pair_entry.get("runs") or {}
            for r_name in (story.get("run_name"), story.get("compare_run_name")):
                if not r_name:
                    continue
                if run_filter and not any(rf in r_name for rf in run_filter):
                    continue
                if r_name not in pair_runs:
                    continue
                key = (r_name, repo, task_id, feats)
                if key not in seen:
                    seen.add(key)
                    targets.append(key)
        return targets

    allowed_runs = {r["run_name"] for r in all_runs if not run_filter or any(rf in r["run_name"] for rf in run_filter)}
    for p in all_pairs:
        pair_id = str(p.get("pair_id") or "")
        if pair_filter and not any(pf in pair_id or pf in p["repo"] for pf in pair_filter):
            continue
        repo = str(p["repo"])
        task_id = int(p["task_id"])
        feats = tuple(int(f) for f in (p.get("features") or [p["feature_a"], p["feature_b"]]))
        for r_name in p.get("runs") or {}:
            if r_name not in allowed_runs:
                continue
            key = (r_name, repo, task_id, feats)
            if key not in seen:
                seen.add(key)
                targets.append(key)
    return targets


def _build_export_dataset(
    *,
    repo_root: Path | str,
    extra_logs_dirs: Sequence[Path | str] | None,
    story_traces_only: bool,
    run_filter: list[str] | None,
    pair_filter: list[str] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, Any]]]:
    root = Path(repo_root)
    logs_dir = root / "logs"
    results_dir = root / "results"
    dataset_dir = root / "dataset"
    resolved_extra = resolve_extra_logs_dirs(extra_logs_dirs)

    all_runs = list_runs(logs_dir=logs_dir, results_dir=results_dir, extra_logs_dirs=resolved_extra)
    all_pairs = list_pairs_index(logs_dir=logs_dir, results_dir=results_dir, extra_logs_dirs=resolved_extra)
    all_stories = load_story_traces(
        logs_dir=logs_dir,
        results_dir=results_dir,
        extra_logs_dirs=resolved_extra,
        pairs_index=all_pairs,
    )

    targets = _collect_export_targets(
        all_runs=all_runs,
        all_pairs=all_pairs,
        all_stories=all_stories,
        story_traces_only=story_traces_only,
        run_filter=run_filter,
        pair_filter=pair_filter,
    )

    replays: dict[str, dict[str, Any]] = {}
    exported_tuples: set[tuple[str, str, int, tuple[int, ...]]] = set()
    for r_name, repo, task_id, feats in targets:
        feat_slug = "_".join(f"f{f}" for f in feats)
        pair_key = f"{r_name}:{repo}:{task_id}:{feat_slug}"
        try:
            rep = compile_pair_replay(
                run_name=r_name,
                repo=repo,
                task_id=task_id,
                features=feats,
                logs_dir=logs_dir,
                results_dir=results_dir,
                dataset_dir=dataset_dir,
                extra_logs_dirs=resolved_extra,
            )
            replays[pair_key] = scrub_export_payload(compact_replay_for_export(rep))
            exported_tuples.add((r_name, repo, task_id, feats))
        except Exception as exc:
            print(f"Warning: could not compile replay for {pair_key}: {exc}")

    filtered_pairs: list[dict[str, Any]] = []
    for p in all_pairs:
        repo = str(p["repo"])
        task_id = int(p["task_id"])
        feats = tuple(int(f) for f in (p.get("features") or [p["feature_a"], p["feature_b"]]))
        matching_runs = {k: v for k, v in (p.get("runs") or {}).items() if (k, repo, task_id, feats) in exported_tuples}
        if matching_runs:
            pair_copy = dict(p)
            pair_copy["runs"] = matching_runs
            pair_copy["team_size_max"] = max(
                (int(r.get("team_size") or 2) for r in matching_runs.values()),
                default=int(p.get("team_size_max") or 2),
            )
            filtered_pairs.append(pair_copy)

    exported_run_names = {r_name for p in filtered_pairs for r_name in p["runs"]}
    filtered_runs = [r for r in all_runs if r["run_name"] in exported_run_names]

    recomputed_stories = load_story_traces(
        logs_dir=logs_dir,
        results_dir=results_dir,
        extra_logs_dirs=resolved_extra,
        pairs_index=filtered_pairs,
    )

    return (
        scrub_export_payload(filtered_runs),
        scrub_export_payload(filtered_pairs),
        scrub_export_payload(recomputed_stories),
        replays,
    )


if __name__ == "__main__":
    main()
