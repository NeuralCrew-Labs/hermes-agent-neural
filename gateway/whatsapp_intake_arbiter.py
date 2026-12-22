"""Intelligent WhatsApp burst classifier and mid-execution (busy) intake arbiter.

Runs on the lightweight ``whatsapp_intake_arbiter`` auxiliary task with strict JSON
validation and zero closed keyword tables. All failures/timeouts degrade safely:
- idle burst analysis falls back to ``COMPOSITE_TASK`` (no dropped content)
- busy arbitration falls back to ``QUEUE`` (no lost follow-ups)
- parallel quick-reply generation returns ``None`` so callers degrade to ``QUEUE``
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Optional

from gateway.progress_narrator import sanitize_context_snippet

logger = logging.getLogger("gateway.whatsapp_intake_arbiter")

DEFAULT_ARBITER_TIMEOUT_S = 5.0
AUX_TASK = "whatsapp_intake_arbiter"
VALID_IDLE_KINDS = frozenset({"COMPOSITE_TASK", "INDEPENDENT_TASKS"})
VALID_BUSY_ACTIONS = frozenset({"STEER", "QUICK_REPLY", "QUEUE", "ABSORB"})

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)
_SECRET_LEAK_RE = re.compile(r"\b(?:sk-[a-zA-Z0-9_-]{8,}|ghp_[a-zA-Z0-9]{8,}|Bearer\s+\S+)\b")
_PATH_LEAK_RE = re.compile(r"/(?:opt|root|home|etc|var|tmp)/\S*", re.IGNORECASE)

_IDLE_SYSTEM_PROMPT = (
    "Eres el árbitro de entrada de WhatsApp de un asistente inteligente. "
    "Recibes una ráfaga de mensajes consecutivos enviados en pocos segundos (con remitente, "
    "texto, adjuntos y posible cita). Determina si todos los mensajes forman UNA sola tarea "
    "compuesta (COMPOSITE_TASK) o si contienen DOS O MÁS solicitudes independientes "
    "(INDEPENDENT_TASKS) que conviene responder de forma ordenada y diferenciada sin mezclarlas.\n"
    "Responde EXCLUSIVAMENTE un objeto JSON válido con esta forma:\n"
    '{"kind": "COMPOSITE_TASK" | "INDEPENDENT_TASKS", "groups": [[1, 2], ...], "rationale": "breve nota"}\n'
    "Los índices en groups son base-1 y deben cubrir cada mensaje exactamente una vez."
)

_BUSY_SYSTEM_PROMPT = (
    "Eres el árbitro de mensajes en ejecución de WhatsApp de un asistente inteligente. "
    "Mientras el asistente ejecuta una tarea activa, llega un mensaje o micro-ráfaga entrante. "
    "Evalúa el contexto de la tarea activa y TODOS los mensajes del lote (respetando remitentes "
    "en grupos) para elegir EXACTAMENTE UNA acción:\n"
    '- "STEER": el mensaje modifica, corrige, precisa, recorta, amplía o cancela parcialmente '
    "la tarea activa y debe inyectarse EN VUELO antes de entregar el resultado.\n"
    '- "QUICK_REPLY": es una pregunta puntual, aclaración o duda de estado respondible en paralelo '
    "con contexto actual sin interrumpir ni hacer esperar a la tarea pesada.\n"
    '- "QUEUE": introduce una nueva tarea independiente que exige ejecución completa al terminar la actual.\n'
    '- "ABSORB": es únicamente un acuse fático o cierre de cortesía que no requiere interrupción ni respuesta.\n'
    "No uses reglas rígidas por palabras sueltas; razona por intención real y contexto.\n"
    "Responde EXCLUSIVAMENTE un objeto JSON válido con esta forma:\n"
    '{"action": "STEER" | "QUICK_REPLY" | "QUEUE" | "ABSORB", "confidence": 0.0..1.0, "reason": "breve nota"}'
)

_QUICK_REPLY_SYSTEM_PROMPT = (
    "Eres el canal de respuesta rápida en paralelo de un asistente en WhatsApp. "
    "El asistente sigue ejecutando una tarea más larga en segundo plano; tú respondes en "
    "español neutro, claro, cálido y conciso (1 a 3 frases, máximo 450 caracteres) la pregunta "
    "o aclaración puntual usando SOLO el contexto proporcionado. "
    "Si no tienes certeza suficiente para responder con precisión, devuelve exactamente: NEED_QUEUE. "
    "PROHIBIDO revelar rutas del sistema, código, claves, tokens o detalles internos."
)


@dataclass(frozen=True)
class IdleBatchVerdict:
    kind: str
    groups: tuple[tuple[int, ...], ...]
    rationale: str = ""
    used_fallback: bool = False


@dataclass(frozen=True)
class BusyArbiterVerdict:
    action: str
    confidence: float = 0.0
    reason: str = ""
    used_fallback: bool = False


def _extract_json_object(raw: Any) -> Optional[dict[str, Any]]:
    """Parse the first JSON object from model output, tolerating optional markdown fences."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    fence = _FENCE_RE.search(text)
    if fence:
        text = fence.group(1).strip()
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        parsed = json.loads(text[start : end + 1])
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


