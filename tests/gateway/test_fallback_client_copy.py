"""Unit tests for T6: 2-hop fallback chains, unpinned cron fallback + failure_deliver
isolation, and external client channel error-reply sanitization in the gateway."""

from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from cron import scheduler
from cron.scheduler_delivery import _resolve_delivery_targets
from gateway.config import Platform
from gateway.platforms.event import MessageEvent
from gateway.run import GatewayRunner
from gateway.run_turn_persistence import (
    _EXTERNAL_CLIENT_FAILURE_COPY,
    external_client_failure_reply,
    is_external_client_channel,
    sanitize_failed_turn_reply_for_source,
)
from gateway.session import SessionSource
from gateway.session_results import execution_result


_FORBIDDEN_CLIENT_TERMS_RE = re.compile(
    r"(?:Provider said:|HTTP\s*\d{3}|\b(?:401|402|429|500|502|503|529)\b|"
    r"\bhermes\s+|/retry\b|/new\b|/model\b|/login\b|/compress\b|"
    r"\b(?:openai|anthropic|openrouter|codex|nous|zai|deepseek)\b)",
    re.IGNORECASE,
)


def _assert_clean_spanish_client_copy(text: str) -> None:
    assert text == _EXTERNAL_CLIENT_FAILURE_COPY
    assert "Disculpa" in text
    assert not _FORBIDDEN_CLIENT_TERMS_RE.search(text), f"Technical jargon leaked to client: {text!r}"


# ---------------------------------------------------------------------------
# 1. Two-entry fallback_providers chain (primary fails, fb1 fails, fb2 succeeds)
# ---------------------------------------------------------------------------


def test_init_fallback_chain_skips_failing_first_entry_and_activates_second():
    """walk_init_fallback_chain advances past a failing fallback[0] and resolves fallback[1]."""
    from agent.agent_init_fallback import walk_init_fallback_chain

    agent = SimpleNamespace(
        provider="openai-codex",
        requested_provider="openai-codex",
        model="gpt-5.6",
        api_mode="codex_responses",
        _fallback_activated=False,
        _transport_cache={},
    )
    chain = [
        {"provider": "anthropic", "model": "claude-sonnet-5"},
        {"provider": "openrouter", "model": "z-ai/glm-5.2"},
    ]
    fb2_client = MagicMock(base_url="https://openrouter.ai/api/v1", api_key="or-key")

    def fake_resolve(provider, **kwargs):
        if provider == "anthropic":
            raise ConnectionError("anthropic unreachable")
        if provider == "openrouter":
            return fb2_client, "z-ai/glm-5.2"
        raise AssertionError(f"unexpected provider {provider!r}")

    with (
        patch("agent.auxiliary_client.resolve_provider_client", side_effect=fake_resolve),
        patch("hermes_cli.fallback_config.resolve_entry_api_key", return_value="k"),
        patch("agent.chat_completion_helpers._fallback_api_mode_hint", return_value=(False, None)),
        patch("agent.chat_completion_helpers._fallback_api_mode_resolved", return_value="chat_completions"),
    ):
        pick = walk_init_fallback_chain(agent, chain)

    assert pick.client is fb2_client
    assert agent._fallback_activated is True
    assert agent.provider == "openrouter"
    assert agent.model == "z-ai/glm-5.2"


