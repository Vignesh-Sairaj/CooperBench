"""Mounted append-only plain-text shared log coordination for Mini-SWE-Agent v2."""

from __future__ import annotations

import json
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml

SharedLogTaxonomy = Literal["intents", "delm", "none"]

INTENT_TAGS: tuple[str, ...] = ("PROPOSAL", "REQUEST", "RESPONSE", "ACK", "FYI")
DELM_TAGS: tuple[str, ...] = ("FACT", "FAIL")

CONTAINER_SHARED_DIR = "/shared"
CONTAINER_META_DIR = "/var/run/cb_shared_log"
CONTAINER_POST_LOG_PATH = "/usr/local/bin/post_log"

_LOG_LINE_RE = re.compile(
    r"^\[#(?P<seq>\d+)\s+(?P<hms>\d{2}:\d{2}:\d{2}Z)\s+(?P<actor>\S+?)(?:\s+(?P<tag>[A-Za-z]+))?\]\s?(?P<body>.*)$"
)


@dataclass(frozen=True, slots=True)
class SharedLogPaths:
    """Host-side paths for one pair's mounted shared log."""

    root: Path
    public_dir: Path
    meta_dir: Path
    log_file: Path
    events_file: Path


def allowed_tags_for_taxonomy(taxonomy: str) -> tuple[str, ...]:
    """Return the uppercase tag tuple permitted for a shared-log taxonomy."""
    if taxonomy == "intents":
        return INTENT_TAGS
    if taxonomy == "delm":
        return DELM_TAGS
    if taxonomy == "none":
        return ()
    raise ValueError(f"Unsupported shared_log_taxonomy {taxonomy!r}; expected 'intents', 'delm', or 'none'")


def read_shared_log_agent_settings(agent_config: str | Path | None) -> dict[str, Any]:
    """Read shared-log settings from an agent config YAML without altering defaults."""
    if not agent_config:
        return {}
    path = Path(agent_config)
    if not path.exists():
        return {}
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    cfg = raw.get("config", raw) if isinstance(raw, dict) else {}
    agent_cfg = cfg.get("agent", {}) if isinstance(cfg, dict) else {}
    return agent_cfg if isinstance(agent_cfg, dict) else {}


def is_shared_log_enabled(agent_config: str | Path | None) -> bool:
    """Return True when ``agent_config`` opts into ``agent.shared_log``."""
    return bool(read_shared_log_agent_settings(agent_config).get("shared_log", False))


def prepare_shared_log_dirs(
    log_dir: Path | str,
    *,
    shared_log_path: str = "/shared/comms.log",
) -> SharedLogPaths:
    """Create fresh world-writable public and metadata directories for one pair.

    ``public_dir`` contains only the append-only log file so ``ls /shared`` inside
    each container exposes nothing else; locks and JSONL metadata live in ``meta_dir``.
    """
    root = Path(log_dir).resolve() / "shared_log"
    if root.exists():
        shutil.rmtree(root)

    public_dir = root / "public"
    meta_dir = root / "meta"
    public_dir.mkdir(parents=True, exist_ok=True)
    meta_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o777)
    os.chmod(public_dir, 0o777)
    os.chmod(meta_dir, 0o777)

    log_filename = Path(shared_log_path).name or "comms.log"
    log_file = public_dir / log_filename
    log_file.write_text("", encoding="utf-8")
    os.chmod(log_file, 0o666)

    events_file = meta_dir / "events.jsonl"
    events_file.write_text("", encoding="utf-8")
    os.chmod(events_file, 0o666)

    for aux_name, initial in (("seq", "0\n"), ("comms.lock", "")):
        aux_path = meta_dir / aux_name
        aux_path.write_text(initial, encoding="utf-8")
        os.chmod(aux_path, 0o666)

    return SharedLogPaths(
        root=root,
        public_dir=public_dir,
        meta_dir=meta_dir,
        log_file=log_file,
        events_file=events_file,
    )


