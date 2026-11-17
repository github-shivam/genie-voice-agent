# Task: Genie may only suggest topics it can actually answer

Work on the `conversational-upgrade` branch, or a new branch from it. Do not push, and do not merge to `main`: a push to `main` deploys to EC2.

## The problem

Transcript from a real session:

> **User:** I want to know about voice AI call flows.
> **Genie:** Sorry. I searched the voice AI knowledge base for call flows twice, but the passages found don't answer the question. Try asking about a related topic, such as voice AI call design, reminders, or healthcare privacy rules.
> **User:** Okay, tell me about call design.
> **Genie:** I searched the voice AI knowledge base for call design, and the passages found don't answer the question. Try rephrasing, or ask about a related topic such as voice AI call flows, reminders, or healthcare privacy rules.

The knowledge base has no content on call flows or call design. The agent made those suggestions up. In its second reply it even suggested "call flows", the topic that had just failed. Its replies also expose how it works internally ("searched … twice", "the passages found").

**Root cause.** The agent writes `respond` replies as free text. No tool ever tells it which topics the knowledge base can answer, so any topic it names is a guess. This breaks the existing rule that Genie states nothing a tool did not return in that turn: a suggestion is an implicit claim that Genie can answer it.

## Hard rules

- **No hardcoded topic lists, keyword lists or regex** for deciding what to suggest or for checking the model's text. Suggestions must come from data built from the knowledge base itself, so they stay correct when documents are added or removed.
- **A topic may be suggested only if it has been verified answerable** by the real answer pipeline: retrieval plus the answer model with `found=true`, the same gate users hit.
- **Suggestions are structured data, enforced in code.** Handle them the same way incident `choices` work today: the model passes IDs, and code keeps only IDs that a tool returned in this turn (as `t.seen` does for incidents). The model's free text must not name topics.
- Every new setting goes in `config.py` and the README configuration table, behind a flag.
- Keep every existing grounding invariant.

## Changes

### 1. Prompt hygiene (small, do first)

In `agent_system_prompt` (`prompts.py`), rules for `respond`:

- Never name a topic, question, document or example as something Genie can help with, unless it was passed as a suggestion ID returned by a tool in this turn.
- Never describe internal mechanics: searching, how many searches, passages, tools or the knowledge base's internals. Say plainly that Genie does not have information on that.
- When nothing verified is available to suggest, say it is not covered and, at most, give the general capability summary (`capabilities.for_model()`, already built from the tool registry). Turn `RESPOND_CAPABILITIES_ENABLED` on by default for this.

### 2. A verified topic catalog, built from the knowledge base

Add `scripts/build_topic_catalog.py` and a `topic_catalog.py` module behind an interface:

```
TopicCatalog.nearest(query: str, k: int) -> list[Topic]
Topic = { id, label (short, speakable, no digits or markdown), question (what to ask), source_uri, kb_version, verified_at }
```

- **Build (offline).** List the documents in the Knowledge Base's data source. For each document, have a model propose candidate topics, each with a short label and a natural question, using a forced tool call with structured output. Run every candidate's question through the real pipeline (`pipeline.search_kb`, then `pipeline.answer_from_passages`). Keep only candidates that come back with `found=true`. Remove near-duplicates by retrieval or embedding similarity, not string matching.
- **Store** it so that it scales and is shared by all backend instances. Choose and justify one option, behind the interface:
  - a DynamoDB table plus embeddings (Titan) for nearest-neighbour lookup, or
  - a separate Bedrock Knowledge Base data source, or a metadata-filtered index, so `nearest` is a `retrieve` call.

  Normal question retrieval must never return catalog entries as answer passages.
- **Freshness.** Record which KB sync or ingestion job the catalog was built from. Document running the script after every KB sync, and add it to `docs/kb-setup.md`. Log a warning at startup if the catalog is older than the last KB ingestion job, when that can be read.
- Config: `TOPIC_CATALOG_ENABLED`, `TOPIC_CATALOG_TABLE` (or index ID), `TOPIC_SUGGESTIONS_K` (default 2), `TOPIC_SUGGESTION_MIN_SCORE`.

### 3. Suggestions at runtime

- When `search_knowledge_base` does not answer, its `Observation` includes up to `TOPIC_SUGGESTIONS_K` nearest catalog topics (ID and label), marked as "verified answerable". Record them on the `AgentTurn` (for example, `t.topics`), as `t.seen` records incidents.
- Add `suggestions: string[]` (topic IDs) to the `respond` tool. In `_respond`, keep only IDs in `t.topics`, de-duplicated. Drop any topic whose question was itself searched this turn without an answer. That should not happen, because catalog topics are verified, but code enforces it anyway.
- The suggestions reach the user as **data**:
  - Add `suggestions: [{id, label, question}]` to `ChatResponse`.
  - Text chat shows them as clickable chips, like incident choices. Clicking one asks its `question`.
  - Voice mode speaks the model's short not-found line, then the labels, joined by code with a fallback lead-in from `prompts.py`. The `spoken_line` checks apply.
- If no topics pass, there are no suggestions, only the plain not-found line.
- Because every suggested topic was verified answerable, following a suggestion can never lead to "I couldn't find that".

### 4. Tests and evals

- **Unit tests:** unverified IDs are dropped; a topic searched this turn is not suggested; no suggestions means a plain reply; chips render and ask the topic's question (Vitest).
- **New eval `scripts/eval_suggestions.py`:** run questions that are known to be outside the knowledge base, including the two from the transcript above. For every suggestion returned, ask it through the live pipeline and assert that it is answered (`grounded=True`). Report the share of suggestions that are answerable (target 100%) and the share of not-found replies that mention internal mechanics (target 0%). Use a model judge with a structured output for the second measure, not regex.
- `eval_routing.py` must still score 100%.

## Process

1. Write a short plan first: files, the storage choice with its reason, config keys and tests. Wait for my approval.
2. Implement in the order above, running `pytest` and `npm test` after each step.
3. Update the README and `docs/kb-setup.md`.
4. Finish with a summary table: each change, its flag, its default, and the eval numbers.
