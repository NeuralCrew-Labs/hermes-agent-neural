"""Contract tests for WhatsApp progress UX, dynamic Spanish narrator, edit-in-place final handoff, and clarify rotation."""

from __future__ import annotations

import asyncio
import queue
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import hermes_yaml as yaml
import pytest

from gateway.display_config import resolve_display_setting, resolve_tool_progress
from gateway.platforms.base import BasePlatformAdapter, SendResult, _ExtractedResponse, _FinalEditTarget
from gateway.progress_narrator import (
    EMERGENCY_FALLBACK_ES,
    format_clarify_record,
    narrate_pre_expiry_handover,
    narrate_progress_sync,
    progress_text,
    sanitize_context_snippet,
    sanitize_narrator_line,
    strip_clarify_skip_hint,
)
from gateway.run_turn_progress import _ProgressStatusUpdate
from gateway.run_turn_runner import TurnRunner
from gateway.turn_context import TurnContext


def _make_whatsapp_adapter():
    from plugins.platforms.whatsapp.adapter import WhatsAppAdapter

    adapter = object.__new__(WhatsAppAdapter)
    adapter._config = SimpleNamespace(platform=SimpleNamespace(value="whatsapp"), extra={})
    adapter._bridge_url = "http://localhost:3000"
    adapter._bridge_running = True
    adapter._bridge_unavailable = AsyncMock(return_value=False)
    adapter._http_session = None
    adapter._final_edit_targets = {}
    adapter._post_delivery_callbacks = {}
    return adapter


class _DummyAdapter(BasePlatformAdapter):
    async def connect(self) -> bool:
        return True

    async def disconnect(self) -> None:
        return None

    async def send(self, chat_id: str, content: str, reply_to=None, metadata=None) -> SendResult:
        return SendResult(success=True, message_id="sent-1")

    async def get_chat_info(self, chat_id: str) -> dict:
        return {}


def _make_base_adapter():
    adapter = object.__new__(_DummyAdapter)
    adapter.platform = SimpleNamespace(value="whatsapp")
    adapter._final_edit_targets = {}
    adapter._post_delivery_callbacks = {}
    adapter._active_sessions = {}
    adapter._pending_messages = {}
    adapter._background_tasks = set()
    adapter._expected_cancelled_tasks = set()
    adapter._streaming_tts_completed_turns = set()
    adapter._typing_paused = set()
    adapter.gateway_runner = None
    adapter.send = AsyncMock(return_value=SendResult(success=True, message_id="sent-1"))
    adapter.edit_message = AsyncMock(return_value=SendResult(success=True, message_id="bubble-1"))
    adapter._send_with_retry = AsyncMock(return_value=SendResult(success=True, message_id="retry-1"))
    adapter._release_turn_marker = AsyncMock()
    adapter._final_delivery_adapter = lambda _src: adapter
    adapter._get_human_delay = lambda: None
    adapter.warning_text = lambda msg, _title, **_kw: msg
    return adapter


def _make_source(chat_id="573001112233@s.whatsapp.net", chat_type="dm"):
    return SimpleNamespace(
        platform=SimpleNamespace(value="whatsapp"),
        chat_id=chat_id,
        chat_type=chat_type,
        thread_id=None,
        parent_chat_id=None,
    )


def _make_event(chat_id="573001112233@s.whatsapp.net", session_key="wa:1", generation=1):
    event = SimpleNamespace(
        source=_make_source(chat_id),
        message_id="inbound-1",
        text="hola",
        metadata={},
        internal=False,
        _hermes_run_generation=generation,
        _hermes_session_key=session_key,
    )
    return event


def _make_turn_runner(ctx: TurnContext, adapter=None) -> TurnRunner:
    runner_host = SimpleNamespace(
        _delivery_adapter_for=lambda _src: adapter,
        _is_agent_interrupted=lambda _sk: False,
    )
    tr = object.__new__(TurnRunner)
    tr._runner = runner_host
    tr._ctx = ctx
    tr._approval_owner = None
    tr._stream_consumer = lambda: None
    tr._agent_interrupted = lambda: False
    tr._schedule = lambda coro, _label: (asyncio.get_event_loop().create_task(coro) if asyncio.get_event_loop().is_running() else coro.close())
    return tr