def _format_batch_items_for_prompt(batch_items: list[dict[str, Any]], *, chat_type: str) -> str:
    lines: list[str] = []
    for idx, item in enumerate(batch_items, start=1):
        sender = sanitize_context_snippet(item.get("sender_name") or item.get("sender_id") or "", max_len=60)
        text = sanitize_context_snippet(item.get("text") or "", max_len=400)
        media = item.get("media_types") or []
        reply_to = item.get("reply_to_id")
        parts: list[str] = [f"{idx}."]
        if chat_type == "group" and sender:
            parts.append(f"[{sender}]")
        if text:
            parts.append(text)
        if media:
            parts.append(f"(adjunto: {', '.join(str(m) for m in media[:3])})")
        if reply_to:
            parts.append("(responde a un mensaje previo)")
        lines.append(" ".join(parts))
    return "\n".join(lines)


def _format_active_context(active_context: dict[str, Any]) -> str:
    intent = sanitize_context_snippet(active_context.get("user_intent") or "", max_len=300)
    step = sanitize_context_snippet(active_context.get("current_step") or "", max_len=160)
    recent = [
        sanitize_context_snippet(s, max_len=100)
        for s in (active_context.get("recent_steps") or ())[-4:]
        if s
    ]
    elapsed_s = max(0, int(active_context.get("elapsed_s") or 0))
    lines = [
        f"Tarea activa: {intent or 'en curso (sin resumen aún)'}",
        f"Tiempo transcurrido: {elapsed_s}s",
    ]
    if step:
        lines.append(f"Paso actual: {step}")
    if recent:
        lines.append("Pasos recientes: " + " -> ".join(recent))
    return "\n".join(lines)


def _normalize_groups(raw_groups: Any, count: int) -> tuple[tuple[int, ...], ...]:
    """Validate base-1 index groups covering ``1..count``; collapse to single group on invalid shape."""
    default = (tuple(range(1, count + 1)),)
    if not isinstance(raw_groups, list) or not raw_groups:
        return default
    seen: set[int] = set()
    normalized: list[tuple[int, ...]] = []
    for grp in raw_groups:
        if not isinstance(grp, list) or not grp:
            return default
        clean: list[int] = []
        for idx in grp:
            if isinstance(idx, bool) or not isinstance(idx, int) or idx < 1 or idx > count or idx in seen:
                return default
            seen.add(idx)
            clean.append(idx)
        normalized.append(tuple(sorted(clean)))
    if len(seen) != count:
        return default
    return tuple(normalized)


def _call_arbiter_sync(
    *,
    system_prompt: str,
    user_prompt: str,
    max_tokens: int,
    temperature: float,
    timeout_s: float,
) -> Optional[str]:
    from agent.auxiliary_client import call_llm

    resp = call_llm(
        task=AUX_TASK,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        max_tokens=max_tokens,
        temperature=temperature,
        timeout=timeout_s,
    )
    choices = getattr(resp, "choices", None) or ()
    content = getattr(getattr(choices[0], "message", None), "content", None) if choices else None
    return content if isinstance(content, str) else None


