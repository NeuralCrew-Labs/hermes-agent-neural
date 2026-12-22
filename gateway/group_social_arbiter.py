"""Native gateway social arbiter for group chats (WhatsApp-first, channel-agnostic contract).

Sits at gateway ingress (after authorization and burst collection, before turn claim /
Pre-Lector Cognitivo). Keeps a bounded short-term passive ring-buffer per ``chat_id`` and
uses the lightweight ``group_social_arbiter`` auxiliary task (zero closed keyword tables)
to decide whether a group message/burst warrants:
- ``OBSERVE_ONLY``: record in ring-buffer only (0 main LLM tokens, 0 progress bubbles)
- ``RESPOND``: inject sanitized ``<group_recent_context>`` into the user turn and continue
- ``ESCALATE_DM``: stay silent in the group and send a deduped private alert to admins
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from gateway.progress_narrator import sanitize_context_snippet
from gateway.whatsapp_intake_arbiter import _extract_json_object

logger = logging.getLogger("gateway.group_social_arbiter")

AUX_TASK = "group_social_arbiter"
DEFAULT_ARBITER_TIMEOUT_S = 7.0
VALID_ACTIONS = frozenset({"OBSERVE_ONLY", "RESPOND", "ESCALATE_DM"})
DEFAULT_RING_MAX_MESSAGES = 20
DEFAULT_RING_TTL_SECONDS = 1800
DEFAULT_ESCALATION_COOLDOWN_SECONDS = 600
DEFAULT_MAX_BOT_HOPS = 2
DEFAULT_BOT_COOLDOWN_SECONDS = 30.0

_SYSTEM_PROMPT = (
    "Eres el árbitro social de un asistente de IA que participa en grupos de mensajería "
    "(con clientes, equipo interno u otros agentes). Tu trabajo es decidir si el asistente "
    "debe intervenir o guardar silencio leyendo el contexto real del hilo.\n\n"
    "Elige EXACTAMENTE una acción:\n"
    '- "OBSERVE_ONLY": conversación entre personas o clientes que NO va dirigida al asistente, '
    "incluyendo citas documentales donde alguien cita un mensaje/archivo previo del asistente "
    "pero le habla explícitamente a otra persona (p. ej. '@Yulieth' o un compañero).\n"
    '- "RESPOND": el mensaje realmente pide ayuda, pregunta, ordena o menciona directamente '
    "al asistente (o da seguimiento directo a una conversación dirigida al asistente).\n"
    '- "ESCALATE_DM": solo en grupos con clientes — surge una queja crítica, cobro delicado, '
    "incidente o solicitud urgente que NO debe responderse en público delante del cliente y "
    "requiere alerta privada inmediata al equipo administrador.\n\n"
    "Prioriza siempre evitar interrupciones innecesarias en grupos con clientes. "
    "No uses listas rígidas de palabras clave; razona por intención social real.\n"
    "Responde EXCLUSIVAMENTE un objeto JSON válido:\n"
    '{"action": "OBSERVE_ONLY" | "RESPOND" | "ESCALATE_DM", '
    '"confidence": 0.0..1.0, '
    '"reason": "explicación breve", '
    '"posture_note": "breve nota de rol/registro si RESPOND, vacío si no", '
    '"escalation_summary": "resumen 1-2 frases para DM admin si ESCALATE_DM, vacío si no"}'
)

_NON_ACTIONABLE_MEDIA_KINDS = frozenset({"sticker", "reaction", "dice"})
_ROOT_DEFAULTS_LOCK = threading.Lock()
_ROOT_DEFAULTS_CACHE: dict[tuple[str, str], tuple[int, dict[str, Any]]] = {}


def _clean_str_list(raw: Any) -> list[str]:
    if not isinstance(raw, (list, tuple, set)):
        return []
    return [str(item).strip() for item in raw if str(item or "").strip()]


def _clean_policy_map(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    return {
        str(k).strip(): str(v).strip().lower()
        for k, v in raw.items()
        if str(k or "").strip() and str(v or "").strip()
    }


def clear_root_defaults_cache() -> None:
    """Clear the cached root WhatsApp group defaults (for tests)."""
    with _ROOT_DEFAULTS_LOCK:
        _ROOT_DEFAULTS_CACHE.clear()


def load_root_platform_group_defaults(
    platform_key: str = "whatsapp",
    root_home: Optional[Path] = None,
) -> dict[str, Any]:
    """Load and mtime-cache ``platforms.<platform_key>.extra`` group arbiter defaults from root ``config.yaml``."""
    plat = str(platform_key or "whatsapp").strip().lower()
    try:
        from hermes_constants import get_default_hermes_root

        root = Path(root_home) if root_home is not None else get_default_hermes_root()
        cfg_path = root / "config.yaml"
        stat = cfg_path.stat()
    except OSError:
        return {}

    cache_key = (str(cfg_path), plat)
    mtime_ns = stat.st_mtime_ns
    with _ROOT_DEFAULTS_LOCK:
        cached = _ROOT_DEFAULTS_CACHE.get(cache_key)
        if cached is not None and cached[0] == mtime_ns:
            return dict(cached[1])

    try:
        from utils import fast_safe_load

        data = fast_safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        top_plat = data.get(plat)
        if not isinstance(top_plat, dict):
            top_plat = {}
        plat_extra = (
            (data.get("platforms") or {}).get(plat) or {}
        ).get("extra") or {}
        if not isinstance(plat_extra, dict):
            plat_extra = {}
        merged_extra = {**top_plat, **plat_extra}
        defaults: dict[str, Any] = {
            "group_social_arbiter": merged_extra.get("group_social_arbiter"),
            "group_admin_ids": _clean_str_list(merged_extra.get("group_admin_ids")),
            "group_escalation_targets": _clean_str_list(merged_extra.get("group_escalation_targets")),
            "group_policies": _clean_policy_map(merged_extra.get("group_policies")),
        }
    except Exception as exc:  # health: allow BLE001 -- fail soft on unreadable/invalid root config
        logger.debug("load_root_platform_group_defaults(%s) skipped for %s: %s", plat, cfg_path, exc)
        return {}

    with _ROOT_DEFAULTS_LOCK:
        _ROOT_DEFAULTS_CACHE[cache_key] = (mtime_ns, defaults)
    return dict(defaults)


def load_root_whatsapp_group_defaults(
    root_home: Optional[Path] = None,
    *,
    platform_key: str = "whatsapp",
) -> dict[str, Any]:
    """Backward-compatible alias for :func:`load_root_platform_group_defaults`."""
    return load_root_platform_group_defaults(platform_key, root_home)


def resolve_group_arbiter_settings(
    extra: Optional[dict[str, Any]],
    *,
    root_home: Optional[Path] = None,
    platform_key: str = "whatsapp",
    default: bool = True,
) -> dict[str, Any]:
    """Merge per-profile platform ``extra`` over inherited root ``config.yaml`` defaults."""
    local = extra if isinstance(extra, dict) else {}
    root = load_root_whatsapp_group_defaults(root_home, platform_key=platform_key)
    admin_ids = _clean_str_list(local.get("group_admin_ids")) or list(root.get("group_admin_ids") or ())
    escalation_targets = (
        _clean_str_list(local.get("group_escalation_targets"))
        or list(root.get("group_escalation_targets") or ())
    )
    root_policies = _clean_policy_map(root.get("group_policies"))
    local_policies = _clean_policy_map(local.get("group_policies"))
    merged_policies = {**root_policies, **local_policies}
    if "group_social_arbiter" in local and local["group_social_arbiter"] is not None:
        enabled = local["group_social_arbiter"]
    elif root.get("group_social_arbiter") is not None:
        enabled = root["group_social_arbiter"]
    else:
        enabled = default
    return {
        "group_social_arbiter": enabled,
        "group_admin_ids": admin_ids,
        "group_escalation_targets": escalation_targets,
        "group_policies": merged_policies,
    }


_TRUTHY_FLAGS = frozenset({"true", "1", "yes", "on"})


def is_group_social_arbiter_enabled(
    extra: Optional[dict[str, Any]],
    *,
    env_value: Optional[str] = None,
    root_home: Optional[Path] = None,
    platform_key: str = "whatsapp",
    default: bool = True,
) -> bool:
    """Single source of truth: explicit ``extra`` -> scoped env -> root config -> ``default``."""
    local = extra if isinstance(extra, dict) else {}
    if local.get("group_social_arbiter") is not None:
        raw = local["group_social_arbiter"]
        return raw.strip().lower() in _TRUTHY_FLAGS if isinstance(raw, str) else bool(raw)
    if env_value is not None and str(env_value).strip() != "":
        return str(env_value).strip().lower() in _TRUTHY_FLAGS
    try:
        root_raw = load_root_whatsapp_group_defaults(root_home, platform_key=platform_key).get("group_social_arbiter")
        if root_raw is not None:
            return root_raw.strip().lower() in _TRUTHY_FLAGS if isinstance(root_raw, str) else bool(root_raw)
    except Exception:  # health: allow BLE001 -- fall back to caller default
        pass
    return bool(default)


@dataclass(frozen=True)
class GroupSocialVerdict:
    action: str
    confidence: float = 0.0
    reason: str = ""
    posture_note: str = ""
    escalation_summary: str = ""
    used_fallback: bool = False


class GroupRingBuffer:
    """Thread-safe bounded passive memory per group ``chat_id`` with optional atomic disk persistence."""

    def __init__(
        self,
        *,
        max_messages: int = DEFAULT_RING_MAX_MESSAGES,
        ttl_seconds: float = DEFAULT_RING_TTL_SECONDS,
        state_path: Optional[Path] = None,
        escalation_cooldown_seconds: float = DEFAULT_ESCALATION_COOLDOWN_SECONDS,
        max_bot_hops: int = DEFAULT_MAX_BOT_HOPS,
        bot_cooldown_seconds: float = DEFAULT_BOT_COOLDOWN_SECONDS,
    ) -> None:
        self._max_messages = max(1, int(max_messages))
        self._ttl_seconds = float(ttl_seconds)
        self._state_path = Path(state_path) if state_path is not None else None
        self._escalation_cooldown_seconds = float(escalation_cooldown_seconds)
        self._max_bot_hops = max(0, int(max_bot_hops))
        self._bot_cooldown_seconds = float(bot_cooldown_seconds)
        self._lock = threading.Lock()
        self._buffers: dict[str, deque[dict[str, Any]]] = {}
        self._bot_hops: dict[str, tuple[int, float]] = {}
        self._escalations: dict[tuple[str, str], float] = {}
        if self._state_path is not None:
            self._load()

    def _load(self) -> None:
        if self._state_path is None or not self._state_path.exists():
            return
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            now = time.time()
            for chat_id, entries in raw.items():
                if not isinstance(entries, list):
                    continue
                fresh = [
                    e for e in entries
                    if isinstance(e, dict) and (now - float(e.get("timestamp") or 0.0)) <= self._ttl_seconds
                ]
                if fresh:
                    self._buffers[str(chat_id)] = deque(fresh[-self._max_messages :], maxlen=self._max_messages)
        except Exception as exc:  # health: allow BLE001 -- ring-buffer is short-term memory; fail open cleanly
            logger.debug("GroupRingBuffer load skipped: %s", exc)

    def _persist_snapshot_locked(self) -> Optional[dict[str, list[dict[str, Any]]]]:
        if self._state_path is None:
            return None
        return {cid: list(dq) for cid, dq in self._buffers.items() if dq}

    def _write_snapshot(self, snapshot: Optional[dict[str, list[dict[str, Any]]]]) -> None:
        if snapshot is None or self._state_path is None:
            return
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix="grb-", suffix=".json", dir=str(self._state_path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(snapshot, fh, ensure_ascii=False)
                os.chmod(tmp, 0o600)
                os.replace(tmp, self._state_path)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        except Exception as exc:  # health: allow BLE001 -- persistence is best-effort
            logger.debug("GroupRingBuffer persist skipped: %s", exc)

    def _prune_locked(self, chat_id: str, now: float) -> deque[dict[str, Any]]:
        dq = self._buffers.get(chat_id)
        if dq is None:
            dq = deque(maxlen=self._max_messages)
            self._buffers[chat_id] = dq
            return dq
        while dq and (now - float(dq[0].get("timestamp") or 0.0)) > self._ttl_seconds:
            dq.popleft()
        return dq

    def record(self, chat_id: str, entry: dict[str, Any]) -> None:
        now = float(entry.get("timestamp") or time.time())
        clean = {
            "timestamp": now,
            "sender_id": str(entry.get("sender_id") or ""),
            "sender_name": sanitize_context_snippet(entry.get("sender_name") or "", max_len=60),
            "sender_role": str(entry.get("sender_role") or "member"),
            "text": sanitize_context_snippet(entry.get("text") or "", max_len=320),
            "media_types": [str(m) for m in (entry.get("media_types") or ())[:3]],
            "reply_to_author_id": str(entry.get("reply_to_author_id") or ""),
            "reply_to_is_bot": bool(entry.get("reply_to_is_bot")),
            "mentioned_other_users": bool(entry.get("mentioned_other_users")),
            "verdict": str(entry.get("verdict") or ""),
        }
        with self._lock:
            dq = self._prune_locked(str(chat_id), now)
            dq.append(clean)
            snapshot = self._persist_snapshot_locked()
        self._write_snapshot(snapshot)

    def recent(self, chat_id: str, *, limit: int = 15) -> list[dict[str, Any]]:
        now = time.time()
        with self._lock:
            dq = self._prune_locked(str(chat_id), now)
            items = list(dq)
        return items[-max(1, int(limit)) :]

    def check_and_note_bot_hop(self, chat_id: str, *, is_bot: bool) -> bool:
        """Return False if this bot-authored message exceeds anti-loop hop/cooldown caps."""
        now = time.monotonic()
        cid = str(chat_id)
        with self._lock:
            if not is_bot:
                self._bot_hops[cid] = (0, now)
                return True
            hops, last_ts = self._bot_hops.get(cid, (0, 0.0))
            if (now - last_ts) > self._bot_cooldown_seconds:
                hops = 0
            hops += 1
            self._bot_hops[cid] = (hops, now)
            return hops <= self._max_bot_hops

    def should_escalate(self, chat_id: str, sender_id: str) -> bool:
        """Dedupe private DM escalations per ``(chat_id, sender_id)`` inside the cooldown window."""
        now = time.monotonic()
        key = (str(chat_id), str(sender_id or "unknown"))
        with self._lock:
            last = self._escalations.get(key)
            if last is not None and (now - last) < self._escalation_cooldown_seconds:
                return False
            self._escalations[key] = now
            return True


def _bare_id(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    if not text:
        return ""
    return text.split(":", 1)[0].split("@", 1)[0]


def classify_sender_role(
    sender_id: Optional[str],
    *,
    is_bot: bool = False,
    admin_ids: Any = (),
    bot_ids: Any = (),
    bridge_home: Any = None,
) -> str:
    """Classify a group sender as ``bot``, ``admin``, or ``member`` across LID/phone variants."""
    if is_bot:
        return "bot"
    if not sender_id:
        return "member"
    raw_sender = str(sender_id).strip()
    sender_aliases = {raw_sender.lower(), _bare_id(raw_sender)}
    try:
        from gateway.whatsapp_identity import expand_whatsapp_aliases
        for alias in expand_whatsapp_aliases(raw_sender, bridge_home):
            sender_aliases.add(str(alias).lower())
            sender_aliases.add(_bare_id(alias))
    except Exception:  # health: allow BLE001 -- alias expansion is best-effort
        pass
    sender_aliases.discard("")

    def _matches(candidates: Any) -> bool:
        for cand in candidates or ():
            c_str = str(cand or "").strip()
            if not c_str:
                continue
            if c_str.lower() in sender_aliases or _bare_id(c_str) in sender_aliases:
                return True
        return False

    if _matches(bot_ids):
        return "bot"
    if _matches(admin_ids):
        return "admin"
    return "member"


def _has_literal_bot_invocation(signals: dict[str, Any]) -> bool:
    return bool(
        signals.get("bot_mentioned")
        or signals.get("mention_pattern_matched")
        or signals.get("spoken_mention")
    )


def is_non_actionable_media_only(
    text: str,
    media_types: list[str],
    signals: dict[str, Any],
    *,
    message_type: Any = None,
) -> bool:
    """True when a group event is sticker/reaction/empty with zero bot invocation."""
    if _has_literal_bot_invocation(signals) or signals.get("reply_to_is_own_message"):
        return False
    msg_type_str = str(getattr(message_type, "value", message_type or "")).strip().lower()
    if msg_type_str in _NON_ACTIONABLE_MEDIA_KINDS:
        return True
    if (text or "").strip():
        return False
    if not media_types:
        return True
    normalized = {str(m).strip().lower() for m in media_types if m}
    return bool(normalized) and normalized.issubset(_NON_ACTIONABLE_MEDIA_KINDS)


def fail_closed_verdict(
    signals: dict[str, Any],
    *,
    sender_role: str = "member",
    group_profile: str = "client",
) -> GroupSocialVerdict:
    """Fail-closed fallback: respond on explicit literal bot invocation or unredirected admin direct reply."""
    if _has_literal_bot_invocation(signals):
        return GroupSocialVerdict(
            action="RESPOND",
            confidence=0.6,
            reason=f"fail_closed_literal_mention_{group_profile}_{sender_role}",
            used_fallback=True,
        )
    if sender_role == "admin" and signals.get("reply_to_is_own_message"):
        bot_ids = {str(b).lower() for b in (signals.get("bot_ids") or ()) if b}
        bot_bares = {_bare_id(b) for b in bot_ids if _bare_id(b)}
        mentioned_ids = [str(m) for m in (signals.get("mentioned_ids") or ()) if m]
        other_mentions = [
            m for m in mentioned_ids
            if m.lower() not in bot_ids and _bare_id(m) not in bot_bares
        ]
        if not other_mentions:
            return GroupSocialVerdict(
                action="RESPOND",
                confidence=0.6,
                reason=f"fail_closed_admin_direct_reply_{group_profile}",
                used_fallback=True,
            )
    return GroupSocialVerdict(
        action="OBSERVE_ONLY",
        confidence=0.0,
        reason="fail_closed_observe",
        used_fallback=True,
    )


def _format_recent_lines(recent_context: list[dict[str, Any]], *, max_lines: int = 12) -> str:
    lines: list[str] = []
    for item in recent_context[-max_lines:]:
        role = str(item.get("sender_role") or "member")
        name = sanitize_context_snippet(item.get("sender_name") or item.get("sender_id") or "participante", max_len=50)
        text = sanitize_context_snippet(item.get("text") or "", max_len=240)
        media = item.get("media_types") or []
        if not text and media:
            text = f"(adjunto: {', '.join(str(m) for m in media[:3])})"
        if not text:
            continue
        tags: list[str] = []
        if role == "admin":
            tags.append("admin")
        elif role == "bot":
            tags.append("bot")
        if item.get("reply_to_is_bot"):
            tags.append("cita al bot")
        tag_str = f" ({', '.join(tags)})" if tags else ""
        lines.append(f"- {name}{tag_str}: {text}")
    return "\n".join(lines)


def _build_user_prompt(
    *,
    chat_name: str,
    group_profile: str,
    sender_name: str,
    sender_role: str,
    text: str,
    batch_items: list[dict[str, Any]],
    signals: dict[str, Any],
    recent_context: list[dict[str, Any]],
) -> str:
    bot_ids = {str(b).lower() for b in (signals.get("bot_ids") or ()) if b}
    bot_bares = {_bare_id(b) for b in bot_ids if _bare_id(b)}
    mentioned_ids = [str(m) for m in (signals.get("mentioned_ids") or ()) if m]
    other_mentions = [
        m for m in mentioned_ids
        if m.lower() not in bot_ids and _bare_id(m) not in bot_bares
    ]
    parts = [
        f"Grupo: {sanitize_context_snippet(chat_name or 'grupo', max_len=80)} (perfil={group_profile})",
        f"Remitente: {sanitize_context_snippet(sender_name or 'desconocido', max_len=60)} (rol={sender_role})",
        (
            "Señales nativas: "
            f"bot_mencionado={bool(signals.get('bot_mentioned'))}, "
            f"patron_mencion={bool(signals.get('mention_pattern_matched'))}, "
            f"mencion_en_voz={bool(signals.get('spoken_mention'))}, "
            f"cita_mensaje_del_bot={bool(signals.get('reply_to_is_own_message'))}, "
            f"menciona_a_otra_persona={bool(other_mentions)}"
        ),
    ]
    if other_mentions:
        parts.append("Otras personas mencionadas (IDs): " + ", ".join(other_mentions[:5]))
    if signals.get("quoted_text"):
        parts.append(f"Texto citado: {sanitize_context_snippet(signals['quoted_text'], max_len=240)}")
    recent_block = _format_recent_lines(recent_context, max_lines=10)
    if recent_block:
        parts.append("Hilo reciente del grupo:\n" + recent_block)
    if len(batch_items) >= 2:
        burst_lines = [
            f"{i}. {sanitize_context_snippet(it.get('text') or '', max_len=240)}"
            for i, it in enumerate(batch_items, start=1)
        ]
        parts.append("Ráfaga actual a evaluar:\n" + "\n".join(burst_lines))
    else:
        parts.append(f"Mensaje actual a evaluar:\n{sanitize_context_snippet(text, max_len=600)}")
    return "\n\n".join(parts)


def _call_group_arbiter_sync(
    *,
    user_prompt: str,
    signals: dict[str, Any],
    sender_role: str,
    group_profile: str,
    timeout_s: float,
) -> GroupSocialVerdict:
    try:
        from agent.auxiliary_client import call_llm

        resp = call_llm(
            task=AUX_TASK,
            messages=[
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            max_tokens=180,
            temperature=0.0,
            timeout=timeout_s,
        )
        choices = getattr(resp, "choices", None) or ()
        content = getattr(getattr(choices[0], "message", None), "content", None) if choices else None
        data = _extract_json_object(content)
        if not data:
            return fail_closed_verdict(signals, sender_role=sender_role, group_profile=group_profile)
        action = str(data.get("action") or "").strip().upper()
        if action not in VALID_ACTIONS:
            return fail_closed_verdict(signals, sender_role=sender_role, group_profile=group_profile)
        try:
            confidence = max(0.0, min(1.0, float(data.get("confidence", 0.0))))
        except (TypeError, ValueError):
            confidence = 0.0
        return GroupSocialVerdict(
            action=action,
            confidence=confidence,
            reason=sanitize_context_snippet(data.get("reason") or "", max_len=140),
            posture_note=sanitize_context_snippet(data.get("posture_note") or "", max_len=160),
            escalation_summary=sanitize_context_snippet(data.get("escalation_summary") or "", max_len=240),
            used_fallback=False,
        )
    except Exception as exc:  # health: allow BLE001 -- fail-closed prevents unwanted client-group replies
        logger.debug("group_social_arbiter fallback used: %s", exc)
        return fail_closed_verdict(signals, sender_role=sender_role, group_profile=group_profile)


async def arbitrate_group_message(
    *,
    chat_id: str,
    chat_name: str = "",
    group_profile: str = "client",
    sender_id: str = "",
    sender_name: str = "",
    sender_role: str = "member",
    text: str = "",
    batch_items: Optional[list[dict[str, Any]]] = None,
    signals: Optional[dict[str, Any]] = None,
    recent_context: Optional[list[dict[str, Any]]] = None,
    timeout_s: Optional[float] = None,
) -> GroupSocialVerdict:
    """Decide whether a group message/burst should be OBSERVE_ONLY, RESPOND, or ESCALATE_DM."""
    sig = dict(signals or {})
    items = list(batch_items or ())
    effective_timeout = float(timeout_s if timeout_s is not None else DEFAULT_ARBITER_TIMEOUT_S)
    user_prompt = _build_user_prompt(
        chat_name=chat_name,
        group_profile=group_profile,
        sender_name=sender_name,
        sender_role=sender_role,
        text=text,
        batch_items=items,
        signals=sig,
        recent_context=list(recent_context or ()),
    )
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(
                _call_group_arbiter_sync,
                user_prompt=user_prompt,
                signals=sig,
                sender_role=sender_role,
                group_profile=group_profile,
                timeout_s=effective_timeout,
            ),
            timeout=effective_timeout + 5.0,
        )
    except Exception as exc:  # health: allow BLE001 -- fail-closed on timeout/thread error
        logger.debug("group_social_arbiter async fallback used for %s: %s", chat_id, exc)
        return fail_closed_verdict(sig, sender_role=sender_role, group_profile=group_profile)


def format_group_respond_text(
    recent_context: list[dict[str, Any]],
    posture_note: str,
    original_text: str,
) -> str:
    """Prepend sanitized recent group context to the user turn without mutating cached system prompts."""
    lines = _format_recent_lines(recent_context, max_lines=12)
    parts: list[str] = []
    if lines:
        parts.append(f"<group_recent_context>\n{lines}\n</group_recent_context>")
    if posture_note:
        parts.append(f"[Postura sugerida: {posture_note}]")
    if not parts:
        return original_text
    parts.append(original_text)
    return "\n\n".join(parts)
