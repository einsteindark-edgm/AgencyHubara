"""MessagingKit — la central de decisión de envío WhatsApp, para plugins.

Fachada SDK (P-28) sobre `src.platform.whatsapp.send_policy` + el rate card:
la ÚNICA forma sancionada de que un plugin consulte SI/CÓMO/CON-QUÉ-COSTO
tocar a un cliente, o derive el `LeadState` de una sesión.

Uso canónico (activity de un plugin)::

    from src.sdk.messagingkit import (
        decide_reengagement,
        get_current_rate_card,
        lead_state_from_metadata,
    )

    lead = lead_state_from_metadata(metadata)
    decision = decide_reengagement(now_ms, metadata, lead, get_current_rate_card())

Consumidores: plugin `reengagement` (snapshot del Window Strategist). La
AUTORIDAD del gasto sigue siendo el gate `check_reengagement_policy` del
RemarketingWorkflow — esta fachada NO habilita a un plugin a mandar por su
cuenta (los sends siguen pasando por las activities de platform).
"""
from __future__ import annotations

# Catálogo de plantillas aprobadas con su copy (`body`) — lo lee el dashboard
# de chats para que el operador humano elija, previsualice y mande una
# plantilla cuando la ventana 24h cerró ("Reactivar conversación").
from src.platform.whatsapp.composition import (
    get_template_registry as get_template_registry,
)
from src.platform.whatsapp.templates.registry import (
    TemplateSpec as TemplateSpec,
    meta_text_param_errors as meta_text_param_errors,
    render_template_body as render_template_body,
    validate_variables as validate_variables,
)
from src.platform.whatsapp.composition import (
    get_current_rate_card as get_current_rate_card,
)
from src.platform.whatsapp.quiet_hours import (
    is_quiet_hours_for_session as is_quiet_hours_for_session,
    resolve_local_timezone as resolve_local_timezone,
)
from src.platform.whatsapp.reengagement_ladder import (
    HOT_FIRST_GAP_MS as HOT_FIRST_GAP_MS,
    LADDER_GAPS_MS as LADDER_GAPS_MS,
    MAX_TEMPLATES_PER_24H as MAX_TEMPLATES_PER_24H,
    NEXT_TOUCH_MORNING as NEXT_TOUCH_MORNING,
    TOUCH_ABSTAINED as TOUCH_ABSTAINED,
    TOUCH_FREE_FORM as TOUCH_FREE_FORM,
    TOUCH_TEMPLATE as TOUCH_TEMPLATE,
    LadderState as LadderState,
    clamp_max_steps as clamp_max_steps,
    ladder_state as ladder_state,
    record_touch as record_touch,
)

# Frecuencia del remarketing (dashboard Agents → Remarketing → Frecuencia):
# cuántos toques máximo hace el bot. Techo en Terraform; guardado en el vault.
from src.platform.whatsapp import reengagement_frequency as _reengagement_frequency
from src.platform.whatsapp.reengagement_frequency import (
    FrequencyState as FrequencyState,
    effective_max_touches as effective_max_touches,
    set_max_touches as set_max_touches,
)
from src.platform.whatsapp import reengagement_index as _reengagement_index

# Opt-out de marketing: el detector determinista que cumple la promesa del
# template de campañas ("respóndeme NO MÁS y te doy de baja"). Lo consulta el
# ingest de chats en cada inbound de texto; la audiencia de campañas excluye
# `marketing_opt_out`.
from src.platform.whatsapp.marketing_opt_out import (
    OPT_OUT_SOURCE_META as OPT_OUT_SOURCE_META,
    OPT_OUT_SOURCE_TEXT as OPT_OUT_SOURCE_TEXT,
    MarketingOptOut as MarketingOptOut,
    detect_marketing_opt_out as detect_marketing_opt_out,
    has_recent_marketing_context as has_recent_marketing_context,
    is_opt_out_text as is_opt_out_text,
    is_meta_opt_out_failure as is_meta_opt_out_failure,
    mark_marketing_opt_out as mark_marketing_opt_out,
    marketing_opt_out_info as marketing_opt_out_info,
    opt_out_campaign_id as opt_out_campaign_id,
)

# Aplazamiento del cliente ("les escribo la otra semana"): el ingest de chats
# estampa la fecha de retoma; el ciclo, la central y el watchdog no tocan
# proactivamente hasta esa fecha.
from src.platform.whatsapp.reengagement_deferral import (
    DEFERRAL_KEY as DEFERRAL_KEY,
    DEFERRAL_KIND_OPEN as DEFERRAL_KIND_OPEN,
    OPEN_DEFERRAL_MS as OPEN_DEFERRAL_MS,
    ReengagementDeferral as ReengagementDeferral,
    apply_reengagement_deferral as apply_reengagement_deferral,
    appointment_pending as appointment_pending,
    is_courtesy_text as is_courtesy_text,
    parse_reengagement_deferral as parse_reengagement_deferral,
    fresh_resume_label as fresh_resume_label,
    postponed_view as postponed_view,
    clear_postponement as clear_postponement,
    manual_postpone_until_ms as manual_postpone_until_ms,
    set_manual_postponement as set_manual_postponement,
    register_reengagement_deferral as register_reengagement_deferral,
    reengagement_deferred_until as reengagement_deferred_until,
)