# 1. display_overrides inheritance & zero regression on other platforms
def test_whatsapp_display_overrides_apply_without_profile_duplication():
    from gateway.platform_registry import platform_registry
    from plugins.platforms.whatsapp import adapter as wa_mod

    ctx = MagicMock()
    captured = {}
    ctx.register_platform.side_effect = lambda **kw: captured.update(kw)
    wa_mod.register(ctx)
    fake_entry = SimpleNamespace(display_tier=captured["display_tier"], display_overrides=captured["display_overrides"])

    with patch.object(platform_registry, "get", side_effect=lambda k: fake_entry if k == "whatsapp" else None):
        empty_cfg = {}
        mode, explicit = resolve_tool_progress(empty_cfg, "whatsapp")
        assert mode == "friendly"
        assert explicit is False
        assert resolve_display_setting(empty_cfg, "whatsapp", "tool_progress_grouping") == "replace"
        assert resolve_display_setting(empty_cfg, "whatsapp", "progress_initial_delay_seconds") == 15
        assert resolve_display_setting(empty_cfg, "whatsapp", "progress_first_turn_delay_seconds") == 25
        assert resolve_display_setting(empty_cfg, "whatsapp", "progress_edit_interval_seconds") == 25
        assert resolve_display_setting(empty_cfg, "whatsapp", "progress_heartbeat_max_interval_seconds") == 60
        assert resolve_display_setting(empty_cfg, "whatsapp", "progress_dynamic_narration") is True
        assert resolve_display_setting(empty_cfg, "whatsapp", "replace_progress_with_final") is True
        assert resolve_display_setting(empty_cfg, "whatsapp", "progress_edit_max_age_seconds") == 840
        assert resolve_display_setting(empty_cfg, "whatsapp", "cleanup_progress") is False

        # Global / unconfigured platforms keep legacy neutral defaults
        assert resolve_display_setting(empty_cfg, "telegram", "progress_initial_delay_seconds") == 0
        assert resolve_display_setting(empty_cfg, "telegram", "progress_first_turn_delay_seconds") == 0
        assert resolve_display_setting(empty_cfg, "telegram", "progress_edit_interval_seconds") == 0
        assert resolve_display_setting(empty_cfg, "telegram", "progress_heartbeat_max_interval_seconds") == 0
        assert resolve_display_setting(empty_cfg, "telegram", "progress_dynamic_narration") is False
        assert resolve_display_setting(empty_cfg, "telegram", "replace_progress_with_final") is False


def test_non_neg_int_normaliser_rejects_bool_and_negatives():
    cfg = {"display": {"platforms": {"whatsapp": {
        "progress_initial_delay_seconds": -5,
        "progress_first_turn_delay_seconds": True,
        "progress_edit_interval_seconds": "invalid",
    }}}}
    assert resolve_display_setting(cfg, "whatsapp", "progress_initial_delay_seconds") == 0
    assert resolve_display_setting(cfg, "whatsapp", "progress_first_turn_delay_seconds") == 0
    assert resolve_display_setting(cfg, "whatsapp", "progress_edit_interval_seconds") == 0


# 2. Live semantic context (zero closed lists) & status_phrases.yaml
def test_friendly_build_message_records_recent_steps_and_sanitizes_context():
    ctx = TurnContext(
        source=_make_source(),
        progress_mode="friendly",
        progress_grouping="replace",
        message="Revisa el resumen de diciembre en /opt/secret/file.py con sk-1234567890abcdef",
    )
    tr = _make_turn_runner(ctx)
    hint1 = tr._progress_build_message("read_file", "leyendo /opt/hermes/secret.yaml", {})
    hint2 = tr._progress_build_message("web_search", "buscando tarifas diciembre ```code```", {})
    assert hint1 and "/opt/" not in hint1
    assert hint2 and "```" not in hint2
    assert ctx._progress_recent_steps == [hint1, hint2]


def test_sanitize_context_snippet_strips_paths_code_and_tokens():
    raw = "Revisa /opt/hermes/config.yaml ```python\nprint(1)\n``` token sk-abcdef123456"
    cleaned = sanitize_context_snippet(raw, max_len=200)
    assert "/opt/" not in cleaned
    assert "```" not in cleaned
    assert "sk-abcdef123456" not in cleaned
    assert "Revisa" in cleaned