def _analyze_idle_batch_sync(
    batch_items: list[dict[str, Any]],
    *,
    chat_type: str,
    timeout_s: float,
) -> IdleBatchVerdict:
    default_groups = (tuple(range(1, len(batch_items) + 1)),)
    user_prompt = (
        f"Tipo de chat: {chat_type}\n"
        f"Mensajes recibidos ({len(batch_items)}):\n"
        f"{_format_batch_items_for_prompt(batch_items, chat_type=chat_type)}"
    )
    try:
        raw = _call_arbiter_sync(
            system_prompt=_IDLE_SYSTEM_PROMPT,
            user_prompt=user_prompt,
            max_tokens=160,
            temperature=0.0,
            timeout_s=timeout_s,
        )
        data = _extract_json_object(raw)
        if not data:
            return IdleBatchVerdict(kind="COMPOSITE_TASK", groups=default_groups, used_fallback=True)
        kind = str(data.get("kind") or "").strip().upper()
        if kind not in VALID_IDLE_KINDS:
            return IdleBatchVerdict(kind="COMPOSITE_TASK", groups=default_groups, used_fallback=True)
        groups = _normalize_groups(data.get("groups"), len(batch_items))
        if kind == "INDEPENDENT_TASKS" and len(groups) < 2:
            kind = "COMPOSITE_TASK"
        rationale = sanitize_context_snippet(data.get("rationale") or "", max_len=160)
        return IdleBatchVerdict(kind=kind, groups=groups, rationale=rationale, used_fallback=False)
    except Exception as exc:  # health: allow BLE001 -- fail-safe to COMPOSITE_TASK so no burst content is dropped
        logger.debug("analyze_idle_batch fallback used: %s", exc)
        return IdleBatchVerdict(kind="COMPOSITE_TASK", groups=default_groups, used_fallback=True)


async def analyze_idle_batch(
    batch_items: list[dict[str, Any]],
    *,
    chat_type: str = "dm",
    timeout_s: Optional[float] = None,
) -> IdleBatchVerdict:
    """Classify a WhatsApp idle burst as one composite task or multiple independent requests."""
    if len(batch_items) < 2:
        return IdleBatchVerdict(kind="COMPOSITE_TASK", groups=((1,),) if batch_items else (), used_fallback=False)
    effective_timeout = float(timeout_s if timeout_s is not None else DEFAULT_ARBITER_TIMEOUT_S)
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_analyze_idle_batch_sync, batch_items, chat_type=chat_type, timeout_s=effective_timeout),
            timeout=effective_timeout + 0.5,
        )
    except Exception as exc:  # health: allow BLE001 -- fail-safe to COMPOSITE_TASK on timeout/thread error
        logger.debug("analyze_idle_batch async fallback used: %s", exc)
        return IdleBatchVerdict(
            kind="COMPOSITE_TASK",
            groups=(tuple(range(1, len(batch_items) + 1)),),
            used_fallback=True,
        )


def format_idle_batch_annotation(
    batch_items: list[dict[str, Any]],
    verdict: IdleBatchVerdict,
    raw_text: str,
    *,
    chat_type: str = "dm",
) -> str:
    """Wrap independent idle burst requests clearly in the user turn without mutating system prompts."""
    if verdict.kind != "INDEPENDENT_TASKS" or len(verdict.groups) < 2 or not batch_items:
        return raw_text
    sections: list[str] = [
        f"[Ráfaga con {len(verdict.groups)} solicitudes independientes — atiende cada una en orden sin mezclarlas:]"
    ]
    for group_idx, idxs in enumerate(verdict.groups, start=1):
        lines: list[str] = []
        for idx in idxs:
            if idx < 1 or idx > len(batch_items):
                continue
            item = batch_items[idx - 1]
            sender = str(item.get("sender_name") or item.get("sender_id") or "").strip()
            text = str(item.get("text") or "").strip()
            if not text:
                media = item.get("media_types") or []
                text = f"(adjunto: {', '.join(str(m) for m in media)})" if media else "(sin texto)"
            prefix = f"[{sender}] " if (chat_type == "group" and sender) else ""
            lines.append(f"{prefix}{text}")
        if lines:
            sections.append(f"Solicitud {group_idx}: " + " / ".join(lines))
    return "\n".join(sections)


def _arbitrate_busy_batch_sync(
    *,
    active_context: dict[str, Any],
    batch_items: list[dict[str, Any]],
    chat_type: str,
    timeout_s: float,
) -> BusyArbiterVerdict:
    user_prompt = (
        f"Tipo de chat: {chat_type}\n"
        f"{_format_active_context(active_context)}\n\n"
        f"Lote entrante ({len(batch_items)} mensaje(s)):\n"
        f"{_format_batch_items_for_prompt(batch_items, chat_type=chat_type)}"
    )
    try:
        raw = _call_arbiter_sync(
            system_prompt=_BUSY_SYSTEM_PROMPT,
            user_prompt=user_prompt,
            max_tokens=120,
            temperature=0.0,
            timeout_s=timeout_s,
        )
        data = _extract_json_object(raw)
        if not data:
            return BusyArbiterVerdict(action="QUEUE", reason="invalid_json", used_fallback=True)
        action = str(data.get("action") or "").strip().upper()
        if action not in VALID_BUSY_ACTIONS:
            return BusyArbiterVerdict(action="QUEUE", reason="invalid_action", used_fallback=True)
        try:
            confidence = max(0.0, min(1.0, float(data.get("confidence", 0.0))))
        except (TypeError, ValueError):
            confidence = 0.0
        reason = sanitize_context_snippet(data.get("reason") or "", max_len=140)
        return BusyArbiterVerdict(action=action, confidence=confidence, reason=reason, used_fallback=False)
    except Exception as exc:  # health: allow BLE001 -- fail-safe to QUEUE so no user message is lost
        logger.debug("arbitrate_busy_batch fallback used: %s", exc)
        return BusyArbiterVerdict(action="QUEUE", reason="fallback_error", used_fallback=True)


