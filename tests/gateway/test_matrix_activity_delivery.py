"""Delivery regressions for sticky-pane sealing and burst coalescing."""
import asyncio
import queue
from types import SimpleNamespace

import pytest

from gateway.platforms.base import SendResult
from gateway.config import Platform
from gateway.matrix_activity_pane import MatrixActivityPane
from gateway.run_turn_runner import TurnRunner
from gateway.turn_context import TurnContext
from tests.waiting import async_wait_until


class _PaneAdapter:
    name = "matrix"

    def __init__(self):
        self.sends = []
        self.edits = []
        self.send_results = []
        self.edit_results = []
        self.send_entered = None
        self.send_release = None
        self.edit_entered = None
        self.edit_release = None

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.sends.append(
            {
                "chat_id": chat_id,
                "content": content,
                "reply_to": reply_to,
                "metadata": dict(metadata or {}),
            }
        )
        if self.send_entered is not None:
            self.send_entered.set()
        if self.send_release is not None:
            await self.send_release.wait()
        if self.send_results:
            return self.send_results.pop(0)
        return SendResult(success=True, message_id="$root")

    async def edit_message(
        self, chat_id, message_id, content, *, finalize=False, metadata=None
    ):
        self.edits.append(
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "content": content,
                "metadata": dict(metadata or {}),
            }
        )
        if self.edit_entered is not None:
            self.edit_entered.set()
        if self.edit_release is not None:
            await self.edit_release.wait()
        if self.edit_results:
            return self.edit_results.pop(0)
        return SendResult(success=True, message_id=message_id)


def _pane(adapter=None):
    return MatrixActivityPane(
        adapter=adapter or _PaneAdapter(),
        chat_id="!room:example",
        reply_to="$user",
        metadata={"thread": "kept"},
    )


@pytest.mark.asyncio
async def test_failed_seal_retries_without_new_root():
    adapter = _PaneAdapter()
    pane = _pane(adapter)
    await pane.set_footer("Working")
    adapter.edit_results = [SendResult(success=False, error="temporary")]
    await pane.close()
    assert pane.closed and pane.footer is None
    assert len(adapter.edits) == 2
    assert len(adapter.sends) == 1
    assert all(e["message_id"] == "$root" for e in adapter.edits)


@pytest.mark.asyncio
async def test_exhausted_seal_retains_acknowledged_footer_and_can_retry():
    adapter = _PaneAdapter()
    pane = _pane(adapter)
    await pane.set_footer("Working")
    adapter.edit_results = [SendResult(success=False, error="offline")] * 10
    await pane.close()
    assert not pane.closed
    assert pane.footer == "Working"
    assert 1 < len(adapter.edits) <= 3
    await pane.append_activity("too late")
    assert pane.activity_lines == []
    adapter.edit_results.clear()
    await pane.close()
    assert pane.closed and pane.footer is None
    assert len(adapter.sends) == 1


@pytest.mark.asyncio
async def test_cancelled_failed_seal_finishes_retry_before_propagating():
    adapter = _PaneAdapter()
    pane = _pane(adapter)
    await pane.set_footer("Working")
    adapter.edit_results = [SendResult(success=False, error="temporary")]
    adapter.edit_entered, adapter.edit_release = asyncio.Event(), asyncio.Event()
    task = asyncio.create_task(pane.close())
    await adapter.edit_entered.wait()
    task.cancel()
    adapter.edit_release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert pane.closed and pane.footer is None
    assert len(adapter.edits) == 2
    assert len(adapter.sends) == 1


@pytest.mark.asyncio
async def test_seal_transport_timeout_is_bounded_and_retryable():
    adapter = _PaneAdapter()
    pane = _pane(adapter)
    await pane.set_footer("Working")
    pane.TRANSPORT_TIMEOUT = 0.01
    pane.SEAL_RETRY_DELAY = 0
    adapter.edit_release = asyncio.Event()
    await asyncio.wait_for(pane.close(), timeout=2.0)
    assert not pane.closed and pane.footer == "Working"
    assert len(adapter.edits) == pane.SEAL_ATTEMPTS
    adapter.edit_release.set()
    await pane.close()
    assert pane.closed
    assert len(adapter.sends) == 1