@pytest.mark.asyncio
async def test_render_friendly_update_passes_live_context_and_never_leaks_raw_step():
    ctx = TurnContext(
        source=_make_source(),
        progress_mode="friendly",
        progress_grouping="replace",
        progress_dynamic_narration=True,
        message="Ayúdame a cuadrar la cuenta de Lucky Brothers de diciembre",
        _progress_recent_steps=["revisando archivos"],
    )
    tr = _make_turn_runner(ctx)
    st = SimpleNamespace(last_rendered_text="🔍 Empezando a revisar diciembre", heartbeat_update=True)

    with patch("gateway.progress_narrator.narrate_progress", new_callable=AsyncMock, return_value="📊 Comparando los totales de Lucky Brothers") as mock_narrate:
        out = await tr._render_friendly_update(st, "ejecutando paso interno: resumen")
        assert out == "📊 Comparando los totales de Lucky Brothers"
        kw = mock_narrate.await_args.kwargs
        assert "Lucky Brothers" in kw["user_intent"]
        assert kw["current_step"] == "ejecutando paso interno: resumen"
        assert kw["recent_steps"] == ("revisando archivos",)
        assert kw["previous_line"] == "🔍 Empezando a revisar diciembre"
        assert kw["update_note"] == "paso largo en curso"
        assert kw["fallback"] == EMERGENCY_FALLBACK_ES

    # When dynamic narration is explicitly disabled, internal step hint is NEVER sent raw
    ctx.progress_dynamic_narration = False
    assert await tr._render_friendly_update(st, "raw_internal_step") == EMERGENCY_FALLBACK_ES


@pytest.mark.asyncio
async def test_narrate_pre_expiry_handover_uses_model_with_fallback():
    fake_resp = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="🙌 Sigo cerrando tu reporte; te lo envío en un mensaje nuevo"))])
    with patch("agent.auxiliary_client.call_llm", return_value=fake_resp) as mock_call:
        out = await narrate_pre_expiry_handover(user_intent="resumen mensual", current_step="generando cierre", elapsed_s=840)
        assert out == "🙌 Sigo cerrando tu reporte; te lo envío en un mensaje nuevo"
        assert mock_call.call_args.kwargs["task"] == "progress_narrator"

    with patch("agent.auxiliary_client.call_llm", side_effect=RuntimeError("boom")):
        out_fb = await narrate_pre_expiry_handover(user_intent="resumen mensual", current_step="generando cierre", elapsed_s=840)
        assert out_fb == progress_text("gateway.progress.continuing_in_new_message")


def test_status_phrases_yaml_is_spanish_without_english_phrases():
    yaml_path = Path(__file__).resolve().parents[2] / "gateway" / "assets" / "status_phrases.yaml"
    data = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    assert data["status"] and data["generic"]
    forbidden = ("still on it", "one sec", "checking that now", "looking into it", "waiting on the slow part")
    for bucket in ("status", "generic"):
        for phrase in data[bucket]:
            low = phrase.lower()
            assert not any(tok in low for tok in forbidden), f"English leak in {bucket}: {phrase}"


# 3. Narrator sanitization & fallback
@pytest.mark.parametrize("bad_output", [
    None,
    "",
    "```python\nprint(1)\n```",
    "⏳ Ejecutando terminal para revisar",
    "🔍 Leyendo /opt/hermes-agent/config.yaml",
    "🛠️ Editando gateway/run_turn.py",
    "🔑 Usando sk-1234567890abcdef",
    "⏳ Error traceback en stdout",
    "⏳ " + "a" * 150,
])
def test_sanitize_narrator_line_falls_back_on_leaks_or_invalid_output(bad_output):
    assert sanitize_narrator_line(bad_output, fallback="⏳ Sigo trabajando en tu solicitud...") == "⏳ Sigo trabajando en tu solicitud..."


def test_sanitize_narrator_line_accepts_clean_spanish_status():
    assert sanitize_narrator_line('  "🔍 Revisando los movimientos de diciembre"  ', fallback="fallback") == "🔍 Revisando los movimientos de diciembre"


