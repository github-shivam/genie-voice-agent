import asyncio
import contextvars
import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from urllib.parse import quote

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import Depends, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response, StreamingResponse

from . import actions, eot, llm, personalize, quota, talker, topic_catalog, turn, users
from . import elevenlabs_client as eleven
from .admin import router as admin_router
from .auth import current_user
from .auth import router as auth_router
from .config import get_settings
from .conversation import conversation
from .conversation import render as conversation_render
from .incident_sources import IncidentSourceError
from .pipeline import run_chat
from .quota import chat_guard, speech_guard, turn_taking_guard
from .quota import router as quota_router
from .schemas import (
    ChatRequest,
    ChatResponse,
    EndOfTurnRequest,
    EndOfTurnResponse,
    GreetingResponse,
    RelationRequest,
    RelationResponse,
    SttResponse,
    SttTokenResponse,
    TtsRequest,
    TurnTakingConfig,
)
from .tts_text import normalize_for_speech

log = logging.getLogger("voice_ai_genie")
if not log.handlers:  # uvicorn only configures its own loggers
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(levelname)s:     %(message)s"))
    log.addHandler(_handler)
    log.setLevel(logging.INFO)

# Carries the text that was actually synthesized (after normalization), URL-encoded. The browser
# compares what its microphone hears against this, not against the raw text, to spot Genie's echo.
SPOKEN_TEXT_HEADER = "X-Spoken-Text"

@asynccontextmanager
async def lifespan(app: FastAPI):
    # The owner and tester accounts come from config; bad settings stop the backend here.
    ready = users.sync_accounts(get_settings())
    log.info("Accounts ready: %s", ", ".join(u.role for u in ready) or "none")
    if get_settings().topic_catalog_enabled:
        # Reports a missing table or permission once, and a catalog older than the last sync,
        # without holding up startup.
        threading.Thread(target=_check_topic_catalog, daemon=True, name="topic-catalog").start()
    yield


def _check_topic_catalog() -> None:
    try:
        topic_catalog.check_at_startup()
    except Exception:
        log.exception("Could not check the topic catalog")


app = FastAPI(title="Voice AI Genie", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[get_settings().frontend_origin],
    allow_credentials=True,  # the login cookie
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=[SPOKEN_TEXT_HEADER],  # a cross-origin page may read what was really spoken
)

app.include_router(actions.router)
app.include_router(admin_router)
app.include_router(auth_router)
app.include_router(quota_router)

MAX_AUDIO_BYTES = 10 * 1024 * 1024


def _voice_error(e: eleven.ElevenLabsError, what: str) -> HTTPException:
    """Turn an ElevenLabs failure into a status the UI can act on."""
    if e.status == 429:
        return HTTPException(429, "The voice service is busy. Please try again in a moment.")
    if e.status is None or e.status >= 500:
        return HTTPException(503, f"{what} is temporarily unavailable. Please try again.")
    return HTTPException(502, f"{what} failed")


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post(
    "/api/stt",
    response_model=SttResponse,
    dependencies=[Depends(speech_guard)],
)
def stt(file: UploadFile = File(...)):
    audio = file.file.read(MAX_AUDIO_BYTES + 1)
    if not audio:
        raise HTTPException(400, "Empty audio")
    if len(audio) > MAX_AUDIO_BYTES:
        raise HTTPException(413, "Audio too large")
    try:
        text = eleven.transcribe(
            audio, file.content_type or "audio/webm", file.filename or "audio.webm"
        )
    except eleven.ElevenLabsError as e:
        log.error("STT error: %s", e)
        raise _voice_error(e, "Speech-to-text")
    if not text:
        raise HTTPException(422, "No speech detected")
    return SttResponse(transcript=text)