def render_post_log_script() -> str:
    """Return the pure POSIX bash ``post_log`` CLI installed into containers."""
    return r"""#!/usr/bin/env bash
set -eu

AGENT="${CB_AGENT_ID:-agent}"
LOG_PATH="${CB_SHARED_LOG_PATH:-/shared/comms.log}"
TAXONOMY="${CB_SHARED_LOG_TAXONOMY:-intents}"
META_DIR="${CB_SHARED_LOG_META_DIR:-/var/run/cb_shared_log}"

usage() {
  case "$TAXONOMY" in
    intents)
      echo "Allowed tags (intents): PROPOSAL REQUEST RESPONSE ACK FYI" >&2
      echo "Usage: post_log <TAG> \"message\"  or  post_log <TAG> <<'EOF' ... EOF  (or --tag <TAG>)" >&2
      ;;
    delm)
      echo "Allowed tags (delm): FACT FAIL" >&2
      echo "Usage: post_log <TAG> \"message\"  or  post_log <TAG> <<'EOF' ... EOF  (or --tag <TAG>)" >&2
      ;;
    none)
      echo "Usage: post_log \"message\"  or  post_log <<'EOF' ... EOF (untagged; taxonomy=none)" >&2
      ;;
    *)
      echo "post_log: invalid CB_SHARED_LOG_TAXONOMY='$TAXONOMY'" >&2
      ;;
  esac
}

TAG_ARG=""
while [ $# -gt 0 ]; do
  case "$1" in
    -h|--help)
      usage
      exit 0
      ;;
    -t|--tag)
      if [ $# -lt 2 ]; then
        echo "post_log: $1 requires a tag argument" >&2
        usage
        exit 2
      fi
      TAG_ARG="$2"
      shift 2
      ;;
    --tag=*)
      TAG_ARG="${1#--tag=}"
      shift
      ;;
    --)
      shift
      break
      ;;
    *)
      break
      ;;
  esac
done

TAG=""
case "$TAXONOMY" in
  intents|delm)
    if [ -z "$TAG_ARG" ]; then
      if [ $# -lt 1 ]; then
        echo "post_log: missing required tag" >&2
        usage
        exit 2
      fi
      TAG_ARG="$1"
      shift
    fi
    TAG="$(printf '%s' "$TAG_ARG" | tr '[:lower:]' '[:upper:]')"
    if [ "$TAXONOMY" = "intents" ]; then
      case "$TAG" in
        PROPOSAL|REQUEST|RESPONSE|ACK|FYI) ;;
        *)
          echo "post_log: invalid tag '$TAG_ARG' for taxonomy 'intents'" >&2
          usage
          exit 2
          ;;
      esac
    else
      case "$TAG" in
        FACT|FAIL) ;;
        *)
          echo "post_log: invalid tag '$TAG_ARG' for taxonomy 'delm'" >&2
          usage
          exit 2
          ;;
      esac
    fi
    ;;
  none)
    if [ -n "$TAG_ARG" ]; then
      echo "post_log: taxonomy 'none' does not accept --tag" >&2
      usage
      exit 2
    fi
    ;;
  *)
    echo "post_log: unknown taxonomy '$TAXONOMY'" >&2
    exit 2
    ;;
esac

if [ $# -gt 0 ]; then
  MSG="$*"
else
  MSG="$(cat)"
fi
MSG="$(printf '%s' "$MSG" | tr -d '\r')"

if [ -z "$(printf '%s' "$MSG" | tr -d '[:space:]')" ]; then
  echo "post_log: message cannot be empty" >&2
  exit 2
fi

mkdir -p "$(dirname "$LOG_PATH")" "$META_DIR"

LOCK_HELD=0
cleanup_lock() {
  if [ "$LOCK_HELD" -eq 1 ]; then
    rmdir "$META_DIR/lock.d" 2>/dev/null || true
    LOCK_HELD=0
  fi
}
trap cleanup_lock EXIT INT TERM

if [ "${CB_SHARED_LOG_FORCE_MKDIR_LOCK:-0}" != "1" ] && command -v flock >/dev/null 2>&1; then
  exec 9>>"$META_DIR/comms.lock"
  flock -x 9
else
  tries=0
  while ! mkdir "$META_DIR/lock.d" 2>/dev/null; do
    tries=$((tries + 1))
    if [ "$tries" -ge 1000 ]; then
      echo "post_log: timed out waiting for shared log lock" >&2
      exit 1
    fi
    sleep 0.01 2>/dev/null || sleep 1
  done
  LOCK_HELD=1
fi

PREV_SEQ=0
if [ -f "$META_DIR/seq" ]; then
  RAW_SEQ="$(tr -d '[:space:]' < "$META_DIR/seq" 2>/dev/null || true)"
  case "$RAW_SEQ" in
    ''|*[!0-9]*) PREV_SEQ=0 ;;
    *) PREV_SEQ="$RAW_SEQ" ;;
  esac
fi
SEQ_NUM=$((PREV_SEQ + 1))
printf '%s\n' "$SEQ_NUM" > "$META_DIR/seq"
SEQ_PADDED="$(printf '%03d' "$SEQ_NUM")"

TS_SHORT="$(date -u +"%H:%M:%SZ")"
TS_ISO="$(date -u +"%Y-%m-%dT%H:%M:%SZ")"
TS_EPOCH="$(date -u +"%s")"

if [ -n "$TAG" ]; then
  PREFIX="[#$SEQ_PADDED $TS_SHORT $AGENT $TAG] "
else
  PREFIX="[#$SEQ_PADDED $TS_SHORT $AGENT] "
fi

printf '%s\n' "$MSG" | while IFS= read -r line; do
  printf '%s%s\n' "$PREFIX" "$line"
done >> "$LOG_PATH"

json_escape_bash() {
  local s="$1"
  s="${s//\\/\\\\}"
  s="${s//\"/\\\"}"
  s="${s//$'\n'/\\n}"
  s="${s//$'\r'/\\r}"
  s="${s//$'\t'/\\t}"
  s="${s//$'\b'/\\b}"
  s="${s//$'\f'/\\f}"
  printf '%s' "$s"
}

if [ "${CB_SHARED_LOG_NO_PYTHON:-0}" != "1" ] && command -v python3 >/dev/null 2>&1; then
  printf '%s' "$MSG" | \
    CB_EV_SEQ="$SEQ_NUM" \
    CB_EV_SEQ_STR="$SEQ_PADDED" \
    CB_EV_TS="$TS_ISO" \
    CB_EV_AGENT="$AGENT" \
    CB_EV_TAG="$TAG" \
    CB_EV_TAXONOMY="$TAXONOMY" \
    python3 -c '
import json, os, sys, time
print(json.dumps({
    "seq": int(os.environ["CB_EV_SEQ"]),
    "seq_str": os.environ["CB_EV_SEQ_STR"],
    "timestamp": time.time(),
    "iso_timestamp": os.environ["CB_EV_TS"],
    "from": os.environ["CB_EV_AGENT"],
    "to": "all",
    "tag": os.environ["CB_EV_TAG"] or None,
    "taxonomy": os.environ["CB_EV_TAXONOMY"],
    "message": sys.stdin.read(),
}, ensure_ascii=False))
' >> "$META_DIR/events.jsonl"
else
  ESC_AGENT="$(json_escape_bash "$AGENT")"
  ESC_MSG="$(json_escape_bash "$MSG")"
  ESC_TAXONOMY="$(json_escape_bash "$TAXONOMY")"
  if [ -n "$TAG" ]; then
    TAG_JSON="\"$(json_escape_bash "$TAG")\""
  else
    TAG_JSON="null"
  fi
  printf '{"seq": %s, "seq_str": "%s", "timestamp": %s, "iso_timestamp": "%s", "from": "%s", "to": "all", "tag": %s, "taxonomy": "%s", "message": "%s"}\n' \
    "$SEQ_NUM" "$SEQ_PADDED" "$TS_EPOCH" "$TS_ISO" "$ESC_AGENT" "$TAG_JSON" "$ESC_TAXONOMY" "$ESC_MSG" >> "$META_DIR/events.jsonl"
fi

if [ "$LOCK_HELD" -eq 1 ]; then
  rmdir "$META_DIR/lock.d" 2>/dev/null || true
  LOCK_HELD=0
fi

if [ -n "$TAG" ]; then
  echo "Posted #$SEQ_PADDED [$TAG] to $LOG_PATH"
else
  echo "Posted #$SEQ_PADDED to $LOG_PATH"
fi
"""


