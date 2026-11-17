from functools import lru_cache

from pydantic import Field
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

    # The agent (agent.py): a small, fast model that reads each question and decides which tools
    # to use (search the knowledge base, read or find incidents, propose a change), looks at what
    # they return and decides the next step. Empty = no agent: every question is answered from
    # the knowledge base as asked, as when the agent model fails.
    agent_model_id: str = "us.anthropic.claude-haiku-5-5"
    # At most this many agent model calls per question. The tool that writes the final answer
    # (the answer model above) is not counted. The last allowed call can only reply.
    agent_max_steps: int = 3
    # Once a question has taken this long, the agent's next call can only reply.
    agent_time_budget_secs: float = 15.0
    # Let the agent change incidents and add work notes, always after the person confirms the
    # exact change. Only for the owner account and only with INCIDENT_SOURCE=dynamodb. Unlike the
    # incident editor it is not limited to this machine.
    agent_actions_enabled: bool = False
    # Changes waiting for confirmation, one per account, kept in this DynamoDB table (partition
    # key 'user_id' String, TTL on 'expires_at'). scripts/seed_incidents.py creates it.
    agent_actions_table: str = "genie_agent_actions"
    # How long a proposed change can still be confirmed.
    agent_action_ttl_secs: int = 120

    # The talking agent: for voice turns it acknowledges the question straight away, handles
    # small talk itself and narrates long waits while the worker (the normal pipeline) works.
    # Empty model id = canned acknowledgements only, with no model call.
    talker_enabled: bool = True
    talker_model_id: str = "us.anthropic.claude-haiku-5-5"
    # The acknowledgement is only said if no part of the answer has arrived this long into the
    # turn, so a fast answer never waits behind "let me look that up". 0 = as soon as it is ready.
    talker_ack_after_ms: int = 1000
    # An acknowledgement ready later than this no longer sounds like a reaction and is not said.
    talker_ack_max_delay_ms: int = 2000
    # Skip the acknowledgement when recent answers have been arriving faster than the gate above:
    # the TALKER_LATENCY_PERCENTILE of the last TALKER_LATENCY_WINDOW answers (kept in memory per
    # backend instance), once there are at least TALKER_LATENCY_MIN_SAMPLES of them.
    talker_ack_adaptive: bool = False
    talker_latency_window: int = 50
    talker_latency_percentile: float = 50.0
    talker_latency_min_samples: int = 5
    # What any model-written line spoken before or instead of the answer must pass (the
    # acknowledgement, and the replies and offers added later): at most this many words, none of
    # these characters (markdown), and no digits.
    spoken_line_max_words: int = 14
    spoken_line_forbidden_chars: str = "*#`_[]<>|"
    # The talker's model writes the small-talk reply (hello, thanks, goodbye, "what can you do?")
    # in the same call that classifies the message, within these limits and the checks above; the
    # fixed lines remain for when it is off, slow or writes something unusable. The name is still
    # added by personalize.py, never by the model.
    talker_replies_enabled: bool = True
    talker_reply_max_words: int = 40
    # The talker model's output limit: 120 was enough for a category and an acknowledgement; a
    # written reply needs more.
    talker_max_tokens: int = 200
    # Give the agent the list of what Genie can do for this person (from the tool registry), so
    # its replies to out-of-scope questions and things not found can suggest what it can help with.
    respond_capabilities_enabled: bool = True
    # Start the knowledge-base search while the agent is still deciding.
    speculative_retrieval: bool = True

    # Verified topic suggestions (topic_catalog.py). When a knowledge-base search does not answer,
    # the agent is shown the nearest topics from a catalog built offline from the knowledge base
    # (scripts/build_topic_catalog.py), each one checked to be answered by the real pipeline, and may
    # offer them by id. Off = no suggestions; a not-found reply is the plain line. Turn it on only
    # once the table exists and the backend may read it and call the embedding model.
    topic_catalog_enabled: bool = False
    # DynamoDB table: partition key 'version' (String), sort key 'topic_id' (String). The build
    # script creates it.
    topic_catalog_table: str = "genie_topic_catalog"
    # At most this many topics are offered with a not-found reply, and only those at least this
    # similar to the search (cosine similarity of Titan embeddings, from -1 to 1).
    topic_suggestions_k: int = 2
    topic_suggestion_min_score: float = 0.3
    # Embeds catalog questions (when building) and failed searches (when suggesting).
    topic_embedding_model_id: str = "amazon.titan-embed-text-v2:0"
    # Each backend instance keeps the catalog in memory and reads it again after this long.
    topic_catalog_refresh_secs: int = 300
    # Building the catalog: the model that proposes topics from each document (empty =
    # BEDROCK_MODEL_ID), how many per document, the similarity above which two candidates count as
    # the same topic, and the most words a topic's label may have.
    topic_catalog_model_id: str = ""
    topic_catalog_topics_per_doc: int = 4
    topic_catalog_dedup_similarity: float = 0.9
    topic_label_max_words: int = 6
    # The knowledge base's data source, for listing its documents and reading its last sync. Empty =
    # the knowledge base's only data source.
    kb_data_source_id: str = ""

    # Semantic end of turn (eot.py): in voice mode a small model judges, from the words heard so
    # far and the conversation, whether the person has finished speaking, and the browser commits
    # the turn after a pause that fits: short when they have finished, long when they are mid-thought.
    # Off = the fixed pause below, as before. The browser gets these values with its Scribe token.
    eot_enabled: bool = False
    eot_model_id: str = ""  # empty = TALKER_MODEL_ID
    # The pause the browser waits before sending, from "surely finished" to "surely not finished".
    eot_min_silence_ms: int = 500
    eot_max_silence_ms: int = 2500
    # The pause when the detector is off, slow or failed (Scribe's own pause detection).
    eot_fallback_silence_ms: int = 800
    # At or above this probability of having finished, the shortest pause is used.
    eot_complete_threshold: float = 0.7
    # The words heard must stop changing for this long before the detector is asked.
    eot_stable_ms: int = 250
    # An answer from the detector later than this is not waited for: the fixed pause is used.
    # Measured with Haiku on Bedrock: median about 1.2 s, so a shorter timeout mostly falls back.
    eot_timeout_ms: int = 1500
    eot_max_tokens: int = 60
    # With VITE_VOICE_BARGE_IN on, something said while Genie works on a question (and nothing is
    # playing) is judged by a small model (empty = TALKER_MODEL_ID): it goes on with that question
    # (merged into it), is a new question (replaces it) or cancels it. Off, slow or failing = a new
    # question, as before.
    voice_relation_enabled: bool = False
    voice_relation_model_id: str = ""
    voice_relation_timeout_ms: int = 1500
    voice_relation_max_tokens: int = 60
    # Per-IP cap on the turn-taking model calls (end of turn, and what a remark while Genie works
    # means), for the tester. They are not questions, so they never count against the hourly limit.
    turn_taking_rate_limit_per_minute: int = 120
    # Threads for those calls, apart from the chat threads.
    turn_taking_workers: int = 8
    # A question abandoned because the person kept talking (the browser merged the two halves and
    # resent them as one) is not counted against the tester's hourly limit, if the backend saw it
    # abandoned before any answer and the merged question arrives within this time.
    quota_continuation_ttl_secs: int = 120

    retrieval_top_k: int = 5
    min_relevance_score: float = 0.35
    voice_max_words: int = 50
    # What the models are asked to keep the spoken answer to: a conversational turn, well under
    # the hard cap above, so the person can steer with a follow-up instead of sitting through a
    # monologue.
    spoken_target_words: int = 25
    # The answer models may end the spoken answer with one short offer of a next step that the
    # passages or the record hold but the spoken answer did not say ("Want the troubleshooting
    # steps?"). It is added in code, only if it passes the line checks and the whole stays within
    # VOICE_MAX_WORDS.
    spoken_follow_up_enabled: bool = True
    spoken_follow_up_max_words: int = 10
    # The agent may go on with the last grounded answer ("tell me more", "go on"): the answer
    # model is given the same passages (or the incident, read again) and what was already said,
    # and says what comes next. The last grounded answer is kept per account in this DynamoDB
    # table (partition key 'user_id' String, TTL on 'expires_at'; scripts/seed_incidents.py
    # creates it) for this long.
    continue_answer_enabled: bool = True
    continue_answer_ttl_secs: int = 600
    answer_memory_table: str = "genie_answer_memory"

    # The conversation the models see (conversation.py). The browser sends its recent turns; the
    # backend keeps the newest that fit this many tokens (estimated as characters divided by
    # HISTORY_CHARS_PER_TOKEN), no single turn over HISTORY_TURN_TOKEN_LIMIT. The defaults match the
    # old six turns of up to 600 characters.
    history_token_budget: int = 900
    history_turn_token_limit: int = 150
    history_chars_per_token: float = Field(default=4.0, gt=0)
    # For an answer that was spoken in voice mode, show the models what was said aloud (and that a
    # longer written answer was on screen) instead of the written answer.
    history_spoken_for_voice: bool = True
    # Turns that no longer fit are folded into a short summary written by a small model (empty =
    # TALKER_MODEL_ID), for reference only, like the rest of the conversation. It is made in the
    # background and kept in memory (HISTORY_SUMMARY_CACHE_SIZE summaries per backend instance), so
    # it is never waited for and not rewritten every turn.
    history_summary_enabled: bool = True
    history_summary_model_id: str = ""
    history_summary_max_words: int = 80
    history_summary_max_tokens: int = 300
    history_summary_cache_size: int = 256
    # Threads for work done off the answer's path: making summaries, and remembering answers for
    # "tell me more" (each has its own pool of this size).
    background_workers: int = 2
    # Voice turns only: speak the answer a sentence at a time, as the model writes it, instead of
    # after the whole spoken field. Faster to start, but a sentence already spoken can no longer be
    # rewritten, so the spoken answer is then whole sentences cut at VOICE_MAX_WORDS.
    spoken_sentence_streaming: bool = True

    # Where live incident data comes from: "dynamodb" (tables mirroring ServiceNow's
    # incident and sys_journal_field tables) or "servicenow" (the real Table API).
    incident_source: str = "dynamodb"
    incident_table: str = "genie_snow_incident"
    journal_table: str = "genie_snow_journal"
    incident_notes_limit: int = 10
    # Local page for editing incidents and adding work notes in the DynamoDB tables. Off by
    # default, only answers requests from this machine, only works with INCIDENT_SOURCE=dynamodb,
    # and only for the owner account.
    incident_admin_enabled: bool = False
    servicenow_instance_url: str = ""  # e.g. https://dev12345.service-now.com
    servicenow_user: str = ""
    servicenow_password: str = ""

    # Accounts. There is no sign-up and no guest use: only these two accounts can sign in, and
    # every chat, speech and greeting endpoint needs one of them. They are created (or updated)
    # in the users database when the backend starts. An account whose username or password is
    # empty is left out. Usernames are 3-30 letters, digits, dots, hyphens or underscores;
    # passwords 8-128 characters. Keep the passwords out of git: backend/.env locally, Secrets
    # Manager in production. Changing a password signs that account out everywhere.
    # The owner has no question limit and is the only one who may use the incident editor.
    owner_username: str = ""
    owner_password: str = ""
    owner_name: str = "Owner"  # what Genie calls the owner
    # The tester may ask TESTER_QUESTIONS_PER_HOUR questions in any 60 minutes. The count is held
    # in memory, so a restart of the backend clears it.
    tester_username: str = ""
    tester_password: str = ""
    tester_name: str = "Tester"
    tester_questions_per_hour: int = 30
    # Relative paths are inside the backend folder. The folder holds password hashes and the
    # session secret, so it is git-ignored.
    users_db_path: str = "data/genie.db"
    # Signs the login cookie. Empty = generate one and keep it in data/session_secret, so
    # logins survive a restart.
    session_secret: str = ""
    session_days: int = 14
    # Set true when the site is served over HTTPS so the cookie is never sent in the clear.
    session_cookie_secure: bool = False
    # Per-IP cap on log-in attempts. It applies to everyone, the owner too.
    auth_rate_limit_per_minute: int = 10

    frontend_origin: str = "http://localhost:5173"
    # Per-IP cap on the endpoints that spend ElevenLabs credits. A voice turn can make several
    # /api/tts calls (acknowledgement, progress lines, answer). The owner is not limited.
    rate_limit_per_minute: int = 60
    # Per-IP cap on /api/chat and /api/chat/stream, each of which makes several Bedrock calls.
    # It applies to the tester on top of the hourly limit; the owner is not limited.
    chat_rate_limit_per_minute: int = 20
    # Threads that answer /api/chat. They are separate from the threads FastAPI shares between
    # every other sync route, so slow questions cannot stall sign-in; extra questions wait.
    chat_workers: int = 16


@lru_cache
def get_settings() -> Settings:
    return Settings()
