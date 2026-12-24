"""Modo vacaciones (operador, 2026-12-24): «que el robot responda que estamos
en vacaciones y que volvemos el 25 de enero del 2027», gastando lo menos posible.

Contrato, con `VACATION_UNTIL` puesto:
  * quien escribe recibe UN aviso fijo con la fecha, sin LLM ni Jev;
  * el bot de ventas no toma el turno, no se abre episodio ni se programa el
    watchdog (la reactivación lo vería como «lead frío»);
  * el mensaje queda en el chat (con la foto o el PDF) para que el equipo lo vea;
  * el mismo cliente no recibe el aviso otra vez en 24 h;
  * la baja («NO MÁS») se sigue respetando;
  * nadie cambia de manos: ni la ruta ni la etiqueta se tocan;
  * el día del regreso el aviso se apaga solo.
Sin `VACATION_UNTIL`, todo sigue como siempre.
"""
from __future__ import annotations

import asyncio
from dataclasses import asdict
from typing import Any

import pytest

import src.plugins.chats.agent.sales.use_cases.ingest_inbound_message as ingest_mod
from src.platform.whatsapp.dtos import OutboundResult
from src.platform.whatsapp.window import SERVICE_WINDOW_MS
from src.plugins.chats.agent.sales.config.vacation import vacation_notice
from src.plugins.chats.agent.sales.contracts import TURN_TRANSCRIBE, IngestRequest
from src.plugins.chats.agent.sales.parsers import WhatsAppMessage
from src.plugins.chats.agent.sales.use_cases.ingest_inbound_message import IngestInboundMessage
from tests.plugins.chats.test_ingest_window_from_customer_time import (
    _SID,
    _Dispatch,
    _factory,
    _History,
    _LoadOrStart,
    _Metadata,
)

_NOW_MS = 1_798_200_000_000  # 2026-12-25
_BACK_MS = 1_800_853_200_000  # 2027-01-25 00:00 en Bogotá
_HOUR_MS = 3_600_000
_NOTICE = "Hola, estamos de vacaciones y volvemos el 25 de enero de 2027."


class _Readings:
    """Las lecturas del cliente cuestan (Jev): en vacaciones nadie las pide."""

    def __init__(self) -> None:
        self.asked = 0

    async def read(self, inbound: Any) -> Any:
        self.asked += 1
        raise RuntimeError("sin lecturas")

    read_ack = read


class _WhatsApp:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.accepts = True

    async def send_notice(self, session_id: str, text: str, **_: Any) -> OutboundResult:
        if not self.accepts:
            return OutboundResult(wa_message_id=None, ok=False, error="131047")
        self.sent.append((session_id, text))
        return OutboundResult(wa_message_id=f"wamid.OUT{len(self.sent)}", ok=True)


class _Shop:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now_ms = _NOW_MS
        self.history, self.bot, self.metadata = _History(), _LoadOrStart(), _Metadata()
        self.whatsapp, self.dispatch, self.readings = _WhatsApp(), _Dispatch(), _Readings()
        monkeypatch.setattr(ingest_mod, "_now_ms", lambda: self.now_ms)
        monkeypatch.setattr(ingest_mod, "dispatch_envelope_with_client", self.dispatch.record)
        monkeypatch.setattr(ingest_mod, "send_notice_to_session", self.whatsapp.send_notice, raising=False)
        self.use_case = IngestInboundMessage(
            history_store=self.history,  # type: ignore[arg-type]
            load_session=self.bot,  # type: ignore[arg-type]
            metadata_store=self.metadata,  # type: ignore[arg-type]
            temporal_client_factory=_factory,  # type: ignore[arg-type]
            readings=self.readings,  # type: ignore[arg-type]
        )

    async def receive(self, message: WhatsAppMessage) -> None:
        await self.use_case.execute(message)
        for _ in range(6):
            await asyncio.sleep(0)


@pytest.fixture
def shop(monkeypatch: pytest.MonkeyPatch) -> _Shop:
    monkeypatch.setenv("VACATION_UNTIL", "2027-01-25")
    monkeypatch.setenv("VACATION_MESSAGE", "Hola, estamos de vacaciones y volvemos el {fecha}.")
    return _Shop(monkeypatch)


