"""Matrix Tool activity payload helpers (always-visible sticky list)."""

from __future__ import annotations

import html as _html
import json
import re
from collections import deque
from typing import Any, Iterable, Sequence


# Replacement events carry HTML twice. Budget escaped JSON, leaving room for event
# metadata and encryption overhead, while keeping the most recent tools visible.
_ITEMS_JSON_LIMIT = 12_000


def matrix_tool_activity_bodies(
    lines: Sequence[str] | Iterable[str],
    footer: str | None = None,
) -> tuple[str, str]:
    """Build plain body + default-collapsed HTML for Matrix tool progress.

    Contract:
    - tools-only plain body: ``🛠 Tool activity (N updates)`` (with optional `` · <footer_text>``)
    - HTML: default-collapsed ``<details><summary><strong>...</strong></summary>...</details>``
      keeping ``<details>`` as the stable root across ``m.replace`` edits (so DOM-reconciling clients
      like Synara Desktop keep an expanded pane open across live updates)
    - no fences, spoilers, or multi-line dumps
    """
    items: deque[tuple[str, int]] = deque()
    items_size = 0
    n = 0
    for line in lines:
        s = str(line or "").strip()
        if not s:
            continue
        if s in {"```", "~~~"} or set(s) <= {"`", "~", " "}:
            continue
        if s.startswith("```") or s.startswith("~~~"):
            continue
        s = s.splitlines()[0].strip()
        s = re.sub(r"\s+", " ", s)
        if len(s) > 400:
            s = s[:397] + "..."
        n += 1
        item = f"<li>{_html.escape(s)}</li>"
        size = len(json.dumps(item, ensure_ascii=True))
        items.append((item, size))
        items_size += size
        while items_size > _ITEMS_JSON_LIMIT:
            _, removed_size = items.popleft()
            items_size -= removed_size
    footer_text = str(footer or "").strip() or None
    title = (
        f"🛠 Tool activity ({n} update{'s' if n != 1 else ''})"
        if n
        else "🛠 Tool activity"
    )
    body = f"{title} · {footer_text}" if footer_text else title
    inner_parts: list[str] = []
    if items:
        if len(items) < n:
            inner_parts.append(f"<p>Showing latest {len(items)} updates.</p>")
        html_items = "".join(item for item, _ in items)
        inner_parts.append(f"<ol>{html_items}</ol>")
    formatted_body = (
        f"<details><summary><strong>{_html.escape(body)}</strong></summary>"
        + "".join(inner_parts)
        + "</details>"
    )
    return body, formatted_body


def is_matrix_pane_target(adapter: Any, source: Any) -> bool:
    """True when this turn answers through Matrix, so tool activity renders as the sticky pane.

    A detached route (a conversation its chat moved past) answers its app viewers through the
    local adapter even when the session started on Matrix, so it keeps the generic progress path.
    """
    from gateway.session_detached import detached_route_of

    if detached_route_of(source) is not None:
        return False
    platform = getattr(source, "platform", None)
    return getattr(adapter, "name", "") == "matrix" or getattr(platform, "value", platform) == "matrix"
