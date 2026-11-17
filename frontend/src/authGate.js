// Ask the server to end the session. The session cookie is HttpOnly, so only the server's response
// can clear it: if the request fails the person is still signed in and must be told so. Resolves with
// null once signed out, or with the message to show when not.
export async function trySignOut(logout) {
  try {
    await logout();
    return null;
  } catch (e) {
    // A server refusal has a useful reason; a lost request (no status) only says "Failed to fetch".
    const reason = e?.status && e.message ? ` ${e.message.replace(/\.$/, "")}.` : "";
    return `Sign-out failed, so you are still signed in.${reason} Please try again.`;
  }
}
