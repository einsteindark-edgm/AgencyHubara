"""Activities Temporal para enviar mensajes a WhatsApp.

Contiene tanto la activity legacy `send_whatsapp_message_activity` (texto
plano) como `send_whatsapp_template_activity` (HU-WA24H-001 F1.7), usado
por el watchdog y por el agente LLM cuando decide enviar un template.

El `name=` del decorator se preserva en todas las activities para no
invalidar history events de workflows en vuelo.

`send_message_to_session` es la version pura (sin decorators de Temporal)
que los handlers HTTP (dashboard handoff) reutilizan para mandar mensajes
del humano al cliente sin pasar por el worker. La activity la envuelve.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from collections.abc import Callable
from dataclasses import asdict, replace
from typing import Any

import structlog
from temporalio import activity
from temporalio.exceptions import ApplicationError

from src.platform.config import (
    mba_controls_thread,
    WORKSPACE_VAULT_DIR,
)
from src.platform.constants import WHATSAPP_SESSION_PREFIX
from src.platform.llm_text_sanitizer import looks_like_admin_leak
from src.platform.temporal.heartbeat import with_heartbeat
from src.platform.whatsapp import client as whatsapp_client
from src.platform.whatsapp.formatting import to_whatsapp_text
from src.platform.whatsapp.composition import (
    get_current_rate_card,
    get_template_registry,
)
from src.platform.whatsapp.cost import (
    OutboundLogEntry,
    add_outbound_to_summary,
    empty_episode_cost_summary,
)
from src.platform.whatsapp.dtos import (
    CarouselCard,
    InteractiveCTAUrlOutbound,
    InteractiveFlowOutbound,
    OutboundResult,
)
from src.platform.whatsapp.quiet_hours import allowed_hours, is_quiet_hours_for_session, resolve_local_timezone
from src.platform.whatsapp.templates.registry import (
    TemplateSpec,
    render_template_body,
)
from src.platform.whatsapp.reengagement_frequency import effective_max_touches
from src.platform.whatsapp.reengagement_ladder import (
    NEXT_TOUCH_MORNING,
    ladder_state,
    next_morning_at_ms,
    record_touch,
)
from src.platform.whatsapp.reengagement_deferral import (
    mark_appointment_touched,
    reengagement_deferred_until,
)
from src.platform.whatsapp.send_policy import (
    CHANNEL_BLOCKED,
    CHANNEL_TEMPLATE,
    TAG_REMARKETING,
    SendDecision,
    annotate_last_outbound_policy,
    decide_reengagement,
    evaluate_send,
    lead_state_from_metadata,
)

log = structlog.get_logger()


# =============================================================================
# Constantes — template send (F1.7)
# =============================================================================


#: Códigos de error Meta que NO deben ser retried. El send no tiene chance
#: de funcionar en un retry inmediato (template paused, no aprobado, user
#: saturado por marketing cap). Aborta el workflow con `non_retryable=True`.
NON_RETRYABLE_META_ERROR_CODES: frozenset[str] = frozenset(
    {
        "131008",  # Template name does not exist OR not approved in this language
        "132012",  # Template has been paused by Meta (low quality)
        "131049",  # Per-user marketing template cap reached
        "131050",  # El cliente eligió no recibir marketing del negocio (baja)
        "131047",  # Re-engagement message — fuera de ventana (defensivo para template)
    }
)


def _now_ms() -> int:
    return int(time.time() * 1000)


@activity.defn(name="check_reengagement_policy")
async def check_reengagement_policy_activity(session_id: str) -> SendDecision:
    """Gate de re-validación del remarketing (WS-B2, plan Window Strategist).

    ANTES de que el RemarketingWorkflow toque al cliente, la central
    `decide_reengagement` re-decide con el estado REAL del vault. Cubre a
    TODOS los dispatchers (agente GraphAgents, dashboard handoff, transition
    INTERESADO) — el intent del agente es un hint; la autoridad es esta
    decisión al ejecutar.

    Orden de precedencia:
      1. metadata ausente → fail-safe suprimir (`metadata_missing`) — mismo
         instinto que `check_remarketing_eligibility`: mejor un remarketing
         perdido que tocar un caso desconocido.
      2. quiet hours (hora local del cliente, helpers compartidos con el
         watchdog) → suprimir (`quiet_hours`). El caller decide si re-agenda.
      3. `decide_reengagement(now, metadata, LeadState, rate_card)` — el
         Free-First Funnel (terminales / Fase A gratis / Fase B quirúrgica).
      4. Escalera de reactivación (`ladder_state`, decisión 2026-09-18):
         agotada → `ladder_exhausted`; el toque anterior no cumplió su hueco
         → `ladder_not_due`; canal plantilla con el tope diario alcanzado →
         `template_daily_cap`. El tag REMARKETING (decisión humana) la salta.
    """
    metadata_file = WORKSPACE_VAULT_DIR / session_id / "metadata.json"
    if not metadata_file.exists():
        return SendDecision(
            allowed=False,
            channel=CHANNEL_BLOCKED,
            recommended_category="service",
            is_free=False,
            expected_cost_micros=0,
            rationale="fail-safe: sin metadata no se re-valida — no tocar",
            suppress_reason="metadata_missing",
        )

    from datetime import datetime, timezone

    if is_quiet_hours_for_session(session_id, datetime.now(timezone.utc)):
        return SendDecision(
            allowed=False,
            channel=CHANNEL_BLOCKED,
            recommended_category="service",
            is_free=False,
            expected_cost_micros=0,
            rationale="fuera del horario local permitido del cliente",
            suppress_reason="quiet_hours",
        )

    metadata = _read_metadata(session_id)
    now_ms = _now_ms()
    lead = lead_state_from_metadata(metadata)
    decision = decide_reengagement(
        now_ms,
        metadata,
        lead,
        get_current_rate_card(),
        # D1.7: con Meta Business Agent al frente, sin toques en ventana.
        mba_controls=mba_controls_thread(metadata, session_id),
    )
    if not decision.allowed or lead.tag == TAG_REMARKETING:
        # REMARKETING = decisión humana (dashboard): salta la escalera igual
        # que salta las demás reglas de la central.
        return decision

    # 3.5 Baja pedida por el cliente ("NO MÁS" tras una plantilla — la
    # promesa del body): ningún toque proactivo más, ni plantilla ni free-form.
    # Sticky: solo la revierte el operador. (El tag REMARKETING del operador
    # ya retornó arriba: es SU decisión re-contactar.)
    if metadata.get("marketing_opt_out"):
        return _ladder_suppress(
            "marketing_opt_out", "el cliente pidió no recibir más mensajes"
        )

    # 3.6 El cliente aplazó con fecha ("les escribo la otra semana"): ningún
    # toque proactivo hasta la fecha que dio (incidente runs 337efe8c /
    # ee3cec91: 4 toques en 24h tras el aplazamiento → "No más").
    if reengagement_deferred_until(metadata, now_ms) is not None:
        return _ladder_suppress(
            "customer_deferred", "el cliente dijo cuándo retoma — no se le escribe antes"
        )

    # 4. Escalera de reactivación (decisión 2026-09-18). El intent puede llegar
    # viejo o duplicado: el toque anterior tiene que haber respirado su hueco
    # y la escalera no puede estar agotada. El PRIMER hueco (dormancia por
    # calor) lo aplica el pre-filtro del ciclo, no este gate — la central
    # también sirve al disparo manual (delay 0); acá lo cubre `customer_active`.
    # Tope de toques del negocio (dashboard Agents → Remarketing → Frecuencia):
    # se lee en cada envío, así que un cambio aplica desde ya.
    ladder = ladder_state(
        now_ms, metadata, max_steps=effective_max_touches(WORKSPACE_VAULT_DIR)
    )
    if ladder.exhausted:
        return _ladder_suppress(
            "ladder_exhausted", "escalera agotada sin respuesta — no se envía más"
        )
    if ladder.step > 0 and not ladder.due:
        return _ladder_suppress(
            "ladder_not_due", "el toque anterior todavía no cumplió su hueco"
        )
    if decision.channel == CHANNEL_TEMPLATE and ladder.template_cap_reached:
        return _ladder_suppress(
            "template_daily_cap",
            "ya salieron las plantillas del día (tope de Meta por usuario)",
        )
    return decision


@activity.defn(name="record_remarketing_touch_activity")
async def record_remarketing_touch_activity(
    session_id: str, kind: str, next_touch: str = ""
) -> None:
    """Consume un peldaño de la escalera de reactivación.

    `kind`: `free_form` | `template` (enviados), `abstained` (el LLM decidió
    NO_MESSAGE) o `failed` (Meta rechazó la plantilla). TODO intento deja
    rastro: sin él la sesión volvía al seed del ciclo cada 45 min (runs
    `01a0b0da`…`01a0b586`). Read-modify-write sobre lectura FRESCA — el send
    acaba de escribir el outbound en el mismo archivo.

    `next_touch`: `NEXT_TOUCH_MORNING` agenda el siguiente toque para la
    mañana siguiente del cliente (hora local, dentro de su ventana de 24 h);
    "" = el hueco normal de la escalera.
    """
    # Bajo el flock del store (hallazgo L-2 de la revisión): se serializa con
    # el dashboard y con el etiquetado SIN_RESPUESTA del ciclo. Import local:
    # platform/state importa de config — evita el ciclo en el import del módulo.
    from src.platform.state import FilesystemMetadataStore

    now_ms = _now_ms()

    def _mutate(data: dict[str, Any]) -> dict[str, Any] | None:
        if not data:
            return None  # sin metadata no se crea una sesión fantasma
        record_touch(data, now_ms, kind, next_at_ms=_scheduled_next_touch(session_id, data, now_ms, next_touch))
        # La cita del cliente es UN toque: el primero después de la fecha la
        # consume (enviado, abstenido o fallido).
        mark_appointment_touched(data, now_ms)
        return data

    if FilesystemMetadataStore(WORKSPACE_VAULT_DIR).update(session_id, _mutate) is None:
        log.warning("remarketing_touch_not_recorded", session_id=session_id, kind=kind)


def _scheduled_next_touch(
    session_id: str, metadata: dict[str, Any], now_ms: int, next_touch: str
) -> int | None:
    """La hora del siguiente toque si este lo agenda; None = hueco normal.
    La ventana es la de 24 h del cliente (sin ella, 24 h desde su último
    mensaje)."""
    if next_touch != NEXT_TOUCH_MORNING:
        return None
    expires = metadata.get("service_window_expires_at_ms")
    if not isinstance(expires, int):
        last_inbound = metadata.get("last_inbound_at_ms")
        if not isinstance(last_inbound, int):
            return None
        expires = last_inbound + 24 * 3600 * 1000
    allowed_from, allowed_until = allowed_hours()
    return next_morning_at_ms(
        now_ms, expires, resolve_local_timezone(session_id),
        allowed_from=allowed_from, allowed_until=allowed_until,
    )


def _ladder_suppress(reason: str, why: str) -> SendDecision:
    return SendDecision(
        allowed=False,
        channel=CHANNEL_BLOCKED,
        recommended_category="service",
        is_free=False,
        expected_cost_micros=0,
        rationale=why,
        suppress_reason=reason,
    )


#: Cap del índice wamid→burbuja de texto en metadata.json. Simétrico al
#: `outbound_media_index` de las fotos: alcanza para resolver las citas
#: recientes sin que el metadata crezca sin límite en un chat largo.
OUTBOUND_TEXT_INDEX_MAX = 60

#: Recorte del texto indexado — la cita se muestra clampeada a 3 líneas.
_OUTBOUND_TEXT_INDEX_MAX_CHARS = 300


def _merge_outbound_text_index(
    metadata: dict[str, Any], sent: list[tuple[str, str]], author: str
) -> None:
    """Mergea las burbujas de texto entregadas al `outbound_text_index`
    (wamid → `{text, author}`), evictando las más viejas por encima del cap.

    Un evento `assistant`/`human` del JSONL es UN texto que sale como N
    burbujas, así que el wamid no cabe en el evento: sin este índice el
    dashboard no puede resolver la cita del cliente a la burbuja concreta
    que citó y muestra "Mensaje no disponible" (caso 2026-09-17).
    """
    if not sent:
        return
    index = dict(metadata.get("outbound_text_index") or {})
    for wamid, text in sent:
        index[wamid] = {
            "text": text[:_OUTBOUND_TEXT_INDEX_MAX_CHARS],
            "author": author,
        }
    if len(index) > OUTBOUND_TEXT_INDEX_MAX:
        # El dict preserva insertion order (JSON round-trip incluido).
        index = dict(list(index.items())[-OUTBOUND_TEXT_INDEX_MAX:])
    metadata["outbound_text_index"] = index


async def send_message_to_session(
    session_id: str, message: str, *, author: str = "agent"
) -> bool:
    """Envia `message` al cliente (ver `_send_freeform`). ``True`` si salió todo."""
    ok, _bubbles = await _send_freeform(session_id, message, author=author)
    return ok


async def send_text_to_session(
    session_id: str, message: str, *, author: str = "agent"
) -> tuple[bool, list[dict[str, str]]]:
    """Como `send_message_to_session`, pero devuelve también las burbujas que
    Meta aceptó (`[{wamid, text}]`): el historial guarda sus wamids y el chat
    les une el doble check de WhatsApp (caso 2026-10-15)."""
    return await _send_freeform(session_id, message, author=author)


async def _send_freeform(
    session_id: str, message: str, *, author: str = "agent"
) -> tuple[bool, list[dict[str, str]]]:
    """Envia `message` al cliente cuyo `session_id` mapea a un numero de WhatsApp.

    Pura (no toca Temporal). Resuelve `phone_number_id` desde `metadata.json` o
    desde `WHATSAPP_PHONE_NUMBER_ID` env var (fallback). Fragmenta el mensaje en
    burbujas separadas por `\\n\\n` con una pausa de 1.5s entre chunks (igual que
    la activity, para preservar UX en WhatsApp).

    WS-B3 (Window Strategist): fingerprint anti doble-toque simétrico al de
    templates — un free-form idéntico dentro de la ventana corta se dedupea
    (retry de Temporal / doble barrido del agente; post 1-oct-2026 es plata).
    Además persiste el `OutboundLogEntry` (kind=text) + `last_outbound` que el
    path free-form nunca escribía — sin eso ni `engaged` (lead_state) ni el
    cost tracking ven los free-form del bot.

    PM2-B3 (premortem 2026-07-14): devuelve ``True`` si TODOS los chunks
    salieron OK, ``False`` si Meta rechazó alguno (ventana cerrada sin metadata
    poblada, número inválido, token vencido). Antes el fallo se tragaba y el
    operador veía "enviado" con el cliente sin recibir nada. Ante el primer
    chunk fallido se CORTA (no se mandan los siguientes); si hubo entrega
    parcial se registra igual el fingerprint para que un retry no re-mande los
    chunks que sí llegaron. El hit de idempotencia devuelve True (ya enviado).

    Cada burbuja entregada queda en `metadata[outbound_text_index]`
    (wamid → texto + `author`) para que el dashboard pueda resolver una cita
    del cliente a la burbuja exacta que citó (ver `_merge_outbound_text_index`).
    `author` distingue al bot (`"agent"`, default) del operador humano
    (`"human"`, handoff) — es la etiqueta que muestra la cita.

    Reutilizada por:
      * `send_whatsapp_message_activity` (worker, dentro de workflows —
        devuelve las burbujas entregadas para la traza v2).
      * `dashboard/handoff.py` (HTTP — propaga False como 502 al operador).

    Devuelve ``(ok, burbujas)``: cada burbuja que Meta aceptó, en orden, con su
    wamid (``""`` si Meta no lo devolvió). Un hit de idempotencia devuelve el
    texto sin wamid: ya salió en el intento anterior.
    """
    from_number = session_id.replace(WHATSAPP_SESSION_PREFIX, "")

    phone_number_id = os.getenv("WHATSAPP_PHONE_NUMBER_ID")
    if not phone_number_id:
        raise RuntimeError("WHATSAPP_PHONE_NUMBER_ID not configured")

    metadata = _read_metadata(session_id)
    phone_number_id = metadata.get("phone_number_id", phone_number_id)

    # Idempotencia: ¿ya mandamos este mismo free-form hace segundos?
    fingerprint = _freeform_fingerprint(message)
    now_ms = _now_ms()
    if _find_recent_freeform_send(metadata, fingerprint, now_ms):
        log.warning(
            "freeform_send_idempotency_hit",
            session_id=session_id,
            note="skipping duplicate free-form send (retry / double-touch)",
        )
        # Salió en el intento anterior: la traza lo cuenta como entregado,
        # sin wamid (ese resultado se perdió con el intento caído).
        return True, [{"wamid": "", "text": message}]

    # Sanitizar markdown del LLM (`**bold**` → `*bold*`): WhatsApp no
    # renderiza markdown y el cliente ve los asteriscos crudos (caso
    # wa_573125671604). Determinista e idempotente.
    message = to_whatsapp_text(message)

    chunks = [chunk.strip() for chunk in message.split("\n\n") if chunk.strip()]
    if not chunks:
        return True, []

    # PM2-B3: `send_text` (devuelve OutboundResult) en vez del legacy
    # `send_message` (swallow). Ante el primer chunk rechazado se corta.
    delivered = 0
    failed_error: str | None = None
    # (wamid, texto) de cada burbuja que Meta ACEPTÓ — destino de las citas.
    sent_bubbles: list[tuple[str, str]] = []
    # wamid de CADA burbuja entregada ("" si Meta no lo devolvió).
    delivered_wamids: list[str] = []
    delivered_bubbles: list[dict[str, str]] = []
    for chunk in chunks:
        result = await whatsapp_client.send_text(phone_number_id, from_number, chunk)
        if not result.ok:
            failed_error = result.error
            break
        delivered += 1
        delivered_wamids.append(result.wa_message_id or "")
        delivered_bubbles.append({"wamid": result.wa_message_id or "", "text": chunk})
        if result.wa_message_id:
            sent_bubbles.append((result.wa_message_id, chunk))
        await asyncio.sleep(1.5)

    if delivered:
        # Persistir outbound + marca de idempotencia en la MISMA escritura
        # (mismo patrón que el template path). El pricing llega por webhook.
        # Se registra TAMBIÉN en entrega parcial: un retry no debe re-mandar
        # los chunks que sí llegaron (el fingerprint lo dedupea).
        #
        # UNA entrada POR BURBUJA, con SU wamid (fix 2026-09-18). Antes era una
        # sola entrada con `wa_message_id=""`: el webhook `message_status` de
        # Meta (que trae el `pricing`) no encontraba el mensaje → 3.012
        # statuses en la cola muerta como `not_found` y el costo de TODO el
        # texto del bot "pendiente" para siempre (313/313 en prod). Y cada
        # burbuja es un mensaje facturable distinto para Meta.
        log_entry = OutboundLogEntry(
            sent_at_ms=now_ms,
            wa_message_id="",
            kind="text",
            template_name=None,
            pricing=None,
            cost_usd_micros=None,
            rate_card_version=None,
        )
        entries = [replace(log_entry, wa_message_id=wamid) for wamid in delivered_wamids]

        def _record_sent(fresh: dict[str, Any]) -> dict[str, Any]:
            for entry in entries:
                _append_outbound_to_active_episode(fresh, entry)
            fresh["last_outbound"] = asdict(entries[-1])
            _record_freeform_send(fresh, fingerprint, now_ms)
            # Misma escritura: el índice de citas no merece IO extra.
            _merge_outbound_text_index(fresh, sent_bubbles, author)
            return fresh

        # Sobre la lectura fresca: el envío tardó segundos (1,5 s entre
        # burbujas) y la copia leída antes ya no es la de disco.
        _update_metadata(session_id, _record_sent)

    if failed_error is not None:
        log.error(
            "freeform_send_failed",
            session_id=session_id,
            error=failed_error,
            delivered_chunks=delivered,
            total_chunks=len(chunks),
        )
        return False, delivered_bubbles
    return True, delivered_bubbles


async def send_image_to_session(
    session_id: str,
    media_id: str,
    caption: str | None = None,
) -> OutboundResult:
    """Envía una imagen (ya subida a Meta, referenciada por `media_id`) al
    cliente de `session_id`.

    Pura (no toca Temporal). Resuelve `phone_number_id` con el mismo criterio
    que `send_message_to_session` (metadata.json → env fallback). Reutilizada
    por el dashboard handoff para que el operador humano mande fotos. El
    `caption` (opcional) es el texto que acompaña la foto en la misma burbuja.
    """
    from_number = session_id.replace(WHATSAPP_SESSION_PREFIX, "")

    phone_number_id = os.getenv("WHATSAPP_PHONE_NUMBER_ID")
    if not phone_number_id:
        raise RuntimeError("WHATSAPP_PHONE_NUMBER_ID not configured")

    metadata = _read_metadata(session_id)
    phone_number_id = metadata.get("phone_number_id", phone_number_id)

    payload = whatsapp_client.wa_dtos.ImageOutbound(media_id=media_id, caption=caption)
    result = await whatsapp_client.send_image(phone_number_id, from_number, payload)

    # PM-B10: registrar el outbound (simetría con el path de texto) — sin esto
    # las fotos del operador son invisibles para cost-tracking / analytics /
    # `lead_state.engaged`. Solo si el envío tuvo éxito, sobre lectura fresca
    # y bajo el candado del store.
    if result.ok:
        log_entry = OutboundLogEntry(
            sent_at_ms=_now_ms(),
            wa_message_id=result.wa_message_id or "",
            kind="image",
            template_name=None,
            pricing=None,
            cost_usd_micros=None,
            rate_card_version=None,
        )

        def _record_image(fresh: dict[str, Any]) -> dict[str, Any] | None:
            if not fresh and metadata:
                # PM2-B2: la lectura fresca vino vacía (OSError transitorio /
                # JSON corrupto) para una sesión que 30ms antes TENÍA datos.
                # Escribir el dict vacío mutado borraría active_route=humano/
                # episodes → el bot revive en medio de la intervención. El log
                # entry es best-effort: mejor perderlo que perder la metadata.
                log.error(
                    "send_image outbound log skipped: fresh metadata read came back "
                    "empty for a session that had data",
                    session_id=session_id,
                )
                return None
            _append_outbound_to_active_episode(fresh, log_entry)
            fresh["last_outbound"] = asdict(log_entry)
            return fresh

        _update_metadata(session_id, _record_image)

    return result


async def send_photo_message_to_session(
    session_id: str,
    media_id: str,
    caption: str,
    *,
    image_url: str | None = None,
) -> OutboundResult:
    """Foto + texto como mensaje NORMAL (no plantilla), para agentes.

    Solo sirve DENTRO de la ventana de servicio 24h — fuera, Meta lo rechaza
    (131047) y el caller cae a la plantilla. Envía con ``send_image_to_session``
    (outbound log incluido) y, si Meta lo aceptó, deja el mensaje en el
    historial del chat con la foto (``image_url``) y el ``wamid`` (destino de
    las citas del cliente). El dashboard del operador NO usa esta: escribe su
    propio evento humano.
    """
    result = await send_image_to_session(session_id, media_id=media_id, caption=caption)
    if not result.ok:
        return result
    history_path = WORKSPACE_VAULT_DIR / session_id / "sessions" / f"{session_id}.jsonl"
    try:
        history_path.parent.mkdir(parents=True, exist_ok=True)
        event: dict[str, Any] = {
            "role": "assistant",
            "content": caption,
            "timestamp": _now_iso_utc(),
        }
        if image_url:
            event["image_url"] = image_url
        if result.wa_message_id:
            event["wamid"] = result.wa_message_id
        with history_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
    except OSError as e:
        # El mensaje YA salió: perder el rastro es malo, pero no se re-envía.
        log.warning("photo_message_history_persist_failed", session_id=session_id, error=str(e))
    return result


#: Quién manda un aviso que no escribió el bot (Flow / botón con enlace dentro
#: de la ventana), si quien llama no lo dice: `kind: notice` en el historial.
NOTICE_SENDER = "aviso"


async def send_flow_to_session(
    session_id: str,
    flow: InteractiveFlowOutbound,
    *,
    history_text: str,
    image_url: str | None = None,
    sender: str = NOTICE_SENDER,
) -> OutboundResult:
    """Abre un WhatsApp Flow como mensaje NORMAL (dentro de la ventana 24h).

    Fuera de la ventana Meta lo rechaza (131047): el caller cae a una plantilla
    con botón FLOW. Si Meta lo aceptó, queda en el log de salientes del
    episodio y en el historial del chat (`history_text`, con la foto del
    encabezado en `image_url` si la hubo).
    """
    phone_number_id, to = _interactive_destination(session_id)
    result = await whatsapp_client.send_flow(phone_number_id, to, flow)
    if result.ok:
        _record_interactive(session_id, result, history_text, image_url, sender=sender)
    return result


async def send_cta_url_to_session(
    session_id: str, cta: InteractiveCTAUrlOutbound, *, sender: str = NOTICE_SENDER
) -> OutboundResult:
    """Texto + un botón con enlace como mensaje NORMAL (dentro de la ventana).
    `sender`: quién lo manda (el historial lo marca como aviso, no del bot)."""
    phone_number_id, to = _interactive_destination(session_id)
    result = await whatsapp_client.send_cta_url(phone_number_id, to, cta)
    if result.ok:
        _record_interactive(
            session_id, result, f"{cta.body}\n[{cta.button_text}] {cta.url}", None, sender=sender
        )
    return result


async def send_notice_to_session(
    session_id: str, text: str, *, sender: str = NOTICE_SENDER
) -> OutboundResult:
    """Un aviso automático de texto simple (dentro de la ventana), p. ej. «estamos
    de vacaciones». No lo escribió el bot: el historial lo marca como aviso."""
    phone_number_id, to = _interactive_destination(session_id)
    result = await whatsapp_client.send_text(phone_number_id, to, text)
    if result.ok:
        _record_interactive(session_id, result, text, None, sender=sender, kind="text")
    return result


def _interactive_destination(session_id: str) -> tuple[str, str]:
    phone_number_id = os.getenv("WHATSAPP_PHONE_NUMBER_ID") or ""
    metadata = _read_metadata(session_id)
    phone_number_id = metadata.get("phone_number_id", phone_number_id)
    if not phone_number_id:
        raise RuntimeError("WHATSAPP_PHONE_NUMBER_ID not configured")
    return phone_number_id, session_id.replace(WHATSAPP_SESSION_PREFIX, "")


def _record_interactive(
    session_id: str,
    result: OutboundResult,
    history_text: str,
    image_url: str | None,
    *,
    sender: str = NOTICE_SENDER,
    kind: str = "interactive",
) -> None:
    log_entry = OutboundLogEntry(
        sent_at_ms=_now_ms(),
        wa_message_id=result.wa_message_id or "",
        kind=kind,
        template_name=None,
        pricing=None,
        cost_usd_micros=None,
        rate_card_version=None,
    )

    def _record(fresh: dict[str, Any]) -> dict[str, Any] | None:
        if not fresh:
            # Lectura fresca vacía: no pisar la metadata con un dict vacío.
            log.error("interactive outbound log skipped: empty metadata", session_id=session_id)
            return None
        _append_outbound_to_active_episode(fresh, log_entry)
        fresh["last_outbound"] = asdict(log_entry)
        return fresh

    _update_metadata(session_id, _record)
    history_path = WORKSPACE_VAULT_DIR / session_id / "sessions" / f"{session_id}.jsonl"
    try:
        history_path.parent.mkdir(parents=True, exist_ok=True)
        # Aviso, no del bot (premortem C5): con `kind`/`sender` el turno
        # siguiente sabe que el LLM no lo tiene en su historial y lo cita
        # (`episode_memory.unseen_notices`); el chat lo muestra igual.
        event: dict[str, Any] = {
            "role": "assistant",
            "kind": "notice",
            "sender": sender or NOTICE_SENDER,
            "content": history_text,
            "timestamp": _now_iso_utc(),
        }
        if image_url:
            event["image_url"] = image_url
        if result.wa_message_id:
            event["wamid"] = result.wa_message_id
        with history_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
    except OSError as e:
        # El mensaje YA salió: perder el rastro es malo, pero no se re-envía.
        log.warning("interactive_history_persist_failed", session_id=session_id, error=str(e))


async def send_document_to_session(
    session_id: str,
    media_id: str,
    caption: str | None = None,
    filename: str | None = None,
) -> OutboundResult:
    """Envía un documento (PDF ya subido a Meta, referenciado por `media_id`)
    al cliente de `session_id`.

    Espejo de `send_image_to_session` para `type=document` de WhatsApp — lo usa
    el dashboard handoff para que el operador mande comprobantes de pago en
    PDF. `filename` es el nombre visible del archivo en la burbuja del cliente;
    `caption` el texto que la acompaña.
    """
    from_number = session_id.replace(WHATSAPP_SESSION_PREFIX, "")

    phone_number_id = os.getenv("WHATSAPP_PHONE_NUMBER_ID")
    if not phone_number_id:
        raise RuntimeError("WHATSAPP_PHONE_NUMBER_ID not configured")

    metadata = _read_metadata(session_id)
    phone_number_id = metadata.get("phone_number_id", phone_number_id)

    payload = whatsapp_client.wa_dtos.DocumentOutbound(
        media_id=media_id, caption=caption, filename=filename
    )
    result = await whatsapp_client.send_document(phone_number_id, from_number, payload)

    # Registro del outbound (simetría con imagen/texto) — sin esto los PDFs del
    # operador son invisibles para cost-tracking / analytics / lead_state.
    if result.ok:
        log_entry = OutboundLogEntry(
            sent_at_ms=_now_ms(),
            wa_message_id=result.wa_message_id or "",
            kind="document",
            template_name=None,
            pricing=None,
            cost_usd_micros=None,
            rate_card_version=None,
        )

        def _record_document(fresh: dict[str, Any]) -> dict[str, Any] | None:
            if not fresh and metadata:
                # PM2-B2: lectura fresca vacía para una sesión con datos —
                # escribir el dict mutado pisaría active_route/episodes. Log
                # best-effort.
                log.error(
                    "send_document outbound log skipped: fresh metadata read came "
                    "back empty for a session that had data",
                    session_id=session_id,
                )
                return None
            _append_outbound_to_active_episode(fresh, log_entry)
            fresh["last_outbound"] = asdict(log_entry)
            return fresh

        _update_metadata(session_id, _record_document)

    return result


@activity.defn(name="send_whatsapp_message_activity")
@with_heartbeat(every=10)
async def send_whatsapp_message_activity(
    session_id: str, message: str, decided_by_engine: bool = False
) -> list[dict[str, str]] | None:
    """Envía el texto del agente y devuelve las burbujas entregadas
    (`[{wamid, text}]`, traza v2). La anotación admite `None` A PROPÓSITO:
    Temporal decodifica el resultado grabado con este tipo, y las histories
    anteriores a la traza v2 grabaron `None` (replay, L-22).

    `decided_by_engine` (3.er argumento, opcional: los que llaman con dos
    argumentos siguen igual, byte a byte): el workflow de ventas V2 lo pasa en
    True porque ese texto ya lo decidió el motor de decisiones (capacidad
    `destinatario` en el egreso, con Jev o con la regla de respaldo). Acá no se
    vuelve a juzgar: el detector de hoy tomaba por token interno textos que el
    motor aprobó («Usa el código VELAS_10 al pagar») y los descartaba en
    silencio, mientras el panel y el historial del LLM los daban por enviados.
    V1, remarketing y ETA no pasan por el motor: para ellos el tripwire de
    abajo sigue siendo la última línea."""
    # Tripwire B9 (premortem run 5f43bcd0): este es el ÚNICO camino por el
    # que texto generado por LLM llega a WhatsApp desde workflows. Si todos
    # los guards del workflow fallan (confluencia de flags nueva, workflow
    # futuro sin guards), el texto administrativo muere acá. El path humano
    # (dashboard → send_message_to_session directo) no pasa por esta activity.
    # Un workflow que no dice que decidió el motor (el default) pasa por él.
    if not decided_by_engine and looks_like_admin_leak(message):
        log.error(
            "admin_text_blocked_at_choke_point",
            session_id=session_id,
            preview=message[:120],
        )
        return []
    _ok, bubbles = await _send_freeform(session_id, message)
    return bubbles


async def _read_metadata_for_typing(session_id: str) -> tuple[str | None, str | None]:
    """Devuelve `(phone_number_id, last_inbound_message_id)` desde metadata.

    Fallback de phone_number_id: env var. message_id NO tiene fallback — sin
    referencia a un mensaje del cliente la API de WhatsApp rechaza la request.
    """
    phone_number_id = os.getenv("WHATSAPP_PHONE_NUMBER_ID")
    message_id: str | None = None
    try:
        metadata_file = WORKSPACE_VAULT_DIR / session_id / "metadata.json"
        if metadata_file.exists():
            data = json.loads(metadata_file.read_text(encoding="utf-8"))
            phone_number_id = data.get("phone_number_id", phone_number_id)
            message_id = data.get("last_inbound_message_id")
    except (OSError, json.JSONDecodeError):
        pass
    return phone_number_id, message_id


@activity.defn(name="send_typing_indicator_activity")
async def send_typing_indicator_activity(session_id: str) -> None:
    """Dispara el "escribiendo..." outbound al cliente.

    Lee `last_inbound_message_id` desde `metadata.json` (escrito por
    `IngestInboundMessage` al recibir cada webhook). Si no hay message_id
    — caso turno proactivo / handoff / ghost trigger — la activity noopea
    silenciosamente: la API de WhatsApp requiere referenciar un mensaje del
    cliente, y un typing indicator sin contexto fresco no aporta UX.

    Best-effort: errores HTTP los absorbe `client.send_typing_indicator`.
    Sin heartbeat porque es una request corta (timeout 4s) y el retry seria
    contraproducente: si fallo, el LLM ya esta procesando y el typing
    seria stale.
    """
    phone_number_id, message_id = await _read_metadata_for_typing(session_id)
    if not phone_number_id or not message_id:
        return
    await whatsapp_client.send_typing_indicator(phone_number_id, message_id)


# =============================================================================
# Template send (HU-WA24H-001 F1.7)
# =============================================================================


#: Tipo del `ApplicationError` de un envío de plantilla que pudo haber salido
#: (timeout, 504): el ETA lo pone en `non_retryable_error_types`.
TEMPLATE_SEND_AMBIGUOUS = "TemplateSendAmbiguous"


def _is_ambiguous_send_error(error: str | None) -> bool:
    """¿Meta pudo haber entregado? Un timeout (`timeout: …`, lo marca el cliente)
    o un 504 (el gateway cortó con el envío en curso). Lo que seguro no salió
    (otro 5xx, una conexión que nunca abrió) no lo es."""
    return bool(error) and (error.startswith("timeout:") or error.startswith("http_504"))


def _parse_meta_error_code(error: str | None) -> str | None:
    """Extrae el código Meta del string de error de `OutboundResult.error`.

    `_post_json` retorna error como `http_<status>: <body>` donde el body tiene
    shape `{"error": {"code": 131008, "message": "...", ...}}`. Hacemos best-
    effort parse — si no encuentra, retorna None y el caller deja retryable.
    """
    if not error:
        return None
    try:
        # Buscar "code": N en el body
        import re

        match = re.search(r'"code"\s*:\s*(\d+)', error)
        if match:
            return match.group(1)
    except Exception:  # noqa: BLE001 — best-effort
        return None
    return None


def _read_metadata(session_id: str) -> dict[str, Any]:
    """Lee metadata.json. Devuelve {} si no existe o está corrupto."""
    metadata_file = WORKSPACE_VAULT_DIR / session_id / "metadata.json"
    if not metadata_file.exists():
        return {}
    try:
        return json.loads(metadata_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _update_metadata(
    session_id: str,
    mutator: Callable[[dict[str, Any]], dict[str, Any] | None],
) -> dict[str, Any] | None:
    """Anota un envío que YA SALIÓ en metadata.json: `mutator` aplica SOLO lo
    del envío sobre la lectura fresca, bajo el candado del store (incidente
    2026-10-06: la copia leída antes del envío pisaba lo que otro escritor
    puso mientras Meta respondía). Import local: platform/state importa de
    config — evita el ciclo en el import del módulo.

    De mejor esfuerzo (PR #393, octava revisión): si la anotación falla (el
    store ya reintentó los errores pasajeros), se registra y se sigue. Lanzar
    haría que Temporal reintentara la activity y el mensaje saldría otra vez
    (misma regla que `_safe_update` del flush: el envío ya ocurrió)."""
    from src.platform.state import FilesystemMetadataStore

    try:
        return FilesystemMetadataStore(WORKSPACE_VAULT_DIR).update(session_id, mutator)
    except Exception as exc:  # noqa: BLE001 — el envío ya ocurrió: nunca reenviar por anotarlo
        log.error("outbound_record_failed_after_send", session_id=session_id, error=repr(exc)[:200])
        return None


def _resolve_phone_number_id(metadata: dict[str, Any]) -> str:
    """Resuelve phone_number_id desde metadata o fallback a env."""
    phone_number_id = metadata.get("phone_number_id") or os.getenv(
        "WHATSAPP_PHONE_NUMBER_ID"
    )
    if not phone_number_id:
        raise ApplicationError(
            "WHATSAPP_PHONE_NUMBER_ID not configured (neither in metadata "
            "nor env var)",
            non_retryable=True,
            type="WhatsAppConfigError",
        )
    return phone_number_id


def record_outbound_in_active_episode(
    metadata: dict[str, Any],
    log_entry: OutboundLogEntry,
) -> dict[str, Any]:
    """Público (SDK ``messagingkit``): anota un outbound que NO envió esta app
    pero sí el número (eco ``standby`` de Meta Business Agent, D1.4) igual que
    un send propio: ``outbound_messages[]`` + ``cost_summary`` pendiente en el
    episodio activo y ``metadata.last_outbound``. El ``pricing`` lo materializa
    después ``IngestDeliveryStatus`` con el status del mismo ``wa_message_id``.
    Devuelve el dict persistido como ``last_outbound``."""
    _append_outbound_to_active_episode(metadata, log_entry)
    metadata["last_outbound"] = asdict(log_entry)
    return metadata["last_outbound"]


# La despedida sale DESPUÉS de que la tool cerró el episodio (el tag cierra en
# `execute_tool`, el texto se envía al final del turno): sin esta ventana esa
# burbuja no quedaba en el episodio y su costo se perdía (plan del laboratorio
# §10). Un turno tarda segundos; dos minutos cubren reintentos del envío.
_FAREWELL_GRACE_MS = 2 * 60 * 1000

#: Lo que sale por fuera del bot después del cierre (plantillas: ETA,
#: invitación a calificar; Flow / botón con enlace): va al último episodio
#: aunque esté cerrado (premortem C7). Un texto libre, solo en la gracia.
_COSTED_AFTER_CLOSE_KINDS = frozenset({"template", "interactive"})


def _append_outbound_to_active_episode(
    metadata: dict[str, Any],
    log_entry: OutboundLogEntry,
) -> None:
    """Mutates: agrega `log_entry` al `outbound_messages[]` del episodio
    activo y actualiza su `cost_summary`. Sin ningún episodio (outbound sin
    haber recibido inbound), retorna sin tocar — el OutboundLogEntry se
    persiste en `metadata.last_outbound` solamente.

    Con el último episodio CERRADO (premortem C7: la invitación a calificar
    sale tras la entrega, los avisos del ETA, lo que manda el equipo) el envío
    va a ESE episodio marcado `after_close`, como los demás costos de la
    conversación (`record_episode_usage`: el abierto o, si no hay, el último):
    sin esto el costo de una plantilla de marketing no aparecía en ninguna
    parte. `IngestDeliveryStatus` materializa su costo; lo que el episodio
    tenía al cerrar sigue congelado. Un texto libre solo si es la despedida
    del turno que lo cerró (`_FAREWELL_GRACE_MS`), también `after_close`.

    Detalle de cost: el `log_entry` viene con `cost_usd_micros=None` y
    `pricing=None` porque el send activity NO conoce el pricing todavía
    (viene por webhook delivery status). `IngestDeliveryStatus` lo
    materializa después usando `materialize_pending_in_summary`.
    """
    episodes = metadata.get("episodes", [])
    if not episodes or not isinstance(episodes[-1], dict):
        return
    last = episodes[-1]
    closed_at = last.get("closed_at_ms")
    after_close = closed_at is not None
    if (
        after_close
        and log_entry.kind not in _COSTED_AFTER_CLOSE_KINDS
        and not (
            isinstance(closed_at, (int, float))
            and log_entry.sent_at_ms - closed_at <= _FAREWELL_GRACE_MS
        )
    ):
        return  # un texto libre mucho después del cierre: no contaminar

    # Asegurar list + summary inicial
    outbound_list = last.setdefault("outbound_messages", [])
    summary_raw = last.get("cost_summary")
    if not isinstance(summary_raw, dict):
        summary = empty_episode_cost_summary()
    else:
        # Reconstruir EpisodeCostSummary desde dict (sin importar
        # CategoryCostBreakdown para no hacer la reconstrucción compleja).
        # Mejor approach pragmático: invocar add_outbound_to_summary que
        # solo necesita los campos planos del summary; reconstruimos lo
        # mínimo. Si la estructura está corrupta, empezamos de cero.
        from src.platform.whatsapp.cost import (
            CategoryCostBreakdown,
            EpisodeCostSummary,
        )

        def _rebuild_breakdown(raw: Any) -> dict[str, CategoryCostBreakdown]:
            if not isinstance(raw, dict):
                return {}
            out: dict[str, CategoryCostBreakdown] = {}
            for k, v in raw.items():
                if isinstance(v, dict) and "count" in v and "usd_micros" in v:
                    out[k] = CategoryCostBreakdown(
                        count=int(v["count"]), usd_micros=int(v["usd_micros"])
                    )
            return out

        try:
            summary = EpisodeCostSummary(
                total_usd_micros=int(summary_raw.get("total_usd_micros", 0)),
                messages_count=int(summary_raw.get("messages_count", 0)),
                messages_billable_count=int(
                    summary_raw.get("messages_billable_count", 0)
                ),
                messages_free_count=int(summary_raw.get("messages_free_count", 0)),
                messages_pending_count=int(
                    summary_raw.get("messages_pending_count", 0)
                ),
                by_category=_rebuild_breakdown(summary_raw.get("by_category", {})),
                by_pricing_type=_rebuild_breakdown(
                    summary_raw.get("by_pricing_type", {})
                ),
            )
        except (ValueError, TypeError):
            log.warning(
                "cost_summary_corrupted_resetting", session_id=metadata.get("session_id")
            )
            summary = empty_episode_cost_summary()

    new_summary = add_outbound_to_summary(summary, log_entry)
    outbound_list.append({**asdict(log_entry), **({"after_close": True} if after_close else {})})
    last["cost_summary"] = asdict(new_summary)


# Idempotencia de template sends (fix integridad — patrón B). Un template es un
# side effect EXTERNO que cuesta dinero (Meta per-message billing). Si la
# activity envía a Meta pero el worker crashea antes de reportar a Temporal, el
# retry reenviaría → doble cobro + doble mensaje. Meta NO expone idempotency key
# para envíos, así que deduplicamos nosotros con un fingerprint del contenido +
# una ventana corta que cubre el retry de Temporal (segundos) sin bloquear
# reenvíos legítimos posteriores (ej. recordatorios horas/días después).
#
# Limitación honesta: NO es exactly-once. Queda una ventana residual mínima si
# el crash ocurre ENTRE el POST a Meta y la persistencia de la marca (un write
# local de ms). Cerrarla del todo exigiría un idempotency key del proveedor (no
# existe) o un check a nivel workflow (ej. `watchdog.fired_at_ms`).
_TEMPLATE_DEDUP_WINDOW_MS = 120_000  # 2 min
_RECENT_TEMPLATE_SENDS_CAP = 20


#: Ventana de dedup free-form (WS-B3). Igual que la de templates: cubre el
#: retry de Temporal y el doble-toque de dos barridos del agente en corto,
#: sin bloquear reenvíos legítimos posteriores.
_FREEFORM_DEDUP_WINDOW_MS = 120_000  # 2 min
_RECENT_FREEFORM_SENDS_CAP = 20


def _freeform_fingerprint(message: str) -> str:
    """Hash estable del contenido de un free-form send."""
    return hashlib.sha256(("free_form|" + message).encode("utf-8")).hexdigest()[:16]


def _find_recent_freeform_send(
    metadata: dict[str, Any], fingerprint: str, now_ms: int
) -> bool:
    """True si hay un envío free-form idéntico dentro de la ventana de dedup."""
    for entry in reversed(metadata.get("recent_freeform_sends") or []):
        sent_at = entry.get("sent_at_ms")
        if (
            entry.get("fingerprint") == fingerprint
            and isinstance(sent_at, int)
            and 0 <= now_ms - sent_at < _FREEFORM_DEDUP_WINDOW_MS
        ):
            return True
    return False


def _record_freeform_send(
    metadata: dict[str, Any], fingerprint: str, now_ms: int
) -> None:
    """Registra (muta `metadata`) el free-form send para dedup de retries."""
    sends = metadata.setdefault("recent_freeform_sends", [])
    sends.append({"fingerprint": fingerprint, "sent_at_ms": now_ms})
    if len(sends) > _RECENT_FREEFORM_SENDS_CAP:
        metadata["recent_freeform_sends"] = sends[-_RECENT_FREEFORM_SENDS_CAP:]


def _template_fingerprint(template_name: str, variables: dict[str, str]) -> str:
    """Hash estable del contenido del template send (nombre + variables)."""
    raw = template_name + "|" + json.dumps(
        variables or {}, sort_keys=True, ensure_ascii=False
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _find_recent_template_send(
    metadata: dict[str, Any], fingerprint: str, now_ms: int
) -> str | None:
    """Devuelve el wa_message_id de un envío idéntico reciente (< ventana), o None.

    Reciente = dentro de `_TEMPLATE_DEDUP_WINDOW_MS` — suficiente para detectar
    un retry de Temporal pero no para confundir un reenvío legítimo posterior.
    """
    for entry in reversed(metadata.get("recent_template_sends") or []):
        sent_at = entry.get("sent_at_ms")
        if (
            entry.get("fingerprint") == fingerprint
            and isinstance(sent_at, int)
            and 0 <= now_ms - sent_at < _TEMPLATE_DEDUP_WINDOW_MS
        ):
            return str(entry.get("wa_message_id") or "")
    return None


def _record_template_send(
    metadata: dict[str, Any], fingerprint: str, wa_message_id: str, now_ms: int
) -> None:
    """Registra (muta `metadata`) el envío para que un retry posterior lo dedupe.

    Capado a los últimos `_RECENT_TEMPLATE_SENDS_CAP` para no crecer sin límite.
    """
    sends = metadata.setdefault("recent_template_sends", [])
    sends.append(
        {
            "fingerprint": fingerprint,
            "wa_message_id": wa_message_id,
            "sent_at_ms": now_ms,
        }
    )
    if len(sends) > _RECENT_TEMPLATE_SENDS_CAP:
        metadata["recent_template_sends"] = sends[-_RECENT_TEMPLATE_SENDS_CAP:]


async def send_template_to_session(
    session_id: str,
    template_name: str,
    variables: dict[str, str],
    *,
    sender: str | None = None,
    header_media_id: str | None = None,
    header_image_url: str | None = None,
    carousel_cards: list[CarouselCard] | None = None,
    flow_token: str | None = None,
    flow_action_data: dict[str, Any] | None = None,
) -> OutboundResult:
    """Envía un template aprobado y persiste el OutboundLogEntry.

    `flow_token` / `flow_action_data`: plantillas con botón FLOW (la invitación
    a calificar). El token identifica qué se responde y entra al fingerprint:
    misma referencia visible con otro token = otro envío.

    `carousel_cards`: tarjetas de producto para plantillas con carrusel
    (campañas): viajan al cliente, entran al fingerprint de idempotencia y
    quedan en el historial (el operador ve qué productos recibió el cliente).

    `sender="human"`: la plantilla la mandó el operador desde el dashboard —
    el evento del historial lleva `sender` y el chat la pinta como burbuja del
    humano. Default None = envío del sistema (watchdog, ETA, campañas).

    `header_media_id`: foto del encabezado (ya subida a Meta) para templates
    con `header_format=image` ("tu pedido está listo" con su foto).
    `header_image_url`: ref servible de esa misma foto — va al historial para
    que el chat la muestre en la burbuja de la plantilla.

    Versión pura (sin decorators Temporal) — testeable sin worker. El activity
    `send_whatsapp_template_activity` es solo el wrapper con heartbeat.

    Flujo:
      1. Resolver `TemplateSpec` desde el registry (composition cached).
      2. Leer metadata.json — phone_number_id + episodio activo.
      3. POST a Cloud API vía `whatsapp_client.send_template`.
      4. Si falla con código non-retryable → ApplicationError(non_retryable=True).
      5. Si falla con código retryable → ApplicationError normal (Temporal
         retry policy decide).
      6. Si OK → persistir OutboundLogEntry (pricing=None, cost=None) en
         episodes[active].outbound_messages[] + actualizar cost_summary.
      7. Retornar OutboundResult.

    El cost se materializa después cuando llega el webhook `message_status`
    con el objeto `pricing` (use case `IngestDeliveryStatus` — F1.10-F1.12).
    """
    # 1. Resolver spec
    registry = get_template_registry()
    if template_name not in registry:
        raise ApplicationError(
            f"Template {template_name!r} not in registry. "
            f"Available: {sorted(registry.keys())}",
            non_retryable=True,
            type="TemplateNotFound",
        )
    spec = registry[template_name]

    # 2. Read metadata + resolver destino
    metadata = _read_metadata(session_id)
    phone_number_id = _resolve_phone_number_id(metadata)
    to_number = session_id.replace(WHATSAPP_SESSION_PREFIX, "")

    # 2.5 Idempotencia: ¿ya enviamos este mismo template hace segundos (retry)?
    # La foto entra al fingerprint: misma referencia con otra foto = otro envío.
    fingerprint_extra: dict[str, str] = {}
    if header_media_id:
        fingerprint_extra["__header_media_id"] = header_media_id
    if flow_token:
        fingerprint_extra["__flow_token"] = flow_token
    if carousel_cards:
        fingerprint_extra["__carousel"] = json.dumps(
            [asdict(card) for card in carousel_cards], sort_keys=True
        )
    fingerprint = _template_fingerprint(
        template_name,
        {**variables, **fingerprint_extra} if fingerprint_extra else variables,
    )
    now_ms = _now_ms()
    prior_wa_id = _find_recent_template_send(metadata, fingerprint, now_ms)
    if prior_wa_id is not None:
        log.warning(
            "template_send_idempotency_hit",
            session_id=session_id,
            template_name=template_name,
            wa_message_id=prior_wa_id,
            note="skipping duplicate template send (Temporal retry)",
        )
        return OutboundResult(wa_message_id=prior_wa_id, ok=True, error=None)

    # 3. Send
    result = await whatsapp_client.send_template(
        phone_number_id,
        to_number,
        spec,
        variables,
        header_media_id=header_media_id,
        carousel_cards=carousel_cards,
        flow_token=flow_token,
        flow_action_data=flow_action_data,
    )

    # 4. Parse error y decidir retry policy
    if not result.ok:
        error_code = _parse_meta_error_code(result.error)
        if error_code in NON_RETRYABLE_META_ERROR_CODES:
            raise ApplicationError(
                f"WhatsApp template send failed (non-retryable, code={error_code}): "
                f"{result.error}",
                non_retryable=True,
                type=f"TemplateMetaError{error_code}",
            )
        # Un timeout o un 504 son AMBIGUOS: Meta pudo entregar la plantilla y
        # la respuesta perderse (L-1). Siguen siendo reintentables, pero con su
        # tipo: quien reintenta con paciencia (el ETA) los corta para no mandar
        # el mismo aviso N veces (premortem de la Ola 0 de Temporal, 2026-10-16).
        if _is_ambiguous_send_error(result.error):
            raise ApplicationError(
                f"WhatsApp template send ambiguous (pudo salir): {result.error}",
                type=TEMPLATE_SEND_AMBIGUOUS,
            )
        raise ApplicationError(
            f"WhatsApp template send failed (retryable): {result.error}",
            type="TemplateSendRetryable",
        )

    # 6. Persistir OutboundLogEntry — pricing y cost vienen después (webhook)
    log_entry = OutboundLogEntry(
        sent_at_ms=_now_ms(),
        wa_message_id=result.wa_message_id or "",
        kind="template",
        template_name=template_name,
        pricing=None,
        cost_usd_micros=None,
        rate_card_version=None,
    )

    def _record_template(fresh: dict[str, Any]) -> dict[str, Any]:
        _append_outbound_to_active_episode(fresh, log_entry)
        fresh["last_outbound"] = asdict(log_entry)
        # Marca de idempotencia: persistida en la MISMA escritura que el
        # outbound para que un retry posterior (post-persistencia) la
        # encuentre y dedupe.
        _record_template_send(
            fresh, fingerprint, result.wa_message_id or "", now_ms
        )
        # WS2: la info de costo/lane del outbound SALE de la central (choke
        # point, WHATSAPP_WINDOW_STRATEGY.md §6). Estimación pre-envío (la
        # verdad autoritativa la trae después el `pricing` del webhook
        # message_status).
        try:
            _decision = evaluate_send(
                now_ms, fresh, CHANNEL_TEMPLATE, spec.category, get_current_rate_card()
            )
            annotate_last_outbound_policy(fresh, _decision)
        except Exception:  # noqa: BLE001 — el estampado nunca debe tumbar el send
            # exc_info=True: sin la causa, un fallo del estimador (ej. shape de
            # rate card cambia) queda invisible — doblemente, porque hoy nadie
            # consume last_outbound_policy (premortem A2/M2).
            log.warning(
                "send_policy_annotate_failed", session_id=session_id, exc_info=True
            )
        return fresh

    # Sobre la lectura fresca (el envío a Meta tardó) y bajo el candado.
    _update_metadata(session_id, _record_template)

    # HU-WA24H-001 pre-mortem F2.2: el dashboard del operador lee el JSONL
    # del session_history para mostrar el chat. Sin esto, los templates
    # enviados quedan invisibles al operador humano que tome el caso.
    # Persistimos un marker semántico — no el body literal del template
    # (vive en Meta Business Manager, no en código), pero suficiente para
    # que el operador entienda qué se mandó.
    _append_template_to_session_history(
        session_id,
        spec,
        variables,
        sender=sender,
        wamid=result.wa_message_id,
        image_url=header_image_url,
        carousel_cards=carousel_cards,
    )

    log.info(
        "template_send_success",
        session_id=session_id,
        template_name=template_name,
        wa_message_id=result.wa_message_id,
    )
    return result


def _append_template_to_session_history(
    session_id: str,
    spec: TemplateSpec,
    variables: dict[str, str],
    *,
    sender: str | None = None,
    wamid: str | None = None,
    image_url: str | None = None,
    carousel_cards: list[CarouselCard] | None = None,
) -> None:
    """Persiste un marker del template enviado al JSONL del session_history.

    `carousel_cards`: los productos del carrusel se listan al pie del
    `content` (el bot y el operador ven qué se ofreció) y quedan en
    `carousel` (sin media_id: no sirve fuera de Meta).

    `image_url`: la foto del encabezado (templates con imagen) — mismo campo
    que las fotos del operador, así el chat la pinta en la burbuja.

    Shape del evento (compatible con `append_assistant_event` shape):
        {"role": "assistant", "kind": "template", "template_name": "...",
         "waba_template_name": "...", "variables": {...},
         "content": "<body del template renderizado con las variables>",
         "timestamp": "<ISO>"}

    El `content` es el texto REAL que recibió el cliente (`render_template_body`):
    el operador lo lee en el chat. OJO: este JSONL es el del DASHBOARD — el
    historial del LLM vive aparte (`EXOCLAW_STATE_DIR`, PR #183) y NO ve la
    plantilla. Para campañas, el contexto le llega por el touch de campaña →
    nota `[RESPUESTA A CAMPAÑA]` del ingest (bug 2026-09-22).
    `sender` (solo si viene) marca el envío del operador humano. `wamid` es
    el id que Meta le dio al template: destino de las citas del cliente (sin
    él, responder citando la plantilla sale "Mensaje no disponible").

    Best-effort: si el write falla, log warning y continúa — el send ya
    ocurrió, el log JSONL es secondary observability.
    """
    history_path = WORKSPACE_VAULT_DIR / session_id / "sessions" / f"{session_id}.jsonl"
    try:
        history_path.parent.mkdir(parents=True, exist_ok=True)
        event: dict[str, Any] = {
            "role": "assistant",
            "kind": "template",
            "template_name": spec.name,
            "waba_template_name": spec.waba_template_name,
            "variables": variables,
            "content": render_template_body(spec, variables),
            "timestamp": _now_iso_utc(),
        }
        if sender:
            event["sender"] = sender
        if wamid:
            event["wamid"] = wamid
        if image_url:
            event["image_url"] = image_url
        if carousel_cards:
            event["content"] += "\n\n" + "\n".join(
                f"🖼 {card.body_text or card.product_retailer_id or ''}"
                for card in carousel_cards
            )
            event["carousel"] = [
                {
                    "body_text": card.body_text,
                    "product_retailer_id": card.product_retailer_id,
                    "quick_reply_payload": card.quick_reply_payload,
                }
                for card in carousel_cards
            ]
        with history_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
    except OSError as e:
        log.warning(
            "template_session_history_persist_failed",
            session_id=session_id,
            template_name=spec.name,
            error=str(e),
        )


def _now_iso_utc() -> str:
    """ISO 8601 UTC string para timestamps del JSONL (simetría con
    assistant_event y human_event existentes)."""
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


@activity.defn(name="send_whatsapp_template_activity")
@with_heartbeat(every=10)
async def send_whatsapp_template_activity(
    session_id: str,
    template_name: str,
    variables: dict[str, str],
    carousel_cards: list[CarouselCard] | None = None,
) -> OutboundResult:
    """Activity wrapper que delega a `send_template_to_session`.

    `carousel_cards` es opcional (4º arg posicional): los callers viejos
    siguen mandando 3 args; el workflow de campañas manda las tarjetas.
    """
    return await send_template_to_session(
        session_id, template_name, variables, carousel_cards=carousel_cards
    )
