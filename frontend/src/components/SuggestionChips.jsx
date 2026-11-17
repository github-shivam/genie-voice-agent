// Verified topics Genie offered after something it does not cover (ChatResponse.suggestions). Each
// one was checked against the knowledge base, so asking its question gets an answer. The chip shows
// the topic's label; clicking it asks the topic's question.
export default function SuggestionChips({ suggestions, onAsk, disabled = false }) {
  if (!suggestions?.length || !onAsk) return null;
  return (
    <div className="suggestions" role="group" aria-label="Topics you can ask about">
      {suggestions.map((s) => (
        <button key={s.id} type="button" disabled={disabled} onClick={() => onAsk(s.question)}>
          {s.label}
        </button>
      ))}
    </div>
  );
}