def test_narrate_progress_sync_uses_progress_narrator_task_and_falls_back_on_error():
    fake_resp = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="🧾 Verificando el resumen del mes"))])
    with patch("agent.auxiliary_client.call_llm", return_value=fake_resp) as mock_call:
        out = narrate_progress_sync(
            user_intent="cuadrar factura de diciembre",
            current_step="comparando totales",
            recent_steps=("leyendo factura",),
            elapsed_s=30,
            fallback=EMERGENCY_FALLBACK_ES,
        )
        assert out == "🧾 Verificando el resumen del mes"
        assert mock_call.call_args.kwargs["task"] == "progress_narrator"
        assert mock_call.call_args.kwargs["max_tokens"] == 48
        user_msg = mock_call.call_args.kwargs["messages"][1]["content"]
        assert "cuadrar factura de diciembre" in user_msg
        assert "comparando totales" in user_msg
        assert "leyendo factura" in user_msg

    with patch("agent.auxiliary_client.call_llm", side_effect=RuntimeError("timeout")):
        assert narrate_progress_sync(current_step="x", elapsed_s=30, fallback="⏳ Sigo en ello") == "⏳ Sigo en ello"


# 4. Delayed start, hybrid cadence, dedup, and 840s pre-expiry handover
def test_delayed_start_respects_normal_and_first_turn_windows():
    now = time.monotonic()
    ctx_normal = TurnContext(
        source=_make_source(),
        progress_mode="friendly",
        progress_grouping="replace",
        progress_initial_delay_seconds=15,
        progress_first_turn_delay_seconds=25,
        is_first_turn=False,
        turn_started_monotonic=now,
        _progress_phase_started_at=now,
    )
    tr_normal = _make_turn_runner(ctx_normal)
    st = SimpleNamespace(progress_msg_id=None)
    assert tr_normal._progress_delay_pending(st) is True
    ctx_normal._progress_phase_started_at = now - 16
    assert tr_normal._progress_delay_pending(st) is False

    ctx_first = TurnContext(
        source=_make_source(),
        progress_mode="friendly",
        progress_grouping="replace",
        progress_initial_delay_seconds=15,
        progress_first_turn_delay_seconds=25,
        is_first_turn=True,
        turn_started_monotonic=now - 16,
        _progress_phase_started_at=now - 16,
    )
    tr_first = _make_turn_runner(ctx_first)
    assert tr_first._progress_delay_pending(st) is True
    ctx_first._progress_phase_started_at = now - 26
    assert tr_first._progress_delay_pending(st) is False


@pytest.mark.asyncio
async def test_hybrid_cadence_dedups_and_honors_heartbeat_ceiling():
    adapter = _make_base_adapter()
    now = time.monotonic()
    ctx = TurnContext(
        source=_make_source(),
        progress_mode="friendly",
        progress_grouping="replace",
        progress_edit_interval_seconds=25,
        progress_heartbeat_max_interval_seconds=60,
        progress_dynamic_narration=False,
        replace_progress_with_final=True,
        turn_started_monotonic=now - 100,
        _progress_phase_started_at=now - 100,
        _progress_bubble_msg_id="bubble-1",
        _progress_bubble_created_at=now - 100,
    )
    tr = _make_turn_runner(ctx, adapter=adapter)
    st = tr._progress_edit_state(adapter)
    st.progress_msg_id = "bubble-1"
    st.progress_lines = ["🔍 Revisando la información..."]
    st.last_rendered_text = "🔍 Revisando la información..."
    st.last_activity_key = "🔍 Revisando la información..."

    # Same activity after 30s (cooldown passed, ceiling not yet reached) -> skipped
    res = await tr._emit_progress_tick(st, "🔍 Revisando la información...", now - 30, 25.0)
    assert res is None
    assert adapter.edit_message.await_count == 0

    # New activity after 30s -> edits immediately
    st.progress_lines = ["✍️ Preparando la respuesta y los cambios..."]
    res2 = await tr._emit_progress_tick(st, "✍️ Preparando la respuesta y los cambios...", now - 30, 25.0)
    assert res2 is not None
    assert adapter.edit_message.await_count == 1

    # Same text after 65s (ceiling due) -> still dedups identical text so no useless edit
    await tr._emit_progress_tick(st, "✍️ Preparando la respuesta y los cambios...", now - 65, 25.0)
    assert adapter.edit_message.await_count == 1