@app.post(
    "/api/stt/token",
    response_model=SttTokenResponse,
    dependencies=[Depends(speech_guard)],
)
def stt_token():
    s = get_settings()
    try:
        token = eleven.realtime_scribe_token()
    except eleven.ElevenLabsError as e:
        log.error("STT token error: %s", e)
        raise _voice_error(e, "Speech-to-text")
    return SttTokenResponse(
        token=token,
        language_code=s.elevenlabs_language_code or None,
        keyterms=eleven.realtime_keyterms(),
        turn_taking=TurnTakingConfig(
            enabled=eot.detector(s) is not None,
            stable_ms=s.eot_stable_ms,
            timeout_ms=s.eot_timeout_ms,
            fallback_silence_ms=s.eot_fallback_silence_ms,
            max_silence_ms=max(s.eot_max_silence_ms, s.eot_fallback_silence_ms),
            relation_enabled=bool(eot.relation_model(s)),
            relation_timeout_ms=s.voice_relation_timeout_ms,
        ),
    )


@app.post(
    "/api/voice/relation",
    response_model=RelationResponse,
    dependencies=[Depends(turn_taking_guard)],
)
async def voice_relation(req: RelationRequest):
    """What a remark made while Genie works on a question means: it goes on with that question,
    is a new one, or cancels it. Never fails: off, slow or broken means a new question."""
    s = get_settings()
    if not eot.relation_model(s):
        return RelationResponse(relation="new_question", source="off")
    with conversation(req.history, summarize=False):
        history = conversation_render()
    future = asyncio.get_running_loop().run_in_executor(
        _turn_taking_pool, eot.relation, req.previous, req.utterance, history
    )
    done, _ = await asyncio.wait({future}, timeout=s.voice_relation_timeout_ms / 1000)
    got = future.result() if done else None
    if not done:
        log.info("Remark while working: no answer within %d ms, a new question", s.voice_relation_timeout_ms)
    return RelationResponse(relation=got or "new_question", source="model" if got else "fallback")


# The turn-taking model calls run on threads of their own, so a slow one never holds up a question.
_turn_taking_pool = ThreadPoolExecutor(
    max_workers=get_settings().turn_taking_workers, thread_name_prefix="turn-taking"
)


@app.post(
    "/api/voice/end-of-turn",
    response_model=EndOfTurnResponse,
    dependencies=[Depends(turn_taking_guard)],
)
async def end_of_turn(req: EndOfTurnRequest):
    """Has the person finished speaking? The probability, and how long a pause to wait for before
    the browser sends the turn. Never fails: when the detector is off, slow or broken the answer is
    the fixed pause."""
    s = get_settings()
    d = eot.detector(s)
    if d is None:
        return EndOfTurnResponse(wait_ms=eot.wait_ms(None, s), source="off")
    with conversation(req.history, summarize=False):
        history = conversation_render()
    # Not wait_for: that would wait for the model call to finish before giving up on it.
    future = asyncio.get_running_loop().run_in_executor(
        _turn_taking_pool, eot.predict, req.partial, history, d
    )
    done, _ = await asyncio.wait({future}, timeout=s.eot_timeout_ms / 1000)
    if done:
        p = future.result()
    else:
        log.info("End of turn: no answer within %d ms, using the fixed pause", s.eot_timeout_ms)
        p = None
    return EndOfTurnResponse(
        probability=p, wait_ms=eot.wait_ms(p, s), source="model" if p is not None else "fallback"
    )


def _chat_error(e: IncidentSourceError | BotoCoreError | ClientError) -> HTTPException:
    if isinstance(e, IncidentSourceError):
        log.error("Incident source error: %s", e)
        if e.status == 429 or e.status is None or e.status >= 500:
            return HTTPException(503, "Incident data is temporarily unavailable. Please try again.")
        return HTTPException(502, "Incident lookup failed")
    log.error("AWS error: %s", e)
    return HTTPException(502, "Knowledge base or incident data request failed")


def _address(req: ChatRequest, user: users.User) -> personalize.Address:
    """Who is being spoken to: the signed-in user's name."""
    return personalize.Address(user.name, since_name=req.since_name, hour=req.local_hour)


