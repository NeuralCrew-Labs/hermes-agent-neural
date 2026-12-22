"""Tests for Discord adaptation of Bloques 1, 2, and 3 (discord-ux-intelligence)."""

from __future__ import annotations

import time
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
    load_root_platform_group_defaults,
    resolve_group_arbiter_settings,
)
from gateway.platforms.base import SendResult, _FinalEditTarget
from gateway.platforms.event import MessageEvent, MessageType
from gateway.platforms.helpers import typing_refresh_wanted
from gateway.session import SessionSource


def _dc_adapter(extra=None):
    from plugins.platforms.discord.adapter import DiscordAdapter

    adapter = DiscordAdapter(PlatformConfig(enabled=True, token="dc-token", extra=dict(extra or {})))
    adapter._client = SimpleNamespace(user=SimpleNamespace(id=111222333, name="Ragnar", bot=True))
    adapter.send = AsyncMock(return_value=SendResult(success=True, message_id="99"))
    adapter.edit_message = AsyncMock(return_value=SendResult(success=True, message_id="77"))
    adapter._threads = SimpleNamespace(mark_async=AsyncMock(), is_participating=lambda _tid: False)
    return adapter


def _dc_event(
    text: str,
    *,
    chat_id: str = "1567587903406612661",
    chat_type: str = "channel",
    thread_id=None,
    user_id: str = "742803595241717840",
    is_bot: bool = False,
    profile=None,
    signals=None,
    batch_items=None,
    msg_type: MessageType = MessageType.TEXT,
) -> MessageEvent:
    src = SessionSource(
        platform=Platform.DISCORD,
        chat_id=chat_id,
        chat_name="general",
        chat_type=chat_type,
        user_id=user_id,
        user_name="Jesús Díaz",
        thread_id=thread_id,
        is_bot=is_bot,
        profile=profile,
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


# ── D1: Delayed progress, finalize=True edit-in-place & overflow flags ───────


def test_d1_discord_display_settings_and_adapter_finalize_flags():
    from plugins.platforms.discord.adapter import DiscordAdapter

    cfg = {
        "display": {
            "platforms": {
                "discord": {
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
    mode, explicit = resolve_tool_progress(cfg, "discord")
    assert mode == "friendly" and explicit is True
    assert resolve_display_setting(cfg, "discord", "replace_progress_with_final") is True
    assert resolve_display_setting(cfg, "discord", "cleanup_progress") is False
    assert resolve_display_setting(cfg, "discord", "progress_edit_max_age_seconds") == 3600
    assert DiscordAdapter.REQUIRES_EDIT_FINALIZE is True
    assert DiscordAdapter.SPLITS_OVERSIZED_FINAL_EDIT is True


@pytest.mark.asyncio
async def test_d1_try_edit_final_target_passes_finalize_true_on_discord():
    adapter = _dc_adapter()
    adapter.register_final_edit_target(
        "agent:main:discord:dm:742803595241717840",
        _FinalEditTarget(chat_id="742803595241717840", message_id="77", created_at=9999999999.0, max_age_s=3600.0, generation=1),
    )
    res = await adapter._try_edit_final_target(
        adapter, "agent:main:discord:dm:742803595241717840", 1, "## Respuesta final",
    )
    assert res is not None and res.success is True
    adapter.edit_message.assert_awaited_once_with("742803595241717840", "77", "## Respuesta final", finalize=True)


# ── D2: Root-inherited batching, on_typing presence & smart busy ─────────────


def test_d2_secondary_profile_inherits_root_discord_batch_settings(tmp_path, monkeypatch):
    (tmp_path / "config.yaml").write_text(
        "discord:\n"
        "  text_batch_delay_seconds: 4.5\n"
        "  text_batch_split_delay_seconds: 6.0\n"
        "  text_batch_presence_extend_seconds: 3.5\n"
        "  text_batch_hard_cap_seconds: 18.0\n"
        "  multimodal_batching: true\n",
        encoding="utf-8",
    )
    roshi_home = tmp_path / "profiles" / "roshi"
    roshi_home.mkdir(parents=True)
    monkeypatch.setattr("hermes_constants.get_default_hermes_root", lambda: tmp_path)
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: roshi_home)

    adapter = _dc_adapter({})
    assert adapter._text_batch_delay_seconds == 4.5
    assert adapter._text_batch_split_delay_seconds == 6.0
    assert adapter._text_batch_presence_extend_seconds == 3.5
    assert adapter._text_batch_hard_cap_seconds == 18.0
    assert adapter._multimodal_batching is True


def test_d2_explicit_override_beats_root_and_root_empty_keeps_legacy(tmp_path, monkeypatch):
    (tmp_path / "config.yaml").write_text(
        "discord:\n"
        "  text_batch_delay_seconds: 4.5\n"
        "  text_batch_split_delay_seconds: 6.0\n",
        encoding="utf-8",
    )
    roshi_home = tmp_path / "profiles" / "roshi"
    roshi_home.mkdir(parents=True)
    monkeypatch.setattr("hermes_constants.get_default_hermes_root", lambda: tmp_path)
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: roshi_home)
    override = _dc_adapter({"text_batch_delay_seconds": 3.0})
    assert override._text_batch_delay_seconds == 3.0
    assert override._text_batch_split_delay_seconds == 6.0

    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: tmp_path)
    root_default = _dc_adapter({})
    assert root_default._text_batch_delay_seconds == 0.6
    assert root_default._text_batch_split_delay_seconds == 2.0


@pytest.mark.asyncio
async def test_d2_on_typing_drives_is_sender_composing():
    adapter = _dc_adapter()
    ch = SimpleNamespace(id=1567587903406612661)
    human = SimpleNamespace(id=742803595241717840, bot=False)
    other_bot = SimpleNamespace(id=999888777, bot=True)

    adapter._record_user_typing(ch, other_bot)
    assert await adapter._is_sender_composing(_dc_event("hola", user_id="999888777", is_bot=True)) is False

    adapter._record_user_typing(ch, human)
    ev = _dc_event("hola", chat_id="1567587903406612661", user_id="742803595241717840")
    assert await adapter._is_sender_composing(ev) is True

    adapter._typing_timestamps[("1567587903406612661", "742803595241717840")] = time.monotonic() - 10.0
    assert await adapter._is_sender_composing(ev) is False


@pytest.mark.asyncio
async def test_d2_discord_quick_reply_passes_raw_finalize_and_metadata():
    from gateway.run_busy import GatewayBusySessionMixin

    class _B(GatewayBusySessionMixin):
        pass

    b = _B.__new__(_B)
    b._send_busy_reply = AsyncMock()
    adapter = _dc_adapter()
    adapter.format_message = MagicMock(side_effect=lambda s: f"FMT:{s}")
    ctx = SimpleNamespace(
        _progress_bubble_msg_id="77",
        _progress_bubble_created_at=time.monotonic() - 1000.0,
        _progress_bubble_expired=False,
        progress_edit_max_age_seconds=3600.0,
        is_first_turn=True,
        _progress_phase_started_at=0.0,
        progress_queue=MagicMock(),
    )
    ev = _dc_event("cuánto falta?", chat_type="dm")
    ev.metadata = {"thread_id": "555666777"}
    await b._deliver_whatsapp_quick_reply(ev, ev.source, adapter, ctx, "Ya casi listo")

    adapter.format_message.assert_not_called()
    adapter.edit_message.assert_awaited_once()
    kwargs = adapter.edit_message.await_args.kwargs
    assert kwargs["content"] == "Ya casi listo"
    assert kwargs["finalize"] is True
    assert kwargs["metadata"] == {"thread_id": "555666777"}
    ctx.progress_queue.put.assert_called_once_with(("__reset__",))


@pytest.mark.asyncio
async def test_d2_idle_batch_analysis_skips_bot_sources():
    adapter = _dc_adapter()
    runner = _make_inbound_runner(adapter, tmp_path=MagicMock())
    ev_bot = _dc_event(
        "parte 1",
        is_bot=True,
        batch_items=[{"text": "parte 1"}, {"text": "parte 2"}],
    )
    with patch("gateway.whatsapp_intake_arbiter.analyze_idle_batch", new=AsyncMock()) as mock_an:
        await runner._apply_whatsapp_idle_batch_analysis(ev_bot, ev_bot.source)
        mock_an.assert_not_called()


# ── D3: Discord group social arbiter, auto_thread guard & isolation ──────────


def test_d3_root_group_defaults_merges_top_level_discord_and_platform_extra(tmp_path):
    clear_root_defaults_cache()
    (tmp_path / "config.yaml").write_text(
        "discord:\n"
        "  group_social_arbiter: true\n"
        "  group_admin_ids:\n"
        "    - '742803595241717840'\n"
        "platforms:\n"
        "  discord:\n"
        "    extra:\n"
        "      group_escalation_targets:\n"
        "        - '713538631918157853'\n",
        encoding="utf-8",
    )
    defaults = load_root_platform_group_defaults("discord", root_home=tmp_path)
    assert defaults["group_social_arbiter"] is True
    assert defaults["group_admin_ids"] == ["742803595241717840"]
    assert defaults["group_escalation_targets"] == ["713538631918157853"]
    assert is_group_social_arbiter_enabled({}, root_home=tmp_path, platform_key="discord", default=False) is True
    resolved = resolve_group_arbiter_settings({}, root_home=tmp_path, platform_key="discord", default=False)
    assert resolved["group_social_arbiter"] is True
    clear_root_defaults_cache()


def test_d3_discord_group_signals_detects_other_bot_and_free_response():
    adapter = _dc_adapter({"group_social_arbiter": True})
    other_bot = SimpleNamespace(id=999000222, name="Roshi", bot=True)
    own_bot = SimpleNamespace(id=111222333, name="Ragnar", bot=True)
    msg_other = SimpleNamespace(
        mentions=[],
        reference=SimpleNamespace(resolved=SimpleNamespace(author=other_bot, content="9 am")),
    )
    msg_own = SimpleNamespace(
        mentions=[own_bot],
        reference=SimpleNamespace(resolved=SimpleNamespace(author=own_bot, content="ok")),
    )
    adapter._self_is_explicitly_mentioned = lambda m: own_bot in getattr(m, "mentions", [])

    sig_other = adapter._discord_group_signals(
        msg_other, is_free_channel=False, in_bot_thread=False, mention_prefix=False,
    )
    assert sig_other["reply_to_is_other_bot"] is True
    assert sig_other["reply_to_is_own_message"] is False
    assert sig_other["is_free_response"] is False

    sig_own = adapter._discord_group_signals(
        msg_own, is_free_channel=True, in_bot_thread=True, mention_prefix=True,
    )
    assert sig_own["reply_to_is_other_bot"] is False
    assert sig_own["reply_to_is_own_message"] is True
    assert sig_own["bot_mentioned"] is True
    assert sig_own["is_free_response"] is True


@pytest.mark.asyncio
async def test_d3_free_response_and_bot_bypass_arbiter(tmp_path):
    adapter = _dc_adapter({"group_social_arbiter": True})
    runner = _make_inbound_runner(adapter, tmp_path)

    ev_free = _dc_event("mensaje en canal libre", signals={"is_free_response": True, "bot_mentioned": False})
    ev_bot = _dc_event("reporte de bot", is_bot=True, signals={"bot_mentioned": False})
    with patch("gateway.group_social_arbiter.arbitrate_group_message", new=AsyncMock()) as mock_arb:
        assert await runner._apply_group_social_arbiter(ev_free, ev_free.source, is_internal=False) is True
        assert await runner._apply_group_social_arbiter(ev_bot, ev_bot.source, is_internal=False) is True
        mock_arb.assert_not_called()


@pytest.mark.asyncio
async def test_d3_reply_to_other_bot_and_profile_buffer_isolation(tmp_path):
    adapter = _dc_adapter({"group_social_arbiter": True})
    runner = _make_inbound_runner(adapter, tmp_path)

    ev_silent = _dc_event(
        "agrega dos viñetas",
        chat_id="1567587903406612661",
        thread_id="222333444",
        chat_type="thread",
        signals={"reply_to_is_other_bot": True, "bot_mentioned": False, "mention_pattern_matched": False, "reply_to_is_own_message": False},
    )
    with patch("gateway.group_social_arbiter.arbitrate_group_message", new=AsyncMock()) as mock_arb:
        assert await runner._apply_group_social_arbiter(ev_silent, ev_silent.source, is_internal=False) is False
        mock_arb.assert_not_called()

    ev_roshi = _dc_event(
        "charla en hilo",
        chat_id="1567587903406612661",
        thread_id="222333444",
        chat_type="thread",
        profile="roshi",
        signals={"bot_mentioned": False},
    )
    with patch(
        "gateway.group_social_arbiter.arbitrate_group_message",
        new=AsyncMock(return_value=GroupSocialVerdict(action="OBSERVE_ONLY", confidence=0.9)),
    ):
        assert await runner._apply_group_social_arbiter(ev_roshi, ev_roshi.source, is_internal=False) is False

    assert len(runner._group_ring_buffer.recent("discord:222333444")) == 1
    assert len(runner._group_ring_buffer.recent("roshi:discord:222333444")) == 1


def test_d3_typing_refresh_suppressed_for_passive_discord_thread():
    adapter = _dc_adapter({"group_social_arbiter": True})
    ev_passive = _dc_event("charla", chat_type="thread", thread_id="222333444", signals={"bot_mentioned": False})
    ev_mention = _dc_event("@Ragnar hola", chat_type="thread", thread_id="222333444", signals={"bot_mentioned": True})
    assert typing_refresh_wanted(adapter, ev_passive) is False
    assert typing_refresh_wanted(adapter, ev_mention) is True


def test_d3_apply_yaml_config_forwards_discord_ux_keys():
    from plugins.platforms.discord.adapter import _apply_yaml_config

    dc_cfg = {
        "text_batch_delay_seconds": 4.5,
        "text_batch_split_delay_seconds": 6.0,
        "text_batch_presence_extend_seconds": 3.5,
        "text_batch_hard_cap_seconds": 18.0,
        "multimodal_batching": True,
        "group_social_arbiter": True,
        "group_admin_ids": ["742803595241717840"],
        "group_escalation_targets": ["713538631918157853"],
        "group_policies": {},
    }
    seeded = _apply_yaml_config({"discord": dc_cfg}, dc_cfg)
    assert seeded is not None
    for k, v in dc_cfg.items():
        assert seeded[k] == v


@pytest.mark.asyncio
async def test_d3_handle_discord_message_admits_unmentioned_human_without_auto_thread():
    import discord
    from plugins.platforms.discord.adapter import DiscordAdapter

    adapter = _dc_adapter({"require_mention": True, "auto_thread": True, "group_social_arbiter": True})
    adapter._discord_group_social_arbiter_enabled = lambda: True
    adapter._auto_create_thread = AsyncMock()
    adapter._resolve_channel_prompt = lambda *_a, **_kw: None
    adapter._resolve_channel_context = lambda *_a, **_kw: None
    adapter._fetch_channel_context = AsyncMock(return_value="")
    adapter.handle_message = AsyncMock()
    adapter._enqueue_text_event = MagicMock()
    adapter._text_batch_delay_seconds = 0.0

    channel = SimpleNamespace(
        id=1567587903406612661,
        name="general",
        guild=SimpleNamespace(id=1, name="NCL"),
        topic=None,
        category_id=None,
        category=None,
        permissions_for=lambda _m: None,
        send=AsyncMock(),
    )

    human_msg = SimpleNamespace(
        id=9001,
        content="hola equipo",
        author=SimpleNamespace(id=742803595241717840, name="Jesús", display_name="Jesús", bot=False),
        channel=channel,
        guild=channel.guild,
        mentions=[],
        attachments=[],
        message_snapshots=[],
        reference=None,
        type=discord.MessageType.default,
        created_at=None,
        webhook_id=None,
    )
    bot_msg = SimpleNamespace(
        **{
            **human_msg.__dict__,
            "id": 9002,
            "author": SimpleNamespace(id=888777666, name="OtherBot", display_name="OtherBot", bot=True),
        }
    )

    with patch.object(DiscordAdapter, "_self_is_explicitly_mentioned", return_value=False), \
         patch.object(DiscordAdapter, "_is_bot_tag_debounce_continuation", return_value=False), \
         patch("plugins.platforms.discord.adapter.discord.DMChannel", tuple()), \
         patch("plugins.platforms.discord.adapter.discord.Thread", tuple()):
        admitted_human = await adapter._handle_message(human_msg)
        admitted_bot = await adapter._handle_message(bot_msg)

    assert admitted_human is True
    assert admitted_bot is False
    adapter._auto_create_thread.assert_not_awaited()
    adapter._threads.mark_async.assert_not_awaited()
    dispatched_ev = adapter.handle_message.await_args.args[0]
    assert dispatched_ev._group_signals["bot_mentioned"] is False
    assert dispatched_ev._group_signals["is_free_response"] is False
