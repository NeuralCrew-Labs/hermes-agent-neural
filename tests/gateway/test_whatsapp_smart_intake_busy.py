"""Tests for unified WhatsApp burst collection and smart busy intake arbitration."""

from __future__ import annotations

import asyncio
import queue
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.platforms.event import MessageEvent, MessageType
from gateway.platforms.helpers import (
    await_batch_quiet_and_presence,
    build_batch_item,
    merge_inbound_batch_event,
    resolve_batch_params_for_event,
)
from gateway.session import SessionSource
from gateway.whatsapp_intake_arbiter import (
    BusyArbiterVerdict,
    IdleBatchVerdict,
    analyze_idle_batch,
    arbitrate_busy_batch,
    format_idle_batch_annotation,
    generate_quick_reply,
)


def _ev(
    text: str,
    *,
    user_id: str = "u1",
    user_name: str = "Jesus",
    chat_id: str = "c1",
    chat_type: str = "dm",
    msg_type: MessageType = MessageType.TEXT,
    media_urls=None,
    media_types=None,
    message_id: str = "m1",
    reply_to_message_id: str | None = None,
) -> MessageEvent:
    src = SessionSource(
        platform=Platform.WHATSAPP,
        chat_id=chat_id,
        chat_type=chat_type,
        user_id=user_id,
        user_name=user_name,
    )
    return MessageEvent(
        text=text,
        source=src,
        message_type=msg_type,
        media_urls=list(media_urls or ()),
        media_types=list(media_types or ()),
        message_id=message_id,
        reply_to_message_id=reply_to_message_id,
    )


def _mock_llm_response(content: str):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


# ── 1. Unified WhatsApp burst collector & structured _batch_items ────────────


def test_whatsapp_canonical_batch_defaults_and_no_profile_overrides():
    from plugins.platforms.whatsapp.adapter import WhatsAppAdapter

    cfg = PlatformConfig(
        enabled=True,
        extra={
            "profile_batch_overrides": {
                "roshi": {"text_batch_delay_seconds": 1.0, "multimodal_batching": False}
            }
        },
    )
    adapter = WhatsAppAdapter(cfg)
    assert adapter._text_batch_delay_seconds == 5.0
    assert adapter._text_batch_split_delay_seconds == 6.5
    assert adapter._text_batch_presence_extend_seconds == 4.0
    assert adapter._text_batch_hard_cap_seconds == 20.0
    assert adapter._multimodal_batching is True

    params = resolve_batch_params_for_event(adapter, _ev("hola", user_id="u1"))
    assert params == {
        "delay": 5.0,
        "split_delay": 6.5,
        "presence_extend": 4.0,
        "hard_cap": 20.0,
        "multimodal": True,
    }


def test_merge_preserves_structured_batch_items_for_multi_sender_group():
    first = _ev("revisa el reel", user_id="u1", user_name="Jesus", chat_type="group", message_id="m1")
    second = _ev(
        "y revisa el audio",
        user_id="u2",
        user_name="Jonathan",
        chat_type="group",
        message_id="m2",
        reply_to_message_id="m1",
    )
    third = _ev(
        "",
        user_id="u1",
        user_name="Jesus",
        chat_type="group",
        msg_type=MessageType.VOICE,
        media_urls=["/tmp/a.ogg"],
        media_types=["audio/ogg"],
        message_id="m3",
    )
    first._batch_items = [build_batch_item(first)]  # type: ignore[attr-defined]
    merge_inbound_batch_event(first, second, lambda a, b: f"{a}\n{b}" if a else b)
    merge_inbound_batch_event(first, third, lambda a, b: f"{a}\n{b}" if a else b)

    items = first._batch_items  # type: ignore[attr-defined]
    assert len(items) == 3
    assert items[0]["sender_name"] == "Jesus"
    assert items[1]["sender_name"] == "Jonathan"
    assert items[1]["reply_to_id"] == "m1"
    assert items[2]["media_types"] == ["audio/ogg"]


