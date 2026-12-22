"""Tests for native gateway group social arbiter (Option C)."""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.group_social_arbiter import (
    GroupRingBuffer,
    GroupSocialVerdict,
    arbitrate_group_message,
    classify_sender_role,
    fail_closed_verdict,
    format_group_respond_text,
    is_non_actionable_media_only,
)
from gateway.platforms.event import MessageEvent, MessageType
from gateway.platforms.helpers import merge_inbound_batch_event
from gateway.session import SessionSource


def _group_ev(
    text: str,
    *,
    chat_id: str = "120363430610606995@g.us",
    chat_name: str = "Neural Golden-Lucky",
    user_id: str = "153580212334603@lid",
    user_name: str = "Jesus",
    msg_type: MessageType = MessageType.TEXT,
    media_types=None,
    signals=None,
    is_bot: bool = False,
    platform: Platform = Platform.WHATSAPP,
    chat_type: str = "group",
) -> MessageEvent:
    src = SessionSource(
        platform=platform,
        chat_id=chat_id,
        chat_name=chat_name,
        chat_type=chat_type,
        user_id=user_id,
        user_name=user_name,
        is_bot=is_bot,
    )
    ev = MessageEvent(
        text=text,
        source=src,
        message_type=msg_type,
        media_types=list(media_types or ()),
        message_id="m1",
    )
    if signals is not None:
        ev._wa_group_signals = dict(signals)  # type: ignore[attr-defined]
    return ev


def _make_adapter(*, arbiter_enabled: bool = True, allowed_groups=None):
    from plugins.platforms.whatsapp.adapter import WhatsAppAdapter

    extra = {
        "group_policy": "allowlist",
        "group_allow_from": list(allowed_groups or ("120363430610606995@g.us",)),
        "group_social_arbiter": arbiter_enabled,
        "group_admin_ids": ["153580212334603@lid", "43001262956766@lid"],
        "group_escalation_targets": ["43001262956766@lid"],
        "group_policies": {"120363430610606995@g.us": "client"},
        "require_mention": True,
    }
    adapter = WhatsAppAdapter(PlatformConfig(enabled=True, extra=extra))
    adapter.send = AsyncMock()
    return adapter


# ── 1. Adapter signal hardening ──────────────────────────────────────────────


def test_message_mentions_bot_rejects_bare_number_without_at():
    adapter = _make_adapter()
    data_bare = {
        "botIds": ["573166910728@s.whatsapp.net"],
        "mentionedIds": [],
        "body": "El número de oficina es 573166910728 para soporte",
    }
    assert adapter._message_mentions_bot(data_bare) is False

    data_at = {**data_bare, "body": "Hola @573166910728 revisa esto"}
    assert adapter._message_mentions_bot(data_at) is True

    data_native = {**data_bare, "mentionedIds": ["573166910728@s.whatsapp.net"], "body": "Hola"}
    assert adapter._message_mentions_bot(data_native) is True


def test_should_process_message_admits_allowed_group_and_blocks_unlisted():
    adapter = _make_adapter(arbiter_enabled=True, allowed_groups=["120363430610606995@g.us"])
    allowed = {"chatId": "120363430610606995@g.us", "isGroup": True, "body": "charla normal"}
    blocked = {"chatId": "999999999999999999@g.us", "isGroup": True, "body": "hola @ragnar"}
    assert adapter._should_process_message(allowed) is True
    assert adapter._should_process_message(blocked) is False


def test_merge_inbound_batch_event_unions_wa_group_signals():
    ev1 = _group_ev("mira esto", signals={"bot_mentioned": False, "mentioned_ids": ["u_other@lid"], "bot_ids": ["bot@lid"]})
    ev2 = _group_ev(
        "y @bot opinas?",
        signals={
            "bot_mentioned": True,
            "mentioned_ids": ["bot@lid"],
            "bot_ids": ["bot@lid"],
            "quoted_author_id": "bot@lid",
            "quoted_text": "Cuenta de cobro",
        },
    )
    merge_inbound_batch_event(ev1, ev2, lambda a, b: f"{a}\n{b}")
    sig = ev1._wa_group_signals  # type: ignore[attr-defined]
    assert sig["bot_mentioned"] is True
    assert sig["mentioned_ids"] == ["u_other@lid", "bot@lid"]
    assert sig["quoted_author_id"] == "bot@lid"
    assert sig["quoted_text"] == "Cuenta de cobro"