@pytest.mark.asyncio
async def test_heartbeat_and_tool_updates_share_interval_and_idle_flush(monkeypatch):
    import gateway.matrix_activity_pane as module
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock.now))
    adapter = _PaneAdapter()
    pane = _pane(adapter)
    pane.publish_interval = 1.5
    await pane.append_activity("status")
    for i in range(30):
        await pane.set_footer(f"Working {i}")
        await pane.append_activity(f"tool {i}")
    assert not adapter.edits
    clock.now = 1.5
    await pane.flush()
    assert len(adapter.edits) == 1
    html = adapter.edits[-1]["metadata"]["matrix_formatted_body"]
    assert "Working 29" in html and "tool 29" in html
    await pane.flush()
    assert len(adapter.edits) == 1
    await pane.close()
    assert len(adapter.edits) == 2
    assert "Working" not in adapter.edits[-1]["content"]


@pytest.mark.asyncio
async def test_queue_burst_coalesces_and_final_seal_preserves_all_labels():
    adapter = _PaneAdapter()
    pane = _pane(adapter)
    await pane.set_footer("Working")
    ctx = TurnContext()
    ctx.matrix_activity_pane, ctx.progress_queue = pane, queue.Queue()
    ctx._run_still_current = lambda: True
    runner = TurnRunner(SimpleNamespace(), ctx)
    for i in range(80):
        ctx.progress_queue.put(f"tool {i}")
    task = asyncio.create_task(runner._send_matrix_activity_progress())
    await async_wait_until(lambda: len(pane.activity_lines) == 80, what="burst drained into the pane")
    assert len(adapter.edits) <= 1
    task.cancel()
    await task
    await pane.close()
    assert pane.activity_lines == [f"tool {i}" for i in range(80)]
    assert len(adapter.sends) == 1
    assert len(adapter.edits) <= 2
    assert "Working" not in adapter.edits[-1]["content"]
    assert all(e["message_id"] == "$root" for e in adapter.edits)


@pytest.mark.asyncio
async def test_cancel_preserves_dequeued_label_waiting_for_heartbeat_lock():
    adapter = _PaneAdapter()
    pane = _pane(adapter)
    await pane.set_footer("Working")
    dequeued = asyncio.Event()

    class SignallingQueue(queue.Queue):
        def get_nowait(self):
            raw = super().get_nowait()
            dequeued.set()
            return raw

    ctx = TurnContext()
    ctx.matrix_activity_pane, ctx.progress_queue = pane, SignallingQueue()
    ctx._run_still_current = lambda: True
    runner = TurnRunner(SimpleNamespace(), ctx)
    ctx.progress_queue.put("last tool")
    # A heartbeat owns the same lock while the consumer dequeues its label.
    async with pane.lock:
        task = asyncio.create_task(runner._send_matrix_activity_progress())
        await asyncio.wait_for(dequeued.wait(), timeout=2.0)
        task.cancel()
        await asyncio.sleep(0)
    await asyncio.wait_for(task, timeout=2.0)
    await pane.close()
    assert pane.activity_lines == ["last tool"]
    assert "last tool" in adapter.edits[-1]["metadata"]["matrix_formatted_body"]
    assert len(adapter.sends) == 1


@pytest.mark.asyncio
async def test_cancel_drain_coalesces_even_when_transport_exceeds_edit_interval(monkeypatch):
    import gateway.matrix_activity_pane as module

    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock.now))

    class SlowAdapter(_PaneAdapter):
        async def edit_message(self, *args, **kwargs):
            clock.now += 2.0
            return await super().edit_message(*args, **kwargs)

    adapter = SlowAdapter()
    pane = _pane(adapter)
    await pane.set_footer("Working")
    ctx = TurnContext()
    ctx.matrix_activity_pane, ctx.progress_queue = pane, queue.Queue()
    ctx._run_still_current = lambda: True
    runner = TurnRunner(SimpleNamespace(), ctx)
    task = asyncio.create_task(runner._send_matrix_activity_progress())
    await asyncio.sleep(0)
    labels = [f"tool {i}" for i in range(30)]
    for label in labels:
        ctx.progress_queue.put(label)
    clock.now = 2.0
    task.cancel()
    await asyncio.wait_for(task, timeout=2.0)
    assert not adapter.edits  # The shutdown drain collects; close publishes once.
    await pane.close()
    assert pane.activity_lines == labels
    assert len(adapter.edits) == 1
    assert len(adapter.sends) == 1
    html = adapter.edits[-1]["metadata"]["matrix_formatted_body"]
    assert all(label in html for label in labels)
    assert "Working" not in html