@pytest.mark.asyncio
async def test_phase_change_during_cooldown_flushes_after_interval():
    adapter = _make_base_adapter()
    now = time.monotonic()
    ctx = TurnContext(
        source=_make_source(),
        progress_mode="friendly",
        progress_grouping="replace",
        progress_edit_interval_seconds=25,
        progress_heartbeat_max_interval_seconds=60,
        progress_dynamic_narration=False,
        replace_progress_with_final=True,
        turn_started_monotonic=now - 50,
        _progress_phase_started_at=now - 50,
        _progress_bubble_msg_id="bubble-1",
        _progress_bubble_created_at=now - 50,
    )
    tr = _make_turn_runner(ctx, adapter=adapter)
    st = tr._progress_edit_state(adapter)
    st.progress_msg_id = "bubble-1"
    st.last_rendered_text = "🔍 Revisando la información..."
    st.last_activity_key = "🔍 Revisando la información..."

    new_phase = "✍️ Preparando la respuesta y los cambios..."
    st.progress_lines = [new_phase]

    # Arrives 5s after last edit (inside 25s cooldown) -> buffered in pending_raw_msg, no edit yet
    res_held = await tr._emit_progress_tick(st, new_phase, now - 5, 25.0)
    assert res_held is None
    assert st.pending_raw_msg == new_phase
    assert adapter.edit_message.await_count == 0

    # Once 25s have elapsed, flushing pending_raw_msg edits once and clears the slot
    res_flushed = await tr._emit_progress_tick(st, st.pending_raw_msg, now - 26, 25.0)
    assert res_flushed is not None
    assert st.pending_raw_msg is None
    assert adapter.edit_message.await_count == 1


@pytest.mark.asyncio
async def test_pre_expiry_handover_edits_once_and_marks_expired():
    adapter = _make_base_adapter()
    now = time.monotonic()
    ctx = TurnContext(
        source=_make_source(),
        progress_mode="friendly",
        progress_grouping="replace",
        replace_progress_with_final=True,
        progress_edit_max_age_seconds=840,
        _progress_bubble_msg_id="bubble-old",
        _progress_bubble_created_at=now - 841,
    )
    tr = _make_turn_runner(ctx, adapter=adapter)
    st = tr._progress_edit_state(adapter)
    st.progress_msg_id = "bubble-old"

    assert await tr._check_bubble_pre_expiry(st) is True
    assert ctx._progress_bubble_expired is True
    assert st.suppress_replace_updates is True
    adapter.edit_message.assert_awaited_once()
    sent_text = adapter.edit_message.await_args.kwargs.get("content") or adapter.edit_message.await_args.args[2]
    assert sent_text == progress_text("gateway.progress.continuing_in_new_message")
    # Calling again is a no-op
    assert await tr._check_bubble_pre_expiry(st) is False
    assert adapter.edit_message.await_count == 1


@pytest.mark.asyncio
async def test_drain_on_cancel_skips_flush_when_replace_progress_with_final():
    adapter = _make_base_adapter()
    ctx = TurnContext(
        source=_make_source(),
        progress_mode="friendly",
        progress_grouping="replace",
        replace_progress_with_final=True,
        progress_queue=queue.Queue(),
    )
    ctx.progress_queue.put("🛠️ Procesando tu solicitud...")
    tr = _make_turn_runner(ctx, adapter=adapter)
    st = tr._progress_edit_state(adapter)
    st.progress_msg_id = "bubble-1"
    await tr._drain_progress_on_cancel(st)
    adapter.edit_message.assert_not_awaited()


# 5. WhatsAppAdapter.edit_message formatting & continuation_message_ids
@pytest.mark.asyncio
async def test_whatsapp_edit_message_formats_markdown_and_returns_continuations():
    adapter = _make_whatsapp_adapter()
    adapter.format_message = lambda s: f"FMT:{s}"

    class _FakeResp:
        status = 200

        async def json(self):
            return {"success": True, "messageIds": ["cont-1", "cont-2"]}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

    captured = {}

    def _fake_bridge_req(method, endpoint, timeout, json=None):
        captured["method"] = method
        captured["endpoint"] = endpoint
        captured["json"] = json
        return _FakeResp()

    adapter._bridge_req = _fake_bridge_req
    result = await adapter.edit_message("573001112233@s.whatsapp.net", "msg-1", "**hola**", finalize=True)
    assert result.success is True
    assert result.message_id == "msg-1"
    assert result.continuation_message_ids == ("cont-1", "cont-2")
    assert captured["json"]["message"] == "FMT:**hola**"