def _message(now_ms: int = _NOW_MS, **fields: Any) -> WhatsAppMessage:
    base: dict[str, Any] = {
        "message_id": f"wamid.IN{now_ms}",
        "from_number": _SID.removeprefix("wa_"),
        "phone_number_id": "PID",
        "text": "Hola, ¿tienen velas de vainilla?",
        "media": None,
        "timestamp": str(now_ms // 1000),
    }
    return WhatsAppMessage(**{**base, **fields})


@pytest.mark.asyncio
async def test_a_customer_gets_the_notice_and_the_sales_bot_stays_asleep(shop: _Shop) -> None:
    await shop.receive(_message())

    assert shop.whatsapp.sent == [(_SID, _NOTICE)]
    assert shop.bot.calls == []
    assert shop.dispatch.event_types == []
    assert shop.readings.asked == 0
    assert shop.history.events == [(_SID, "Hola, ¿tienen velas de vainilla?")]  # el equipo lo ve
    meta = shop.metadata.read(_SID)
    assert not meta.get("episodes")
    assert meta["service_window_expires_at_ms"] == _NOW_MS + SERVICE_WINDOW_MS


@pytest.mark.asyncio
async def test_the_same_customer_is_not_told_twice_in_a_day(shop: _Shop) -> None:
    await shop.receive(_message())
    shop.now_ms = _NOW_MS + 5 * _HOUR_MS
    await shop.receive(_message(shop.now_ms, text="¿Hola?"))
    assert len(shop.whatsapp.sent) == 1
    assert len(shop.history.events) == 2  # su segundo mensaje igual queda en el chat

    shop.now_ms = _NOW_MS + 25 * _HOUR_MS
    await shop.receive(_message(shop.now_ms, text="Buenas"))
    assert len(shop.whatsapp.sent) == 2


@pytest.mark.asyncio
async def test_if_whatsapp_rejects_the_notice_the_next_message_tries_again(shop: _Shop) -> None:
    shop.whatsapp.accepts = False
    await shop.receive(_message())

    shop.whatsapp.accepts = True
    shop.now_ms = _NOW_MS + _HOUR_MS
    await shop.receive(_message(shop.now_ms))
    assert shop.whatsapp.sent == [(_SID, _NOTICE)]


@pytest.mark.asyncio
async def test_a_message_that_arrives_with_its_window_closed_gets_no_notice(shop: _Shop) -> None:
    """Meta rechaza el texto libre fuera de las 24 h (131047)."""
    await shop.receive(_message(_NOW_MS - 3 * 24 * _HOUR_MS))

    assert shop.whatsapp.sent == []
    assert len(shop.history.events) == 1


@pytest.mark.asyncio
async def test_a_photo_is_kept_for_the_team_without_paying_for_vision(shop: _Shop, monkeypatch) -> None:
    async def _persist(session_id: str, media_id: str, mime_type: str | None):
        return (f"/media/{media_id}.jpg", f"{media_id}.jpg")

    async def _vision(request: IngestRequest) -> None:
        raise AssertionError("en vacaciones no se describe la foto")

    monkeypatch.setattr(shop.use_case, "_persist_inbound_image", _persist)
    monkeypatch.setattr(shop.use_case, "describe_image", _vision)

    await shop.receive(_message(
        text=None, msg_type="image", media={"type": "image", "id": "MEDIA1", "mime_type": "image/jpeg", "caption": "¿tienen esta?"},
    ))

    [(_, text)] = shop.history.events
    assert "¿tienen esta?" in text
    assert shop.history.kwargs[0]["image_url"] == "/media/MEDIA1.jpg"
    assert shop.metadata.read(_SID)["media_index"][0]["media_id"] == "MEDIA1"
    assert shop.whatsapp.sent == [(_SID, _NOTICE)]
    assert shop.metadata.read(_SID).get("active_route") != "humano"


@pytest.mark.asyncio
async def test_a_pdf_is_kept_and_nobody_promises_to_review_it(shop: _Shop, monkeypatch) -> None:
    async def _persist(session_id: str, media_id: str, mime_type: str | None):
        return (f"/media/{media_id}.pdf", f"{media_id}.pdf")

    promised: list[str] = []

    async def _send_once(parsed: Any, text: str) -> None:
        promised.append(text)

    monkeypatch.setattr(shop.use_case, "_persist_inbound_document", _persist)
    monkeypatch.setattr(shop.use_case, "_send_once", _send_once)

    await shop.receive(_message(
        text=None, msg_type="document",
        media={"type": "document", "id": "DOC1", "mime_type": "application/pdf", "filename": "pago.pdf"},
    ))

    assert shop.history.kwargs[0]["document_url"] == "/media/DOC1.pdf"
    assert promised == []
    assert shop.whatsapp.sent == [(_SID, _NOTICE)]


@pytest.mark.asyncio
async def test_a_voice_note_is_still_transcribed_so_its_content_is_not_lost(shop: _Shop) -> None:
    """Del audio solo se guarda la transcripción: sin ella el equipo no sabría
    qué dijo el cliente, y Meta borra el archivo antes del 25 de enero."""
    request = IngestRequest(message=asdict(
        _message(text=None, msg_type="audio", audio={"id": "AUD1", "mime_type": "audio/ogg", "voice": True})
    ))
    state = await shop.use_case.read_state(request)
    turn = await shop.use_case.prepare_turn(request, state)

    assert turn.outcome == TURN_TRANSCRIBE


@pytest.mark.asyncio
async def test_an_opt_out_is_honored_and_gets_no_notice(shop: _Shop) -> None:
    await shop.receive(_message(text="NO MÁS"))

    assert shop.metadata.read(_SID)["marketing_opt_out"]
    assert shop.whatsapp.sent == []


@pytest.mark.asyncio
async def test_a_conversation_with_the_team_stays_with_the_team(shop: _Shop) -> None:
    episodes = [{"episode_id": "ep_003", "started_at_ms": _NOW_MS - _HOUR_MS, "closed_at_ms": None}]
    shop.metadata.store[_SID] = {"active_route": "humano", "tag": "HUMANO", "episodes": episodes}

    await shop.receive(_message())

    meta = shop.metadata.read(_SID)
    assert (meta["active_route"], meta["tag"], meta["episodes"]) == ("humano", "HUMANO", episodes)
    assert shop.whatsapp.sent == [(_SID, _NOTICE)]


@pytest.mark.parametrize("answer", ["no_entendido", "se_cae"])
@pytest.mark.asyncio
async def test_a_voice_note_nobody_could_transcribe_gets_the_notice_not_a_request_to_write(
    shop: _Shop, monkeypatch, answer: str
) -> None:
    """«¿Me lo escribes en un mensaje?» promete que alguien lo lee ahora."""
    from src.platform.audio import composition
    from src.platform.audio.dtos import TranscriptionResult

    class _Port:
        async def transcribe(self, _: Any) -> TranscriptionResult:
            if answer == "se_cae":
                raise RuntimeError("proveedor caído")
            return TranscriptionResult(text="", ok=False, error="empty")

    asked_to_write: list[str] = []

    async def _send_once(parsed: Any, text: str) -> None:
        asked_to_write.append(text)

    monkeypatch.setattr(composition, "get_audio_transcription_port", lambda: _Port())
    monkeypatch.setattr(shop.use_case, "_send_once", _send_once)

    await shop.receive(_message(
        text=None, msg_type="audio", audio={"id": "AUD1", "mime_type": "audio/ogg", "voice": True},
    ))

    assert asked_to_write == []
    [(_, text)] = shop.history.events
    assert "nota de voz" in text  # el equipo sabe que hubo un audio
    assert shop.whatsapp.sent == [(_SID, _NOTICE)]


@pytest.mark.asyncio
async def test_the_day_the_shop_is_back_the_bot_sells_again_by_itself(shop: _Shop) -> None:
    """25 de enero, 00:00 en Bogotá (05:00 UTC): un aviso que diga «volvemos el
    25» ya no es cierto, aunque nadie haya cambiado la configuración."""
    shop.now_ms = _BACK_MS - 60_000
    await shop.receive(_message(shop.now_ms))
    assert (len(shop.whatsapp.sent), len(shop.bot.calls)) == (1, 0)

    shop.now_ms = _BACK_MS
    await shop.receive(_message(shop.now_ms))
    assert (len(shop.whatsapp.sent), len(shop.bot.calls)) == (1, 1)


@pytest.mark.parametrize("until", [None, "", "off", "PLACEHOLDER_set_out_of_band", "25 de enero"])
def test_without_a_valid_date_the_bot_sells_as_always(until: str | None) -> None:
    env = {} if until is None else {"VACATION_UNTIL": until}
    assert vacation_notice(_NOW_MS, {**env, "VACATION_MESSAGE": "Volvemos el {fecha}."}) is None


def test_the_date_is_written_the_way_people_say_it() -> None:
    env = {"VACATION_UNTIL": "2027-02-01", "VACATION_MESSAGE": "Volvemos el {fecha}."}
    assert vacation_notice(_NOW_MS, env) == "Volvemos el 1 de febrero de 2027."


def test_a_date_without_a_message_is_not_a_vacation() -> None:
    """Sin texto no hay qué decir: el bot sigue vendiendo en vez de callarse."""
    assert vacation_notice(_NOW_MS, {"VACATION_UNTIL": "2027-01-25"}) is None