@pytest.mark.asyncio
async def test_presence_extend_waits_while_composing_and_respects_hard_cap():
    ev = _ev("parte 1")
    ev._batch_first_ts = time.monotonic()  # type: ignore[attr-defined]
    checks = {"n": 0}

    async def _composing(_pending):
        checks["n"] += 1
        return checks["n"] == 1

    adapter = SimpleNamespace(
        _text_batch_delay_seconds=0.02,
        _text_batch_split_delay_seconds=0.04,
        _text_batch_presence_extend_seconds=0.03,
        _text_batch_hard_cap_seconds=0.5,
        _multimodal_batching=True,
        _pending_text_batches={"k": ev},
        _pending_text_batch_tasks={},
        _text_batch_delay_for=lambda _p: 0.02,
        _is_sender_composing=_composing,
        config=SimpleNamespace(extra={}),
    )
    ok = await await_batch_quiet_and_presence(adapter, "k", current_task=None)
    assert ok is True
    assert checks["n"] == 2


# ── 2. Idle burst analyzer ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_idle_single_message_short_circuits_without_llm():
    with patch("gateway.whatsapp_intake_arbiter._call_arbiter_sync") as mock_call:
        verdict = await analyze_idle_batch([build_batch_item(_ev("hola"))])
    assert verdict.kind == "COMPOSITE_TASK"
    assert verdict.used_fallback is False
    mock_call.assert_not_called()


@pytest.mark.asyncio
async def test_idle_independent_tasks_annotates_user_turn():
    items = [
        build_batch_item(_ev("mándame el reporte de ventas")),
        build_batch_item(_ev("recuérdame la hora de la reunión")),
    ]
    with patch(
        "gateway.whatsapp_intake_arbiter._call_arbiter_sync",
        return_value='{"kind": "INDEPENDENT_TASKS", "groups": [[1], [2]], "rationale": "dos temas"}',
    ):
        verdict = await analyze_idle_batch(items)
    assert verdict.kind == "INDEPENDENT_TASKS"
    assert verdict.groups == ((1,), (2,))
    annotated = format_idle_batch_annotation(items, verdict, "raw")
    assert "Solicitud 1:" in annotated
    assert "Solicitud 2:" in annotated


@pytest.mark.asyncio
async def test_idle_invalid_json_falls_back_to_composite():
    items = [build_batch_item(_ev("a")), build_batch_item(_ev("b"))]
    with patch("gateway.whatsapp_intake_arbiter._call_arbiter_sync", return_value="not json"):
        verdict = await analyze_idle_batch(items)
    assert verdict.kind == "COMPOSITE_TASK"
    assert verdict.used_fallback is True


# ── 3. Busy arbiter & smart handler ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_busy_arbiter_valid_verdicts_and_fail_safe():
    ctx = {"user_intent": "reporte ventas", "current_step": "analizando", "elapsed_s": 20}
    items = [build_batch_item(_ev("incluye también Agua de Dios"))]
    with patch(
        "gateway.whatsapp_intake_arbiter._call_arbiter_sync",
        return_value='```json\n{"action": "STEER", "confidence": 0.92, "reason": "amplía alcance"}\n```',
    ):
        v = await arbitrate_busy_batch(active_context=ctx, batch_items=items)
    assert v.action == "STEER"
    assert v.confidence == pytest.approx(0.92)
    assert v.used_fallback is False

    with patch("gateway.whatsapp_intake_arbiter._call_arbiter_sync", side_effect=RuntimeError("boom")):
        v_err = await arbitrate_busy_batch(active_context=ctx, batch_items=items)
    assert v_err.action == "QUEUE"
    assert v_err.used_fallback is True


