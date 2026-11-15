// While Genie is speaking the microphone stays open so the person can interrupt. Echo cancellation
// keeps most of Genie's voice out, but on speakers some leaks back and is transcribed. This tells
// that apart from the person speaking.
//
// What leaks back is Genie's own sentence, in order. A person interrupting says other words, or at
// most repeats a few of Genie's words inside a longer sentence of their own. So the check looks for
// runs of consecutive heard words that appear in the same order in what Genie said, not for single
// words that happen to occur in it.

// Genie's voice can still arrive in a transcript this long after the clip ended (the microphone
// pipeline and Scribe's pause detection delay it). Anything later is the person, even if it repeats
// Genie's words, such as a follow-up question about what was just said.
export const ECHO_TAIL_MS = 1500;

const MIN_RUN = 3; // consecutive heard words in Genie's order that count as Genie
const ECHO_SHARE = 0.7; // share of heard words that must be covered by such runs
const MAX_SPOKEN_NUMBER = 999_999_999;

// Words people use to take the floor. Genie does say them inside sentences ("please wait for the
// vendor"), so a bare "wait" or "stop" is Genie's echo only when that is all Genie is saying.
// (Filler like "okay" is deliberately not here: Genie's own acknowledgements start with it.)
const TAKE_THE_FLOOR = new Set([
  "stop", "wait", "hold", "cancel", "pause", "enough", "quiet", "shush", "nevermind", "hang", "shut",
]);
const FLOOR_FILLER = new Set(["on", "up", "it", "please"]);

const isTakeTheFloor = (words) =>
  words.some((w) => TAKE_THE_FLOOR.has(w)) &&
  words.every((w) => TAKE_THE_FLOOR.has(w) || FLOOR_FILLER.has(w));

const ONES = [
  "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven",
  "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen",
];
const TENS = ["", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"];
const SCALES = [
  [1_000_000, "million"],
  [1_000, "thousand"],
];

// 45 -> ["forty", "five"], so "45" and "forty-five" tokenize the same way.
function numberWords(n) {
  if (n < 20) return [ONES[n]];
  if (n < 100) return [TENS[Math.floor(n / 10)], ...(n % 10 ? [ONES[n % 10]] : [])];
  if (n < 1000) {
    return [ONES[Math.floor(n / 100)], "hundred", ...(n % 100 ? numberWords(n % 100) : [])];
  }
  for (const [size, name] of SCALES) {
    if (n >= size) {
      return [...numberWords(Math.floor(n / size)), name, ...(n % size ? numberWords(n % size) : [])];
    }
  }
  return [];
}

// Lowercase words, with digits written out as words and apostrophes dropped ("it's" is "its"), and
// letters split from digits ("P1" is "p one"), so
// that what Scribe heard and what the speech engine was given line up whichever way each wrote it.
export function tokenize(text) {
  const raw = (text || "").toLowerCase().replace(/(?<=\p{L})'(?=\p{L})/gu, "").match(/\p{L}+|\p{N}+/gu) || [];
  return raw.flatMap((token) => {
    if (!/^\d+$/.test(token)) return [token];
    const n = Number(token);
    if (token.length > 1 && token.startsWith("0")) return [...token].flatMap((d) => numberWords(Number(d)));
    return n <= MAX_SPOKEN_NUMBER ? numberWords(n) : [...token].flatMap((d) => numberWords(Number(d)));
  });
}

// Whether there is anything to act on at all. An empty transcript is neither echo nor a question.
export const hasWords = (text) => tokenize(text).length > 0;

// The longest stretch of `heard` starting at `from` that also runs, in order and without a break,
// through `spoken` from `at`. One word may differ in the middle (a misheard word). Returns how many
// heard words it covers and how many of them matched exactly.
function runAt(heard, from, spoken, at) {
  let length = 0;
  let exact = 0;
  let slip = false;
  while (from + length < heard.length && at + length < spoken.length) {
    if (heard[from + length] === spoken[at + length]) {
      exact++;
    } else if (
      !slip &&
      exact > 0 &&
      heard[from + length + 1] !== undefined &&
      spoken[at + length + 1] === heard[from + length + 1]
    ) {
      slip = true; // one misheard word, as long as the words around it agree
    } else {
      break;
    }
    length++;
  }
  return { length, exact };
}

function bestRun(heard, from, spoken) {
  let best = { length: 0, exact: 0 };
  for (let at = 0; at < spoken.length; at++) {
    const run = runAt(heard, from, spoken, at);
    if (run.exact > best.exact || (run.exact === best.exact && run.length > best.length)) best = run;
  }
  return best;
}

// True when what was heard is (nearly all) Genie's own words in `spokenText`: the text that was
// actually synthesized. False for an empty `heard`; callers decide what to do with silence.
export function isEchoOf(heard, spokenText) {
  const h = tokenize(heard);
  const s = tokenize(spokenText);
  if (h.length === 0 || s.length === 0) return false;

  if (h.length <= 2) {
    // One or two words: Genie's only if they are all there, in order, together.
    if (isTakeTheFloor(h)) return h.length === s.length && h.every((w, i) => w === s[i]);
    return bestRun(h, 0, s).length === h.length;
  }

  let matched = 0;
  for (let i = 0; i < h.length; ) {
    const run = bestRun(h, i, s);
    if (run.exact >= MIN_RUN) {
      matched += run.length;
      i += run.length;
    } else {
      i++;
    }
  }
  return matched / h.length >= ECHO_SHARE;
}

// `clips` is what Genie has said: { text, at } where `text` is the synthesized text and `at` is
// when the clip ended, or null while it is still playing. Only a clip that is playing, or ended
// less than `tailMs` before `asOf`, can be echoing into the microphone. `asOf` is when the person
// started talking (a transcript arrives later than the sound), by default now.
export function isEchoOfPlayback(heard, clips, asOf = Date.now(), tailMs = ECHO_TAIL_MS) {
  return clips.some(
    (clip) => (clip.at === null || asOf - clip.at < tailMs) && isEchoOf(heard, clip.text),
  );
}