# 6. send_final_ledgered edit-in-place + fallback
@pytest.mark.asyncio
async def test_send_final_ledgered_edits_in_place_and_falls_back_on_error():
    adapter = _make_base_adapter()
    event = _make_event(session_key="wa:1", generation=7)
    adapter.register_final_edit_target(
        "wa:1",
        _FinalEditTarget(chat_id=event.source.chat_id, message_id="bubble-7", created_at=time.monotonic(), max_age_s=840, generation=7),
    )

    async def _passthrough_bracket(adp, _ev, _sk, _txt, send_fn, **_kw):
        res = await send_fn(adp, None)
        return res, adp

    with patch("gateway.platforms.base.ledger_bracket", side_effect=_passthrough_bracket):
        res, _ = await adapter.send_final_ledgered(event, "wa:1", "Respuesta final", {}, reply_to=None)
    assert res.success is True
    adapter.edit_message.assert_awaited_once_with(event.source.chat_id, "bubble-7", "Respuesta final", finalize=True)
    adapter._send_with_retry.assert_not_awaited()

    # Fallback when edit_message fails
    adapter.edit_message.reset_mock()
    adapter.edit_message.return_value = SendResult(success=False, error="too old")
    adapter.register_final_edit_target(
        "wa:1",
        _FinalEditTarget(chat_id=event.source.chat_id, message_id="bubble-8", created_at=time.monotonic(), max_age_s=840, generation=7),
    )
    with patch("gateway.platforms.base.ledger_bracket", side_effect=_passthrough_bracket):
        res2, _ = await adapter.send_final_ledgered(event, "wa:1", "Respuesta final 2", {}, reply_to=None)
    assert res2.success is True
    adapter.edit_message.assert_awaited_once()
    adapter._send_with_retry.assert_awaited_once()


# 7. Media-only attachment delivery & error edit-in-place
@pytest.mark.asyncio
async def test_deliver_attachments_media_only_edits_active_bubble():
    adapter = _make_base_adapter()
    adapter._send_image_batch = AsyncMock()
    adapter._deliver_media_attachments = AsyncMock()
    event = _make_event(session_key="wa:media", generation=2)
    adapter.register_final_edit_target(
        "wa:media",
        _FinalEditTarget(chat_id=event.source.chat_id, message_id="bubble-m", created_at=time.monotonic(), max_age_s=840, generation=2),
    )
    extracted = _ExtractedResponse(
        text_content="", images=["https://example.com/a.png"], media_files=[], local_files=[],
        force_document_attachments=False, pre_extract="MEDIA:...",
    )
    await adapter._deliver_attachments(event, extracted, {}, anything_sent=False, record_delivery=lambda _r: None)
    adapter.edit_message.assert_awaited_once_with(
        event.source.chat_id, "bubble-m", progress_text("gateway.progress.media_only_caption"), finalize=True,
    )


@pytest.mark.asyncio
async def test_notify_turn_error_edits_active_bubble_before_sending():
    adapter = _make_base_adapter()
    event = _make_event(session_key="wa:err", generation=3)
    adapter.register_final_edit_target(
        "wa:err",
        _FinalEditTarget(chat_id=event.source.chat_id, message_id="bubble-e", created_at=time.monotonic(), max_age_s=840, generation=3),
    )
    await adapter._notify_turn_error(event, RuntimeError("boom"))
    adapter.edit_message.assert_awaited_once()
    adapter.send.assert_not_awaited()


# 8. clarify multi-select poll, skip_hint strip, Q&A record, and reset rotation
@pytest.mark.asyncio
async def test_whatsapp_send_clarify_honors_multi_select_and_strips_skip_hint():
    adapter = _make_whatsapp_adapter()
    adapter.send_poll = AsyncMock(return_value=SendResult(success=True, message_id="poll-1"))
    fake_pending = SimpleNamespace(multi_select=True)
    with patch("approval.clarify_gateway.get_pending", return_value=fake_pending):
        res = await adapter.send_clarify(
            "573001112233@s.whatsapp.net",
            '¿Qué opciones prefieres?\nResponde "skip" para omitir esta pregunta.',
            ["Opción A", "Opción B", "Opción C"],
            "cid-1",
            "wa:1",
        )
    assert res.success is True
    assert adapter.send_poll.await_args.args[1] == "¿Qué opciones prefieres?"
    assert adapter.send_poll.await_args.kwargs["selectable_count"] == 0


