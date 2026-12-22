"""Dynamic Spanish progress narrator and concise clarify record formatting for WhatsApp UX.

Runs on the lightweight ``progress_narrator`` auxiliary task with a tight timeout and strict
leak sanitization. Uses live task context (user intent, current step, recent steps, elapsed
time) instead of closed tool-to-phrase tables; falls back to one minimal Spanish status line
only when the model is unconfigured, slow, unavailable, or returns unsafe output.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Optional

from agent.i18n import t

logger = logging.getLogger("gateway.progress_narrator")

DEFAULT_NARRATOR_TIMEOUT_S = 4.5
DEFAULT_MAX_LINE_LEN = 120
EMERGENCY_FALLBACK_ES = "⏳ Sigo trabajando en tu solicitud..."

_DEFAULT_ES_STRINGS: dict[str, str] = {
    "gateway.progress.continuing_in_new_message": (
        "⏳ Sigo trabajando en esto; apenas termine te envío el resultado en un mensaje nuevo 🙌"
    ),
    "gateway.progress.media_only_caption": "📎 Aquí tienes el archivo:",
    "gateway.progress.silent_closed": "Listo ✅",
    "gateway.progress.clarify_waiting": "💬 Esperando tu respuesta en la pregunta de abajo 👇",
    "gateway.progress.clarify_record": "❓ *Consulta:* {question}\n✅ *Tu respuesta:* {answer}",
    "gateway.progress.clarify_skipped": "❓ *Consulta:* {question}\n⏭️ *Estado:* Omitiste esta pregunta",
    "gateway.progress.clarify_expired": "❓ *Consulta:* {question}\n⏳ *Estado:* Sin respuesta (expiró)",
}

_CODE_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
_SECRET_RE = re.compile(r"\b(?:sk-[a-zA-Z0-9_-]{8,}|ghp_[a-zA-Z0-9]{8,}|Bearer\s+\S+)\b")
_PATH_RE = re.compile(r"/(?:opt|root|home|etc|var|tmp)/\S*", re.IGNORECASE)

_LEAK_PATTERNS = (
    re.compile(r"```"),
    re.compile(r"/(?:opt|root|home|etc|var|tmp)/", re.IGNORECASE),
    _SECRET_RE,
    re.compile(
        r"\b(?:terminal|execute_code|process_manage|read_file|write_file|edit_file|patch|"
        r"search_files|session_search|skill_view|skills_list|skill_manage|web_search|"
        r"web_extract|vision_analyze|delegate_task|browser_\w+)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b(?:api[_\s-]?key|token|traceback|exception|stderr|stdout)\b", re.IGNORECASE),
    re.compile(r"\b[a-zA-Z0-9_/-]+\.(?:py|js|ts|yaml|yml|json|env|sh|db)\b", re.IGNORECASE),
)

_SYSTEM_PROMPT = (
    "Eres el narrador de estado en vivo de un asistente en WhatsApp. "
    "Con base en lo que pidió el usuario y el paso actual, escribe UNA sola línea corta "
    "(máximo 110 caracteres) en español neutro, cálido y coloquial, empezando con exactamente 1 emoji "
    "acorde al paso real. No uses frases genéricas repetidas si tienes contexto específico. "
    "PROHIBIDO mencionar nombres de herramientas, comandos, rutas, nombres de archivo, "
    "código, claves, errores técnicos o comillas."
)

_HANDOVER_SYSTEM_PROMPT = (
    "Eres el narrador de estado en vivo de un asistente en WhatsApp. "
    "La tarea superó el margen de edición de esta burbuja. Escribe UNA sola línea corta "
    "(máximo 110 caracteres) en español neutro, cálido y coloquial con exactamente 1 emoji al inicio, "
    "avisando que sigues avanzando y que apenas termines enviarás el resultado en un mensaje nuevo. "
    "PROHIBIDO mencionar herramientas, comandos, rutas, código, claves, errores técnicos o comillas."
)


def progress_text(key: str, **kwargs: Any) -> str:
    """Resolve *key* via active locale catalog if present, else fall back to built-in Spanish default."""
    rendered = t(key, **kwargs)
    if rendered and rendered != key:
        return rendered
    template = _DEFAULT_ES_STRINGS.get(key, key)
    return template.format(**kwargs) if kwargs else template


def sanitize_context_snippet(text: Any, *, max_len: int = 200) -> str:
    """Strip code blocks, filesystem paths, and secret tokens before sending context to the narrator."""
    if not text:
        return ""
    cleaned = _CODE_FENCE_RE.sub(" ", str(text))
    cleaned = _SECRET_RE.sub("[redacted]", cleaned)
    cleaned = _PATH_RE.sub(" ", cleaned)
    cleaned = " ".join(cleaned.split()).strip()
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 1].rstrip() + "…"


def sanitize_narrator_line(raw: Any, *, fallback: str, max_len: int = DEFAULT_MAX_LINE_LEN) -> str:
    """Validate and clean a model-generated progress line; return *fallback* on any leak or invalid shape."""
    if not isinstance(raw, str):
        return fallback
    line = " ".join(raw.replace("\r", "\n").splitlines()).strip()
    if not line or any(pattern.search(line) for pattern in _LEAK_PATTERNS):
        return fallback
    line = line.strip("\"'`«»").strip()
    if not line or len(line) > max_len:
        return fallback
    return line


def _build_narrator_user_prompt(
    *,
    current_step: str,
    elapsed_s: int,
    user_intent: Optional[str] = None,
    recent_steps: tuple[str, ...] = (),
    update_note: Optional[str] = None,
    previous_line: Optional[str] = None,
) -> str:
    parts: list[str] = []
    if user_intent:
        parts.append(f"Solicitud del usuario: {sanitize_context_snippet(user_intent, max_len=200)}")
    if recent_steps:
        cleaned_recent = [sanitize_context_snippet(s, max_len=80) for s in recent_steps[-4:] if s]
        if cleaned_recent:
            parts.append("Pasos recientes: " + " → ".join(cleaned_recent))
    parts.append(f"Paso actual: {sanitize_context_snippet(current_step, max_len=120) or 'avanzando con la solicitud'}")
    parts.append(f"Tiempo transcurrido: {max(0, int(elapsed_s))}s")
    if update_note:
        parts.append(f"Novedad: {sanitize_context_snippet(update_note, max_len=120)}")
    if previous_line:
        parts.append(f"Línea anterior (varía la redacción si aporta claridad): {previous_line}")
    return "\n".join(parts)


def _call_narrator_sync(
    *,
    system_prompt: str,
    user_prompt: str,
    fallback: str,
    timeout_s: float,
) -> str:
    try:
        from agent.auxiliary_client import call_llm
        resp = call_llm(
            task="progress_narrator",
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            max_tokens=48,
            temperature=0.4,
            timeout=timeout_s,
        )
        choices = getattr(resp, "choices", None) or ()
        content = getattr(getattr(choices[0], "message", None), "content", None) if choices else None
        return sanitize_narrator_line(content, fallback=fallback)
    except Exception as exc:  # health: allow BLE001 -- narrator is best-effort UX; any LLM/network failure falls back to Spanish status text
        logger.debug("progress_narrator fallback used: %s", exc)
        return fallback


def narrate_progress_sync(
    *,
    current_step: str,
    elapsed_s: int,
    fallback: str = EMERGENCY_FALLBACK_ES,
    user_intent: Optional[str] = None,
    recent_steps: tuple[str, ...] = (),
    update_note: Optional[str] = None,
    previous_line: Optional[str] = None,
    timeout_s: float = DEFAULT_NARRATOR_TIMEOUT_S,
) -> str:
    """Generate one short sanitized Spanish progress line synchronously via ``progress_narrator`` aux task."""
    return _call_narrator_sync(
        system_prompt=_SYSTEM_PROMPT,
        user_prompt=_build_narrator_user_prompt(
            current_step=current_step,
            elapsed_s=elapsed_s,
            user_intent=user_intent,
            recent_steps=recent_steps,
            update_note=update_note,
            previous_line=previous_line,
        ),
        fallback=fallback,
        timeout_s=timeout_s,
    )


async def narrate_progress(
    *,
    current_step: str,
    elapsed_s: int,
    fallback: str = EMERGENCY_FALLBACK_ES,
    user_intent: Optional[str] = None,
    recent_steps: tuple[str, ...] = (),
    update_note: Optional[str] = None,
    previous_line: Optional[str] = None,
    timeout_s: float = DEFAULT_NARRATOR_TIMEOUT_S,
) -> str:
    """Non-blocking wrapper around :func:`narrate_progress_sync` bounded by *timeout_s*."""
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(
                narrate_progress_sync,
                current_step=current_step,
                elapsed_s=elapsed_s,
                fallback=fallback,
                user_intent=user_intent,
                recent_steps=recent_steps,
                update_note=update_note,
                previous_line=previous_line,
                timeout_s=timeout_s,
            ),
            timeout=timeout_s + 0.5,
        )
    except Exception as exc:  # health: allow BLE001 -- narrator is best-effort UX; timeout/thread failures fall back to Spanish status text
        logger.debug("progress_narrator async fallback used: %s", exc)
        return fallback


async def narrate_pre_expiry_handover(
    *,
    user_intent: Optional[str] = None,
    current_step: str = "terminando la solicitud",
    elapsed_s: int = 840,
    timeout_s: float = DEFAULT_NARRATOR_TIMEOUT_S,
) -> str:
    """Ask the narrator for a warm handover line before WhatsApp's 15-minute edit window closes."""
    fallback = progress_text("gateway.progress.continuing_in_new_message")
    user_prompt = _build_narrator_user_prompt(
        current_step=current_step,
        elapsed_s=elapsed_s,
        user_intent=user_intent,
        update_note="esta burbuja dejará de actualizarse; el resultado llegará en un mensaje nuevo",
    )
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(
                _call_narrator_sync,
                system_prompt=_HANDOVER_SYSTEM_PROMPT,
                user_prompt=user_prompt,
                fallback=fallback,
                timeout_s=timeout_s,
            ),
            timeout=timeout_s + 0.5,
        )
    except Exception as exc:  # health: allow BLE001 -- pre-expiry handover must never break progress loop
        logger.debug("progress_narrator handover fallback used: %s", exc)
        return fallback