# El send de templates aprobados, para plugins que mandan proactivo (marketing:
# campañas directas). La activity se registra en el worker del plugin; la
# función pura es la unidad testeable sin Temporal. El template DEBE existir en
# el catálogo (`platform/whatsapp/templates/catalog.yaml`) y estar aprobado por
# Meta — la central `evaluate_send` sigue siendo la autoridad del costo.
from src.platform.whatsapp.activities import (
    send_template_to_session as send_template_to_session,
    send_whatsapp_template_activity as send_whatsapp_template_activity,
)
# Tarjeta de un carrusel de plantilla MARKETING (campañas con productos).
from src.platform.whatsapp.dtos import (
    CarouselCard as CarouselCard,
)
from src.platform.whatsapp.templates.registry import (
    CAROUSEL_MAX_CARDS as CAROUSEL_MAX_CARDS,
    CAROUSEL_MIN_CARDS as CAROUSEL_MIN_CARDS,
    carousel_template_name as carousel_template_name,
)
from src.platform.whatsapp.send_policy import (
    LeadState as LeadState,
    SendDecision as SendDecision,
    decide_reengagement as decide_reengagement,
    evaluate_send as evaluate_send,
    lead_state_from_metadata as lead_state_from_metadata,
)

# Guard de ventana de servicio 24h — lo consume el endpoint del operador
# (chats `POST /messages`) para cortar un free-form fuera de ventana antes de
# que Meta lo rechace en silencio. Fail-open cuando la metadata no está poblada.
from src.platform.whatsapp.window import (
    compute_service_window_expiry as compute_service_window_expiry,
    is_in_service_window as is_in_service_window,
    is_service_window_closed as is_service_window_closed,
)

# Foto + texto como mensaje normal (dentro de la ventana 24h), con historial:
# el Agente ETA manda así la foto del pedido listo cuando la conversación está
# abierta (fuera de ventana usa la plantilla con encabezado imagen).
from src.platform.whatsapp.activities import (
    send_photo_message_to_session as send_photo_message_to_session,
)

# Oído `standby` (D1.4, chats): cuando Meta Business Agent controla el hilo,
# los ecos de lo que MBA envió se anotan como outbound pendiente de pricing en
# el episodio activo (mismo log que un send propio; el status con `pricing`
# lo materializa `IngestDeliveryStatus`), y cada inbound del cliente reabre la
# ventana de servicio 24h con `compute_service_window_expiry`.
from src.platform.whatsapp.activities import (
    record_outbound_in_active_episode as record_outbound_in_active_episode,
)
from src.platform.whatsapp.cost import (
    OutboundLogEntry as OutboundLogEntry,
)

# Mensajes interactivos DENTRO de la ventana 24h, con historial y log de
# salientes: el plugin de reseñas abre el formulario de calificación (Flow) y
# manda el botón «Opinar en Google». Fuera de la ventana Meta los rechaza
# (131047) y el caller cae a la plantilla con botón FLOW.
from src.platform.whatsapp.activities import (
    send_cta_url_to_session as send_cta_url_to_session,
    send_flow_to_session as send_flow_to_session,
    # Aviso automático de texto simple («estamos de vacaciones»).
    send_notice_to_session as send_notice_to_session,
)
from src.platform.whatsapp.dtos import (
    InteractiveCTAUrlOutbound as InteractiveCTAUrlOutbound,
    InteractiveFlowOutbound as InteractiveFlowOutbound,
    OutboundResult as OutboundResult,
)

# Los envíos del turno de ventas (motor de decisiones F4): el workflow V2 nace
# importando solo el SDK (P-28). El texto al cliente, el "escribiendo…", el
# evento de Meta del cierre (CAPI) y el flush del outbox de eventos del turno.
# Se registran en el worker de ventas; el workflow solo los agenda.
from src.platform.whatsapp.activities import (
    send_typing_indicator_activity as send_typing_indicator_activity,
    send_whatsapp_message_activity as send_whatsapp_message_activity,
)
from src.platform.whatsapp.capi_activity import (
    flush_capi_outbox_activity as flush_capi_outbox_activity,
    send_capi_event_activity as send_capi_event_activity,
)

# Índice incremental de reactivación (Punto 2, escala): shortlist para el
# snapshot builder + update en el ingest. Asignaciones (no import-as) para
# que ruff no las pode como unused — son la superficie pública del kit. Van al
# final: una asignación entre imports hace que todos los de abajo violen E402.
load_reengagement_index = _reengagement_index.load_index
update_reengagement_index_entry = _reengagement_index.update_index_entry
update_reengagement_index_entries = _reengagement_index.update_index_entries
reengagement_shortlist = _reengagement_index.shortlist_session_ids

# Frecuencia del remarketing: nombres propios del kit (el módulo de platform
# llama `ceiling`/`read_state` a lo que acá es `frequency_ceiling`/…).
frequency_ceiling = _reengagement_frequency.ceiling
read_frequency_state = _reengagement_frequency.read_state
