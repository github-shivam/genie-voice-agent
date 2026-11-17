// The tester's question counter in the header, from /api/auth/usage ({ limit, remaining,
// resets_in_secs }). Empty for the owner (limit null), who has no limit, or before it is known.
export function usageLabel(usage) {
  if (!usage || usage.limit == null) return "";
  const { limit, remaining } = usage;
  if (remaining > 0) return `${remaining} of ${limit} question${limit === 1 ? "" : "s"} left this hour`;
  // Rounded up, like the backend's message: "in 1 min" for anything under a minute.
  const minutes = Math.max(1, Math.ceil((usage.resets_in_secs ?? 3600) / 60));
  return `Limit reached. Next question in ${minutes} min`;
}
