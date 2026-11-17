"""Writes diagrams/architecture.svg: Voice AI Genie as it is in the code now.

Swim lanes, left to right: browser -> backend route -> backend module -> external service.

Regenerate after the architecture changes (from the project root), then render the PNG with Chrome:

    python diagrams/make_architecture.py diagrams/architecture.svg
    chrome --headless=new --hide-scrollbars --force-device-scale-factor=2 --window-size=1400,1130 \
           --screenshot=diagrams/architecture.png file:///<full path>/diagrams/architecture.svg
"""
from html import escape
from pathlib import Path
import sys

OUT = Path(sys.argv[1])
W, H = 1400, 1130

INK, MUTED, LINE, PANEL = "#1F1F1D", "#5E5E58", "#B9B9AF", "#E2E2DA"
BLUE, BLUE_FILL, BLUE_SOFT, BLUE_SOFT_LINE = "#2F6FDB", "#E8EEFB", "#F1F5FD", "#9DB6E8"
PURPLE_SOFT, PURPLE_LINE = "#F5F0FC", "#BFA9E6"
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


def arrow(d, color=LINE, both=True, dashed=False, sw=1.5):
    m = {LINE: "a", ORANGE: "w", BLUE: "b"}[color]
    start = f' marker-start="url(#{m})"' if both else ""
    dash = ' stroke-dasharray="5 4"' if dashed else ""
    add(f'<path d="{d}" fill="none" stroke="{color}" stroke-width="{sw}"{dash}{start} marker-end="url(#{m})"/>')


# ---------------------------------------------------------------------------------------------
add(f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" '
    f'font-family="Segoe UI, Arial, sans-serif" role="img" aria-label="Voice AI Genie architecture: browser, FastAPI backend and the services behind it">')
add(f'<rect width="100%" height="100%" fill="#ffffff"/>')
add('<defs>'
    f'<marker id="a" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M0 0L10 5L0 10z" fill="{LINE}"/></marker>'
    f'<marker id="w" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M0 0L10 5L0 10z" fill="{ORANGE}"/></marker>'
    f'<marker id="b" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M0 0L10 5L0 10z" fill="{BLUE}"/></marker>'
    '</defs>')

text(24, 36, "Voice AI Genie: how a question travels", 20, 600, INK)
text(24, 58, "Browser, FastAPI backend, and the services behind it. Only live speech skips the backend.", 13, 400, MUTED)

# panels -----------------------------------------------------------------------------------------
PY = 84
panel(24, PY, 250, 960, "Browser (React + Vite, port 5173)")
panel(314, PY, 700, 960, "FastAPI backend (backend/app, port 8000)")
panel(1054, PY, 322, 320, "ElevenLabs")
panel(1054, 412, 322, 434, "AWS Bedrock and incident data")
panel(1054, 942, 322, 102, "Local files")

# lane geometry
L = {1: 140, 2: 228, 3: 316, 5: 862, 6: 950}
LH = 72
BX, BW = 40, 218          # browser boxes
RX, RW = 330, 200         # routes
MX = 566                  # modules start
EX, EW = 1070, 290        # external boxes
cy = lambda y, h=LH: y + h / 2

# --- browser column ---------------------------------------------------------------------------
box(BX, L[1], BW, LH, "Voice loop", "useRealtimeScribe, VoiceOverlay", "Silero VAD, echo check")
box(BX, L[2], BW, LH, "Fallback recorder", "useRecorder", "if live input can't start")
box(BX, L[3], BW, LH, "Speech queue", "useSpeechQueue", "talker + answer clips, ducking")
CHAT_Y = 593
box(BX, CHAT_Y, BW, LH, "Chat UI", "App.jsx, Composer, MessageBubble", "history, incident, name counter")
box(BX, L[5], BW, LH, "Incident editor", "IncidentAdmin, UserMenu item", "local only, off by default")
box(BX, L[6], BW, LH, "Account", "AuthScreen, UserMenu, usage", "sign in, sign out, questions left")

# --- routes -----------------------------------------------------------------------------------
box(RX, L[1], RW, LH, "/api/stt/token", "single-use token")
box(RX, L[2], RW, LH, "/api/stt", "batch transcription")
box(RX, L[3], RW, LH, "/api/tts", "MP3 stream, X-Spoken-Text")
box(RX, CHAT_Y, RW, LH, "/api/chat/stream", "also /api/chat, /api/greeting", fill=BLUE_FILL, stroke=BLUE, sw=2.5)
box(RX, L[5], RW, LH, "/api/admin/*", "this machine only")
box(RX, L[6], RW, LH, "/api/auth/*", "login, logout, me, usage")