def test_runtime_fallback_chain_advances_through_two_entries_on_failure():
    """AIAgent._try_activate_fallback skips failing fallback[0] and succeeds on fallback[1]."""
    from run_agent import AIAgent

    chain = [
        {"provider": "anthropic", "model": "claude-sonnet-5"},
        {"provider": "openrouter", "model": "z-ai/glm-5.2"},
    ]
    with (
        patch("tools.schemas.get_tool_definitions", return_value=[]),
        patch("tools.schemas.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
    ):
        agent = AIAgent(
            api_key="primary-key",
            base_url="https://api.openai.com/v1",
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
            fallback_model=chain,
        )

    fb2_client = MagicMock(base_url="https://openrouter.ai/api/v1", api_key="or-key")
    attempted = []

    def fake_resolve(provider, **kwargs):
        attempted.append(provider)
        if provider == "anthropic":
            raise RuntimeError("HTTP 503 Service Unavailable")
        return fb2_client, "z-ai/glm-5.2"

    with patch("agent.auxiliary_client.resolve_provider_client", side_effect=fake_resolve):
        # _try_activate_fallback walks the chain: skips failing fallback[0] and activates fallback[1].
        assert agent._try_activate_fallback() is True

    assert attempted == ["anthropic", "openrouter"]
    assert agent._fallback_activated is True
    assert agent.provider == "openrouter"
    assert agent.model == "z-ai/glm-5.2"


# ---------------------------------------------------------------------------
# 2. Unpinned cron inherits fallback_providers + failure_deliver isolates client
# ---------------------------------------------------------------------------


def test_unpinned_cron_inherits_two_fallback_chain_and_isolates_failure_deliver():
    """An unpinned cron job inherits the 2-entry fallback chain and routes failures away from WhatsApp."""
    job = {
        "id": "client-followup",
        "name": "Client follow-up",
        "prompt": "Send reminder",
        "model": None,
        "provider": None,
        "base_url": None,
        "deliver": "whatsapp:+573001112233",
        "failure_deliver": "local",
    }
    cfg = {
        "model": {"default": "gpt-5.6", "provider": "openai-codex"},
        "fallback_providers": [
            {"provider": "anthropic", "model": "claude-sonnet-5"},
            {"provider": "openrouter", "model": "z-ai/glm-5.2"},
        ],
    }

    assert scheduler._job_route_pinned(job) is False
    inherited = scheduler._job_fallback_chain(job, cfg)
    assert inherited == cfg["fallback_providers"]

    # Normal delivery goes to the client destination; failure delivery is isolated to local silence.
    with patch(
        "cron.scheduler_delivery.resolve_cron_destination",
        return_value=({"platform": "whatsapp", "chat_id": "+573001112233", "thread_id": None}, None),
    ):
        normal_targets = _resolve_delivery_targets(job, for_failure=False)
    failure_targets = _resolve_delivery_targets(job, for_failure=True)

    assert normal_targets == [{"platform": "whatsapp", "chat_id": "+573001112233", "thread_id": None}]
    assert failure_targets == []


# ---------------------------------------------------------------------------
# 3. Gateway error-response sanitization for external client vs internal/CLI
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "platform, expected",
    [
        (Platform.WHATSAPP, True),
        (Platform.WHATSAPP_CLOUD, True),
        ("whatsapp", True),
        (Platform.LOCAL, False),
        (Platform.TELEGRAM, False),
        (Platform.DISCORD, False),
        (Platform.SLACK, False),
        (Platform.API_SERVER, False),
    ],
)
def test_is_external_client_channel_classification(platform, expected):
    source = SessionSource(platform=platform, chat_id="c1", user_id="u1")
    assert is_external_client_channel(source) is expected


def test_sanitize_failed_turn_reply_whatsapp_vs_internal():
    """agent_failed_early sanitizes WhatsApp replies while preserving internal/operator copy."""
    technical_reply = (
        "HTTP 429 from OpenRouter. Provider said: rate limit exceeded.\n"
        "Try /retry or /model or `hermes auth add openrouter`."
    )
    wa_source = SessionSource(platform=Platform.WHATSAPP, chat_id="+573001112233", user_id="u1")
    tg_source = SessionSource(platform=Platform.TELEGRAM, chat_id="12345", user_id="u2")
    local_source = SessionSource(platform=Platform.LOCAL, chat_id="local", user_id="op")
    bot_wa_source = SessionSource(platform=Platform.WHATSAPP, chat_id="bot", user_id="b1", is_bot=True)

    wa_out, wa_replaced = sanitize_failed_turn_reply_for_source(
        wa_source, technical_reply, agent_failed_early=True,
    )
    assert wa_replaced is True
    _assert_clean_spanish_client_copy(wa_out)

    # Non-failed turns on WhatsApp are untouched.
    ok_out, ok_replaced = sanitize_failed_turn_reply_for_source(
        wa_source, "Hola, tu cita quedó confirmada.", agent_failed_early=False,
    )
    assert ok_replaced is False
    assert ok_out == "Hola, tu cita quedó confirmada."

    # Internal / operator surfaces keep technical copy unchanged.
    for internal_source in (tg_source, local_source, bot_wa_source):
        out, replaced = sanitize_failed_turn_reply_for_source(
            internal_source, technical_reply, agent_failed_early=True,
        )
        assert replaced is False
        assert out == technical_reply


