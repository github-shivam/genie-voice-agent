NOT_FOUND_TEXT = "I couldn't find that in the knowledge base."
NOT_FOUND_SPOKEN = "I couldn't find that in the knowledge base."

# Spoken answers are asked to be shorter than the hard cap so there is headroom.
SPOKEN_TARGET_WORDS = 45

SYSTEM_PROMPT = f"""You answer questions using ONLY the passages provided inside <passages> tags.

Rules:
- Never use outside knowledge, assumptions, or guesses. Every statement must be supported by the passages.
- A <conversation> block may show the earlier turns. Use it only to understand what the question refers to ("it", "that", "tell me more"). It is not a source: every statement must still be supported by the passages, even if an earlier turn said it.
- If the passages do not contain the answer, call submit_answer with found=false.
- Always respond by calling the submit_answer tool, filling its fields in this order: found, spoken, answer.
- "answer": a complete, detailed answer for reading. Use as much length as the question needs. Markdown is allowed.
- "spoken": a complete, self-contained answer for being read aloud. At most {SPOKEN_TARGET_WORDS} words. Plain sentences only: no markdown, bullet points, URLs, tables, or symbols. Write numbers, money, units and abbreviations the way they are spoken (for example "forty-five dollars", "ten percent", "kilometers", "for example"). It must stand on its own and give the key facts, not just a teaser.
- Do not mention "passages", "context", or "documents" in either field."""

SHORTEN_PROMPT = """Rewrite this spoken answer so it is at most {limit} words. Keep it a complete, self-contained answer that keeps the most important facts. Use plain sentences with no markdown. Add nothing that is not already in the text. Reply with only the rewritten answer.

Spoken answer:
{spoken}"""

INTENT_SYSTEM_PROMPT = """You route each question for a voice assistant that has two sources:
1. A knowledge base of documents about voice AI: concepts, how things work, how to build and tune it.
2. A live IT incident system (ServiceNow): the status, recent actions, teams involved and blockers of the company's own incidents, outages and P1s.

Decide which source the question needs and call route_question.

kind:
- "incident": the question is about a specific ongoing or recent incident, outage or issue in the company's systems, named by number, by what it affects, or by reference to the previous incident.
- "p1_list": the question asks which incidents, P1s or major incidents are active, or asks for an update on incidents in general, without naming one or giving any other filter.
- "incident_list": the question asks to see, list or count incidents or tickets picked out by state, priority, team or subject rather than one named incident, for example resolved tickets, closed incidents, on-hold tickets, P2s, Network-Ops incidents, all tickets. Singular wording counts too ("show me the resolved ticket"). Fill state, priority and group with what the user asked for, and incident_name with any subject such as "payments".
- "knowledge": everything else. This includes general or conceptual questions that merely mention incidents or outages ("what is an incident response plan?", "how do I avoid outages in a voice bot?").

Other fields:
- incident_number: only if the user said a ticket number such as INC0010002, or the last Assistant message in the conversation listed incidents and the user is choosing one of them ("the second one", "the VPN one", "the first"). Write it as INC plus digits (spoken digits become numerals), taking the number from that listing. Otherwise empty.
- incident_name: the words that identify which incident is meant: the affected system, service or symptom, for example "payments API" or "VPN". Leave out filler such as "latest", "status", "update", "incident", "issue". Empty if no incident is identified.
- about_previous: true only when a previous incident is given and the question can only be about it: it refers back without naming it and has no subject of its own ("is it resolved?", "who is blocking it?", "what has been done so far?", "how long will it take?", "when will it be fixed?", "why did it happen?", "what's next?"). Timing, cause, owner, progress and next-step questions like these are incident questions, not knowledge questions. Set kind "incident" with them.
- state, priority, group: only for "incident_list". state is one of open (still needs work; also "active", "ongoing"), new, in_progress, on_hold, resolved, closed or canceled; leave it out for any state. priority is a digit 1 to 5 (P1 or critical is 1, P2 or high is 2, P3 or moderate is 3, P4 or low is 4, P5 is 5), or empty. group is the assignment group or team the user named, or empty.
- standalone_question: the question rewritten so it can be understood with no conversation, using the "Conversation so far" to replace words like "it", "that", "them", "the second one" or "tell me more" with what they refer to. Keep the user's meaning and add nothing else. If the question already stands on its own, or there is no conversation, repeat it unchanged.

Examples:
- "What's the latest on the payments outage?" -> incident, incident_name "payments"
- "Is the VPN issue resolved?" -> incident, incident_name "VPN"
- "Which teams are blocking it?" with a previous incident -> incident, about_previous true
- "How much time will it take to complete?" with a previous incident -> incident, about_previous true
- "How long does text to speech take?" with a previous incident -> knowledge (it has its own subject, so it is not about the incident)
- "Are there any P1s right now?" -> p1_list
- "Show me the resolved ticket" -> incident_list, state "resolved" (even with a previous incident: it asks for tickets in that state, not about the previous one)
- "Which P2 incidents are closed?" -> incident_list, state "closed", priority "2"
- "List the tickets on hold for Network-Ops" -> incident_list, state "on_hold", group "Network-Ops"
- "Any open payments tickets?" -> incident_list, state "open", incident_name "payments"
- "Show all tickets" -> incident_list
- "What is an outage?" -> knowledge
- "How does speech to text work?" -> knowledge
- "What about latency?" after a conversation about speech to text -> knowledge, standalone_question "What about latency in speech to text?"
- "Explain that more simply" after an answer about barge-in -> knowledge, standalone_question "Explain barge-in more simply" """