# browser <-> route arrows (+ a label above each)
labels = {1: "token", 2: "audio", 3: "MP3", 5: "edit", 6: "cookie"}
for lane, y in L.items():
    arrow(f"M{BX + BW + 2} {cy(y)}H{RX - 2}")
    text((BX + BW + RX) / 2, cy(y) - 7, labels[lane], 10.5, 400, MUTED, "middle")
arrow(f"M{BX + BW + 2} {cy(CHAT_Y)}H{RX - 2}", color=BLUE)
text((BX + BW + RX) / 2, cy(CHAT_Y) - 7, "events", 10.5, 400, MUTED, "middle")

# --- modules, lanes 1-3: elevenlabs_client (tall, shared) and tts_text --------------------------------
CLX, CLW = 730, 170
box(CLX, L[1], CLW, L[3] + LH - L[1], "elevenlabs_client.py", "realtime token,", "batch STT, streamed TTS,", "retries on 429 / 5xx")
box(MX, L[3], 134, LH, "tts_text.py", "numbers, URLs", "to words")
arrow(f"M{RX + RW + 2} {cy(L[1])}H{CLX - 2}", both=False)
arrow(f"M{RX + RW + 2} {cy(L[2])}H{CLX - 2}", both=False)
arrow(f"M{RX + RW + 2} {cy(L[3])}H{MX - 2}", both=False)
arrow(f"M{MX + 136} {cy(L[3])}H{CLX - 2}", both=False)

# --- ElevenLabs --------------------------------------------------------------------------------
box(EX, L[1], EW, LH, "Scribe v2 Realtime", "live transcription (WebSocket)")
box(EX, L[2], EW, LH, "Scribe v2", "batch transcription")
box(EX, L[3], EW, LH, "Eleven v4 Turbo", "text to speech")
for lane in (1, 2, 3):
    arrow(f"M{CLX + CLW + 2} {cy(L[lane])}H{EX - 2}")

# live speech: browser -> ElevenLabs, around the backend
CORR = 124
arrow(f"M{BX + BW / 2} {L[1] - 2}V{CORR}H{EX + EW / 2}V{L[1] - 2}", color=ORANGE, dashed=True, sw=1.8)
text(660, CORR - 5, "live speech over WebSocket, straight to ElevenLabs", 11, 600, ORANGE)

# --- chat turn panel ---------------------------------------------------------------------------
CPX, CPY, CPW, CPH = MX, 412, 432, 434
add(f'<rect x="{CPX}" y="{CPY}" width="{CPW}" height="{CPH}" rx="10" fill="#FBFBF9" stroke="{PANEL}" stroke-width="1.5"/>')
text(CPX + 14, CPY + 22, "One chat turn: the worker always runs; the talker joins for voice", 12, 600, MUTED)
add(f'<rect x="{CPX + 16}" y="{CPY + 32}" width="{CPW - 32}" height="30" rx="8" fill="#fff" stroke="{LINE}" stroke-width="1.25" stroke-dasharray="4 3"/>')
text(CPX + CPW / 2, CPY + 52, "turn.py: only one of them answers; cancelled if the browser disconnects", 11.5, 600, INK, "middle")

RY0, RH, RG = 486, 52, 10
ry = lambda i: RY0 + i * (RH + RG)
RXX, RWW = CPX + 16, CPW - 32
row(RXX, ry(0), RWW, RH, "talker.py", "acknowledges at once, small talk, \"still working\" lines", "TALKER, voice only (never states a fact)", PURPLE_SOFT, PURPLE_LINE)
row(RXX, ry(1), RWW, RH, "agent.py", "picks tools, reads results, decides the next step", "WORKER  1 agent", BLUE_SOFT, BLUE_SOFT_LINE)
row(RXX, ry(2), RWW, RH, "kb.py", "retrieve passages (speculative, while it decides)", "WORKER  2a knowledge base", BLUE_SOFT, BLUE_SOFT_LINE)
row(RXX, ry(3), RWW, RH, "incident_sources.py, actions.py", "incident records; changes after you confirm", "WORKER  2b incident", BLUE_SOFT, BLUE_SOFT_LINE)
row(RXX, ry(4), RWW, RH, "llm.py, voice_limit.py", "answer streamed: found, spoken, then the full text", "WORKER  3 answer", BLUE_SOFT, BLUE_SOFT_LINE)
# worker order, down the left edge of its rows
arrow(f"M{CPX + 8} {ry(1) + 8}V{ry(4) + RH - 8}", both=False, sw=1.2)