# ── 2. Ring-buffer, role classification & fail-closed ────────────────────────


def test_ring_buffer_ttl_cap_and_bot_hop_guard(tmp_path):
    ring = GroupRingBuffer(
        max_messages=3, ttl_seconds=60, state_path=tmp_path / "grb.json",
        max_bot_hops=2, bot_cooldown_seconds=30,
    )
    now = time.time()
    ring.record("g1", {"timestamp": now - 120, "sender_name": "old", "text": "expirado"})
    for i in range(4):
        ring.record("g1", {"timestamp": now + i, "sender_name": f"u{i}", "text": f"msg {i}"})
    recent = ring.recent("g1")
    assert [m["text"] for m in recent] == ["msg 1", "msg 2", "msg 3"]

    assert ring.check_and_note_bot_hop("g1", is_bot=True) is True
    assert ring.check_and_note_bot_hop("g1", is_bot=True) is True
    assert ring.check_and_note_bot_hop("g1", is_bot=True) is False
    # Human resets consecutive bot hops
    assert ring.check_and_note_bot_hop("g1", is_bot=False) is True
    assert ring.check_and_note_bot_hop("g1", is_bot=True) is True


def test_classify_sender_role_and_non_actionable_media():
    assert classify_sender_role("153580212334603@lid", admin_ids=["153580212334603@lid"]) == "admin"
    assert classify_sender_role("bot@lid", is_bot=True) == "bot"
    assert classify_sender_role("999@lid", admin_ids=["153580212334603@lid"]) == "member"

    assert is_non_actionable_media_only("", ["sticker"], {}) is True
    assert is_non_actionable_media_only("", ["image"], {}) is False
    assert is_non_actionable_media_only("", ["sticker"], {"bot_mentioned": True}) is False


def test_fail_closed_verdict():
    assert fail_closed_verdict({"bot_mentioned": False}).action == "OBSERVE_ONLY"
    assert fail_closed_verdict({"reply_to_is_own_message": True}).action == "OBSERVE_ONLY"
    assert fail_closed_verdict({"bot_mentioned": True}).action == "RESPOND"
    assert fail_closed_verdict({"mention_pattern_matched": True}).action == "RESPOND"


@pytest.mark.asyncio
async def test_arbitrate_group_message_fail_closed_on_error():
    v_obs = await arbitrate_group_message(
        chat_id="g1", text="quote de doc", signals={"reply_to_is_own_message": True},
    )
    assert v_obs.used_fallback is True
    with patch(
        "gateway.group_social_arbiter._call_group_arbiter_sync",
        return_value=fail_closed_verdict({"reply_to_is_own_message": True}),
    ):
        v = await arbitrate_group_message(
            chat_id="g1", text="quote de doc", signals={"reply_to_is_own_message": True},
        )
    assert v.action == "OBSERVE_ONLY"


# ── 3. End-to-end runner ingress integration ─────────────────────────────────


def _make_inbound_runner(adapter, tmp_path):
    from gateway.run_inbound import GatewayInboundMixin

    class _R(GatewayInboundMixin):
        pass

    r = _R.__new__(_R)
    r._intake_adapter_for = lambda _s: adapter
    r._delivery_adapter_for = lambda _s: adapter
    r._group_ring_buffer = GroupRingBuffer(state_path=tmp_path / "grb.json")
    return r


