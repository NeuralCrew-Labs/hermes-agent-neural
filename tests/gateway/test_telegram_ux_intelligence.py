"""Tests for Telegram adaptation of Bloques 1, 2, and 3 (telegram-ux-intelligence)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.display_config import resolve_display_setting, resolve_tool_progress
from gateway.group_social_arbiter import (
    GroupRingBuffer,
    GroupSocialVerdict,
    clear_root_defaults_cache,
    is_group_social_arbiter_enabled,
    is_non_actionable_media_only,
    resolve_group_arbiter_settings,
)
from gateway.platforms.base import SendResult, _FinalEditTarget
from gateway.platforms.event import MessageEvent, MessageType
from gateway.platforms.helpers import merge_inbound_batch_event
from gateway.session import SessionSource
from plugins.platforms.telegram.telegram_batching import merge_batched_event


def _tg_msg(
    text: str = "hola",
    *,
    chat_id: int = -100111222333,
    chat_type: str = "supergroup",
    thread_id=None,
    user_id: int = 8709909260,
    username: str = "jesusdiaz",
    entities=None,
    reply_to_message=None,
    is_bot: bool = False,
):
    chat = SimpleNamespace(
        id=chat_id,
        type=chat_type,
        title="Grupo Prueba",
        is_forum=(thread_id is not None),
    )
    user = SimpleNamespace(id=user_id, full_name="Jesús Díaz", username=username, is_bot=is_bot)
    return SimpleNamespace(
        text=text,
        caption=None,
        entities=list(entities or ()),
        caption_entities=[],
        chat=chat,
        from_user=user,
        message_id=42,
        message_thread_id=thread_id,
        reply_to_message=reply_to_message,
        date=None,
    )


def _tg_adapter(extra=None):
    from plugins.platforms.telegram.adapter import TelegramAdapter

    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="123:abc", extra=dict(extra or {})))
    adapter._bot = SimpleNamespace(id=999000111, username="ragnar_dev_bot")
    adapter._bot_username = "ragnar_dev_bot"
    adapter._bot_id = 999000111
    adapter.send = AsyncMock()
    adapter.edit_message = AsyncMock(return_value=SendResult(success=True, message_id="77"))
    return adapter


def _tg_event(
    text: str,
    *,
    chat_id: str = "-100111222333",
    chat_type: str = "group",
    thread_id=None,
    user_id: str = "8709909260",
    signals=None,
    batch_items=None,
    msg_type: MessageType = MessageType.TEXT,
) -> MessageEvent:
    src = SessionSource(
        platform=Platform.TELEGRAM,
        chat_id=chat_id,
        chat_name="Grupo Prueba",
        chat_type=chat_type,
        user_id=user_id,
        user_name="Jesús Díaz",
        thread_id=thread_id,
    )
    ev = MessageEvent(text=text, source=src, message_type=msg_type, message_id="42")
    if signals is not None:
        ev._group_signals = dict(signals)  # type: ignore[attr-defined]
    if batch_items is not None:
        ev._batch_items = list(batch_items)  # type: ignore[attr-defined]
    return ev


def _make_inbound_runner(adapter, tmp_path):
    from gateway.run_inbound import GatewayInboundMixin

    class _R(GatewayInboundMixin):
        pass

    r = _R.__new__(_R)
    r._intake_adapter_for = lambda _s: adapter
    r._delivery_adapter_for = lambda _s: adapter
    r._group_ring_buffer = GroupRingBuffer(state_path=tmp_path / "grb.json")
    return r


# ── T1: Delayed progress, finalize=True edit-in-place & overflow ─────────────


def test_t1_telegram_display_settings_and_final_edit_finalize_true():
    cfg = {
        "display": {
            "platforms": {
                "telegram": {
                    "tool_progress": "friendly",
                    "tool_progress_grouping": "replace",
                    "progress_initial_delay_seconds": 15,
                    "progress_first_turn_delay_seconds": 25,
                    "progress_edit_interval_seconds": 20,
                    "progress_dynamic_narration": True,
                    "replace_progress_with_final": True,
                    "cleanup_progress": False,
                    "progress_edit_max_age_seconds": 3600,
                }
            }
        }
    }
    mode, explicit = resolve_tool_progress(cfg, "telegram")
    assert mode == "friendly" and explicit is True
    assert resolve_display_setting(cfg, "telegram", "replace_progress_with_final") is True
    assert resolve_display_setting(cfg, "telegram", "cleanup_progress") is False
    assert resolve_display_setting(cfg, "telegram", "progress_edit_max_age_seconds") == 3600
    assert resolve_display_setting(cfg, "telegram", "progress_edit_interval_seconds") == 20


@pytest.mark.asyncio
async def test_t1_try_edit_final_response_passes_finalize_true():
    adapter = _tg_adapter()
    adapter.register_final_edit_target(
        "agent:main:telegram:dm:8709909260",
        _FinalEditTarget(chat_id="8709909260", message_id="77", created_at=9999999999.0, max_age_s=3600.0, generation=1),
    )
    res = await adapter._try_edit_final_target(
        adapter, "agent:main:telegram:dm:8709909260", 1, "Respuesta *final*",
    )
    assert res is not None and res.success is True
    adapter.edit_message.assert_awaited_once_with("8709909260", "77", "Respuesta *final*", finalize=True)


def test_t1_markdown_v2_adds_blank_line_before_glued_heading_outside_code():
    from plugins.platforms.telegram.telegram_markdown import to_markdown_v2

    raw = "Intro line\n## Section\n- item\n\n```python\nline\n# comment\n```"
    out = to_markdown_v2(raw)
    assert "Intro line\n\n*Section*\n" in out
    assert "line\n# comment" in out
    assert "line\n\n# comment" not in out


# ── T2: Human batch delay, _batch_items[], and smart busy mode ───────────────


def test_t2_explicit_text_batch_delay_not_clamped_to_fast_default():
    adapter_default = _tg_adapter()
    short_ev = _tg_event("hola")
    short_ev._last_chunk_len = 4
    assert adapter_default._text_batch_delay_explicit is False
    assert adapter_default._text_batch_delay_for(short_ev) == adapter_default._TEXT_BATCH_FAST_DELAY_S

    adapter_human = _tg_adapter({"text_batch_delay_seconds": 4.5, "text_batch_split_delay_seconds": 6.0})
    assert adapter_human._text_batch_delay_explicit is True
    assert adapter_human._text_batch_delay_for(short_ev) == 4.5
    split_ev = _tg_event("x" * 4050)
    split_ev._last_chunk_len = 4050
    assert adapter_human._text_batch_delay_for(split_ev) == 6.0


def test_t2_secondary_profile_inherits_root_text_batch_delays(tmp_path, monkeypatch):
    (tmp_path / "config.yaml").write_text(
        "platforms:\n"
        "  telegram:\n"
        "    extra:\n"
        "      text_batch_delay_seconds: 4.5\n"
        "      text_batch_split_delay_seconds: 6.0\n",
        encoding="utf-8",
    )
    roshi_home = tmp_path / "profiles" / "roshi"
    roshi_home.mkdir(parents=True)
    monkeypatch.setattr("hermes_constants.get_default_hermes_root", lambda: tmp_path)
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: roshi_home)

    adapter = _tg_adapter({})
    assert adapter._text_batch_delay_explicit is True
    assert adapter._text_batch_delay_seconds == 4.5
    assert adapter._text_batch_split_delay_seconds == 6.0
    short_ev = _tg_event("hola")
    short_ev._last_chunk_len = 4
    assert adapter._text_batch_delay_for(short_ev) == 4.5


def test_t2_secondary_profile_explicit_override_beats_root_batch_delays(tmp_path, monkeypatch):
    (tmp_path / "config.yaml").write_text(
        "platforms:\n"
        "  telegram:\n"
        "    extra:\n"
        "      text_batch_delay_seconds: 4.5\n"
        "      text_batch_split_delay_seconds: 6.0\n",
        encoding="utf-8",
    )
    roshi_home = tmp_path / "profiles" / "roshi"
    roshi_home.mkdir(parents=True)
    monkeypatch.setattr("hermes_constants.get_default_hermes_root", lambda: tmp_path)
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: roshi_home)

    adapter = _tg_adapter({"text_batch_delay_seconds": 3.0})
    assert adapter._text_batch_delay_explicit is True
    assert adapter._text_batch_delay_seconds == 3.0
    assert adapter._text_batch_split_delay_seconds == 6.0


def test_t2_root_profile_empty_extra_keeps_legacy_fast_clamp(tmp_path, monkeypatch):
    (tmp_path / "config.yaml").write_text(
        "platforms:\n"
        "  telegram:\n"
        "    extra:\n"
        "      text_batch_delay_seconds: 4.5\n"
        "      text_batch_split_delay_seconds: 6.0\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("hermes_constants.get_default_hermes_root", lambda: tmp_path)
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: tmp_path)

    adapter = _tg_adapter({})
    assert adapter._text_batch_delay_explicit is False
    short_ev = _tg_event("hola")
    short_ev._last_chunk_len = 4
    assert adapter._text_batch_delay_for(short_ev) == adapter._TEXT_BATCH_FAST_DELAY_S


def test_t2_merge_batched_event_populates_batch_items():
    pending = {}
    ev1 = _tg_event("foto 1", msg_type=MessageType.PHOTO)
    ev1.media_urls = ["/tmp/1.jpg"]
    ev1.media_types = ["image/jpeg"]
    ev2 = _tg_event("foto 2", msg_type=MessageType.PHOTO)
    ev2.media_urls = ["/tmp/2.jpg"]
    ev2.media_types = ["image/jpeg"]

    key = merge_batched_event(
        pending, "k", ev1, merge_caption=lambda a, b: f"{a}\n{b}", route_key=lambda e: "r", reroute=lambda e: None
    )
    merge_batched_event(
        pending, key, ev2, merge_caption=lambda a, b: f"{a}\n{b}", route_key=lambda e: "r", reroute=lambda e: None
    )
    items = getattr(pending[key], "_batch_items", None)
    assert isinstance(items, list) and len(items) == 2
    assert items[0]["text"] == "foto 1" and items[1]["text"] == "foto 2"


def test_t2_merge_inbound_batch_event_unions_telegram_group_signals():
    ev1 = _tg_event("mira", signals={"bot_mentioned": False, "mentioned_ids": ["alice"], "bot_ids": ["999000111"], "is_free_response": False})
    ev2 = _tg_event("y @ragnar_dev_bot", signals={"bot_mentioned": True, "mentioned_ids": ["ragnar_dev_bot"], "bot_ids": ["ragnar_dev_bot"], "quoted_text": "doc"})
    merge_inbound_batch_event(ev1, ev2, lambda a, b: f"{a}\n{b}")
    sig = ev1._group_signals  # type: ignore[attr-defined]
    assert sig["bot_mentioned"] is True
    assert sig["mentioned_ids"] == ["alice", "ragnar_dev_bot"]
    assert sig["quoted_text"] == "doc"


@pytest.mark.asyncio
async def test_t2_telegram_quick_reply_uses_finalize_true_without_preformat():
    import time
    from gateway.run_busy import GatewayBusySessionMixin

    class _B(GatewayBusySessionMixin):
        pass

    b = _B.__new__(_B)
    b._send_busy_reply = AsyncMock()
    adapter = _tg_adapter()
    adapter.format_message = MagicMock(side_effect=lambda s: f"ESCAPED:{s}")
    ctx = SimpleNamespace(
        _progress_bubble_msg_id="77",
        _progress_bubble_created_at=time.monotonic() - 1000.0,  # >840s WA cap, <3600s TG cap
        _progress_bubble_expired=False,
        progress_edit_max_age_seconds=3600.0,
        is_first_turn=True,
        _progress_phase_started_at=0.0,
        progress_queue=MagicMock(),
    )
    ev = _tg_event("cuánto falta?", chat_type="dm")
    await b._deliver_whatsapp_quick_reply(ev, ev.source, adapter, ctx, "Ya casi listo *ok*")

    adapter.format_message.assert_not_called()
    adapter.edit_message.assert_awaited_once()
    kwargs = adapter.edit_message.await_args.kwargs
    assert kwargs["content"] == "Ya casi listo *ok*"
    assert kwargs["finalize"] is True
    ctx.progress_queue.put.assert_called_once_with(("__reset__",))


@pytest.mark.asyncio
async def test_t2_smart_busy_stale_turn_requeues_instead_of_steering_dead_agent():
    from gateway.run_busy import GatewayBusySessionMixin

    class _B(GatewayBusySessionMixin):
        pass

    b = _B.__new__(_B)
    running_agent = MagicMock()
    running_agent.steer = MagicMock()
    stale_state = SimpleNamespace(turn=SimpleNamespace(agent=None, ctx=None, started_ts=0.0, running_event=lambda: None))
    initial_state = SimpleNamespace(turn=SimpleNamespace(agent=running_agent, ctx=None, started_ts=0.0, running_event=lambda: None))
    b._peek_session_state = MagicMock(return_value=stale_state)
    b._resolve_busy_steer_or_redirect = AsyncMock()
    b._deliver_whatsapp_quick_reply = AsyncMock()

    adapter = _tg_adapter()
    ev = _tg_event("ajusta la tabla", chat_type="dm")
    with patch(
        "gateway.whatsapp_intake_arbiter.arbitrate_busy_batch",
        new=AsyncMock(return_value=SimpleNamespace(action="STEER", confidence=0.93, used_fallback=False)),
    ):
        consumed = await b._handle_whatsapp_smart_busy(
            ev, ev.source, "agent:roshi:telegram:dm:996914419", adapter, initial_state, running_agent,
        )
    assert consumed is False
    b._resolve_busy_steer_or_redirect.assert_not_awaited()
    running_agent.steer.assert_not_called()


# ── T3: Telegram GroupSocialArbiter, topics & ingest bypass ──────────────────


def test_t3_telegram_arbiter_default_false_and_inherits_root_true(tmp_path):
    clear_root_defaults_cache()
    assert is_group_social_arbiter_enabled({}, root_home=tmp_path, platform_key="telegram", default=False) is False

    (tmp_path / "config.yaml").write_text(
        "platforms:\n"
        "  telegram:\n"
        "    extra:\n"
        "      group_social_arbiter: true\n"
        "      group_admin_ids:\n"
        "        - '8709909260'\n"
        "      group_escalation_targets:\n"
        "        - '8709909260'\n",
        encoding="utf-8",
    )
    resolved = resolve_group_arbiter_settings({}, root_home=tmp_path, platform_key="telegram", default=False)
    assert resolved["group_social_arbiter"] is True
    assert resolved["group_admin_ids"] == ["8709909260"]
    assert resolved["group_escalation_targets"] == ["8709909260"]
    clear_root_defaults_cache()


def test_t3_should_process_message_admits_unmentioned_when_arbiter_on(monkeypatch):
    monkeypatch.setattr(
        "gateway.group_social_arbiter.load_root_whatsapp_group_defaults",
        lambda root_home=None, platform_key="whatsapp": {},
    )
    adapter = _tg_adapter({"require_mention": True, "group_social_arbiter": True})
    msg = _tg_msg("charla entre humanos sin mención")
    assert adapter._should_process_message(msg) is True

    adapter_off = _tg_adapter({"require_mention": True, "group_social_arbiter": False})
    assert adapter_off._should_process_message(msg) is False


@pytest.mark.asyncio
async def test_t3_free_response_ingest_group_bypasses_arbiter(tmp_path):
    adapter = _tg_adapter({
        "group_social_arbiter": True,
        "free_response_chats": ["-1003820724234"],
    })
    runner = _make_inbound_runner(adapter, tmp_path)
    ev = _tg_event(
        "https://x.com/alguien/status/12345",
        chat_id="-1003820724234",
        signals={"is_free_response": True, "bot_mentioned": False},
    )
    with patch("gateway.group_social_arbiter.arbitrate_group_message", new=AsyncMock()) as mock_arb:
        assert await runner._apply_group_social_arbiter(ev, ev.source, is_internal=False) is True
        mock_arb.assert_not_called()


@pytest.mark.asyncio
async def test_t3_forum_topics_isolate_ring_buffer_and_escalate_dm(tmp_path):
    adapter = _tg_adapter({
        "group_social_arbiter": True,
        "group_admin_ids": ["8709909260"],
        "group_escalation_targets": ["8709909260"],
    })
    runner = _make_inbound_runner(adapter, tmp_path)
    ev_t10 = _tg_event("tema diez", thread_id="10", user_id="555555", signals={"bot_mentioned": False})
    ev_t20 = _tg_event("tema veinte", thread_id="20", user_id="555555", signals={"bot_mentioned": False})

    with patch(
        "gateway.group_social_arbiter.arbitrate_group_message",
        new=AsyncMock(return_value=GroupSocialVerdict(action="OBSERVE_ONLY", confidence=0.9)),
    ):
        assert await runner._apply_group_social_arbiter(ev_t10, ev_t10.source, is_internal=False) is False
        assert await runner._apply_group_social_arbiter(ev_t20, ev_t20.source, is_internal=False) is False

    assert [m["text"] for m in runner._group_ring_buffer.recent("-100111222333:t:10")] == ["tema diez"]
    assert [m["text"] for m in runner._group_ring_buffer.recent("-100111222333:t:20")] == ["tema veinte"]

    ev_esc = _tg_event("queja urgente del cliente", thread_id="10", user_id="555555", signals={"bot_mentioned": False})
    with patch(
        "gateway.group_social_arbiter.arbitrate_group_message",
        new=AsyncMock(
            return_value=GroupSocialVerdict(
                action="ESCALATE_DM", confidence=0.92, escalation_summary="Queja urgente en tema 10."
            )
        ),
    ):
        assert await runner._apply_group_social_arbiter(ev_esc, ev_esc.source, is_internal=False) is False
        assert await runner._apply_group_social_arbiter(ev_esc, ev_esc.source, is_internal=False) is False
    adapter.send.assert_awaited_once()
    assert adapter.send.await_args.args[0] == "8709909260"


def test_t3_dice_treated_as_non_actionable_media():
    assert is_non_actionable_media_only("", ["dice"], {}) is True
    assert is_non_actionable_media_only("", ["dice"], {"bot_mentioned": True}) is False


@pytest.mark.asyncio
async def test_t3_reply_to_other_bot_fast_paths_observe_only_without_llm(tmp_path):
    adapter = _tg_adapter({"group_social_arbiter": True})
    other_bot = SimpleNamespace(id=8722709840, full_name="Roshi", username="roshincl_bot", is_bot=True)
    own_bot = SimpleNamespace(id=999000111, full_name="Ragnar", username="ragnar_dev_bot", is_bot=True)
    human = SimpleNamespace(id=996914419, full_name="Jesús", username="jesusdiaz", is_bot=False)

    sig_other = adapter._telegram_group_signals(_tg_msg("Agrégalo en 2 viñetas", reply_to_message=SimpleNamespace(from_user=other_bot, text="9 am")))
    sig_own = adapter._telegram_group_signals(_tg_msg("Agrégalo", reply_to_message=SimpleNamespace(from_user=own_bot, text="9 am")))
    sig_human = adapter._telegram_group_signals(_tg_msg("Agrégalo", reply_to_message=SimpleNamespace(from_user=human, text="9 am")))
    assert sig_other["reply_to_is_other_bot"] is True
    assert sig_own["reply_to_is_other_bot"] is False
    assert sig_human["reply_to_is_other_bot"] is False

    runner = _make_inbound_runner(adapter, tmp_path)
    ev_silent = _tg_event(
        "Agrégalo en 2 viñetas",
        chat_id="-1003847840247",
        signals={"reply_to_is_other_bot": True, "bot_mentioned": False, "mention_pattern_matched": False, "reply_to_is_own_message": False},
    )
    with patch("gateway.group_social_arbiter.arbitrate_group_message", new=AsyncMock()) as mock_arb:
        assert await runner._apply_group_social_arbiter(ev_silent, ev_silent.source, is_internal=False) is False
        mock_arb.assert_not_called()

    ev_mentioned = _tg_event(
        "@ragnar_dev_bot mira esto",
        chat_id="-1003847840247",
        signals={"reply_to_is_other_bot": True, "bot_mentioned": True, "mention_pattern_matched": False, "reply_to_is_own_message": False},
    )
    with patch(
        "gateway.group_social_arbiter.arbitrate_group_message",
        new=AsyncMock(return_value=GroupSocialVerdict(action="RESPOND", confidence=0.9)),
    ) as mock_arb:
        assert await runner._apply_group_social_arbiter(ev_mentioned, ev_mentioned.source, is_internal=False) is True
        mock_arb.assert_awaited_once()


@pytest.mark.asyncio
async def test_t3_multiplexed_profiles_isolate_group_ring_buffer_keys(tmp_path):
    adapter = _tg_adapter({"group_social_arbiter": True})
    runner = _make_inbound_runner(adapter, tmp_path)

    ev_root = _tg_event("hola equipo", chat_id="-1003847840247", signals={"bot_mentioned": False})
    ev_roshi = _tg_event("hola equipo", chat_id="-1003847840247", signals={"bot_mentioned": False})
    ev_roshi.source.profile = "roshi"

    with patch(
        "gateway.group_social_arbiter.arbitrate_group_message",
        new=AsyncMock(return_value=GroupSocialVerdict(action="OBSERVE_ONLY", confidence=0.9)),
    ):
        assert await runner._apply_group_social_arbiter(ev_root, ev_root.source, is_internal=False) is False
        assert await runner._apply_group_social_arbiter(ev_roshi, ev_roshi.source, is_internal=False) is False

    assert len(runner._group_ring_buffer.recent("-1003847840247")) == 1
    assert len(runner._group_ring_buffer.recent("roshi:-1003847840247")) == 1


def test_t3_fail_closed_admin_direct_reply_responds_unless_other_mentioned():
    from gateway.group_social_arbiter import fail_closed_verdict

    assert fail_closed_verdict(
        {"reply_to_is_own_message": True, "bot_ids": ["8722709840"], "mentioned_ids": []},
        sender_role="admin",
    ).action == "RESPOND"
    assert fail_closed_verdict(
        {"reply_to_is_own_message": True, "bot_ids": ["8722709840"], "mentioned_ids": ["ragnarbot"]},
        sender_role="admin",
    ).action == "OBSERVE_ONLY"
    assert fail_closed_verdict(
        {"reply_to_is_own_message": True},
        sender_role="member",
    ).action == "OBSERVE_ONLY"


def test_t3_typing_refresh_suppressed_for_passive_group_or_other_bot_reply():
    from gateway.platforms.helpers import typing_refresh_wanted

    adapter = _tg_adapter({"group_social_arbiter": True})
    ev_other_bot = _tg_event("cita a otro bot", signals={"reply_to_is_other_bot": True, "bot_mentioned": False})
    ev_passive = _tg_event("charla entre humanos", signals={"bot_mentioned": False})
    ev_mentioned = _tg_event("@ragnar_dev_bot hola", signals={"bot_mentioned": True})
    ev_free = _tg_event("https://x.com/test", signals={"is_free_response": True, "bot_mentioned": False})

    assert typing_refresh_wanted(adapter, ev_other_bot) is False
    assert typing_refresh_wanted(adapter, ev_passive) is False
    assert typing_refresh_wanted(adapter, ev_mentioned) is True
    assert typing_refresh_wanted(adapter, ev_free) is True
