"""Writes diagrams/architecture.svg: Voice AI Genie as it is in the code now.

Swim lanes, left to right: browser -> backend route -> backend module -> external service.

Regenerate after the architecture changes (from the project root), then render the PNG with Chrome
(the window size is the W x H printed by the script):

    python diagrams/make_architecture.py diagrams/architecture.svg
    chrome --headless=new --hide-scrollbars --force-device-scale-factor=2 --window-size=<W>,<H> \
           --screenshot=diagrams/architecture.png file:///<full path>/diagrams/architecture.svg
"""
from html import escape
from pathlib import Path
import sys

OUT = Path(sys.argv[1])
W = 1400

INK, MUTED, LINE, PANEL = "#1F1F1D", "#5E5E58", "#B9B9AF", "#E2E2DA"
BLUE, BLUE_FILL, BLUE_SOFT, BLUE_SOFT_LINE = "#2F6FDB", "#E8EEFB", "#F1F5FD", "#9DB6E8"
PURPLE_SOFT, PURPLE_LINE = "#F5F0FC", "#BFA9E6"
GREEN_SOFT, GREEN_LINE = "#EFF7F1", "#9FCDAE"
ORANGE = "#EE6A33"

parts: list[str] = []
add = parts.append


def text(x, y, s, size=11.5, weight=400, fill=MUTED, anchor="start"):
    add(f'<text x="{x}" y="{y}" font-size="{size}" font-weight="{weight}" fill="{fill}" text-anchor="{anchor}">{escape(s)}</text>')