@pytest.mark.asyncio
async def test_2026_12_21_incident_quote_ragnar_address_yulieth_observes_only(tmp_path):
    adapter = _make_adapter()
    runner = _make_inbound_runner(adapter, tmp_path)
    ev = _group_ev(
        "Buenos días @194373190996209 te recomiendo el pago de esta cuenta de cobro",
        signals={
            "bot_mentioned": False,
            "mention_pattern_matched": False,
            "reply_to_is_own_message": True,
            "mentioned_ids": ["194373190996209@lid"],
            "bot_ids": ["573166910728@s.whatsapp.net"],
            "quoted_text": "Cuenta de cobro Lucky Brothers — diciembre 2026",
        },
    )
    with patch(
        "gateway.group_social_arbiter.arbitrate_group_message",
        new=AsyncMock(
            return_value=GroupSocialVerdict(
                action="OBSERVE_ONLY", confidence=0.97, reason="cita documental dirigida a Yulieth"
            )
        ),
    ):
        proceed = await runner._apply_group_social_arbiter(ev, ev.source, is_internal=False)

    assert proceed is False
    assert len(runner._group_ring_buffer.recent(ev.source.chat_id)) == 1


@pytest.mark.asyncio
async def test_respond_injects_recent_context_without_losing_original_text(tmp_path):
    adapter = _make_adapter()
    runner = _make_inbound_runner(adapter, tmp_path)
    ring = runner._group_ring_buffer
    ring.record("120363430610606995@g.us", {"sender_name": "Cliente", "text": "El reel quedó muy largo"})
    ring.record("120363430610606995@g.us", {"sender_name": "Jonathan", "sender_role": "admin", "text": "Sí, bajémoslo a 20s"})

    ev = _group_ev(
        "@Ragnar resume lo que acabamos de acordar",
        signals={"bot_mentioned": True, "bot_ids": ["573166910728@s.whatsapp.net"]},
    )
    with patch(
        "gateway.group_social_arbiter.arbitrate_group_message",
        new=AsyncMock(
            return_value=GroupSocialVerdict(
                action="RESPOND", confidence=0.95, posture_note="Respuesta breve al cliente"
            )
        ),
    ):
        proceed = await runner._apply_group_social_arbiter(ev, ev.source, is_internal=False)

    assert proceed is True
    assert "<group_recent_context>" in ev.text
    assert "bajémoslo a 20s" in ev.text
    assert "[Postura sugerida: Respuesta breve al cliente]" in ev.text
    assert ev.text.endswith("@Ragnar resume lo que acabamos de acordar")


@pytest.mark.asyncio
async def test_escalate_dm_silences_group_and_dedupes_private_alert(tmp_path):
    adapter = _make_adapter()
    runner = _make_inbound_runner(adapter, tmp_path)
    ev = _group_ev(
        "Llevamos dos días esperando respuesta por este cobro urgente",
        user_id="cliente@lid",
        user_name="Cliente Lucky",
        signals={"bot_mentioned": False},
    )
    with patch(
        "gateway.group_social_arbiter.arbitrate_group_message",
        new=AsyncMock(
            return_value=GroupSocialVerdict(
                action="ESCALATE_DM",
                confidence=0.91,
                escalation_summary="Cliente reclama demora en revisión de cobro.",
            )
        ),
    ):
        assert await runner._apply_group_social_arbiter(ev, ev.source, is_internal=False) is False
        assert await runner._apply_group_social_arbiter(ev, ev.source, is_internal=False) is False

    adapter.send.assert_awaited_once()
    target, msg = adapter.send.await_args.args
    assert target == "43001262956766@lid"
    assert "Cliente reclama demora" in msg


@pytest.mark.asyncio
async def test_dm_and_commands_bypass_arbiter_completely(tmp_path):
    adapter = _make_adapter()
    runner = _make_inbound_runner(adapter, tmp_path)
    dm_ev = _group_ev("hola", chat_type="dm")
    cmd_ev = _group_ev("/status", chat_type="group")
    with patch("gateway.group_social_arbiter.arbitrate_group_message", new=AsyncMock()) as mock_arb:
        assert await runner._apply_group_social_arbiter(dm_ev, dm_ev.source, is_internal=False) is True
        assert await runner._apply_group_social_arbiter(cmd_ev, cmd_ev.source, is_internal=False) is True
        assert await runner._apply_group_social_arbiter(
            _group_ev("sticker", msg_type=MessageType.STICKER, media_types=["sticker"]),
            _group_ev("sticker", msg_type=MessageType.STICKER, media_types=["sticker"]).source,
            is_internal=True,
        ) is True
    mock_arb.assert_not_called()
    assert format_group_respond_text([], "", "texto") == "texto"


