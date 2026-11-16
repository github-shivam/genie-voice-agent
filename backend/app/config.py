from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    elevenlabs_api_key: str = ""
    elevenlabs_voice_id: str = "21m00Tcm4TlvDq8ikWAM"
    elevenlabs_tts_model: str = "eleven_v4_turbo"
    elevenlabs_stt_model: str = "scribe_v2"
    # Eleven v4 only honours stability and similarity (no style/speed/SSML).
    elevenlabs_stability: float = 0.5
    elevenlabs_similarity: float = 0.75
    # Stream audio to the browser as it is generated. Turn off if the model/endpoint
    # combination rejects /stream; the app then returns the whole clip at once.
    elevenlabs_tts_stream: bool = True
    # ISO code such as "en"; empty lets ElevenLabs decide / auto-detect.
    elevenlabs_language_code: str = ""
    # Comma-separated terms that bias batch transcription. Adds a 20% STT surcharge.
    elevenlabs_keyterms: str = ""

    aws_region: str = "us-east-1"
    kb_id: str = ""
    bedrock_model_id: str = ""

    # Small, fast model that decides whether a question is about a live incident or the
    # knowledge base. Empty turns it off and routing falls back to simple rules.
    intent_model_id: str = "us.anthropic.claude-haiku-5-5"

    # The talking agent: for voice turns it acknowledges the question straight away, handles
    # small talk itself and narrates long waits while the worker (the normal pipeline) works.
    # Empty model id = canned acknowledgements only, with no model call.
    talker_enabled: bool = True
    talker_model_id: str = "us.anthropic.claude-haiku-5-5"
    # Start the knowledge-base search while the routing model is still deciding.
    speculative_retrieval: bool = True

    retrieval_top_k: int = 5
    min_relevance_score: float = 0.35
    voice_max_words: int = 50
    # Voice turns only: speak the answer a sentence at a time, as the model writes it, instead of
    # after the whole spoken field. Faster to start, but a sentence already spoken can no longer be
    # rewritten, so the spoken answer is then whole sentences cut at VOICE_MAX_WORDS.
    spoken_sentence_streaming: bool = False

    # Where live incident data comes from: "dynamodb" (tables mirroring ServiceNow's
    # incident and sys_journal_field tables) or "servicenow" (the real Table API).
    incident_source: str = "dynamodb"
    incident_table: str = "genie_snow_incident"
    journal_table: str = "genie_snow_journal"
    incident_notes_limit: int = 10
    # Local page for editing incidents and adding work notes in the DynamoDB tables. Off by
    # default, only answers requests from this machine, and only works with
    # INCIDENT_SOURCE=dynamodb.
    incident_admin_enabled: bool = False
    # Comma-separated usernames allowed to use that page (case does not matter). Empty = nobody.
    # Anyone can sign up, so list only accounts that already exist: an unused name could be taken.
    incident_admin_users: str = ""
    servicenow_instance_url: str = ""  # e.g. https://dev12345.service-now.com
    servicenow_user: str = ""
    servicenow_password: str = ""

    # Accounts. Signing in is optional: guests can use Genie without a name. With
    # AUTH_REQUIRED=true the chat and speech endpoints reject guests.
    auth_required: bool = False
    # Relative paths are inside the backend folder. The folder holds password hashes and the
    # session secret, so it is git-ignored.
    users_db_path: str = "data/genie.db"
    # Signs the login cookie. Empty = generate one and keep it in data/session_secret, so
    # logins survive a restart.
    session_secret: str = ""
    session_days: int = 14
    # Set true when the site is served over HTTPS so the cookie is never sent in the clear.
    session_cookie_secure: bool = False
    # Per-IP cap on sign-up and log-in attempts.
    auth_rate_limit_per_minute: int = 10

    frontend_origin: str = "http://localhost:5173"
    # Per-IP cap on the endpoints that spend ElevenLabs credits. A voice turn can make several
    # /api/tts calls (acknowledgement, progress lines, answer).
    rate_limit_per_minute: int = 60
    # Per-IP cap on /api/chat and /api/chat/stream, each of which makes several Bedrock calls.
    chat_rate_limit_per_minute: int = 20
    # Threads that answer /api/chat. They are separate from the threads FastAPI shares between
    # every other sync route, so slow questions cannot stall sign-in; extra questions wait.
    chat_workers: int = 16


@lru_cache
def get_settings() -> Settings:
    return Settings()