def test_strip_clarify_skip_hint_and_format_clarify_record():
    q = '¿Confirmas el envío?\nResponde "skip" para omitir esta pregunta.'
    assert strip_clarify_skip_hint(q) == "¿Confirmas el envío?"
    assert "Confirmas el envío" in format_clarify_record(q, "Sí, adelante")
    assert "Sí, adelante" in format_clarify_record(q, "Sí, adelante")
    assert "Omitiste" in format_clarify_record(q, None, skipped=True)
    assert "expiró" in format_clarify_record(q, None, expired=True)


def test_clarify_finalize_freezes_old_bubble_and_emits_reset():
    scheduled = []
    adapter = _make_base_adapter()
    ctx = TurnContext(
        source=_make_source(),
        replace_progress_with_final=True,
        progress_queue=queue.Queue(),
        _progress_bubble_msg_id="bubble-q",
        _progress_bubble_created_at=time.monotonic(),
        _status_chat_id="573001112233@s.whatsapp.net",
    )
    ctx._status_adapter = adapter
    tr = _make_turn_runner(ctx, adapter=adapter)
    tr._schedule = lambda coro, _label: (scheduled.append(coro), coro.close())

    prior = tr._prepare_clarify_progress_bubble()
    assert prior == "bubble-q"
    assert len(scheduled) == 1

    tr._finalize_clarify_progress_bubble(
        prior, question='¿Qué mes?\nReply "skip" to skip this question.',
        response="Diciembre", answered=True, skipped=False,
    )
    assert len(scheduled) == 2
    assert ctx._progress_bubble_msg_id is None
    assert ctx._progress_bubble_created_at is None
    assert ctx._progress_bubble_expired is False
    assert ctx.is_first_turn is False
    assert ctx.progress_queue.get_nowait() == ("__reset__",)
    assert ctx._progress_clarify_active is False


@pytest.mark.asyncio
async def test_clarify_active_flag_blocks_progress_and_pre_expiry_and_clears_without_prior_bubble():
    adapter = _make_base_adapter()
    now = time.monotonic()
    ctx = TurnContext(
        source=_make_source(),
        progress_mode="friendly",
        progress_grouping="replace",
        replace_progress_with_final=True,
        progress_edit_max_age_seconds=840,
        _progress_bubble_msg_id="bubble-old",
        _progress_bubble_created_at=now - 900,
        _status_chat_id="573001112233@s.whatsapp.net",
    )
    ctx._status_adapter = adapter
    tr = _make_turn_runner(ctx, adapter=adapter)
    tr._schedule = lambda coro, _label: coro.close()
    st = tr._progress_edit_state(adapter)
    st.progress_msg_id = "bubble-old"

    assert tr._prepare_clarify_progress_bubble() is None  # expired bubble not marked waiting
    assert ctx._progress_clarify_active is True  # STILL paused while poll is open
    assert await tr._check_bubble_pre_expiry(st) is False
    assert await tr._emit_progress_tick(st, "nuevo paso", now - 100, 25.0) is None
    adapter.edit_message.assert_not_awaited()

    tr._finalize_clarify_progress_bubble(None, question="¿Ok?", response="Sí", answered=True, skipped=False)
    assert ctx._progress_clarify_active is False


@pytest.mark.asyncio
async def test_try_edit_final_target_consumes_target_on_reconnected_delivery_adapter():
    old_adapter = _make_base_adapter()
    new_adapter = _make_base_adapter()
    new_adapter.register_final_edit_target(
        "wa:reconn",
        _FinalEditTarget(
            chat_id="573001112233@s.whatsapp.net",
            message_id="bubble-new",
            created_at=time.monotonic(),
            max_age_s=840,
            generation=9,
        ),
    )
    res = await old_adapter._try_edit_final_target(new_adapter, "wa:reconn", 9, "Final tras reconexión", finalize=True)
    assert res is not None and res.success is True
    new_adapter.edit_message.assert_awaited_once_with(
        "573001112233@s.whatsapp.net", "bubble-new", "Final tras reconexión", finalize=True,
    )
    assert new_adapter.pop_final_edit_target("wa:reconn", generation=9) is None