HY = ry(4) + RH + 12
hw = (RWW - 28) / 3
for i, (t, s) in enumerate([("conversation.py", "history for follow-ups"),
                            ("personalize.py", "when to say the name"),
                            ("json_stream.py", "reads the answer live")]):
    x0 = RXX + i * (hw + 14)
    add(f'<rect x="{x0}" y="{HY}" width="{hw}" height="38" rx="8" fill="#fff" stroke="{LINE}" stroke-width="1.25"/>')
    text(x0 + hw / 2, HY + 16, t, 11.5, 600, INK, "middle")
    text(x0 + hw / 2, HY + 31, s, 10.5, 400, MUTED, "middle")

# route -> chat panel
arrow(f"M{RX + RW + 2} {cy(CHAT_Y)}H{CPX - 2}", color=BLUE)

# --- AWS / incident data (aligned with the rows) ----------------------------------------------
box(EX, ry(0), EW, RH * 2 + RG, "Bedrock Haiku", "the agent and the talker's acknowledgements")
box(EX, ry(2), EW, RH, "Bedrock Knowledge Base", "retrieve passages")
box(EX, ry(3), EW, RH, "Incident data", "DynamoDB tables, or ServiceNow")
box(EX, ry(4), EW, RH, "Bedrock answer model", "converse_stream, forced tool call")
for i in range(5):
    arrow(f"M{RXX + RWW + 2} {ry(i) + RH / 2}H{EX - 2}")

# --- lane 5: incident editor ----------------------------------------------------------------------
box(MX, L[5], 210, LH, "incident_admin.py", "edit incidents, add work notes", "keeps ServiceNow-shaped records")
arrow(f"M{RX + RW + 2} {cy(L[5])}H{MX - 2}", both=False)
# its writes go to the same incident data, up the gap between the panels
arrow(f"M{MX + 212} {cy(L[5])}H1034V{ry(3) + RH / 2}H{EX - 2}")

# --- lane 6: accounts ---------------------------------------------------------------------------------
box(MX, L[6], 210, LH, "users.py, sessions.py", "owner + tester from config, cookie", "quota.py, rate_limit.py")
arrow(f"M{RX + RW + 2} {cy(L[6])}H{MX - 2}", both=False)
box(EX, L[6], EW, LH, "backend/data", "genie.db (accounts), session_secret")
arrow(f"M{MX + 212} {cy(L[6])}H{EX - 2}")

# --- legend and notes -----------------------------------------------------------------------------------
LY = 1066
add(f'<path d="M24 {LY}H60" stroke="{LINE}" stroke-width="1.5" marker-end="url(#a)" fill="none"/>')
text(68, LY + 4, "HTTP: JSON, newline-delimited events, MP3", 11.5)
add(f'<path d="M330 {LY}H366" stroke="{ORANGE}" stroke-width="1.8" stroke-dasharray="5 4" marker-end="url(#w)" fill="none"/>')
text(374, LY + 4, "live speech WebSocket", 11.5)
add(f'<rect x="530" y="{LY - 8}" width="20" height="14" rx="4" fill="{BLUE_SOFT}" stroke="{BLUE_SOFT_LINE}"/>')
text(558, LY + 4, "worker: the only source of facts", 11.5)
add(f'<rect x="780" y="{LY - 8}" width="20" height="14" rx="4" fill="{PURPLE_SOFT}" stroke="{PURPLE_LINE}"/>')
text(808, LY + 4, "talker: keeps the conversation alive", 11.5)
text(24, LY + 28, "Only the owner and tester accounts (from config) can sign in; the login cookie guards /api/chat*, /api/stt*, /api/tts and /api/greeting, and anyone else gets a 401.", 11, 400, MUTED)
text(24, LY + 46, "The tester gets 30 questions an hour plus per-IP caps; the owner has no limits. Log-in is capped per IP. The incident editor is owner-only, from this machine only.", 11, 400, MUTED)

add("</svg>")
OUT.write_text("\n".join(parts), encoding="utf-8")
print("wrote", OUT, f"({OUT.stat().st_size} bytes)")