@pytest.mark.asyncio
async def test_cancelled_progress_transport_error_still_allows_turn_cleanup():
    entered, release = asyncio.Event(), asyncio.Event()

    class FailingAdapter(_PaneAdapter):
        async def send(self, *args, **kwargs):
            entered.set()
            await release.wait()
            raise TimeoutError("homeserver unavailable")

    pane = _pane(FailingAdapter())
    ctx = TurnContext()
    ctx.matrix_activity_pane, ctx.progress_queue = pane, queue.Queue()
    ctx._run_still_current = lambda: True
    ctx.progress_queue.put("last tool")
    runner = TurnRunner(SimpleNamespace(), ctx)
    task = asyncio.create_task(runner._send_matrix_activity_progress())
    try:
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        task.cancel()
        release.set()
        done, _ = await asyncio.wait({task}, timeout=2.0)
        assert task in done, "transport failure swallowed the cleanup cancellation"
        await task
        assert pane.activity_lines == ["last tool"]
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await task


def test_suppressed_warning_does_not_enter_activity_pane(monkeypatch):
    """A diagnostic the notification policy hides must not reach the sticky pane."""
    import sys
    import types

    fake_run = types.ModuleType("gateway.run")
    fake_run._prepare_gateway_status_message = lambda platform, event_type, message, chat_type=None: message
    fake_run._redact_gateway_user_facing_secrets = lambda text: text
    fake_run._send_or_update_status_coro = lambda *args, **kwargs: None
    monkeypatch.setitem(sys.modules, "gateway.run", fake_run)
    queued = []
    ctx = TurnContext()
    ctx.mute_notification_reply = False
    ctx.source = SimpleNamespace(platform=Platform.MATRIX)
    ctx.matrix_activity_pane = object()
    ctx.progress_queue = SimpleNamespace(put=queued.append)
    ctx.user_config = {
        "display": {"platforms": {"matrix": {"suppress_warning_notifications": True}}},
    }
    runner = TurnRunner(SimpleNamespace(), ctx)
    runner._status_live = lambda: True
    runner._status_callback_sync("warn", "disk almost full")
    assert queued == []
    runner._status_callback_sync("status", "still working")
    assert queued == ["still working"]


@pytest.mark.asyncio
async def test_pane_re_resolves_adapter_and_edits_same_root_after_swap(caplog):
    """A reconnect swaps the adapter mid-turn: the next update edits the SAME root via the
    replacement (#138133), and a reconnect gap (resolver -> None) skips without losing state."""
    first, second = _PaneAdapter(), _PaneAdapter()
    live = {"adapter": first}
    pane = MatrixActivityPane(
        resolve_adapter=lambda: live["adapter"],
        chat_id="!room:example",
        reply_to="$user",
        metadata={"thread": "kept"},
    )
    await pane.append_activity("first tool")
    assert len(first.sends) == 1 and pane.root_event_id == "$root"

    live["adapter"] = None
    with caplog.at_level("DEBUG", logger="gateway.matrix_activity_pane"):
        assert await pane.append_activity("gap tool") is None
    assert "no live adapter" in caplog.text
    assert pane.root_event_id == "$root"
    assert pane.activity_lines == ["first tool", "gap tool"]
    assert len(first.sends) == 1 and not first.edits

    live["adapter"] = second
    await pane.append_activity("second tool")
    assert not second.sends and not first.edits
    assert [e["message_id"] for e in second.edits] == ["$root"]
    edit = second.edits[0]
    assert "gap tool" in edit["metadata"]["matrix_formatted_body"]
    assert edit["metadata"]["matrix_formatted_body_unprefixed"] is True
    await pane.close()
    assert pane.closed and not second.sends and len(first.sends) == 1