@pytest.mark.asyncio
async def test_quick_reply_sanitizes_and_handles_need_queue():
    ctx = {"user_intent": "auditar logs", "elapsed_s": 30}
    items = [build_batch_item(_ev("¿cómo vas?"))]
    with patch(
        "gateway.whatsapp_intake_arbiter._call_arbiter_sync",
        return_value="Voy revisando los últimos registros, enseguida te aviso.",
    ):
        reply = await generate_quick_reply(active_context=ctx, recent_history=[], batch_items=items)
    assert reply == "Voy revisando los últimos registros, enseguida te aviso."

    with patch("gateway.whatsapp_intake_arbiter._call_arbiter_sync", return_value="NEED_QUEUE"):
        assert await generate_quick_reply(active_context=ctx, recent_history=[], batch_items=items) is None

    with patch(
        "gateway.whatsapp_intake_arbiter._call_arbiter_sync",
        return_value="Mira /opt/hermes-agent-data/state.db",
    ):
        assert await generate_quick_reply(active_context=ctx, recent_history=[], batch_items=items) is None


def _make_smart_runner():
    from gateway.run_busy import GatewayBusySessionMixin
    from gateway.run_inbound import GatewayInboundMixin
    from gateway.run_config_loaders import GatewayConfigLoadersMixin

    class _Runner(GatewayInboundMixin, GatewayBusySessionMixin, GatewayConfigLoadersMixin):
        pass

    r = _Runner.__new__(_Runner)
    r._draining = False
    r._restart_requested = False
    r._busy_input_mode = "smart"
    r._busy_text_mode = "queue"
    r.config = SimpleNamespace(multiplex_profiles=False)
    r._is_user_authorized_for_source = lambda _s: True
    r._admit_bot_message_for_source = lambda _s: True
    r._admit_bot_chain = lambda _e: True
    r._mute_drops = lambda _e: False
    r._route_plaintext_approval_while_busy = AsyncMock(return_value=False)
    r._busy_command_turn = AsyncMock(return_value=(False, None))
    r._send_busy_reply = AsyncMock()
    r._queue_or_replace_pending_event = MagicMock()
    r._resolve_busy_steer_or_redirect = AsyncMock()
    r.session_store = None
    return r


def _make_turn_state(agent, *, bubble_id=None, bubble_age=10.0):
    pq: queue.Queue = queue.Queue()
    ctx = SimpleNamespace(
        user_intent="Generar reporte Golden Game",
        last_progress_msg=["consultando ventas"],
        _progress_recent_steps=["consultando ventas"],
        _progress_bubble_msg_id=bubble_id,
        _progress_bubble_created_at=(time.monotonic() - bubble_age) if bubble_id else None,
        _progress_bubble_expired=False,
        _progress_phase_started_at=time.monotonic() - 30.0,
        is_first_turn=True,
        progress_queue=pq,
    )
    turn = SimpleNamespace(
        agent=agent,
        ctx=ctx,
        started_ts=time.time() - 30.0,
        running_event=lambda: _ev("Generar reporte Golden Game"),
    )
    return SimpleNamespace(turn=turn), ctx, pq


@pytest.mark.asyncio
async def test_smart_busy_steer_updates_progress_and_skips_queue():
    runner = _make_smart_runner()
    agent = object()
    state, ctx, pq = _make_turn_state(agent, bubble_id="b1")
    runner._peek_session_state = lambda _k: state
    runner._delivery_adapter_for = lambda _s: SimpleNamespace(format_message=lambda x: x)
    runner._resolve_busy_steer_or_redirect = AsyncMock(
        return_value=SimpleNamespace(steered=True, redirected=False)
    )
    ev = _ev("incluye también Agua de Dios")
    with patch(
        "gateway.whatsapp_intake_arbiter.arbitrate_busy_batch",
        new=AsyncMock(return_value=BusyArbiterVerdict(action="STEER", confidence=0.95)),
    ):
        handled = await runner._handle_active_session_busy_message(ev, "s1")
    assert handled is True
    runner._resolve_busy_steer_or_redirect.assert_awaited_once()
    runner._queue_or_replace_pending_event.assert_not_called()
    assert "Ajuste del usuario aplicado en curso" in ctx._progress_recent_steps
    assert pq.get_nowait() == "incorporando el ajuste que acabas de pedir"