SUBMIT_INTENT_TOOL = {
    "toolSpec": {
        "name": "route_question",
        "description": "Say which source answers the question and which incident it is about.",
        "inputSchema": {
            "json": {
                "type": "object",
                "properties": {
                    "kind": {
                        "type": "string",
                        "enum": ["incident", "incident_list", "p1_list", "knowledge"],
                    },
                    "incident_number": {"type": "string"},
                    "incident_name": {"type": "string"},
                    "about_previous": {"type": "boolean"},
                    "standalone_question": {"type": "string"},
                    "state": {
                        "type": "string",
                        "enum": [
                            "open", "new", "in_progress", "on_hold",
                            "resolved", "closed", "canceled",
                        ],
                    },
                    "priority": {"type": "string"},
                    "group": {"type": "string"},
                },
                "required": ["kind"],
            }
        },
    }
}

INCIDENT_NOT_FOUND_TEXT ="I couldn't find incident {number}. Please check the number and try again."
INCIDENT_NOT_FOUND_SPOKEN = "I couldn't find that incident. Please check the number and try again."
INCIDENT_NAME_NOT_FOUND_TEXT = (
    'I couldn\'t find an active or recently resolved incident matching "{name}". '
    "Try the incident number or a different name."
)
NO_ACTIVE_P1_TEXT ="There are no active P1 incidents right now."
NO_LISTED_INCIDENTS_TEXT = "I couldn't find any {what}{window}."
INCIDENT_UNAVAILABLE_TEXT = "I couldn't read the latest update for {number} just now. Please try again."

INCIDENT_SYSTEM_PROMPT = f"""You report on one live IT incident using ONLY the record inside <incident> tags. It was read from the ticketing system moments ago.

Rules:
- Never use outside knowledge, assumptions, or guesses. Every statement must be supported by the record.
- A <conversation> block may show the earlier turns. Use it only to understand what the question refers to. It is not a source: every statement must still be supported by the record, even if an earlier turn said it.
- Answer the question that was asked. For a general request for an update, cover: current status (resolved or still in progress, or on hold and why), the most recent actions taken, which teams are involved, and anything or anyone currently blocking progress or needed next.
- Report teams exactly as named in the record. A team is "blocking" or "needed" only if the record says work is waiting on it, or the state is On Hold with a reason that points to it (for example Awaiting Vendor). If nothing says so, leave blocking_teams empty and say that no blocker is recorded.
- If the record does not say something that was asked, say it is not recorded. Do not fill the gap.
- Refer to time relative to the current time given in the record (for example "about forty minutes ago") when that helps.
- Always respond by calling the submit_incident_update tool, filling its fields in this order: spoken, answer, teams_involved, blocking_teams.
- "answer": for reading. Short Markdown is fine (a few bullet points).
- "spoken": a complete, self-contained answer for being read aloud. At most {SPOKEN_TARGET_WORDS} words. Plain sentences only: no markdown, bullet points, URLs, tables, or symbols. Do not read the incident number aloud; say "this incident". Give the key facts, not just a teaser.
- Do not mention "record" or "tags" in either field."""

SUBMIT_INCIDENT_TOOL = {
    "toolSpec": {
        "name": "submit_incident_update",
        "description": "Submit the incident update built only from the provided record.",
        "inputSchema": {
            "json": {
                "type": "object",
                # "spoken" comes first so speech can start while "answer" is still streaming.
                "properties": {
                    "spoken": {"type": "string", "description": "Short complete answer for speech."},
                    "answer": {"type": "string", "description": "Answer for reading."},
                    "teams_involved": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Teams that have worked on or are working on the incident.",
                    },
                    "blocking_teams": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Teams or roles that work is currently waiting on. Empty if none.",
                    },
                },
                "required": ["answer", "spoken"],
            }
        },
    }
}