def parse_shared_log_events(
    shared_log_root: Path | str,
    *,
    log_filename: str = "comms.log",
) -> list[dict[str, Any]]:
    """Extract conversation-shaped entries from ``meta/events.jsonl`` and any raw log fallback lines."""
    root = Path(shared_log_root)
    events_file = root / "meta" / "events.jsonl"
    log_file = root / "public" / log_filename

    records: list[dict[str, Any]] = []
    recorded_seqs: set[int] = set()

    if events_file.is_file():
        for raw_line in events_file.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            seq = item.get("seq")
            if isinstance(seq, int):
                recorded_seqs.add(seq)
            records.append(
                {
                    "from": item.get("from", "unknown"),
                    "to": item.get("to", "all"),
                    "tag": item.get("tag"),
                    "message": item.get("message", ""),
                    "timestamp": item.get("timestamp"),
                    "seq": seq,
                }
            )

    if log_file.is_file():
        records.extend(
            _parse_untracked_log_lines(log_file.read_text(encoding="utf-8", errors="replace"), recorded_seqs)
        )

    return records


def _parse_untracked_log_lines(text: str, recorded_seqs: set[int]) -> list[dict[str, Any]]:
    """Parse log lines missing from ``events.jsonl`` (e.g. direct ``>>`` appends)."""
    extras: list[dict[str, Any]] = []
    pending_raw: list[str] = []
    current_formatted: tuple[int, str, str, str | None] | None = None
    current_body: list[str] = []

    def _flush_raw() -> None:
        if pending_raw:
            extras.append(
                {
                    "from": "unknown",
                    "to": "all",
                    "tag": None,
                    "message": "\n".join(pending_raw),
                    "timestamp": None,
                    "seq": None,
                }
            )
            pending_raw.clear()

    def _flush_formatted() -> None:
        nonlocal current_formatted
        if current_formatted is not None:
            seq, _hms, actor, tag = current_formatted
            extras.append(
                {
                    "from": actor,
                    "to": "all",
                    "tag": tag,
                    "message": "\n".join(current_body),
                    "timestamp": None,
                    "seq": seq,
                }
            )
            current_formatted = None
            current_body.clear()

    for line in text.splitlines():
        match = _LOG_LINE_RE.match(line)
        if match:
            seq = int(match.group("seq"))
            if seq in recorded_seqs:
                _flush_raw()
                _flush_formatted()
                continue
            _flush_raw()
            key = (
                seq,
                match.group("hms"),
                match.group("actor"),
                match.group("tag").upper() if match.group("tag") else None,
            )
            if current_formatted != key:
                _flush_formatted()
                current_formatted = key
            current_body.append(match.group("body"))
        else:
            _flush_formatted()
            if line.strip() or pending_raw:
                pending_raw.append(line)

    _flush_formatted()
    _flush_raw()
    return extras