@pytest.mark.asyncio
async def test_smart_busy_steer_failure_falls_back_to_queue():
    runner = _make_smart_runner()
    agent = object()
    state, _ctx, _pq = _make_turn_state(agent)
    runner._peek_session_state = lambda _k: state
    runner._delivery_adapter_for = lambda _s: SimpleNamespace(format_message=lambda x: x)
    runner._resolve_busy_steer_or_redirect = AsyncMock(
        return_value=SimpleNamespace(steered=False, redirected=False)
    )
    ev = _ev("ajusta el formato")
    with patch(
        "gateway.whatsapp_intake_arbiter.arbitrate_busy_batch",
        new=AsyncMock(return_value=BusyArbiterVerdict(action="STEER", confidence=0.8)),
    ):
        handled = await runner._handle_active_session_busy_message(ev, "s1")
    assert handled is True
    runner._queue_or_replace_pending_event.assert_called_once_with("s1", ev)


@pytest.mark.asyncio
async def test_smart_busy_quick_reply_edits_active_bubble_and_emits_reset():
    runner = _make_smart_runner()
    agent = object()
    state, ctx, pq = _make_turn_state(agent, bubble_id="bubble-42", bubble_age=25.0)
    adapter = SimpleNamespace(
        format_message=lambda x: f"FMT:{x}",
        edit_message=AsyncMock(return_value=SimpleNamespace(success=True)),
    )
    runner._peek_session_state = lambda _k: state
    runner._delivery_adapter_for = lambda _s: adapter
    ev = _ev("¿cuál es el ID del grupo?")
    with (
        patch(
            "gateway.whatsapp_intake_arbiter.arbitrate_busy_batch",
            new=AsyncMock(return_value=BusyArbiterVerdict(action="QUICK_REPLY", confidence=0.9)),
        ),
        patch(
            "gateway.whatsapp_intake_arbiter.generate_quick_reply",
            new=AsyncMock(return_value="Es 120363xxx@g.us"),
        ),
    ):
        handled = await runner._handle_active_session_busy_message(ev, "s1")
    assert handled is True
    adapter.edit_message.assert_awaited_once_with(
        chat_id="c1", message_id="bubble-42", content="FMT:Es 120363xxx@g.us"
    )
    runner._send_busy_reply.assert_not_called()
    assert ctx._progress_bubble_msg_id is None
    assert ctx.is_first_turn is False
    assert pq.get_nowait() == ("__reset__",)


@pytest.mark.asyncio
async def test_smart_busy_quick_reply_without_bubble_sends_direct():
    runner = _make_smart_runner()
    state, ctx, pq = _make_turn_state(object(), bubble_id=None)
    adapter = SimpleNamespace(format_message=lambda x: x, edit_message=AsyncMock())
    runner._peek_session_state = lambda _k: state
    runner._delivery_adapter_for = lambda _s: adapter
    ev = _ev("¿qué hora es la junta?")
    with (
        patch(
            "gateway.whatsapp_intake_arbiter.arbitrate_busy_batch",
            new=AsyncMock(return_value=BusyArbiterVerdict(action="QUICK_REPLY", confidence=0.88)),
        ),
        patch(
            "gateway.whatsapp_intake_arbiter.generate_quick_reply",
            new=AsyncMock(return_value="A las 3:00 PM."),
        ),
    ):
        handled = await runner._handle_active_session_busy_message(ev, "s1")
    assert handled is True
    adapter.edit_message.assert_not_called()
    runner._send_busy_reply.assert_awaited_once_with(ev, adapter, "A las 3:00 PM.")
    assert pq.get_nowait() == ("__reset__",)


@pytest.mark.asyncio
async def test_smart_busy_quick_reply_llm_failure_degrades_to_queue():
    runner = _make_smart_runner()
    state, _ctx, _pq = _make_turn_state(object(), bubble_id="b1")
    runner._peek_session_state = lambda _k: state
    runner._delivery_adapter_for = lambda _s: SimpleNamespace(format_message=lambda x: x)
    ev = _ev("pregunta compleja")
    with (
        patch(
            "gateway.whatsapp_intake_arbiter.arbitrate_busy_batch",
            new=AsyncMock(return_value=BusyArbiterVerdict(action="QUICK_REPLY", confidence=0.6)),
        ),
        patch("gateway.whatsapp_intake_arbiter.generate_quick_reply", new=AsyncMock(return_value=None)),
    ):
        await runner._handle_active_session_busy_message(ev, "s1")
    runner._queue_or_replace_pending_event.assert_called_once_with("s1", ev)