@pytest.mark.asyncio
async def test_interleaved_activity_and_commentary_share_one_root_in_order():
    adapter = _PaneAdapter()
    pane = MatrixActivityPane(adapter=adapter, chat_id="!room:example", reply_to="$user")

    await pane.append("Checking the cron backlog first.")
    assert len(adapter.sends) == 1
    assert adapter.sends[0]["content"] == "💬 Commentary (1 update)"
    assert "<li>💬 Checking the cron backlog first.</li>" in adapter.sends[0]["metadata"]["matrix_formatted_body"]

    await pane.append_activity("💻 terminal: ls")
    assert len(adapter.sends) == 1
    assert len(adapter.edits) == 1
    assert adapter.edits[-1]["message_id"] == "$root"
    assert adapter.edits[-1]["content"] == "🛠 Activity (1 tool · 1 note)"

    await pane.append("Found the stale jobs.\nCounting records now.")
    await pane.append_activity("📖 read_file: config.yaml")
    await pane.replace_activity("📖 read_file: config.yaml", "📖 read_file: config.yaml (×2)")
    await pane.set_footer("⏳ Working — 10 min — iteration 7/90, terminal")
    assert adapter.edits[-1]["content"] == (
        "🛠 Activity (2 tools · 2 notes)\n"
        "⏳ Working — 10 min\n"
        "Iteration 7/90 · terminal"
    )
    assert adapter.edits[-1]["metadata"]["matrix_formatted_body"].startswith(
        "<details><summary>"
        "<strong>🛠 Activity (2 tools · 2 notes)</strong>"
        "<br>⏳ Working — 10 min"
        "<br>Iteration 7/90 · terminal"
        "</summary><ol>"
    )

    await pane.close()
    final_edit = adapter.edits[-1]
    assert len(adapter.sends) == 1
    assert final_edit["content"] == "🛠 Activity (2 tools · 2 notes)"
    html = final_edit["metadata"]["matrix_formatted_body"]
    assert html.startswith("<details><summary><strong>🛠 Activity (2 tools · 2 notes)</strong></summary><ol>")
    assert (
        "<li>💬 Checking the cron backlog first.</li>"
        "<li>💻 terminal: ls</li>"
        "<li>💬 Found the stale jobs.<br>Counting records now.</li>"
        "<li>📖 read_file: config.yaml (×2)</li>"
    ) in html
    assert pane.activity_lines == ["💻 terminal: ls", "📖 read_file: config.yaml (×2)"]
    assert pane.commentary_items == ["Checking the cron backlog first.", "Found the stale jobs.\nCounting records now."]


@pytest.mark.asyncio
async def test_bind_turn_wiring_unifies_or_isolates_panes_by_config():
    from gateway.matrix_commentary_pane import MatrixCommentaryPane
    from gateway.run_turn import GatewayTurnMixin
    from gateway.session import SessionSource

    adapter = SimpleNamespace(name="matrix")
    source = SessionSource(platform=Platform.MATRIX, chat_id="!room:example.org", user_id="@user:example.org")
    host = SimpleNamespace(
        _delivery_adapter_for=lambda _source: adapter,
        _run_agent_progress_threading=lambda *_a, **_k: ({"thread_id": "$t"}, "$reply", None),
        hooks=object(),
    )
    turn_runner = SimpleNamespace(
        _step_callback_sync=object(),
        _event_callback_sync=object(),
        _status_callback_sync=object(),
    )

    # Both enabled -> single shared interleaved pane.
    both_ctx = TurnContext(source=source, tool_progress_enabled=True, interim_assistant_messages_enabled=True)
    GatewayTurnMixin._run_agent_bind_turn_wiring(host, both_ctx, turn_runner, source, "$e1", False)
    assert isinstance(both_ctx.matrix_activity_pane, MatrixActivityPane)
    assert both_ctx.matrix_commentary_pane is both_ctx.matrix_activity_pane

    # Commentary disabled -> tool activity only, commentary pane stays None.
    tools_only_ctx = TurnContext(source=source, tool_progress_enabled=True, interim_assistant_messages_enabled=False)
    GatewayTurnMixin._run_agent_bind_turn_wiring(host, tools_only_ctx, turn_runner, source, "$e2", False)
    assert isinstance(tools_only_ctx.matrix_activity_pane, MatrixActivityPane)
    assert tools_only_ctx.matrix_commentary_pane is None

    # Tool progress disabled -> commentary-only pane still works independently.
    commentary_only_ctx = TurnContext(source=source, tool_progress_enabled=False, interim_assistant_messages_enabled=True)
    GatewayTurnMixin._run_agent_bind_turn_wiring(host, commentary_only_ctx, turn_runner, source, "$e3", False)
    assert commentary_only_ctx.matrix_activity_pane is None
    assert isinstance(commentary_only_ctx.matrix_commentary_pane, MatrixCommentaryPane)