def _run_agent_error_reply(platform, err, *, provider="openai-codex"):
    runner = object.__new__(GatewayRunner)

    async def stop_typing(event, source):
        return None

    runner._hmwa_stop_typing_for_turn = stop_typing
    runner._session_state = lambda key: SimpleNamespace(
        turn=SimpleNamespace(agent=SimpleNamespace(provider=provider) if provider else None),
    )
    source = SessionSource(platform=platform, chat_id="c1", user_id="u1")
    prepared = runner._PreparedTurn([], "", None, None, None, None)
    captured = {}
    token = execution_result.set(captured)
    try:
        try:
            raise err
        except Exception as raised:
            reply = asyncio.run(
                runner._hmwa_agent_error_reply(
                    raised, MessageEvent(text="hola", source=source), source, None, "sess-key", prepared,
                )
            )
    finally:
        execution_result.reset(token)
    return reply, captured.get("result", {})


def test_hmwa_agent_error_reply_sanitizes_whatsapp_and_keeps_logs_and_local_detail(caplog):
    """_hmwa_agent_error_reply sends friendly Spanish copy on WhatsApp, logs full error, and keeps LOCAL detail."""
    err = RuntimeError("HTTP 401 from OpenAI. Provider said: invalid_api_key. Run hermes login")
    err.status_code = 401

    with caplog.at_level("ERROR", logger="gateway.run"):
        wa_reply, wa_result = _run_agent_error_reply(Platform.WHATSAPP, err)

    _assert_clean_spanish_client_copy(wa_reply)
    assert "Agent error in session sess-key" in caplog.text
    assert "invalid_api_key" in caplog.text

    # LOCAL client keeps full technical detail in captured result error.
    local_reply, local_result = _run_agent_error_reply(Platform.LOCAL, err)
    assert "RuntimeError: HTTP 401 from OpenAI" in local_result["error"]
    assert "/login" in local_reply or "hermes" in local_reply


def _make_hmwa_runner(agent_result, shaped_response, *, rotate_calls=None):
    runner = object.__new__(GatewayRunner)
    source = SessionSource(platform=Platform.WHATSAPP, chat_id="+573001112233", user_id="u1")
    event = MessageEvent(text="necesito ayuda", source=source)
    session_entry = SimpleNamespace(session_id="sid-1", session_key="skey-1", last_prompt_tokens=0)
    prepared = runner._PreparedTurn([], "necesito ayuda", None, None, None, None)
    prepared.persist_user_display_kind = None

    delivered_payloads = []

    async def noop(*_a, **_kw):
        return None

    async def fake_run_agent(*_a, **_kw):
        return agent_result

    async def fake_shape(*_a, **_kw):
        return shaped_response, False, []

    async def fake_rotate(entry, key, src):
        if rotate_calls is not None:
            rotate_calls.append((entry.session_id, key, src.platform))
        return SimpleNamespace(session_id="sid-2", session_key=key, last_prompt_tokens=0)

    async def fake_deliver(_ev, _src, _entry, _key, _gen, _res, _msgs, response, footer_line, _silence):
        delivered_payloads.append((response, footer_line))
        return "delivered"

    runner._clear_session_env = lambda *_a: None
    runner._reply_anchor_for_event = lambda *_a: None
    runner._run_agent = fake_run_agent
    runner._hmwa_stop_typing_for_turn = noop
    runner._is_session_run_current = lambda *_a: True
    runner._hmwa_shape_agent_response = fake_shape
    runner._usage_window_chat_wording = lambda _res, resp: resp
    runner._hmwa_prepend_reasoning = lambda _res, resp, *_a: resp
    runner._hmwa_runtime_footer_line = lambda *_a: "openrouter/glm-5.2"
    runner._hmwa_post_turn_hooks = noop
    runner._hmwa_defer_exhaustion_reset = lambda *_a: False
    runner._hmwa_rotate_exhausted_session = fake_rotate
    runner._hmwa_replay_exhausted_request = lambda *_a: None
    runner._hmwa_persist_turn_transcript = noop
    runner._record_room_silence_decision = noop
    runner._deliver_turn_response_then_limit_offer = fake_deliver
    return runner, event, source, session_entry, prepared, delivered_payloads