def test_group_social_arbiter_defaults_true_and_respects_opt_out(monkeypatch):
    from plugins.platforms.whatsapp.adapter import WhatsAppAdapter
    from gateway.group_social_arbiter import clear_root_defaults_cache

    clear_root_defaults_cache()
    monkeypatch.delenv("WHATSAPP_GROUP_SOCIAL_ARBITER", raising=False)
    monkeypatch.setattr(
        "gateway.group_social_arbiter.load_root_whatsapp_group_defaults",
        lambda root_home=None: {},
    )
    adapter_default = WhatsAppAdapter(PlatformConfig(enabled=True, extra={"group_policy": "open"}))
    assert adapter_default._whatsapp_group_social_arbiter_enabled() is True

    adapter_opt_out = WhatsAppAdapter(
        PlatformConfig(enabled=True, extra={"group_policy": "open", "group_social_arbiter": False})
    )
    assert adapter_opt_out._whatsapp_group_social_arbiter_enabled() is False

    monkeypatch.setenv("WHATSAPP_GROUP_SOCIAL_ARBITER", "false")
    assert adapter_default._whatsapp_group_social_arbiter_enabled() is False


@pytest.mark.asyncio
async def test_group_policy_open_admits_new_group_with_default_client_profile(tmp_path):
    from plugins.platforms.whatsapp.adapter import WhatsAppAdapter

    adapter = WhatsAppAdapter(
        PlatformConfig(enabled=True, extra={"group_policy": "open", "require_mention": True})
    )
    adapter.send = AsyncMock()
    new_jid = "999888777@g.us"
    assert adapter._should_process_message({"chatId": new_jid, "isGroup": True, "body": "hola"}) is True

    runner = _make_inbound_runner(adapter, tmp_path)
    ev = _group_ev("hola gente", chat_id=new_jid, chat_name="Grupo Nuevo", signals={"bot_mentioned": False})
    with patch(
        "gateway.group_social_arbiter.arbitrate_group_message",
        new=AsyncMock(return_value=GroupSocialVerdict(action="OBSERVE_ONLY", confidence=0.9)),
    ) as mock_arb:
        proceed = await runner._apply_group_social_arbiter(ev, ev.source, is_internal=False)

    assert proceed is False
    assert mock_arb.await_args.kwargs["group_profile"] == "client"


def test_resolve_group_arbiter_settings_inherits_root_and_allows_profile_override(tmp_path):
    from gateway.group_social_arbiter import clear_root_defaults_cache, resolve_group_arbiter_settings

    clear_root_defaults_cache()
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "platforms:\n"
        "  whatsapp:\n"
        "    extra:\n"
        "      group_social_arbiter: true\n"
        "      group_admin_ids:\n"
        "        - admin1@lid\n"
        "        - admin2@lid\n"
        "      group_escalation_targets:\n"
        "        - admin1@lid\n"
        "      group_policies:\n"
        "        internal@g.us: internal\n"
        "        shared@g.us: client\n",
        encoding="utf-8",
    )

    inherited = resolve_group_arbiter_settings({}, root_home=tmp_path)
    assert inherited["group_social_arbiter"] is True
    assert inherited["group_admin_ids"] == ["admin1@lid", "admin2@lid"]
    assert inherited["group_escalation_targets"] == ["admin1@lid"]
    assert inherited["group_policies"] == {"internal@g.us": "internal", "shared@g.us": "client"}

    overridden = resolve_group_arbiter_settings(
        {
            "group_social_arbiter": False,
            "group_admin_ids": ["local_admin@lid"],
            "group_policies": {"shared@g.us": "multi_agent"},
        },
        root_home=tmp_path,
    )
    assert overridden["group_social_arbiter"] is False
    assert overridden["group_admin_ids"] == ["local_admin@lid"]
    assert overridden["group_escalation_targets"] == ["admin1@lid"]
    assert overridden["group_policies"] == {"internal@g.us": "internal", "shared@g.us": "multi_agent"}
    clear_root_defaults_cache()


