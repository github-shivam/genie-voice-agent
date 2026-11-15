// When the page opens, must the person see the sign-in card first?
//
// Signing in is optional by default: a first-time visitor is offered the card, and someone who chose
// "Continue as guest" before (remembered in the browser) goes straight to the chat. With the backend's
// AUTH_REQUIRED=true there are no guests, so a remembered guest choice means nothing and the card always
// comes first until someone is signed in.
export function needsSignIn({ user, required, guestChosen }) {
  if (user) return false;
  return required || !guestChosen;
}

// "Continue as guest" is only offered when guests can actually use the app.
export function guestsAllowed(required) {
  return !required;
}

// Can the card be closed to go back to the chat? Only when there is a chat to go back to: someone is
// signed in, or guests are allowed and this person already chose to be one.
export function canDismissSignIn({ user, required, guestChosen }) {
  return !!user || (!required && guestChosen);
}