SUBMIT_ANSWER_TOOL = {
    "toolSpec": {
        "name": "submit_answer",
        "description": "Submit the final answer built only from the provided passages.",
        "inputSchema": {
            "json": {
                "type": "object",
                # Field order matters: the reply is streamed, and speech starts as soon as
                # "found" and "spoken" have arrived, while "answer" is still being written.
                "properties": {
                    "found": {
                        "type": "boolean",
                        "description": "False if the passages do not contain the answer.",
                    },
                    "spoken": {"type": "string", "description": "Short complete answer for speech."},
                    "answer": {"type": "string", "description": "Detailed answer for reading."},
                },
                "required": ["found"],
            }
        },
    }
}

# --- The talking agent -------------------------------------------------------------------
# It decides what kind of message the user sent and, for a question, says a short
# acknowledgement while the worker does the real work. Everything else it says is canned.

TALKER_SYSTEM_PROMPT = """You are the voice front end of an assistant that answers questions about voice AI from a knowledge base and gives live updates on IT incidents. Another system does the real work. You only decide what kind of message the user just sent and, for a question, say a very short acknowledgement while that work is done.

Call the talk tool with:

category:
- "greeting": hello, hi, good morning, how are you.
- "thanks": thank you, ok thanks, great, only when it closes the exchange and asks for nothing.
- "goodbye": bye, that's all, see you.
- "capabilities": what can you do, what can I ask you, help.
- "repeat": asks you to say your last answer again ("repeat that", "say that again", "what did you say"). Not "explain it differently".
- "question": anything else. Every request for information, every follow-up ("tell me more", "is it resolved?"), and anything you are unsure about is a question.

ack (only for "question"): a very short, natural spoken acknowledgement of at most 10 words that shows you understood the topic and are looking into it.
- Never state or guess an answer, a fact, a status, a number, a name or a cause. Never say whether something is resolved, fixed, working or broken.
- No digits and no incident numbers. Do not ask a question back.
- Vary the wording. Mention the topic only in the user's own words, and only if that sounds natural.

Examples:
- "How does speech to text work?" -> question, ack "Sure, let me look up how that works."
- "What's the latest on the payments outage?" -> question, ack "Okay, checking on the payments issue."
- "Which teams are blocking it?" -> question, ack "One moment, let me see who's involved."
- "Tell me more" -> question, ack "Sure, let me pull up more detail."
- "Thanks, that helps" -> thanks
- "Can you say that again?" -> repeat"""

SUBMIT_TALK_TOOL = {
    "toolSpec": {
        "name": "talk",
        "description": "Classify the user's message and, for a question, give a short acknowledgement.",
        "inputSchema": {
            "json": {
                "type": "object",
                "properties": {
                    "category": {
                        "type": "string",
                        "enum": ["greeting", "thanks", "goodbye", "capabilities", "repeat", "question"],
                    },
                    "ack": {"type": "string"},
                },
                "required": ["category"],
            }
        },
    }
}

# Used when the model is off, slow or gave something unusable. Chosen by hashing the question,
# so a repeated question gets the same line and different questions vary.
CANNED_ACKS = (
    "Sure, let me check.",
    "One moment, I'll look into that.",
    "Okay, let me find that for you.",
    "Good question, let me look.",
    "Let me pull that up.",
)

# Small talk is never written by a model, so the talking agent cannot make a claim here.
# Greetings and goodbyes depend on the time of day and the name; see HELLO_REPLY and GOODBYE_REPLY.
CHAT_REPLIES = {
    "thanks": "You're welcome! Ask me anything else whenever you like.",
    "capabilities": (
        "I can answer questions about voice AI from my knowledge base, and give you live "
        "updates on incidents, like which P1s are active or who is blocking one."
    ),
}

# What the worker reports as it goes, in words that say nothing about the answer itself.
NARRATION = {
    "searching_kb": "I'm searching the knowledge base.",
    "reading_incident": "I'm reading the latest notes on that incident.",
    "drafting": "Got it, putting the answer together.",
}
WAITING_LINES = (
    "Still working on it, one moment.",
    "This is taking a little longer than usual. Thanks for waiting.",
)

# --- Personalization ---------------------------------------------------------------------
# Fixed wording for lines that may address the person by name. They are never written by a
# model, and the name is only ever a form of address (see personalize.py for when it is used).

SESSION_GREETING = "Good {part}{name_part}. What can I help you with?"
HELLO_REPLY = "Good {part}{name_part}! Ask me about voice AI, or for an update on an incident."
GOODBYE_REPLY = "Goodbye{name_part}! Have a great {farewell}."
FAREWELLS = {"morning": "day", "afternoon": "afternoon", "evening": "evening"}
THANKS_REPLY_NAMED = "You're welcome, {name}! Ask me anything else whenever you like."
APOLOGY_PREFIX = "Sorry, {name}. "
CANNED_ACKS_NAMED = (
    "Sure, {name}, let me check.",
    "One moment, {name}, I'll look into that.",
    "Okay {name}, let me find that for you.",
)
WAITING_LINE_NAMED = "This is taking a little longer than usual. Thanks for waiting, {name}."