def test_handle_message_with_agent_failed_early_sanitizes_whatsapp_and_logs_warning(caplog):
    """Full _handle_message_with_agent early-failure path sanitizes WhatsApp delivery and logs warning."""
    raw_reply = "HTTP 503 from OpenRouter. Provider said: overloaded. Try /retry or /new."
    agent_result = {
        "failed": True,
        "completed": False,
        "failure_reason": "overloaded",
        "error": "HTTP 503 from OpenRouter: overloaded",
        "final_response": raw_reply,
        "messages": [],
    }
    runner, event, source, session_entry, prepared, delivered_payloads = _make_hmwa_runner(
        agent_result, raw_reply,
    )

    async def fake_preagent_setup(*_a, **_kw):
        return (source, session_entry, "skey-1", prepared, [], {}, ("", source)), None

    with (
        patch("gateway.run_turn_setup_guard.run_preagent_setup", side_effect=fake_preagent_setup),
        caplog.at_level("WARNING", logger="gateway.run"),
    ):
        result = asyncio.run(runner._handle_message_with_agent(event, source, "qkey-1", 1))

    assert result == "delivered"
    assert len(delivered_payloads) == 1
    delivered_response, delivered_footer = delivered_payloads[0]
    _assert_clean_spanish_client_copy(delivered_response)
    assert delivered_footer == ""
    assert "Sanitizing failed-turn reply for external client channel whatsapp" in caplog.text
    assert "reason=overloaded" in caplog.text
    assert "error_len=" in caplog.text
    assert "HTTP 503 from OpenRouter: overloaded" not in caplog.text


def test_handle_message_with_agent_compression_exhausted_sanitizes_whatsapp():
    """compression_exhausted=True on WhatsApp rotates session internally but sends only _EXTERNAL_CLIENT_FAILURE_COPY."""
    rotate_calls = []
    agent_result = {
        "failed": False,
        "completed": True,
        "compression_exhausted": True,
        "final_response": "Partial technical answer",
        "messages": [],
    }
    runner, event, source, session_entry, prepared, delivered_payloads = _make_hmwa_runner(
        agent_result, "Partial technical answer", rotate_calls=rotate_calls,
    )

    async def fake_preagent_setup(*_a, **_kw):
        return (source, session_entry, "skey-1", prepared, [], {}, ("", source)), None

    with patch("gateway.run_turn_setup_guard.run_preagent_setup", side_effect=fake_preagent_setup):
        result = asyncio.run(runner._handle_message_with_agent(event, source, "qkey-1", 1))

    assert result == "delivered"
    assert len(rotate_calls) == 1
    assert len(delivered_payloads) == 1
    delivered_response, delivered_footer = delivered_payloads[0]
    _assert_clean_spanish_client_copy(delivered_response)
    assert delivered_footer == ""


def test_hmwa_content_policy_error_reply_sanitizes_whatsapp():
    """_hmwa_content_policy_error_reply returns _EXTERNAL_CLIENT_FAILURE_COPY on WhatsApp without provider details."""
    runner = object.__new__(GatewayRunner)
    runner._session_state = lambda key: SimpleNamespace(
        turn=SimpleNamespace(agent=SimpleNamespace(provider="openai-codex")),
    )
    wa_source = SessionSource(platform=Platform.WHATSAPP, chat_id="+573001112233", user_id="u1")
    prepared = runner._PreparedTurn([], None, None, None, None, None)
    captured = {}
    token = execution_result.set(captured)
    try:
        with patch.object(GatewayRunner, "async_session_store", property(lambda _self: SimpleNamespace())):
            reply = asyncio.run(
                runner._hmwa_content_policy_error_reply(
                    RuntimeError("content_filter triggered by OpenAI"),
                    MessageEvent(text="hola", source=wa_source),
                    wa_source,
                    None,
                    "sess-key",
                    prepared,
                )
            )
    finally:
        execution_result.reset(token)

    _assert_clean_spanish_client_copy(reply)
    assert captured.get("result", {}).get("failure_reason") == "content_policy_blocked"