def test_startup_guard_allows_arbiter_gated_whatsapp_open_group_policy(monkeypatch):
    from gateway.config import GatewayConfig
    from gateway.group_social_arbiter import clear_root_defaults_cache
    from gateway.run import _own_policy_open_startup_violation

    clear_root_defaults_cache()
    monkeypatch.delenv("GATEWAY_ALLOW_ALL_USERS", raising=False)
    monkeypatch.setenv("WHATSAPP_ALLOW_ALL_USERS", "false")
    monkeypatch.delenv("WHATSAPP_GROUP_SOCIAL_ARBITER", raising=False)
    monkeypatch.setattr(
        "gateway.group_social_arbiter.load_root_whatsapp_group_defaults",
        lambda root_home=None: {},
    )

    cfg_protected = GatewayConfig()
    cfg_protected.platforms = {
        Platform.WHATSAPP: PlatformConfig(
            enabled=True,
            extra={"dm_policy": "allowlist", "group_policy": "open", "group_social_arbiter": True},
        )
    }
    assert _own_policy_open_startup_violation(cfg_protected) is None

    cfg_default_arbiter = GatewayConfig()
    cfg_default_arbiter.platforms = {
        Platform.WHATSAPP: PlatformConfig(
            enabled=True,
            extra={"dm_policy": "allowlist", "group_policy": "open"},
        )
    }
    assert _own_policy_open_startup_violation(cfg_default_arbiter) is None

    cfg_unprotected_group = GatewayConfig()
    cfg_unprotected_group.platforms = {
        Platform.WHATSAPP: PlatformConfig(
            enabled=True,
            extra={"dm_policy": "allowlist", "group_policy": "open", "group_social_arbiter": False},
        )
    }
    assert _own_policy_open_startup_violation(cfg_unprotected_group) is not None

    cfg_open_dm = GatewayConfig()
    cfg_open_dm.platforms = {
        Platform.WHATSAPP: PlatformConfig(
            enabled=True,
            extra={"dm_policy": "open", "group_policy": "open", "group_social_arbiter": True},
        )
    }
    assert _own_policy_open_startup_violation(cfg_open_dm) is not None


@pytest.mark.asyncio
async def test_arbiter_skips_fifo_replay_via_executing_admission(tmp_path):
    from gateway.session_ingress import executing_admission

    adapter = _make_adapter()
    runner = _make_inbound_runner(adapter, tmp_path)
    ev = _group_ev("@Ragnar hola", signals={"bot_mentioned": True})
    token = executing_admission.set(True)
    try:
        with patch("gateway.group_social_arbiter.arbitrate_group_message", new=AsyncMock()) as mock_arb:
            assert await runner._apply_group_social_arbiter(ev, ev.source, is_internal=False) is True
            mock_arb.assert_not_called()
    finally:
        executing_admission.reset(token)
    assert runner._group_ring_buffer.recent(ev.source.chat_id) == []


def test_sticker_placeholder_fast_path_and_timeout():
    from gateway.group_social_arbiter import DEFAULT_ARBITER_TIMEOUT_S

    assert DEFAULT_ARBITER_TIMEOUT_S == 7.0
    assert (
        is_non_actionable_media_only(
            "[Sticker] [sticker could not be downloaded]",
            [],
            {},
            message_type=MessageType.STICKER,
        )
        is True
    )
    assert (
        is_non_actionable_media_only(
            "[Sticker] [sticker could not be downloaded]",
            [],
            {"reply_to_is_own_message": True},
            message_type=MessageType.STICKER,
        )
        is False
    )
