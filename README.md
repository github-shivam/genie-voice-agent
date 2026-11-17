# Voice AI Genie

Chat app where you ask by text or voice and get answers as text and voice. Answers come from an AWS Bedrock Knowledge Base, or, when you ask about an incident, from live incident data (see [Live incident updates](#live-incident-updates)). The text answer can be as long as needed. The spoken answer is a complete answer of at most 50 words. Voice mode is a hands-free conversation you can interrupt by talking over it.

- **Frontend:** React + Vite (`frontend/`)
- **Backend:** FastAPI (`backend/`), using Bedrock (retrieve + converse) and ElevenLabs (speech-to-text and text-to-speech)
- **Accounts:** two fixed accounts set in config (an owner with no limits, and a tester limited to 30 questions an hour), stored in a local SQLite file (see below)

## Architecture
![Voice AI Genie architecture: browser, FastAPI backend and the services behind it](diagrams/architecture.svg)

The browser talks to the FastAPI backend for everything except live speech, which goes straight to ElevenLabs over a WebSocket (using a single-use token from the backend). A chat turn runs the **worker**, an AI agent that decides which tools to use (search the Knowledge Base, read or find incidents, propose a change) and keeps going until it has the answer (see [The agent](#the-agent)), and, for voice, the **talker** beside it; `turn.py` lets only one of them answer. Accounts and the login cookie are local (SQLite in `backend/data`), and the incident editor writes to the same incident data the worker reads. The diagram is `diagrams/architecture.svg` (with a PNG next to it); `diagrams/make_architecture.py` regenerates it.

## Accounts and personalization
There is **no sign-up and no guest use**. Exactly two accounts exist, and their usernames, passwords and names are set in config (`backend/.env` locally, Secrets Manager in production; never in git):

| Account | Settings | Limits |
|---|---|---|
| **Owner** | `OWNER_USERNAME`, `OWNER_PASSWORD`, `OWNER_NAME` | None: no hourly limit and no per-IP caps on chat or speech. The only account that may use the incident editor |
| **Tester** | `TESTER_USERNAME`, `TESTER_PASSWORD`, `TESTER_NAME` | `TESTER_QUESTIONS_PER_HOUR` questions (default 30) in any 60 minutes, plus the per-IP caps |

- **Where the accounts come from.** When the backend starts it creates both accounts in the users database, or brings an existing one's name and password up to date. Changing a password signs that account out everywhere. An account whose username or password is empty is left out (with a warning in the log); a password under 8 characters, a username that is not 3 to 30 letters, digits, dots, hyphens or underscores, or the same username for both stops the backend with a message naming the setting. Accounts made through the old sign-up stay in the file but can no longer sign in, and their old logins stop working.
- **The tester's limit.** A question is one message to Genie, typed or spoken (one call to `/api/chat` or `/api/chat/stream`). It counts when it is sent, so a cancelled or failed question still counts; a question refused for asking too fast does not. One exception: when voice mode merges a question with what you went on to say after a pause (see [Voice mode](#voice-mode)), the abandoned first half is given back, so the merged question costs one. The browser marks the merged request as continuing the first one's id, and the backend gives the first one back only if it saw that request abandoned before anything was answered, within `QUOTA_CONTINUATION_TTL_SECS` (default 120), once, and for the same account. The per-IP chat cap still counts both requests. Speech (`/api/tts`, `/api/stt`) does not count. The 31st question within an hour gets a 429 with a `Retry-After` header and "You've used your 30 questions for this hour. You can ask again in N minutes." The count is kept in memory, so restarting the backend clears it. The header shows the tester "18 of 30 questions left this hour", or "Limit reached. Next question in 12 min" (from `GET /api/auth/usage`); the owner sees no counter.
- **Signing in.** Whenever nobody is signed in the page shows the sign-in card (username and password), and every chat, speech and greeting endpoint returns 401. There is no email, so a forgotten password is changed in config.
- **The account menu.** When you are signed in, the header shows your name with a user icon. Click it to open a menu with **Edit incidents** (only for the owner, when the incident editor is switched on, see below) and **Sign out**. It works from the keyboard (arrow keys, Home and End, Esc closes it) and shows just the icon on a narrow screen.
- Accounts live in a local SQLite file (`USERS_DB_PATH`, default `backend/data/genie.db`, git-ignored). Passwords are hashed with scrypt. Login is a signed `HttpOnly` cookie, valid for `SESSION_DAYS`; the signing secret comes from `SESSION_SECRET` or is generated once into `backend/data/session_secret`. Signing out clears the cookie and gives the account a new session key, so any copy of the cookie stops working too; this signs the account out on every device. Never commit `backend/data/`.
- **Why the app can open straight on the chat after a restart:** restarting the server does not sign anyone out (the cookie and its secret survive). To see the sign-in card, sign out, use a private window, or clear the site's data.
- **Greeting:** opening voice mode makes Genie greet first for the time of day on the browser's clock ("Good morning, Shivam. What can I help you with?"), then listen. It is skipped if voice mode was closed less than a minute ago.
- **When the name is used** (`personalize.py`) is decided in code, not by a model, so it is not tacked onto every reply. It is said in greetings and goodbyes, in thanks, apologies ("Sorry, Shivam. I couldn't find that…") and "which one do you mean?" questions, and occasionally in the quick acknowledgement, each only if enough questions have passed since it was last said, and at most once per turn. It is **never** used in, or sent to the models that write, the answers themselves.
- Greetings and goodbyes also follow the time of day ("Have a great afternoon").
- Text-to-speech may mispronounce some names.

## Voice mode
The mic button opens a full-screen voice conversation (`VoiceOverlay.jsx`). It runs as a loop with no re-tapping: **listening → thinking → speaking → listening again**. Pause when you're done and Genie answers; tap the orb to send early. **Captions** shows or hides the live transcript and the spoken reply (remembered in the browser). **Mute mic** pauses the loop, and **End** (or Esc) returns to the text chat, which keeps the whole conversation. If the mic hears nothing for a while the session pauses instead of listening forever. If realtime transcription can't start, it falls back to record-and-upload and you tap the orb when you finish speaking.

- **One microphone session per conversation.** The microphone and the Scribe connection open once when voice mode opens (after the greeting is queued) and stay open until voice mode closes, the mic is muted or the connection fails. Each committed transcript is one turn; the connection is not closed after it. Every new capture stream makes the browser's echo cancellation start over, which is when Genie's own voice used to leak in the most. What happens to a transcript is decided in `App.jsx` (`onCommitted`) from what Genie is doing, not by opening or closing the mic. A long conversation outlives one Scribe session (it has a time limit); the app then reconnects silently.
- **To interrupt, just start talking while Genie is speaking** (or tap the orb). What you were saying becomes your next question. Genie's own voice is told apart from yours in three ways:
  1. Browser echo cancellation (the one long-lived stream above).
  2. **Echo check** (`echo.js`): what the microphone heard is compared with the text that was *actually spoken*, in order. `/api/tts` expands numbers, abbreviations and URLs to words and returns that text in an `X-Spoken-Text` header, so "P1" and "3" match what Scribe heard. Only runs of three or more words in Genie's order count (one misheard word is allowed), and it only applies to a clip that is playing or ended in the last 1.5 s (`ECHO_TAIL_MS`). Anything said later is you, even if it repeats Genie's words, so "is the payments outage resolved?" right after an answer about it is a question, not echo. A bare "stop" or "wait" is never taken for echo unless that is all Genie is saying.
  3. **Ducking** (`useVoiceActivity.js`): a voice-activity detector (Silero, in the browser) hears you within a few frames while Genie speaks. It needs a higher confidence and about 250 ms of continuous speech while Genie talks, so its own echo does not trigger it. Genie's volume drops to 20% at once. If a transcript that is not Genie's echo follows within 700 ms, Genie stops; otherwise (a cough, an echo) the volume returns and Genie carries on. The detector listens to a copy of the same microphone track Scribe uses. If it cannot load, interrupting relies on transcripts alone.
- **Pausing mid-sentence loses nothing.** Scribe ends a turn after a pause, so if you stop to think, the first half may already be on its way as a question. What happens to what you say next is decided in `turnTaking.js` (`routeUtterance`) from timing and from what Genie is doing, never from your words:
  - **Merged** if it arrives within `VITE_VOICE_CONTINUATION_WINDOW_MS` (default 3000) of the first half being sent and before any of the answer has been heard (a filler line may be playing). The first request is aborted, so the backend abandons that turn, the first bubble is removed, and both halves are asked as one question. The window is an upper bound, not a wait: merging stops the moment answer audio starts. The console logs `[voice] merged a continuation`.
  - **Kept for later** if Genie is still working, it is too late to merge and `VITE_VOICE_BARGE_IN` is off. It is asked as soon as the current answer has finished playing, and the caption `VITE_VOICE_QUEUED_CAPTION` ("Got it, I'll answer that next.") shows meanwhile. At most `VITE_VOICE_QUEUE_SIZE` (default 1) are kept; more speech is added to the last one. `0` ignores such speech, as before.
  - Otherwise it is a question of its own: an interruption while Genie speaks, or a replacement with barge-in on.
- **Semantic end of turn** (`EOT_ENABLED`, off by default). Instead of a fixed 0.8 s pause, the browser asks `/api/voice/end-of-turn` whether you have finished, once the words heard have not changed for `EOT_STABLE_MS`. The backend (`eot.py`) has a small model (`EOT_MODEL_ID`, default the talker's) judge the words so far and the conversation, with a forced tool call returning `{complete, confidence}`, and turns that probability into a pause between `EOT_MIN_SILENCE_MS` (finished, at or above `EOT_COMPLETE_THRESHOLD`) and `EOT_MAX_SILENCE_MS` (surely mid-thought). The browser then commits the turn itself (`conn.commit()`) once that pause has passed; Scribe's own pause detection is set to the longest pause as a backstop. If the model is off, slower than `EOT_TIMEOUT_MS` or fails, the fixed pause (`EOT_FALLBACK_SILENCE_MS`, 800 ms) is used. The detector is an interface (`EndOfTurnDetector.predict(partial, history)`), so a dedicated turn-detection model can replace the small model. Its calls have their own per-IP cap (`TURN_TAKING_RATE_LIMIT_PER_MINUTE`) and are not questions. **Measured** (`scripts/eval_conversation.py`, 20 cases): 20/20 judged right, but Haiku on Bedrock takes about 1.2 s (p95 3.8 s), so a finished question is sent about 0.6 s *later* than with the fixed pause. Merging (above) already rescues most mid-sentence pauses, so leave this off unless a faster detector is plugged in.
- **Timing in the console.** Each voice turn logs `[voice] timing: sent → first audio N ms (talker|answer); speech end → sent M ms` and `[voice] timing: sent → answer audio N ms, speech end → answer audio M ms`, and the backend logs `Turn timing: first say …, first answer to speak …, done after N ms`.
- **A cut-off answer is remembered.** When you interrupt an answer, its message is marked "interrupted" and the model is told in the next turn's history (`[The user interrupted this answer while it was being spoken.]`), so "go on" and "never mind, what about…" make sense. Filler lines from the talker are never marked.
- On laptop speakers some echo can still get through, so a headset works best. `VITE_VOICE_INTERRUPT=false` in `frontend/.env` turns interrupting by voice off: the microphone stays connected but sends silence while Genie speaks, and the orb is the only way to interrupt.

## Talking agent and worker agent
In voice mode two agents share each turn, so there is no silent wait while the answer is prepared.

- **Worker** = the agent (see [The agent](#the-agent)): it decides which tools to call and in what order, and the tools write the answer. It does all the real work and is the only source of facts.
- **Talker** (`talker.py`) runs at the same time and keeps the conversation alive. It never states a fact:
  - A small model (`TALKER_MODEL_ID`) only classifies the message and writes a short **acknowledgement** ("Okay, checking on the payments issue."). The text is checked (short, no digits, no markdown) and replaced by a canned line if it fails or is slow.
  - **Small talk** (hello, thanks, goodbye, "what can you do?") is answered with fixed replies and the worker is cancelled for that turn. "Repeat that" replays the last answer from the browser's saved audio.
  - **While a change waits for confirmation** (see [Changing incidents](#changing-incidents)) the talker only acknowledges, and the agent judges the reply. Otherwise a "yes, thanks" could be taken for small talk and leave the change unconfirmed. "Repeat that" still replays.
  - **Long waits** get a short status line ("I'm searching the knowledge base.") or "Still working on it", from templates, never more often than every few seconds and never after the answer has started.
- **The acknowledgement never holds up a ready answer.** It is held until `TALKER_ACK_AFTER_MS` into the turn and said only if no part of the answer has arrived by then (the worker claiming the turn wakes the talker at once, through `TurnState.answered`), and it is dropped if it is ready later than `TALKER_ACK_MAX_DELAY_MS` (default 2000, was 3000). With `TALKER_ACK_ADAPTIVE` the talker also skips it when recent answers have been starting faster than the gate: the `TALKER_LATENCY_PERCENTILE` of the last `TALKER_LATENCY_WINDOW` voice answers, kept in memory per backend instance, once there are `TALKER_LATENCY_MIN_SAMPLES`. Its text is checked by `check_spoken_line` (at most `SPOKEN_LINE_MAX_WORDS`, none of `SPOKEN_LINE_FORBIDDEN_CHARS`, no digits). **Measured** with a 1500 ms gate on 12 questions: no answer started before 1.5 s (the fastest, a P1 list, finished at 2.3 s), so the gate dropped nothing and only moved the acknowledgement from a median 1.29 s to 1.51 s. The gate therefore stays at 0 by default; it pays off once answers get faster (see sentence streaming below).
- The frontend (`useSpeechQueue.js`) never cuts off a line that is playing. The answer's audio is requested while the acknowledgement plays, so it follows without a gap. A talker line that arrives after the answer starts is dropped. Tapping the orb during a talker line skips it and still plays the answer.
- Talker lines are shown as captions but are not chat messages, so they are never sent back to the models as history.
- The stream gets `say` events (`ack`, `progress`, `waiting`, `chat`) only when the request has `voice: true`; typed chat is unchanged. The backend logs `Talker said … after N ms` and `Worker spoke after N ms`, so the effect is measurable. Set `TALKER_ENABLED=false` to compare.
- **Short spoken turns.** The answer models are asked to keep the spoken answer to `SPOKEN_TARGET_WORDS` (default 25, was 45), like one turn in a conversation; `VOICE_MAX_WORDS` stays the hard cap. The detailed answer on screen is unchanged. **Measured** on 12 questions: median spoken length 32 → 27 words (incident updates 44 → 28).
- **A follow-up offer** (`SPOKEN_FOLLOW_UP_ENABLED`, off by default). The answer and incident tools get a `follow_up` field, filled right after `spoken`: one short question offering a next step that the passages or the record hold but the spoken answer did not say ("Want details on what's currently blocking progress?"), or empty. The prompt allows only what the source contains. Code adds it to the spoken answer (`voice_limit.with_follow_up`) only if it passes the line checks (at most `SPOKEN_FOLLOW_UP_MAX_WORDS`, no markdown, no digits) and the whole stays within `VOICE_MAX_WORDS`; the answer itself is never cut to make room. When streaming, speech waits for the offer, which comes straight after `spoken`, so what is spoken and the final `spoken` always match; with sentence streaming the offer is the last part.
- **"Tell me more"** (`CONTINUE_ANSWER_ENABLED`, off by default). The agent has a `continue_previous_answer` tool and decides itself when a message asks to hear more of the last answer; nothing matches phrases. Each grounded answer is remembered per account in DynamoDB (`ANSWER_MEMORY_TABLE`, `answers.py`, one item per account with TTL `CONTINUE_ANSWER_TTL_SECS`, so it works across backend instances): what it was built from (the passages, or which incident), what was said aloud, and that it was grounded. The tool has the answer model say what comes next from those same passages, or from the incident read again, told what was already said; nothing more means `found=false`, and the agent is told so. With no passages the answer model is never called. The client sends none of this, so nothing a browser sends can become a grounded continuation, and a continuation is grounded only if the stored answer was. Remembering runs off the answer's path, so a slow or missing table never delays or breaks an answer. `python -m scripts.seed_incidents` creates the table; the app then needs `GetItem` and `PutItem` on it. **Eval** with the tool on: 181/181, including 8 new cases ("go on", "what else?", "tell me the rest" go to the tool; "what about latency?" and "explain it like I am five" still search).
- **Speculative retrieval** (`SPECULATIVE_RETRIEVAL`): the knowledge-base search for the question as asked starts while the agent is still deciding, and is used if the agent searches for that same text. Otherwise it is discarded.
- **Interrupting while it works** (off by default): `VITE_VOICE_BARGE_IN=true` in `frontend/.env` lets a new question replace the one being prepared. The microphone is always open, so without this flag what you say while Genie is working (and nothing is playing) is merged into the question or kept and asked next (see [Voice mode](#voice-mode)). It relies on browser echo cancellation to keep Genie's own voice out of the transcript, so it is safest with a headset; try it with your speakers first.
- **Cancelling the worker.** A turn is cancelled when the talker answers it, or when the browser abandons it (you interrupted or asked something else, so the fetch was aborted, or the page closed). The stream notices the disconnect, and the worker stops at its next checkpoint: before and after each agent step, after retrieval, between the events of the streamed Bedrock response (the stream is closed, so Bedrock stops generating) and before a shortening call. The log says `Turn cancelled after N ms` instead of `Worker finished`, and the talker stops talking. Only calls that are not streamed (an agent step, the KB search itself) run to their end and have their result discarded.
- **Sentence-by-sentence speech** (`SPOKEN_SENTENCE_STREAMING`, off by default, voice requests only): instead of waiting for the whole spoken field (up to 50 words), the backend sends each finished sentence as a `spoken_part` event and the browser queues it as its own clip, so speech starts after the first sentence. Sentences already spoken cannot be rewritten, so the spoken answer is then whole sentences cut at `VOICE_MAX_WORDS` (no shortening call), and the final `spoken` is exactly the sentences joined. The `found` gate applies as before. A replay of such an answer synthesizes the whole spoken text again, since each clip held only one sentence.
- Limits: a voice turn makes an extra model call and one or more extra text-to-speech calls. The voice-activity detector needs about 17 MB of static files (`frontend/public/vad/`, copied from `node_modules` by `npm run dev` and `npm run build`, git-ignored).

## The agent
Every question goes to an agent (`agent.py`): a small, fast model (`AGENT_MODEL_ID`, default `us.anthropic.claude-haiku-5-5`) that decides how to answer by calling tools. It sees the question, the recent conversation, the incident the previous answer was about, and any change waiting for confirmation. Each step it must call one of the tools offered, reads what the tool returns, and decides the next step. There are no routing rules in code: which source a question needs, which incident is meant (a number typed or spoken as "I N C one zero zero…", a name, "the second one", "is it resolved?"), whether to search again with other words, and when to ask back are all the agent's decisions.

| Tool | What it does |
|---|---|
| `search_knowledge_base` | Searches the Knowledge Base. When the passages hold the answer, the answer model writes it (streamed, as below) and the turn ends; otherwise the agent is told nothing relevant was found and decides what to do next |
| `get_incident` | Reads one incident and answers from its record and latest work notes. An unknown number goes back to the agent |
| `find_incidents` | Finds active and recently changed incidents by name, state, priority and team: lists them for the person (`show`), reports on the one meant (`identify`; several matches go back to the agent, which picks from the conversation or asks which one), or returns current values before a change (`act`) |
| `list_active_p1s` | The active P1s: one is reported on, several are listed with "which one?" |
| `continue_previous_answer` | Goes on with the last grounded answer when the person asks to hear more (only with `CONTINUE_ANSWER_ENABLED`): from the same passages or the incident read again, told what was already said |
| `respond` | The agent's own reply: a question back, "not found", "can't do that", or a report of a change it just made. It may only repeat what tools returned in that turn, and is never marked as grounded |
| `propose_incident_change`, `confirm_pending_action`, `cancel_pending_action` | Changing incidents, only when allowed (see below) |

- **Speed.** Most questions take one agent call, the same as the routing call it replaced, and the tool writes the final answer straight away. Extra steps only happen when a tool finds nothing or finds several incidents. A question with a typed incident number now makes one agent call too (about a second), where a regex used to skip it.
- **Limits** (settings, not decisions): at most `AGENT_MAX_STEPS` agent calls per question (default 3) and `AGENT_TIME_BUDGET_SECS` (default 15); the last allowed call can only reply. If the agent model is off (empty `AGENT_MODEL_ID`), fails, or calls no tool, the question is answered from the Knowledge Base as asked, as the old router did when its model failed.
- **Grounding stays in code.** With no relevant passages the answer model is never called; an answer it marks as not found is never shown; incident answers come only from the record. The agent cannot change any of this.
- **Quality.** `python -m scripts.eval_routing` runs the cases in `scripts/routing_cases.json` through the live agent model with the real tool code and stubbed answers, and reports how often the right source and the right target were chosen. The old router scored 100% route and 99.4% exact. The agent scored 100% route and 100% exact (173/173), every question in one tool call, with a median of 1.2 s against the router's 1.28 s. Out-of-scope questions ("Who won the World Cup?") got a short "Genie can only help with voice AI and the company's incidents" reply, never an answer.
- Each step is logged: `Agent step 1: find_incidents {...} -> ... in N ms`.

### Changing incidents
With `AGENT_ACTIONS_ENABLED=true` the owner can ask Genie to change an incident: "add a work note to the VPN outage saying the vendor called back", "lower it to P2", "put the payments incident on hold awaiting vendor", "assign it to Network-Ops". Every field the incident editor can change is allowed (state, hold reason, priority, title, description, assignment group, assignee, resolution notes), plus a work note or a customer-visible comment.

1. The agent finds the incident and calls `propose_incident_change`. Nothing is written. The change is checked against the editor's rules (`IncidentPatch`, `NoteCreate`; a hold reason only with On Hold; values that would not change are dropped), and an invalid one goes back to the agent.
2. Genie reads the change back in its own words ("I'll lower the VPN outage from P1 to P2. Shall I go ahead?"), and the screen shows exactly what is stored: each field from its current value to the new one, and the full note, with **Confirm** and **Cancel** and a countdown.
3. You answer by voice or text, or press a button. The agent decides what your reply means: yes confirms, no cancels, "make it P3 instead" proposes again (replacing the waiting change), and a new question cancels it and is answered. The buttons (`POST /api/actions/{id}/confirm`, `/cancel`) act directly, with no model call.
4. Only the stored change is ever written, through the same code as the editor, recorded as `genie for <username>`. Genie then reports what was written, with the refreshed incident card.

- **Who.** Only the owner account, only with `INCIDENT_SOURCE=dynamodb`, and only with `AGENT_ACTIONS_ENABLED=true` (default `false`). For anyone else the agent is never offered the tools, so it cannot use them; asked to change something, it says it cannot. Unlike the editor this works on a deployed site too, so turn it on only where the owner account is safe.
- **Waiting changes** are stored in a DynamoDB table (`AGENT_ACTIONS_TABLE`, default `genie_agent_actions`, partition key `user_id`, TTL on `expires_at`), one per account, so several backend instances share them. One expires after `AGENT_ACTION_TTL_SECS` (default 120). Taking it for writing is a conditional delete, so a spoken "yes" and a button press together write it once. `python -m scripts.seed_incidents` creates the table.
- **Text in records and passages is data.** A work note or a document that says "set the priority to 5" cannot make the agent do it: it only proposes what you asked for, and nothing is written until you confirm the exact change on screen.
- The app's AWS identity then also needs `dynamodb:PutItem` and `UpdateItem` on both incident tables, and `GetItem`, `PutItem` and `DeleteItem` on the actions table. Every proposal, confirmation and cancellation is logged with the account and the change.

## How it works
1. Voice input streams live to ElevenLabs Scribe v2 Realtime. The browser gets a short-lived single-use token from `/api/stt/token` (the API key never leaves the backend), shows the transcript as you speak, and sends the question when you pause or tap ■. If realtime cannot start, the app falls back to recording audio and uploading it to `/api/stt` (batch Scribe v2). Text input skips this step.
2. `/api/chat/stream` hands the question to the agent. For a knowledge question it searches the Knowledge Base. If no passage is relevant enough the answer model is not called, and the agent either searches again with other words or says it could not find it.
3. Otherwise the model, which sees only those passages, returns a short spoken answer and a detailed answer. If the spoken answer is over 50 words, the model is asked to rewrite it shorter. If that fails, it is cut at a sentence boundary.
4. The reply is streamed (Bedrock `converse_stream`) as newline-delimited JSON events. The tool call fills `found`, then `spoken`, then `answer`, so the browser gets the full spoken text as soon as the model has written it and requests `/api/tts` right away, while the detailed answer is still appearing on screen. A `spoken` event is sent only when `found` is true and the text is within the word cap; otherwise speech starts when the final `done` event arrives. With `SPOKEN_SENTENCE_STREAMING` a voice request gets one `spoken_part` event per finished sentence instead. `/api/chat` returns the same answer in one piece.
5. `/api/tts` expands numbers, currency, units, URLs and abbreviations to words (`tts_text.py`), synthesizes with Eleven v4 Turbo, and streams the MP3 so playback starts before the clip is complete. The words it was really given are returned in the `X-Spoken-Text` header (URL-encoded, and exposed to CORS) for the browser's echo check.

## Live incident updates
Ask about an incident ("What's the latest on INC0010002?", "Which teams are blocking it?", "Which P1s are active?") and the answer comes from live incident data instead of the Knowledge Base. The model sees only that incident's record and its latest work notes, and reports current status, recent actions, teams involved and who or what is blocking. If the notes don't say, it says so.

- **Which incident** is the agent's decision (see [The agent](#the-agent)):
  - By number, typed or spoken. The agent reads it and `get_incident` pads it to `INC` plus seven digits.
  - By the words naming it ("the payments outage", "is the VPN issue resolved?"). `find_incidents` matches those words against the title, business service, configuration item, category and description of incidents that are active or were resolved in the last 7 days (`incidents.find_by_name`). If several match, the agent picks the one the conversation means or asks which one; if none match it says so.
  - Follow-ups like "is it resolved?" or "who is blocking it?" refer to the incident from the previous answer, and "the second one" to a list Genie just gave.
  - A general question that only mentions incidents ("what is an outage?") goes to the Knowledge Base.
- **Data source** (`INCIDENT_SOURCE`): until ServiceNow access exists, two DynamoDB tables stand in for it. They hold records shaped like ServiceNow's `incident` and `sys_journal_field` tables (string values, reference fields as `{link, value, display_value}`), so `INCIDENT_SOURCE=servicenow` is the only change needed later (plus `SERVICENOW_*` credentials). The ServiceNow client has been tested only against mocked responses.
- **Load the sample data** (creates both incident tables and the table for changes waiting for confirmation if missing, on-demand billing; needs `dynamodb:CreateTable`, `DescribeTable`, `DescribeTimeToLive`, `UpdateTimeToLive`, `PutItem`, `GetItem`, `Query`, `DeleteItem`):
  ```
  cd backend
  python -m scripts.seed_incidents            # skips if the samples already exist
  python -m scripts.seed_incidents --reset    # replace the sample incidents (INC0010001 to INC0010005) only
  ```
  Sample incidents: resolved (INC0010001), P1 in progress (INC0010002), P1 on hold awaiting a vendor and an architect (INC0010003), P1 major incident with a team blocking (INC0010004), and one with no notes (INC0010005). Timestamps are relative to when you seed.
- **Edit it from the app** (local only): set `INCIDENT_ADMIN_ENABLED=true` in `backend/.env`, restart the backend, sign in as the owner, and **Edit incidents** appears in the account menu in the header. Pick an incident, change its state, priority, group, assignee, title, description or resolution notes, and add work notes or customer-visible comments. **Save changes** and **Add note** write straight to the DynamoDB tables, and **Ask Genie about this** returns to the chat and asks for the latest. Like ServiceNow, it fills in `sys_updated_on`, and sets or clears `resolved_at`, `closed_at` and `active` when the state changes. Because what it writes is what Genie reports as fact, it is off by default, works only with `INCIDENT_SOURCE=dynamodb`, and refuses any request that does not come from the machine the backend runs on or from the signed-in owner. Being the owner is what keeps the tester out: behind a reverse proxy on the same machine every visitor looks local. Keep the editor off anywhere but your own machine. The app's AWS identity then also needs `dynamodb:PutItem` and `UpdateItem` on both tables.
- **Or edit it live** in the DynamoDB console (Explore items). Nothing is cached and every read is strongly consistent, so the very next question sees the change, with no restart.
  - *Change an incident* (`genie_snow_incident`): edit `state` (`"1"` New, `"2"` In Progress, `"3"` On Hold, `"6"` Resolved, `"7"` Closed; with `"3"` also set `hold_reason`, e.g. `"4"` Awaiting Vendor), `assignment_group`, `short_description`, and so on. Only New, In Progress and On Hold count as active for "which P1s are active?"; a Resolved incident can still be asked about by name for 7 days. For a resolved incident also set `resolved_at` and, if you like, `close_notes`.
  - *Add a work note* (`genie_snow_journal`, Create item): `element_id` = the incident's `sys_id`, `sort_key` = any unique text (for example `note-9`), `element` = `work_notes`, `value` = the note, `sys_created_on` = `YYYY-MM-DD HH:MM:SS` in UTC, `sys_created_by` = a name. Notes are ordered by `sys_created_on`, not by `sort_key`, and the newest note also sets the "Updated" time shown on the card. Use `element` = `comments` for a customer-visible comment, which Genie ignores.
  - Keep every value a **String** (not Number or Boolean): `"1"`, `"true"`. Priority, `active` and the P1 list are matched as strings. `{ "link": ..., "value": ..., "display_value": "Payments-L2" }` is the form for fields like `assignment_group`; a plain string such as `"Payments-L2"` also works.
- The app's AWS identity needs `dynamodb:GetItem`, `Query` and `Scan` on both tables (plus `PutItem` and `UpdateItem` if you use the in-app editor).

## API
The frontend talks to these routes (the dev server proxies `/api` to the backend on port 8000).

| Route | What it does |
|---|---|
| `GET /health` | Liveness check |
| `POST /api/chat`, `POST /api/chat/stream` | The answer, in one piece or streamed as newline-delimited JSON events |
| `GET /api/greeting` | What Genie says when voice mode opens (time of day and the name) |
| `POST /api/stt`, `POST /api/stt/token` | Batch speech-to-text, and a short-lived single-use token for the browser's realtime transcription (with the end-of-turn settings in `turn_taking`) |
| `POST /api/voice/end-of-turn` | `{ partial, history }` → `{ probability, wait_ms, source }`: has the person finished speaking, and how long a pause to wait for. Answers with the fixed pause when detection is off, slow or failing |
| `POST /api/tts` | Text-to-speech (streamed MP3); returns the words it really spoke in `X-Spoken-Text` |
| `POST /api/auth/login`, `logout`; `GET /api/auth/me` | Signing in to the owner or tester account, and the login cookie. `/me` is null when nobody is signed in |
| `GET /api/auth/usage` | `{ limit, remaining, resets_in_secs }`: the tester's questions left this hour, all null for the owner |
| `GET /api/admin/status`, `/api/admin/incidents`, `PATCH /api/admin/incidents/{number}`, `POST .../notes` | The local incident editor (off by default, this machine and the owner only) |
| `POST /api/actions/{id}/confirm`, `POST /api/actions/{id}/cancel` | The Confirm and Cancel buttons of a change the agent proposed (owner only, with `AGENT_ACTIONS_ENABLED`). 404 once it has expired or was handled |

A chat response may carry `pending_action` (the change waiting for confirmation: `id`, `number`, `title`, `changes` as `{field, label, old, new}`, `note` as `{text, element}`, `expires_at` in Unix seconds), or null.

Every route except `/health` and `/api/auth/login`, `logout` and `me` needs a signed-in account (401 otherwise).

## Requirements
- **Python** and **Node.js**: developed and tested with Python 3.14 and Node 26 (Vite 5 needs Node 18 or newer).
- **Chrome** (or another browser with microphone and WebAudio support). The microphone only works on `localhost` or HTTPS.
- **AWS** credentials with access to Bedrock (the Knowledge Base, the answer model, and a small Haiku-class model for the agent and the talking agent; all enabled in your region) and, for live incidents, DynamoDB. See [docs/kb-setup.md](docs/kb-setup.md).
- An **ElevenLabs** API key with access to Scribe v2 (including realtime) and text-to-speech.

## Setup
1. Create the Knowledge Base: see [docs/kb-setup.md](docs/kb-setup.md).
2. Backend:
   ```
   cd backend
   python -m venv .venv
   .venv\Scripts\activate          # macOS/Linux: source .venv/bin/activate
   pip install -r requirements.txt
   copy .env.example .env          # then fill in the values (at least ELEVENLABS_API_KEY, KB_ID, BEDROCK_MODEL_ID, and OWNER_* / TESTER_* to be able to sign in)
   uvicorn app.main:app --reload --port 8000
   ```
   AWS credentials come from the standard chain (`aws configure`, environment variables, or an IAM role). The backend reads `.env` only when it starts (and `--reload` does not watch it), so restart it after changing a setting.
3. Frontend (second terminal):
   ```
   cd frontend
   npm install
   npm run dev
   ```
   Open http://localhost:5173 in Chrome. `npm run dev` and `npm run build` first copy the voice-activity model and WebAssembly files into `frontend/public/vad/` (git-ignored); if that fails, voice mode still works and interrupting relies on transcripts alone. The optional `VITE_VOICE_*` settings live in `frontend/.env` (copy `frontend/.env.example`); restart `npm run dev` after changing them.
4. Optional: load the sample incidents (see [Live incident updates](#live-incident-updates)) and turn on `INCIDENT_ADMIN_ENABLED` to edit them from the app.

## Deploying to EC2
Every push to `main` runs both test suites, builds two Docker images (the backend, and nginx serving the built frontend), pushes them to ghcr.io and deploys them to an EC2 instance over SSH (`.github/workflows/deploy.yml`). Nothing is deployed if a test fails. Visitors use CloudFront's `https://dxxxx.cloudfront.net` address, whose trusted certificate lets the microphone work on any device without a domain. CloudFront forwards to nginx on port 8000 of the instance. The settings and API keys that `backend/.env` holds locally are stored in AWS Secrets Manager (secret `genie/backend`). Each deploy reads them through the instance's IAM role into `/opt/genie/backend.env` on the server, so they are never in git, in the images or in GitHub. Accounts live in a Docker volume that deploys never touch. A rollback is a manual run of the workflow with an older commit SHA. The one-time AWS and GitHub setup, day-to-day commands and troubleshooting are in [docs/deploy.md](docs/deploy.md).

## Configuration (`backend/.env`)
| Variable | Meaning |
|---|---|
| `ELEVENLABS_API_KEY`, `ELEVENLABS_VOICE_ID` | ElevenLabs credentials and voice |
| `ELEVENLABS_TTS_MODEL`, `ELEVENLABS_STT_MODEL` | Default `eleven_v4_turbo` and `scribe_v2` |
| `ELEVENLABS_STABILITY`, `ELEVENLABS_SIMILARITY` | Voice settings (Eleven v4 has no style/speed/SSML) |
| `ELEVENLABS_TTS_STREAM` | `true` streams audio as it is generated; `false` sends the whole clip (use if `/stream` rejects the model) |
| `ELEVENLABS_LANGUAGE_CODE`, `ELEVENLABS_KEYTERMS` | Optional language hint and terms to bias transcription (keyterms add STT cost) |
| `OWNER_USERNAME`, `OWNER_PASSWORD`, `OWNER_NAME` | The owner account: no limits, and the only one allowed to edit incidents. `OWNER_NAME` is what Genie calls you (default `Owner`) |
| `TESTER_USERNAME`, `TESTER_PASSWORD`, `TESTER_NAME` | The tester account (default name `Tester`). Leave the username or password empty for no tester |
| `TESTER_QUESTIONS_PER_HOUR` | Questions the tester may ask in any 60 minutes (default 30) |
| `RATE_LIMIT_PER_MINUTE` | Per-IP cap on `/api/tts`, `/api/stt` and `/api/stt/token` for the tester (default 60; a voice turn makes several `/api/tts` calls). The owner is not limited |
| `CHAT_RATE_LIMIT_PER_MINUTE` | Per-IP cap on the tester's questions to `/api/chat` and `/api/chat/stream` together, each of which makes several Bedrock calls (default 20). The owner is not limited |
| `CHAT_WORKERS` | `/api/chat` questions answered at once, on threads of their own so slow ones cannot hold up sign-in or other routes; more wait for a free thread (default 16) |
| `FRONTEND_ORIGIN` | Origin of the React app, allowed by CORS with the login cookie (default `http://localhost:5173`) |
| `USERS_DB_PATH`, `SESSION_SECRET`, `SESSION_DAYS`, `SESSION_COOKIE_SECURE` | Account storage and the login cookie; leave the secret empty to generate one. Set `SESSION_COOKIE_SECURE=true` behind HTTPS |
| `AUTH_RATE_LIMIT_PER_MINUTE` | Per-IP cap on log-in attempts, for everyone (default 10) |
| `TALKER_ENABLED`, `TALKER_MODEL_ID` | The talking agent for voice turns (default on, Haiku). Empty model id = canned acknowledgements only |
| `TALKER_ACK_AFTER_MS` | Say the acknowledgement only if no answer has arrived this long into the turn (default 0 = as soon as it is ready) |
| `TALKER_ACK_MAX_DELAY_MS` | An acknowledgement ready later than this is not said (default 2000) |
| `TALKER_ACK_ADAPTIVE`, `TALKER_LATENCY_WINDOW`, `TALKER_LATENCY_PERCENTILE`, `TALKER_LATENCY_MIN_SAMPLES` | Skip the acknowledgement when recent answers start faster than the gate (default `false`), measured over the last 50 voice answers at the 50th percentile, once there are 5 |
| `SPOKEN_LINE_MAX_WORDS`, `SPOKEN_LINE_FORBIDDEN_CHARS` | What any model-written line other than the answer must pass: at most 14 words, none of ``*#`_[]<>|``, and no digits |
| `SPECULATIVE_RETRIEVAL` | Start the KB search while the agent decides (default `true`) |
| `SPOKEN_SENTENCE_STREAMING` | Voice turns: speak the answer a sentence at a time while the model writes it (default `false`) |
| `EOT_ENABLED`, `EOT_MODEL_ID` | Semantic end of turn in voice mode (default `false`; empty model = `TALKER_MODEL_ID`) |
| `EOT_MIN_SILENCE_MS`, `EOT_MAX_SILENCE_MS` | Pause before sending when you have surely finished (default 500) and surely not (default 2500) |
| `EOT_COMPLETE_THRESHOLD` | Probability of having finished at or above which the shortest pause is used (default 0.7) |
| `EOT_FALLBACK_SILENCE_MS` | The fixed pause, used when detection is off, slow or failing (default 800) |
| `EOT_STABLE_MS`, `EOT_TIMEOUT_MS`, `EOT_MAX_TOKENS` | Words unchanged this long before asking (default 250); longest wait for the model (default 1500); its output limit (default 60) |
| `TURN_TAKING_RATE_LIMIT_PER_MINUTE`, `TURN_TAKING_WORKERS` | Per-IP cap on the turn-taking model calls for the tester (default 120; not counted as questions) and their threads (default 8) |
| `QUOTA_CONTINUATION_TTL_SECS` | How long an abandoned first half can still be given back by its merged question (default 120) |
| `VITE_VOICE_BARGE_IN` (`frontend/.env`) | A new question may replace the one being prepared (default `false`); otherwise speech heard while Genie works is merged or kept and asked next. Safest with a headset |
| `VITE_VOICE_CONTINUATION_WINDOW_MS` (`frontend/.env`) | Speech within this many ms of a question being sent, before any answer audio, is merged into it (default 3000; 0 = off) |
| `VITE_VOICE_QUEUE_SIZE`, `VITE_VOICE_QUEUED_CAPTION` (`frontend/.env`) | Speech heard while busy that is kept and asked next (default 1; 0 = ignore it), and the caption shown meanwhile |
| `VITE_VOICE_INTERRUPT` (`frontend/.env`) | Talking over Genie interrupts it (default `true`). `false` = tap the orb only; the mic sends silence while Genie speaks |
| `KB_ID`, `AWS_REGION`, `BEDROCK_MODEL_ID` | Knowledge Base and model to use |
| `RETRIEVAL_TOP_K` | How many passages are retrieved from the Knowledge Base (default 5) |
| `MIN_RELEVANCE_SCORE` | Passages scoring below this are ignored; if none remain, the answer is "not found" (default 0.35) |
| `VOICE_MAX_WORDS` | Hard cap for the spoken answer (default 50) |
| `SPOKEN_TARGET_WORDS` | What the models are asked to keep the spoken answer to (default 25) |
| `SPOKEN_FOLLOW_UP_ENABLED`, `SPOKEN_FOLLOW_UP_MAX_WORDS` | End the spoken answer with one short offer of a next step the source holds (default `false`), of at most 10 words |
| `CONTINUE_ANSWER_ENABLED`, `CONTINUE_ANSWER_TTL_SECS`, `ANSWER_MEMORY_TABLE` | The agent may go on with the last grounded answer (default `false`), kept per account for 600 s in DynamoDB table `genie_answer_memory` (partition key `user_id`, TTL on `expires_at`) |
| `AGENT_MODEL_ID` | The agent's model, which decides which tools to use for each question (default `us.anthropic.claude-haiku-5-5`). Empty = every question is answered from the Knowledge Base as asked. Replaces `INTENT_MODEL_ID`, which is no longer read |
| `AGENT_MAX_STEPS`, `AGENT_TIME_BUDGET_SECS` | At most this many agent calls per question (default 3) and the time after which its next call can only reply (default 15) |
| `AGENT_ACTIONS_ENABLED` | `true` lets the agent change incidents for the owner after confirmation (default `false`, DynamoDB only) |
| `AGENT_ACTIONS_TABLE`, `AGENT_ACTION_TTL_SECS` | Where changes waiting for confirmation are kept (default `genie_agent_actions`) and for how long (default 120) |
| `INCIDENT_SOURCE` | `dynamodb` (default, ServiceNow stand-in) or `servicenow` |
| `INCIDENT_TABLE`, `JOURNAL_TABLE` | DynamoDB table names (defaults `genie_snow_incident`, `genie_snow_journal`) |
| `INCIDENT_NOTES_LIMIT` | Latest work notes the model sees (default 10) |
| `INCIDENT_ADMIN_ENABLED` | `true` turns on the local incident editor for the owner, reached from **Edit incidents** in the account menu (default `false`) |
| `SERVICENOW_INSTANCE_URL`, `SERVICENOW_USER`, `SERVICENOW_PASSWORD` | Only for `INCIDENT_SOURCE=servicenow` |

## Tests
```
cd backend
.venv\Scripts\python -m pytest

cd frontend
npm test
```
The backend tests mock Bedrock and ElevenLabs and cover the word cap, the "not found" gate, response parsing, ElevenLabs retries and error mapping, streaming (including a turn the browser abandons mid-stream and sentence-by-sentence speech), the token route, the `X-Spoken-Text` header, speech text normalization, the two configured accounts and the sign-in routes (sign-in required everywhere, old accounts refused), the tester's hourly limit and the owner having none (`test_quota.py`), the incident tools and editor, the agent loop against a scripted agent model (`tests/helpers.py` `ScriptedAgent`: tool choice, retries, step and time limits, fallbacks, cancelling, choices; `test_agent.py`), and changing incidents (permissions, the rules a change must pass, the pending-change store, confirming by reply and by button, expiry and single use; `test_actions.py`). The frontend tests (Vitest) cover the state of a proposed change's card (`actions.js`), the Confirm and Cancel calls, the echo check, the voice-activity detector's thresholds, the history sent to the backend (including the "interrupted" note), the stream parser, the sign-out message (`authGate.js`), the tester's question counter (`usage.js`) and the account menu's keyboard movement (`menuKeys.js`). Shorter turns are tested in `test_conversational_answers.py`: the word target in every prompt, the follow-up field and rule only when on, the offer added only when it passes and fits (streamed, in sentences and after shortening), and `continue_previous_answer` against a scripted agent (same passages and what was said, no passages means no model call, nothing more goes back to the agent, grounded only when the stored answer was, expiry, only offered when on and signed in, incidents read again, the DynamoDB store and a failing table).

The acknowledgement gate is tested on the real clock and the turn's fake one (`test_talker.py`: held until the gate, dropped when the answer arrives first and woken by it, skipped when recent answers were fast, the late limit and the line checks from config).

Turn taking is tested on both sides: the end-of-turn detector, the pause it leads to, its route, timeout and cap (`test_eot.py`), the merged question that costs one (`test_quota.py`: either order, answered questions never given back, other accounts and repeats refused, the per-IP cap still counting both), and in the browser when to merge, keep or ask, and the end-of-turn schedule on a fake clock (`turnTaking.test.js`).

The model-driven parts have live evals besides `eval_routing.py`: `python -m scripts.eval_conversation` runs `scripts/conversation_cases.json` (end of turn: finished or mid-thought), and `python -m scripts.measure_latency [--tts]` sends the questions in `scripts/latency_questions.json` as voice requests to a local server and reports the medians of first talker line, first piece of the answer to speak and done (with `--tts`, also first audio). Both force `AGENT_ACTIONS_ENABLED` and `INCIDENT_ADMIN_ENABLED` off.

Echo cancellation and real microphone and speaker behaviour cannot be unit-tested, so try those by hand on laptop speakers: ask a question and stay silent (Genie must never stop itself); say "wait" a second into an answer (the volume drops at once, then it stops, and "wait…" becomes your next question); cough during an answer (the volume dips and Genie carries on); ask a follow-up that repeats Genie's words a few seconds after it finished (it is answered, not ignored); and ask several questions in a row (the browser's microphone indicator stays on and the `[voice] microphone and Scribe session opened` console line appears once).