def panel(x, y, w, h, label):
    add(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="10" fill="none" stroke="{PANEL}" stroke-width="1.5"/>')
    text(x + 14, y + 22, label, 12, 600, MUTED)


def box(x, y, w, h, title, *subs, fill="#fff", stroke=LINE, sw=1.5, tag=None):
    add(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="8" fill="{fill}" stroke="{stroke}" stroke-width="{sw}"/>')
    n = len(subs)
    block = 15 + n * 16                      # title line + sub lines
    top = y + (h - block) / 2 + 13
    text(x + w / 2, top, title, 14, 600, INK, "middle")
    for i, s in enumerate(subs):
        text(x + w / 2, top + 18 + i * 16, s, 11.5, 400, MUTED, "middle")
    if tag:
        text(x + w - 10, y + 15, tag, 10, 600, MUTED, "end")


def row(x, y, w, h, title, sub, tag, fill, stroke):
    add(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="8" fill="{fill}" stroke="{stroke}" stroke-width="1.5"/>')
    text(x + 14, y + 21, title, 13.5, 600, INK)
    text(x + w - 12, y + 21, tag, 10, 600, MUTED, "end")
    text(x + 14, y + 40, sub, 11.5, 400, MUTED)


def small(x, y, w, h, title, sub):
    add(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="8" fill="#fff" stroke="{LINE}" stroke-width="1.25"/>')
    text(x + w / 2, y + 16, title, 11.5, 600, INK, "middle")
    text(x + w / 2, y + 31, sub, 10.5, 400, MUTED, "middle")


def arrow(d, color=LINE, both=True, dashed=False, sw=1.5):
    m = {LINE: "a", ORANGE: "w", BLUE: "b"}[color]
    start = f' marker-start="url(#{m})"' if both else ""
    dash = ' stroke-dasharray="5 4"' if dashed else ""
    add(f'<path d="{d}" fill="none" stroke="{color}" stroke-width="{sw}"{dash}{start} marker-end="url(#{m})"/>')


def label(x, y, s):
    text(x, y, s, 10.5, 400, MUTED, "middle")


# geometry -------------------------------------------------------------------------------------------
PY = 84                    # top of the panels
LH = 72                    # lane box height
L1, L2, L3, L4 = 140, 228, 316, 452        # speech lanes and the turn-taking lane
BX, BW = 40, 218          # browser boxes
RX, RW = 330, 200         # routes
MX = 566                  # modules start
EX, EW = 1070, 290        # external boxes
cy = lambda y, h=LH: y + h / 2

# the chat turn panel: the worker's rows, aligned with the services they call
CPX, CPW = MX, 432
CPY = L4 + LH + 40
RH, RG = 52, 10
RY0 = CPY + 74
ry = lambda i: RY0 + i * (RH + RG)
RXX, RWW = CPX + 16, CPW - 32
ROWS = 7
SY = ry(ROWS - 1) + RH + 14             # small helper boxes, two rows of two
SH, SG = 38, 8
CPH = SY + 2 * SH + SG + 14 - CPY

L5 = CPY + CPH + 24                     # incident editor
L6 = L5 + LH + 16                       # accounts
LY = L6 + LH + 36                       # legend
H = LY + 66

# ---------------------------------------------------------------------------------------------
add(f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" '
    f'font-family="Segoe UI, Arial, sans-serif" role="img" aria-label="Voice AI Genie architecture: browser, FastAPI backend and the services behind it">')
add('<rect width="100%" height="100%" fill="#ffffff"/>')
add('<defs>'
    f'<marker id="a" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M0 0L10 5L0 10z" fill="{LINE}"/></marker>'
    f'<marker id="w" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M0 0L10 5L0 10z" fill="{ORANGE}"/></marker>'
    f'<marker id="b" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M0 0L10 5L0 10z" fill="{BLUE}"/></marker>'
    '</defs>')

text(24, 36, "Voice AI Genie: how a question travels", 20, 600, INK)
text(24, 58, "Browser, FastAPI backend, and the services behind it. Only live speech skips the backend.", 13, 400, MUTED)

# panels -----------------------------------------------------------------------------------------
PANEL_H = L6 + LH + 12 - PY
panel(24, PY, 250, PANEL_H, "Browser (React + Vite, port 5173)")
panel(314, PY, 700, PANEL_H, "FastAPI backend (backend/app, port 8000)")
panel(1054, PY, 322, L3 + LH + 10 - PY, "ElevenLabs")
AWS_Y = L4 - 40
panel(1054, AWS_Y, 322, ry(ROWS - 1) + RH + 12 - AWS_Y, "AWS Bedrock and DynamoDB")
panel(1054, L6 - 34, 322, LH + 46, "Local files")

# --- browser column ---------------------------------------------------------------------------
box(BX, L1, BW, LH, "Voice loop", "useRealtimeScribe, VoiceOverlay", "Silero VAD, echo check")
box(BX, L2, BW, LH, "Fallback recorder", "useRecorder", "if live input can't start")
box(BX, L3, BW, LH, "Speech queue", "useSpeechQueue", "talker + answer clips, ducking")
box(BX, L4, BW, LH, "Turn taking", "turnTaking.js", "merge, keep for later, end of turn")
CHAT_Y = ry(1) - 10                      # /api/chat/stream
ACT_Y = ry(4) - 10                       # /api/actions/*
CHAT_UI_H = ACT_Y + LH - CHAT_Y
box(BX, CHAT_Y, BW, CHAT_UI_H, "Chat UI", "App.jsx, Composer, MessageBubble",
    "history, incident, name counter", "", "ActionCard: confirm or cancel", "SuggestionChips: verified topics")
box(BX, L5, BW, LH, "Incident editor", "IncidentAdmin, UserMenu item", "local only, off by default")
box(BX, L6, BW, LH, "Account", "AuthScreen, UserMenu, usage", "sign in, sign out, questions left")

# --- routes -----------------------------------------------------------------------------------
box(RX, L1, RW, LH, "/api/stt/token", "single-use token", "+ end-of-turn settings")
box(RX, L2, RW, LH, "/api/stt", "batch transcription")
box(RX, L3, RW, LH, "/api/tts", "MP3 stream, X-Spoken-Text")
box(RX, L4, RW, LH, "/api/voice/*", "end-of-turn, relation", "not counted as questions")
box(RX, CHAT_Y, RW, LH, "/api/chat/stream", "also /api/chat, /api/greeting", fill=BLUE_FILL, stroke=BLUE, sw=2.5)
box(RX, ACT_Y, RW, LH, "/api/actions/*", "confirm, cancel a change", "owner only")
box(RX, L5, RW, LH, "/api/admin/*", "this machine and owner only")
box(RX, L6, RW, LH, "/api/auth/*", "login, logout, me, usage")

# browser <-> route arrows (+ a label above each)
for y, s in ((L1, "token"), (L2, "audio"), (L3, "MP3"), (L4, "words so far"),
             (ACT_Y, "button"), (L5, "edit"), (L6, "cookie")):
    arrow(f"M{BX + BW + 2} {cy(y)}H{RX - 2}")
    label((BX + BW + RX) / 2, cy(y) - 7, s)
arrow(f"M{BX + BW + 2} {cy(CHAT_Y)}H{RX - 2}", color=BLUE)
label((BX + BW + RX) / 2, cy(CHAT_Y) - 7, "events")

# --- modules, lanes 1-3: elevenlabs_client (tall, shared) and tts_text --------------------------------
CLX, CLW = 730, 170
box(CLX, L1, CLW, L3 + LH - L1, "elevenlabs_client.py", "realtime token,", "batch STT, streamed TTS,", "retries on 429 / 5xx")
box(MX, L3, 134, LH, "tts_text.py", "numbers, URLs", "to words")
arrow(f"M{RX + RW + 2} {cy(L1)}H{CLX - 2}", both=False)
arrow(f"M{RX + RW + 2} {cy(L2)}H{CLX - 2}", both=False)
arrow(f"M{RX + RW + 2} {cy(L3)}H{MX - 2}", both=False)
arrow(f"M{MX + 136} {cy(L3)}H{CLX - 2}", both=False)

# --- ElevenLabs --------------------------------------------------------------------------------
box(EX, L1, EW, LH, "Scribe v2 Realtime", "live transcription (WebSocket)")
box(EX, L2, EW, LH, "Scribe v2", "batch transcription")
box(EX, L3, EW, LH, "Eleven v4 Turbo", "text to speech")
for y in (L1, L2, L3):
    arrow(f"M{CLX + CLW + 2} {cy(y)}H{EX - 2}")

# live speech: browser -> ElevenLabs, around the backend
CORR = 124
arrow(f"M{BX + BW / 2} {L1 - 2}V{CORR}H{EX + EW / 2}V{L1 - 2}", color=ORANGE, dashed=True, sw=1.8)
text(660, CORR - 5, "live speech over WebSocket, straight to ElevenLabs", 11, 600, ORANGE)

# --- lane 4: turn taking ----------------------------------------------------------------------
box(MX, L4, 260, LH, "eot.py", "has the person finished speaking?", "remark: continue, new or cancel")
arrow(f"M{RX + RW + 2} {cy(L4)}H{MX - 2}", both=False)

# --- chat turn panel ---------------------------------------------------------------------------
add(f'<rect x="{CPX}" y="{CPY}" width="{CPW}" height="{CPH}" rx="10" fill="#FBFBF9" stroke="{PANEL}" stroke-width="1.5"/>')
text(CPX + 14, CPY + 22, "One chat turn: the worker always runs; the talker joins for voice", 12, 600, MUTED)
add(f'<rect x="{CPX + 16}" y="{CPY + 32}" width="{CPW - 32}" height="30" rx="8" fill="#fff" stroke="{LINE}" stroke-width="1.25" stroke-dasharray="4 3"/>')
text(CPX + CPW / 2, CPY + 52, "turn.py: only one of them answers; cancelled if the browser disconnects", 11.5, 600, INK, "middle")

row(RXX, ry(0), RWW, RH, "talker.py", "acknowledges, small talk replies, \"still working\" lines", "TALKER, voice only (never states a fact)", PURPLE_SOFT, PURPLE_LINE)
row(RXX, ry(1), RWW, RH, "agent.py", "picks tools, reads results, decides the next step", "WORKER  1 agent", BLUE_SOFT, BLUE_SOFT_LINE)
row(RXX, ry(2), RWW, RH, "kb.py, pipeline.py", "retrieve passages (speculative, while it decides)", "WORKER  2a knowledge base", BLUE_SOFT, BLUE_SOFT_LINE)
row(RXX, ry(3), RWW, RH, "incident_sources.py, actions.py", "incident records; changes after you confirm", "WORKER  2b incident", BLUE_SOFT, BLUE_SOFT_LINE)
row(RXX, ry(4), RWW, RH, "llm.py, voice_limit.py", "streamed: found, spoken, follow-up, full text", "WORKER  3 answer", BLUE_SOFT, BLUE_SOFT_LINE)
row(RXX, ry(5), RWW, RH, "answers.py", "remembers each grounded answer for \"tell me more\"", "AFTER THE ANSWER", GREEN_SOFT, GREEN_LINE)
row(RXX, ry(6), RWW, RH, "topic_catalog.py", "verified topics to suggest when nothing is found", "NOT FOUND", GREEN_SOFT, GREEN_LINE)
# worker order, down the left edge of its rows
arrow(f"M{CPX + 8} {ry(1) + 8}V{ry(4) + RH - 8}", both=False, sw=1.2)

hw = (RWW - 14) / 2
for i, (t, s) in enumerate([("conversation.py, summary.py", "history, summary of older turns"),
                            ("capabilities.py", "what Genie can do, from the tools"),
                            ("personalize.py", "when to say the name"),
                            ("json_stream.py", "reads the answer as it streams")]):
    small(RXX + (i % 2) * (hw + 14), SY + (i // 2) * (SH + SG), hw, SH, t, s)

# routes -> chat panel
arrow(f"M{RX + RW + 2} {cy(CHAT_Y)}H{CPX - 2}", color=BLUE)
arrow(f"M{RX + RW + 2} {cy(ACT_Y)}H{CPX - 2}", both=False)

# --- AWS (aligned with the rows) ---------------------------------------------------------------
HAIKU_H = ry(1) + RH - L4
box(EX, L4, EW, HAIKU_H, "Bedrock Haiku (small model)", "the agent, the talker,", "end of turn, remark relation,", "history summary")
box(EX, ry(2), EW, RH, "Bedrock Knowledge Base", "retrieve passages")
box(EX, ry(3), EW, RH, "Incident data", "DynamoDB tables (or ServiceNow), pending changes")
box(EX, ry(4), EW, RH, "Bedrock answer model", "converse_stream, forced tool call")
box(EX, ry(5), EW, RH, "Answer memory", "DynamoDB genie_answer_memory")
box(EX, ry(6), EW, RH, "Topic catalog", "DynamoDB table + Titan embeddings")
arrow(f"M{MX + 262} {cy(L4)}H{EX - 2}")
for i in range(ROWS):
    arrow(f"M{RXX + RWW + 2} {ry(i) + RH / 2}H{EX - 2}")

# --- lane 5: incident editor ----------------------------------------------------------------------
box(MX, L5, 210, LH, "incident_admin.py", "edit incidents, add work notes", "keeps ServiceNow-shaped records")
arrow(f"M{RX + RW + 2} {cy(L5)}H{MX - 2}", both=False)
# its writes go to the same incident data, up the gap between the panels
arrow(f"M{MX + 212} {cy(L5)}H1034V{ry(3) + RH / 2 + 8}H{EX - 2}")

# --- lane 6: accounts ---------------------------------------------------------------------------------
box(MX, L6, 210, LH, "users.py, sessions.py", "owner + tester from config, cookie", "quota.py, rate_limit.py")
arrow(f"M{RX + RW + 2} {cy(L6)}H{MX - 2}", both=False)
box(EX, L6, EW, LH, "backend/data", "genie.db (accounts), session_secret")
arrow(f"M{MX + 212} {cy(L6)}H{EX - 2}")

# --- legend and notes -----------------------------------------------------------------------------------
add(f'<path d="M24 {LY}H60" stroke="{LINE}" stroke-width="1.5" marker-end="url(#a)" fill="none"/>')
text(68, LY + 4, "HTTP: JSON, newline-delimited events, MP3", 11.5)
add(f'<path d="M330 {LY}H366" stroke="{ORANGE}" stroke-width="1.8" stroke-dasharray="5 4" marker-end="url(#w)" fill="none"/>')
text(374, LY + 4, "live speech WebSocket", 11.5)
add(f'<rect x="530" y="{LY - 8}" width="20" height="14" rx="4" fill="{BLUE_SOFT}" stroke="{BLUE_SOFT_LINE}"/>')
text(558, LY + 4, "worker: the only source of facts", 11.5)
add(f'<rect x="780" y="{LY - 8}" width="20" height="14" rx="4" fill="{PURPLE_SOFT}" stroke="{PURPLE_LINE}"/>')
text(808, LY + 4, "talker: keeps the conversation alive", 11.5)
add(f'<rect x="1040" y="{LY - 8}" width="20" height="14" rx="4" fill="{GREEN_SOFT}" stroke="{GREEN_LINE}"/>')
text(1068, LY + 4, "worker tools around the answer", 11.5)
text(24, LY + 28, "Only the owner and tester accounts (from config) can sign in; every route except /health and login, logout and me needs the login cookie, and anyone else gets a 401.", 11, 400, MUTED)
text(24, LY + 46, "The tester gets 30 questions an hour plus per-IP caps; the owner has no limits. Log-in is capped per IP. The incident editor is owner-only, from this machine only.", 11, 400, MUTED)

add("</svg>")
OUT.write_text("\n".join(parts), encoding="utf-8")
print("wrote", OUT, f"({OUT.stat().st_size} bytes, {W} x {H})")
