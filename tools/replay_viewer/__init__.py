"""Three-pane log replay viewer for CooperBench multi-agent runs."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .compiler import (
    compile_pair_replay,
    list_pairs_index,
    list_runs,
    load_story_traces,
)

if TYPE_CHECKING:
    from .server import (
        compact_replay_for_export as compact_replay_for_export,
    )
    from .server import (
        export_static_html as export_static_html,
    )
    from .server import (
        export_static_site as export_static_site,
    )
    from .server import (
        scrub_export_payload as scrub_export_payload,
    )

__all__ = [
    "compact_replay_for_export",
    "compile_pair_replay",
    "export_static_html",
    "export_static_site",
    "list_pairs_index",
    "list_runs",
    "load_story_traces",
    "scrub_export_payload",
]


def __getattr__(name: str) -> Any:
    if name in (
        "compact_replay_for_export",
        "export_static_html",
        "export_static_site",
        "scrub_export_payload",
    ):
        from . import server

        return getattr(server, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