@pytest.mark.asyncio
async def test_smart_busy_absorb_and_queue_paths():
    runner = _make_smart_runner()
    state, _ctx, _pq = _make_turn_state(object())
    runner._peek_session_state = lambda _k: state
    runner._delivery_adapter_for = lambda _s: SimpleNamespace(format_message=lambda x: x)
    ev_ack = _ev("ok gracias")
    with patch(
        "gateway.whatsapp_intake_arbiter.arbitrate_busy_batch",
        new=AsyncMock(return_value=BusyArbiterVerdict(action="ABSORB", confidence=0.99)),
    ):
        assert await runner._handle_active_session_busy_message(ev_ack, "s1") is True
    runner._queue_or_replace_pending_event.assert_not_called()

    ev_new = _ev("después audita los logs de PROD")
    with patch(
        "gateway.whatsapp_intake_arbiter.arbitrate_busy_batch",
        new=AsyncMock(return_value=BusyArbiterVerdict(action="QUEUE", confidence=0.94)),
    ):
        assert await runner._handle_active_session_busy_message(ev_new, "s1") is True
    runner._queue_or_replace_pending_event.assert_called_once_with("s1", ev_new)


@pytest.mark.asyncio
async def test_hm_busy_preempt_shared_runtime_routes_smart_mode():
    runner = _make_smart_runner()
    state, _ctx, _pq = _make_turn_state(object())
    runner._peek_session_state = lambda _k: state
    runner._delivery_adapter_for = lambda _s: SimpleNamespace(format_message=lambda x: x)
    runner._clarify_takeover = lambda _e, _k: False
    ev = _ev("ok listo")
    with patch(
        "gateway.whatsapp_intake_arbiter.arbitrate_busy_batch",
        new=AsyncMock(return_value=BusyArbiterVerdict(action="ABSORB", confidence=0.97)),
    ):
        consumed = await runner._hm_busy_preempt(ev, ev.source, "s1")
    assert consumed is True

    with patch(
        "gateway.whatsapp_intake_arbiter.arbitrate_busy_batch",
        new=AsyncMock(return_value=BusyArbiterVerdict(action="QUEUE", confidence=0.91)),
    ):
        consumed_q = await runner._hm_busy_preempt(ev, ev.source, "s1")
    assert consumed_q is False


@pytest.mark.asyncio
async def test_hm_admit_to_fifo_runs_idle_batch_analysis_before_serialization():
    runner = _make_smart_runner()
    runner._hm_post_admission_consume = AsyncMock(return_value=(False, None))
    ev = _ev("¿qué hora es en Colombia?\ndime qué es un webhook")
    ev._batch_items = [  # type: ignore[attr-defined]
        build_batch_item(_ev("¿qué hora es en Colombia?")),
        build_batch_item(_ev("dime qué es un webhook")),
    ]
    seen_texts = []

    async def _fake_admit(_authority, incoming):
        seen_texts.append(incoming.text)
        return "admitted"

    with (
        patch(
            "gateway.whatsapp_intake_arbiter.analyze_idle_batch",
            new=AsyncMock(
                return_value=IdleBatchVerdict(
                    kind="INDEPENDENT_TASKS", groups=((1,), (2,)), rationale="dos temas"
                )
            ),
        ) as mock_analyze,
        patch("gateway.session_ingress.admit_message", new=_fake_admit),
    ):
        owned, reply = await runner._hm_admit_to_fifo(object(), ev, ev.source, "s1", busy=False)

    assert owned is True
    assert reply == "admitted"
    mock_analyze.assert_awaited_once()
    assert len(seen_texts) == 1
    assert "Solicitud 1:" in seen_texts[0]
    assert "Solicitud 2:" in seen_texts[0]
    assert ev._batch_items == []  # type: ignore[attr-defined]
