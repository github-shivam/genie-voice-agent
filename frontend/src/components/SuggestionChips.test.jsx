import { describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import SuggestionChips from "./SuggestionChips.jsx";
import MessageBubble from "./MessageBubble.jsx";

const TOPICS = [
  { id: "t1", label: "choosing a TTS engine", question: "What should I look for in a TTS engine?" },
  { id: "t2", label: "barge-in interruption handling", question: "How should a voice agent handle interruptions?" },
];

// The buttons SuggestionChips returns, from its element tree (no DOM needed).
function buttons(props) {
  const tree = SuggestionChips(props);
  return tree ? [].concat(tree.props.children) : [];
}

describe("SuggestionChips", () => {
  it("shows one chip per topic, with its label", () => {
    const html = renderToStaticMarkup(<SuggestionChips suggestions={TOPICS} onAsk={() => {}} />);
    expect(html).toContain('aria-label="Topics you can ask about"');
    expect(html).toContain(">choosing a TTS engine</button>");
    expect(html).toContain(">barge-in interruption handling</button>");
    expect(html.match(/<button/g)).toHaveLength(2);
  });

  it("asks the topic's question, not its label, when clicked", () => {
    const onAsk = vi.fn();
    const [first, second] = buttons({ suggestions: TOPICS, onAsk });
    second.props.onClick();
    first.props.onClick();
    expect(onAsk.mock.calls).toEqual([[TOPICS[1].question], [TOPICS[0].question]]);
  });

  it("renders nothing without suggestions", () => {
    expect(renderToStaticMarkup(<SuggestionChips suggestions={[]} onAsk={() => {}} />)).toBe("");
    expect(renderToStaticMarkup(<SuggestionChips onAsk={() => {}} />)).toBe("");
  });

  it("is disabled while Genie is busy", () => {
    const html = renderToStaticMarkup(<SuggestionChips suggestions={TOPICS} onAsk={() => {}} disabled />);
    expect(html.match(/disabled=""/g)).toHaveLength(2);
  });
});

describe("MessageBubble with suggestions", () => {
  const message = {
    id: 1,
    role: "assistant",
    text: "I don't have information on call flows.\n\nI can tell you about choosing a TTS engine and barge-in interruption handling.",
    spoken: "",
    suggestions: TOPICS,
  };

  it("shows the chips under the lead-in", () => {
    const html = renderToStaticMarkup(<MessageBubble message={message} onAsk={() => {}} />);
    expect(html.indexOf("I can tell you about")).toBeLessThan(html.indexOf('class="suggestions"'));
    expect(html).toContain(">choosing a TTS engine</button>");
  });

  it("shows no chips for an answer without suggestions", () => {
    const html = renderToStaticMarkup(<MessageBubble message={{ ...message, suggestions: [] }} onAsk={() => {}} />);
    expect(html).not.toContain('class="suggestions"');
  });
});