@app.get("/api/greeting", response_model=GreetingResponse)
def greeting(hour: int | None = Query(default=None, ge=0, le=23), user=Depends(current_user)):
    """What Genie says when a voice conversation opens: good morning, afternoon or evening for
    the browser's local `hour`, with the person's name."""
    return GreetingResponse(
        text=personalize.session_greeting(personalize.Address(user.name, hour=hour))
    )


# /api/chat answers in its own threads. As a plain `def` route it would hold one of the 40 threads
# FastAPI shares between every sync route and dependency for the whole Bedrock call, so 40 slow
# questions would stall sign-in and everything else. Questions beyond CHAT_WORKERS wait their turn.
_chat_pool = ThreadPoolExecutor(max_workers=get_settings().chat_workers, thread_name_prefix="chat")


@app.post("/api/chat", response_model=ChatResponse)
async def chat(req: ChatRequest, user=Depends(chat_guard)):
    def work() -> ChatResponse:
        with conversation(req.history), personalize.use(_address(req, user)), actions.acting_as(user):
            return run_chat(req.message, req.incident_context)  # already stripped (ChatRequest)

    try:
        return await asyncio.get_running_loop().run_in_executor(
            _chat_pool, contextvars.copy_context().run, work
        )
    except (IncidentSourceError, BotoCoreError, ClientError) as e:
        raise _chat_error(e)


# How often the stream looks up from waiting for the worker to check that the browser is still there.
DISCONNECT_POLL_SECS = 0.5


def _ms(value: int | None) -> str:
    return "none" if value is None else f"{value} ms"