async def arbitrate_busy_batch(
    *,
    active_context: dict[str, Any],
    batch_items: list[dict[str, Any]],
    chat_type: str = "dm",
    timeout_s: Optional[float] = None,
) -> BusyArbiterVerdict:
    """Decide whether a mid-execution WhatsApp message/burst should STEER, QUICK_REPLY, QUEUE, or ABSORB."""
    if not batch_items:
        return BusyArbiterVerdict(action="ABSORB", confidence=1.0, reason="empty_batch", used_fallback=False)
    effective_timeout = float(timeout_s if timeout_s is not None else DEFAULT_ARBITER_TIMEOUT_S)
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(
                _arbitrate_busy_batch_sync,
                active_context=active_context,
                batch_items=batch_items,
                chat_type=chat_type,
                timeout_s=effective_timeout,
            ),
            timeout=effective_timeout + 0.5,
        )
    except Exception as exc:  # health: allow BLE001 -- fail-safe to QUEUE on timeout/thread error
        logger.debug("arbitrate_busy_batch async fallback used: %s", exc)
        return BusyArbiterVerdict(action="QUEUE", reason="fallback_timeout", used_fallback=True)


def _sanitize_quick_reply(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or text.upper() == "NEED_QUEUE":
        return None
    if _SECRET_LEAK_RE.search(text) or _PATH_LEAK_RE.search(text):
        return None
    return text[:600].rstrip() if len(text) > 600 else text


def _generate_quick_reply_sync(
    *,
    active_context: dict[str, Any],
    recent_history: list[dict[str, Any]],
    batch_items: list[dict[str, Any]],
    chat_type: str,
    timeout_s: float,
) -> Optional[str]:
    history_lines: list[str] = []
    for msg in recent_history[-6:]:
        role = str(msg.get("role") or "")
        if role not in {"user", "assistant"}:
            continue
        snippet = sanitize_context_snippet(msg.get("content") or "", max_len=240)
        if snippet:
            label = "Usuario" if role == "user" else "Asistente"
            history_lines.append(f"{label}: {snippet}")
    parts = [
        f"Tipo de chat: {chat_type}",
        _format_active_context(active_context),
    ]
    if history_lines:
        parts.append("Historial reciente:\n" + "\n".join(history_lines))
    parts.append("Pregunta/mensaje a responder en paralelo:\n" + _format_batch_items_for_prompt(batch_items, chat_type=chat_type))
    try:
        raw = _call_arbiter_sync(
            system_prompt=_QUICK_REPLY_SYSTEM_PROMPT,
            user_prompt="\n\n".join(parts),
            max_tokens=200,
            temperature=0.3,
            timeout_s=timeout_s,
        )
        return _sanitize_quick_reply(raw)
    except Exception as exc:  # health: allow BLE001 -- caller degrades cleanly to QUEUE
        logger.debug("generate_quick_reply failed: %s", exc)
        return None


async def generate_quick_reply(
    *,
    active_context: dict[str, Any],
    recent_history: list[dict[str, Any]],
    batch_items: list[dict[str, Any]],
    chat_type: str = "dm",
    timeout_s: Optional[float] = None,
) -> Optional[str]:
    """Generate a concise read-only parallel Spanish reply without interrupting the running turn."""
    effective_timeout = float(timeout_s if timeout_s is not None else DEFAULT_ARBITER_TIMEOUT_S)
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(
                _generate_quick_reply_sync,
                active_context=active_context,
                recent_history=recent_history,
                batch_items=batch_items,
                chat_type=chat_type,
                timeout_s=effective_timeout,
            ),
            timeout=effective_timeout + 0.5,
        )
    except Exception as exc:  # health: allow BLE001 -- caller degrades cleanly to QUEUE
        logger.debug("generate_quick_reply async failed: %s", exc)
        return None