def _compact_one_line(text: Any, max_len: int = 180) -> str:
    cleaned = " ".join(str(text or "").split()).strip()
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 1].rstrip() + "…"


def strip_clarify_skip_hint(question: str) -> str:
    """Drop the trailing plain-text skip instruction from clarify questions (e.g. native WhatsApp polls)."""
    text = str(question or "").strip()
    if not text:
        return text
    try:
        hint = str(t("gateway.clarify.skip_hint") or "").strip()
        if hint and text.endswith(hint):
            stripped = text[: -len(hint)].rstrip()
            if stripped:
                return stripped
    except (ImportError, KeyError, RuntimeError, ValueError, TypeError) as exc:
        logger.debug("skip_hint lookup unavailable: %s", exc)
    lines = text.splitlines()
    if len(lines) > 1 and "skip" in lines[-1].lower() and ("reply" in lines[-1].lower() or "responde" in lines[-1].lower()):
        return "\n".join(lines[:-1]).rstrip()
    return text


def format_clarify_record(
    question: str,
    answer: Optional[str] = None,
    *,
    skipped: bool = False,
    expired: bool = False,
) -> str:
    """Render a concise Spanish Q&A summary to freeze on the previous progress bubble after clarify resolves."""
    q_clean = _compact_one_line(strip_clarify_skip_hint(question), max_len=180) or "Pregunta"
    if expired:
        return progress_text("gateway.progress.clarify_expired", question=q_clean)
    if skipped:
        return progress_text("gateway.progress.clarify_skipped", question=q_clean)
    a_clean = _compact_one_line(answer, max_len=160) or "—"
    return progress_text("gateway.progress.clarify_record", question=q_clean, answer=a_clean)