@app.post("/api/chat/stream")
async def chat_stream(req: ChatRequest, request: Request, user=Depends(chat_guard)):
    """Same answer as /api/chat, sent as newline-delimited JSON events while it is written.

    `spoken` (once) carries the full text to read aloud as soon as the model has written
    it, so speech can start while `answer` events are still streaming in. With
    SPOKEN_SENTENCE_STREAMING (voice requests only) the spoken text instead arrives as one
    `spoken_part` event per finished sentence, and `done`'s `spoken` is exactly their join. `done` carries
    the final response, identical to /api/chat's. Failures after the response has started
    arrive as an `error` event.

    For a voice request the talking agent runs next to the worker and may add `say` events
    (kind ack, progress, waiting or chat): short lines to speak while the answer is being
    prepared. They are dropped once the answer starts. Small talk is answered by the talker
    alone, as a `say` followed by `done`.

    If the browser closes the stream before the turn is over (the person interrupted, or asked
    something else, or left) the turn is cancelled: the worker stops at its next checkpoint and
    closes the model's stream, so nothing more is paid for.
    """
    message = req.message  # already stripped (ChatRequest)
    # The worker and talker threads hand events to the event loop, so waiting for the next one
    # holds no thread. (A blocking queue.get in asyncio.to_thread held one of the loop's few
    # default-executor threads per open stream for the whole turn.)
    loop = asyncio.get_running_loop()
    events: asyncio.Queue[dict | None] = asyncio.Queue()
    state = turn.TurnState()
    # When the first line to speak and the first piece of the answer to speak went out, for the
    # "Turn timing" log line (ms since the request arrived).
    timing: dict[str, int] = {}

    def put(event: dict | None) -> None:
        if event is not None:
            kind = event.get("type")
            if kind == "say":
                timing.setdefault("say", state.elapsed_ms())
            elif kind in ("spoken", "spoken_part"):
                timing.setdefault("answer", state.elapsed_ms())
        try:
            loop.call_soon_threadsafe(events.put_nowait, event)
        except RuntimeError:
            pass  # the event loop has closed (server shutdown): nobody is reading any more

    quota.question_started(request, user, req.request_id, req.continues)
    address = _address(req, user)
    agent = (
        talker.Talker(state, put, address=address)
        if req.voice and get_settings().talker_enabled
        else None
    )

    spoke_parts: list[str] = []  # set once the first piece of the spoken answer has gone out
    sentences = req.voice and get_settings().spoken_sentence_streaming

    def listener(kind: str, text: str):
        if kind == "progress":
            if agent:
                agent.progress(text)
            return
        if not state.claim("worker"):
            return  # the talker answered this turn
        if kind == "spoken" or (kind == "spoken_part" and not spoke_parts):
            spoke_parts.append(kind)
            log.info("Worker spoke after %d ms", state.elapsed_ms())
            if agent:
                talker.worker_latency().record(state.elapsed_ms())
        put({"type": kind, "text": text})

    def work():
        talker_thread = None
        try:
            with conversation(req.history), personalize.use(address), actions.acting_as(
                user
            ), llm.listening(listener, sentences=sentences), turn.cancellable(state.cancelled.is_set):
                if agent:
                    # The talker needs the conversation history, which lives in this context.
                    talker_thread = threading.Thread(
                        target=contextvars.copy_context().run,
                        args=(agent.run, message, req.incident_context),
                        daemon=True,
                    )
                    talker_thread.start()
                response = run_chat(message, req.incident_context)
            if state.abandoned.is_set():
                log.info("Turn cancelled after %d ms", state.elapsed_ms())
            elif state.claim("worker"):
                log.info("Worker finished after %d ms", state.elapsed_ms())
                if agent and not spoke_parts:  # nothing was streamed: the answer starts now
                    talker.worker_latency().record(state.elapsed_ms())
                put({"type": "done", "response": response.model_dump()})
        except turn.TurnCancelled:
            # The talker has answered this turn, or the browser abandoned it.
            if state.abandoned.is_set():
                log.info("Turn cancelled after %d ms", state.elapsed_ms())
        except (IncidentSourceError, BotoCoreError, ClientError) as e:
            if state.claim("worker"):
                err = _chat_error(e)
                put({"type": "error", "status": err.status_code, "message": err.detail})
        except Exception:
            log.exception("Chat stream failed")
            if state.claim("worker"):
                put({"type": "error", "status": 500, "message": "Could not get an answer"})
        finally:
            state.finished.set()
            if talker_thread and state.owner == "talker":
                talker_thread.join(timeout=5)  # its answer must be queued before the stream ends
            # Abandoned with nothing answered (only filler lines, at most): a merged question that
            # continues this one may give it back.
            quota.question_ended(user, req.request_id, state.abandoned.is_set() and state.owner is None)
            log.info(
                "Turn timing: first say %s, first answer to speak %s, %s after %d ms",
                _ms(timing.get("say")),
                _ms(timing.get("answer")),
                "cancelled" if state.abandoned.is_set() else "done",
                state.elapsed_ms(),
            )
            put(None)

    async def body():
        threading.Thread(target=work, daemon=True).start()
        try:
            while True:
                try:
                    # The timeout is what notices a browser that has gone away while the worker
                    # is still busy.
                    event = await asyncio.wait_for(events.get(), DISCONNECT_POLL_SECS)
                except asyncio.TimeoutError:
                    if await request.is_disconnected():
                        break
                    continue
                if event is None:
                    break
                yield json.dumps(event) + "\n"
        finally:
            # Reached when the stream ends, and also when the response task is cancelled because
            # the browser disconnected. Only a turn still in progress needs cancelling.
            if not state.finished.is_set():
                state.abandon()

    return StreamingResponse(
        body(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/tts", dependencies=[Depends(speech_guard)])
def tts(req: TtsRequest):
    text = normalize_for_speech(req.text)
    headers = {SPOKEN_TEXT_HEADER: quote(text)}
    try:
        if get_settings().elevenlabs_tts_stream:
            return StreamingResponse(
                eleven.synthesize_stream(text), media_type="audio/mpeg", headers=headers
            )
        return Response(content=eleven.synthesize(text), media_type="audio/mpeg", headers=headers)
    except eleven.ElevenLabsError as e:
        log.error("TTS error: %s", e)
        raise _voice_error(e, "Text-to-speech")
