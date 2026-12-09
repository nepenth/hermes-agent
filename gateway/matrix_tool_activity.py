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
_COMMENTARY_CHAR_LIMIT = 600


def _format_tool_item(line: str) -> str:
    s = str(line or "").strip()
    if not s:
        return ""
    if s in {"```", "~~~"} or set(s) <= {"`", "~", " "}:
        return ""
    if s.startswith("```") or s.startswith("~~~"):
        return ""
    s = s.splitlines()[0].strip()
    s = re.sub(r"\s+", " ", s)
    if len(s) > 400:
        s = s[:397] + "..."
    return f"<li>{_html.escape(s)}</li>"


def _format_commentary_item(text: str) -> str:
    s = str(text or "").strip()
    if not s:
        return ""
    if len(s) > _COMMENTARY_CHAR_LIMIT:
        s = s[: _COMMENTARY_CHAR_LIMIT - 3] + "..."
    parts = [p.strip() for p in re.split(r"\n+", s) if p.strip()]
    if not parts:
        return ""
    return "<li>💬 " + "<br>".join(_html.escape(p) for p in parts) + "</li>"


def _capitalize_leading(text: str) -> str:
    return text[0].upper() + text[1:] if text else text


def _format_footer_lines(footer: str | None) -> list[str]:
    """Break a heartbeat footer into compact stacked lines below the summary title.

    Example: ``⏳ Working — 10 min — iteration 7/90, terminal`` becomes:
    ``["⏳ Working — 10 min", "Iteration 7/90 · terminal"]``.
    """
    raw = str(footer or "").strip()
    if not raw:
        return []
    if "\n" in raw:
        return [line.strip() for line in raw.splitlines() if line.strip()]
    parts = [p.strip() for p in re.split(r"\s+(?:—|--)\s+", raw) if p.strip()]
    if len(parts) >= 3:
        detail = _capitalize_leading(" — ".join(parts[2:]))
        if detail.startswith("Iteration "):
            detail = detail.replace(", ", " · ", 1)
        return [f"{parts[0]} — {parts[1]}", detail]
    if len(parts) == 2:
        if parts[1][:1].isdigit():
            return [f"{parts[0]} — {parts[1]}"]
        detail = _capitalize_leading(parts[1])
        if detail.startswith("Iteration "):
            detail = detail.replace(", ", " · ", 1)
        return [parts[0], detail]
    return [raw]


def matrix_activity_bodies(
    entries: Sequence[tuple[str, str] | str] | Iterable[tuple[str, str] | str],
    footer: str | None = None,
) -> tuple[str, str]:
    """Build plain body + default-collapsed HTML for a unified Matrix turn pane.

    Each entry is either ``("tool", text)``, ``("commentary", text)``, or a plain
    ``str`` (treated as ``"tool"``). Entries render chronologically inside one
    default-collapsed ``<details><summary><strong>...</strong></summary><ol>...</ol></details>``
    so ``<details>`` stays the stable root across ``m.replace`` edits.

    Summary titles adapt to what actually occurred in the turn:
    - tools only (or heartbeat-only): ``🛠 Tool activity (N updates)`` / ``🛠 Tool activity``
    - commentary only: ``💬 Commentary (N updates)``
    - interleaved tools + commentary: ``🛠 Activity (X tools · Y notes)``
    """
    items: deque[tuple[str, int]] = deque()
    items_size = 0
    n_tools = 0
    n_notes = 0
    for entry in entries:
        if isinstance(entry, tuple) and len(entry) == 2:
            kind, raw = entry
        else:
            kind, raw = "tool", entry
        if kind == "commentary":
            item = _format_commentary_item(raw)
            if not item:
                continue
            n_notes += 1
        else:
            item = _format_tool_item(raw)
            if not item:
                continue
            n_tools += 1
        size = len(json.dumps(item, ensure_ascii=True))
        items.append((item, size))
        items_size += size
        while items_size > _ITEMS_JSON_LIMIT:
            _, removed_size = items.popleft()
            items_size -= removed_size

    footer_lines = _format_footer_lines(footer)
    total = n_tools + n_notes
    if n_tools and n_notes:
        tool_label = f"{n_tools} tool{'s' if n_tools != 1 else ''}"
        note_label = f"{n_notes} note{'s' if n_notes != 1 else ''}"
        title = f"🛠 Activity ({tool_label} · {note_label})"
    elif n_notes:
        title = f"💬 Commentary ({n_notes} update{'s' if n_notes != 1 else ''})"
    elif n_tools:
        title = f"🛠 Tool activity ({n_tools} update{'s' if n_tools != 1 else ''})"
    else:
        title = "🛠 Tool activity"

    body = "\n".join([title, *footer_lines]) if footer_lines else title
    summary_html = f"<strong>{_html.escape(title)}</strong>"
    if footer_lines:
        summary_html += "<br>" + "<br>".join(_html.escape(line) for line in footer_lines)
    inner_parts: list[str] = []
    if items:
        if len(items) < total:
            inner_parts.append(f"<p>Showing latest {len(items)} updates.</p>")
        html_items = "".join(item for item, _ in items)
        inner_parts.append(f"<ol>{html_items}</ol>")
    formatted_body = (
        f"<details><summary>{summary_html}</summary>"
        + "".join(inner_parts)
        + "</details>"
    )
    return body, formatted_body


def matrix_tool_activity_bodies(
    lines: Sequence[str] | Iterable[str],
    footer: str | None = None,
) -> tuple[str, str]:
    """Build plain body + default-collapsed HTML for Matrix tool progress."""
    return matrix_activity_bodies((("tool", line) for line in lines), footer=footer)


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
