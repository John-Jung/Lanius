/**
 * Text comparison for the Diff tab, run in a Web Worker.
 *
 * Myers' O(ND) difference algorithm in linear space (the "middle snake"
 * bisection), so the cost follows how much the texts differ rather than
 * the square of their length. Large texts are compared in two passes:
 * first by chunks (lines, and JSON or HTML punctuation inside long lines),
 * then character by character only inside the chunks that changed.
 *
 * Time and memory stay bounded: when the texts differ too much to finish
 * within the budget, the unresolved part is reported as one replacement and
 * the result is marked simplified, and long unchanged stretches are returned
 * shortened instead of copied back whole.
 */

export type CompareMode = 'word' | 'byte';

export interface CompareBlock {
  tag: 'equal' | 'insert' | 'delete' | 'replace';
  left: string;
  right: string;
  /** Characters left out of the middle of a long unchanged block. */
  omitted?: number;
}

export interface CompareResult {
  mode: CompareMode;
  blocks: CompareBlock[];
  added: number;
  removed: number;
  unchanged: number;
  /** 2 * unchanged / (left tokens + right tokens), as difflib's ratio(). */
  similarity: number;
  identical: boolean;
  /** Part of the texts was too different to compare within the budget. */
  simplified: boolean;
}

export interface CompareOptions {
  budgetMs?: number;
  /** Shorten unchanged blocks longer than this many characters. */
  collapseEqualOver?: number;
  /** Compare by chunks first above this many characters (character mode). */
  chunkAbove?: number;
}

export const DEFAULT_BUDGET_MS = 2000;
/** Larger inputs are refused before they reach the worker. */
export const MAX_COMPARE_CHARS = 20_000_000;
const COLLAPSE_EQUAL_OVER = 4000;
const COLLAPSE_KEEP = 1000;
const CHUNK_ABOVE = 1_000_000;
/** Longest chunk; keeps base64 or other delimiter-free runs small. */
const CHUNK_MAX = 256;
/** Edit distance beyond which one search gives up (bounds memory). */
const MAX_EDIT_DISTANCE = 1 << 20;

type Op = 'equal' | 'delete' | 'insert';
interface Run { op: Op; a: number; b: number; length: number }
type Ids = Int32Array | Uint16Array;

const SURROGATE = /[\uD800-\uDFFF]/;

/** Characters as ids, and the UTF-16 offset of each when they differ. */
function charTokens(text: string): { ids: Ids; starts: Uint32Array | null } {
  if (!SURROGATE.test(text)) {
    // No surrogates: one UTF-16 unit is one character, 2 bytes each.
    const ids = new Uint16Array(text.length);
    for (let i = 0; i < text.length; i++) ids[i] = text.charCodeAt(i);
    return { ids, starts: null };
  }
  let count = 0;
  for (const _char of text) count++;
  const ids = new Int32Array(count);
  const starts = new Uint32Array(count + 1);
  let index = 0;
  let offset = 0;
  for (const char of text) {
    ids[index] = char.codePointAt(0)!;
    starts[index++] = offset;
    offset += char.length;
  }
  starts[count] = offset;
  return { ids, starts };
}

/** Pieces matched by `pattern`, as ids shared by both sides, with offsets. */
function pieceTokens(text: string, pattern: RegExp, intern: Map<string, number>) {
  const ids: number[] = [];
  const starts: number[] = [];
  const ends: number[] = [];
  for (const match of text.matchAll(pattern)) {
    const piece = match[0];
    if (!piece) continue;
    let id = intern.get(piece);
    if (id === undefined) { id = intern.size; intern.set(piece, id); }
    ids.push(id);
    starts.push(match.index);
    ends.push(match.index + piece.length);
  }
  return { ids: Int32Array.from(ids), starts: Uint32Array.from(starts), ends: Uint32Array.from(ends) };
}

const WORDS = /\S+/g;
// Up to and including a line break or JSON/HTML punctuation, at most CHUNK_MAX
// characters, so a minified line still splits into many small chunks.
const CHUNKS = new RegExp(`[^\\n,;{}>]{0,${CHUNK_MAX - 1}}[\\n,;{}>]|[^\\n,;{}>]{1,${CHUNK_MAX}}`, 'g');

class Differ {
  simplified = false;
  readonly runs: Run[] = [];
  private readonly a: Ids;
  private readonly b: Ids;
  private readonly deadline: number;

  constructor(a: Ids, b: Ids, deadline: number) {
    this.a = a;
    this.b = b;
    this.deadline = deadline;
  }

  push(op: Op, a: number, b: number, length: number): void {
    if (length <= 0) return;
    const last = this.runs[this.runs.length - 1];
    if (last && last.op === op && last.a + (op === 'insert' ? 0 : last.length) === a
      && last.b + (op === 'delete' ? 0 : last.length) === b) {
      last.length += length;
      return;
    }
    this.runs.push({ op, a, b, length });
  }

  /** Diff a[aStart:aEnd] against b[bStart:bEnd], appending runs in order. */
  diff(aStart: number, aEnd: number, bStart: number, bEnd: number): void {
    const { a, b } = this;
    let prefix = 0;
    while (aStart + prefix < aEnd && bStart + prefix < bEnd && a[aStart + prefix] === b[bStart + prefix]) prefix++;
    this.push('equal', aStart, bStart, prefix);
    aStart += prefix;
    bStart += prefix;
    let suffix = 0;
    while (aEnd - suffix > aStart && bEnd - suffix > bStart && a[aEnd - suffix - 1] === b[bEnd - suffix - 1]) suffix++;
    const n = aEnd - suffix - aStart;
    const m = bEnd - suffix - bStart;
    if (n === 0) {
      this.push('insert', aStart, bStart, m);
    } else if (m === 0) {
      this.push('delete', aStart, bStart, n);
    } else {
      const snake = Date.now() > this.deadline ? 'timeout' : this.middleSnake(aStart, aStart + n, bStart, bStart + m);
      if (snake === 'timeout' || snake === 'disjoint') {
        // Nothing in common, or out of time: this part is one replacement.
        if (snake === 'timeout') this.simplified = true;
        this.push('delete', aStart, bStart, n);
        this.push('insert', aStart + n, bStart, m);
      } else {
        this.diff(aStart, snake[0], bStart, snake[1]);
        this.diff(snake[0], aStart + n, snake[1], bStart + m);
      }
    }
    this.push('equal', aEnd - suffix, bEnd - suffix, suffix);
  }

  /**
   * Find a point on an optimal edit path that splits the problem in two
   * (Myers 1986, section 4b; laid out as in diff-match-patch's bisect).
   * Returns absolute [x, y], 'disjoint' when the ranges share nothing, or
   * 'timeout' when the deadline or the edit distance limit is reached.
   */
  private middleSnake(
    aStart: number, aEnd: number, bStart: number, bEnd: number,
  ): [number, number] | 'disjoint' | 'timeout' {
    const { a, b } = this;
    const n = aEnd - aStart;
    const m = bEnd - bStart;
    const fullD = Math.ceil((n + m) / 2);
    const maxD = Math.min(fullD, MAX_EDIT_DISTANCE);
    const offset = maxD + 1;
    const size = 2 * maxD + 3;
    const forward = new Int32Array(size).fill(-1);
    const reverse = new Int32Array(size).fill(-1);
    forward[offset + 1] = 0;
    reverse[offset + 1] = 0;
    const delta = n - m;
    const odd = delta % 2 !== 0;
    // Diagonals that have run off the grid are skipped on later rounds.
    let kStartF = 0, kEndF = 0, kStartR = 0, kEndR = 0;
    for (let d = 0; d < maxD; d++) {
      if (Date.now() > this.deadline) return 'timeout';
      for (let k = -d + kStartF; k <= d - kEndF; k += 2) {
        const index = offset + k;
        let x = k === -d || (k !== d && forward[index - 1] < forward[index + 1])
          ? forward[index + 1]
          : forward[index - 1] + 1;
        let y = x - k;
        while (x < n && y < m && a[aStart + x] === b[bStart + y]) { x++; y++; }
        forward[index] = x;
        if (x > n) kEndF += 2;
        else if (y > m) kStartF += 2;
        else if (odd) {
          const reverseIndex = offset + delta - k;
          if (reverseIndex >= 0 && reverseIndex < size && reverse[reverseIndex] !== -1 && x >= n - reverse[reverseIndex]) {
            return [aStart + x, bStart + y];
          }
        }
      }
      for (let k = -d + kStartR; k <= d - kEndR; k += 2) {
        const index = offset + k;
        let x = k === -d || (k !== d && reverse[index - 1] < reverse[index + 1])
          ? reverse[index + 1]
          : reverse[index - 1] + 1;
        let y = x - k;
        while (x < n && y < m && a[aEnd - x - 1] === b[bEnd - y - 1]) { x++; y++; }
        reverse[index] = x;
        if (x > n) kEndR += 2;
        else if (y > m) kStartR += 2;
        else if (!odd) {
          const forwardIndex = offset + delta - k;
          if (forwardIndex >= 0 && forwardIndex < size && forward[forwardIndex] !== -1) {
            const forwardX = forward[forwardIndex];
            const forwardY = forwardX - (delta - k);
            if (forwardX >= n - x) return [aStart + forwardX, bStart + forwardY];
          }
        }
      }
    }
    // The paths never met: no token of one range occurs in the other, unless
    // the search stopped early at the edit distance limit.
    return maxD < fullD ? 'timeout' : 'disjoint';
  }
}

/**
 * Character runs in UTF-16 units for large texts: chunks first, then
 * characters inside each changed stretch.
 */
function chunkedCharRuns(left: string, right: string, deadline: number): { runs: Run[]; simplified: boolean } {
  const intern = new Map<string, number>();
  const leftChunks = pieceTokens(left, CHUNKS, intern);
  const rightChunks = pieceTokens(right, CHUNKS, intern);
  intern.clear();
  const coarse = new Differ(leftChunks.ids, rightChunks.ids, deadline);
  coarse.diff(0, leftChunks.ids.length, 0, rightChunks.ids.length);
  // Offsets of chunk boundaries; chunks are contiguous and cover the text.
  const leftAt = (index: number) => index < leftChunks.starts.length ? leftChunks.starts[index] : left.length;
  const rightAt = (index: number) => index < rightChunks.starts.length ? rightChunks.starts[index] : right.length;
  const out = new Differ(new Uint16Array(0), new Uint16Array(0), deadline);
  let simplified = coarse.simplified;
  for (let i = 0; i < coarse.runs.length; i++) {
    const run = coarse.runs[i];
    if (run.op === 'equal') {
      const a = leftAt(run.a);
      out.push('equal', a, rightAt(run.b), leftAt(run.a + run.length) - a);
      continue;
    }
    // This change: every deletion and insertion up to the next equal run,
    // in whichever order the search produced them. They are contiguous.
    let deletedChunks = 0;
    let insertedChunks = 0;
    let last = i;
    for (; last < coarse.runs.length && coarse.runs[last].op !== 'equal'; last++) {
      if (coarse.runs[last].op === 'delete') deletedChunks += coarse.runs[last].length;
      else insertedChunks += coarse.runs[last].length;
    }
    i = last - 1;
    const aStart = leftAt(run.a);
    const aEnd = leftAt(run.a + deletedChunks);
    const bStart = rightAt(run.b);
    const bEnd = rightAt(run.b + insertedChunks);
    const leftPart = left.slice(aStart, aEnd);
    const rightPart = right.slice(bStart, bEnd);
    if (SURROGATE.test(leftPart) || SURROGATE.test(rightPart)) {
      // Rare: keep the chunk-level change rather than map code points back.
      out.push('delete', aStart, bStart, aEnd - aStart);
      out.push('insert', aEnd, bStart, bEnd - bStart);
      continue;
    }
    const fine = new Differ(charTokens(leftPart).ids, charTokens(rightPart).ids, deadline);
    fine.diff(0, leftPart.length, 0, rightPart.length);
    simplified ||= fine.simplified;
    for (const part of fine.runs) out.push(part.op, aStart + part.a, bStart + part.b, part.length);
  }
  return { runs: out.runs, simplified };
}

export function compareTexts(
  left: string,
  right: string,
  mode: CompareMode = 'word',
  options: CompareOptions = {},
): CompareResult {
  const deadline = Date.now() + (options.budgetMs ?? DEFAULT_BUDGET_MS);
  const collapseOver = options.collapseEqualOver ?? COLLAPSE_EQUAL_OVER;
  let runs: Run[];
  let simplified: boolean;
  let leftText: (start: number, length: number) => string;
  let rightText: (start: number, length: number) => string;
  let total: number;
  let joiner = '';

  if (mode === 'word') {
    const intern = new Map<string, number>();
    const leftWords = pieceTokens(left, WORDS, intern);
    const rightWords = pieceTokens(right, WORDS, intern);
    intern.clear();
    const differ = new Differ(leftWords.ids, rightWords.ids, deadline);
    differ.diff(0, leftWords.ids.length, 0, rightWords.ids.length);
    runs = differ.runs;
    simplified = differ.simplified;
    const words = (text: string, tokens: typeof leftWords) => (start: number, length: number) => {
      const parts: string[] = [];
      for (let i = start; i < start + length; i++) parts.push(text.slice(tokens.starts[i], tokens.ends[i]));
      return parts.join(' ');
    };
    leftText = words(left, leftWords);
    rightText = words(right, rightWords);
    total = leftWords.ids.length + rightWords.ids.length;
    joiner = ' ';
  } else if (left.length + right.length > (options.chunkAbove ?? CHUNK_ABOVE)) {
    // Counted in UTF-16 units here, which equal characters without surrogates.
    ({ runs, simplified } = chunkedCharRuns(left, right, deadline));
    leftText = (start, length) => left.slice(start, start + length);
    rightText = (start, length) => right.slice(start, start + length);
    total = left.length + right.length;
  } else {
    const leftChars = charTokens(left);
    const rightChars = charTokens(right);
    const differ = new Differ(leftChars.ids, rightChars.ids, deadline);
    differ.diff(0, leftChars.ids.length, 0, rightChars.ids.length);
    runs = differ.runs;
    simplified = differ.simplified;
    const chars = (text: string, starts: Uint32Array | null) => (start: number, length: number) => starts
      ? text.slice(starts[start], starts[start + length])
      : text.slice(start, start + length);
    leftText = chars(left, leftChars.starts);
    rightText = chars(right, rightChars.starts);
    total = leftChars.ids.length + rightChars.ids.length;
  }

  const blocks: CompareBlock[] = [];
  let added = 0, removed = 0, unchanged = 0;
  for (let i = 0; i < runs.length; i++) {
    const run = runs[i];
    if (run.op === 'equal') {
      unchanged += run.length;
      const text = leftText(run.a, run.length);
      if (text.length > collapseOver) {
        // Long unchanged stretch: keep its ends and say how much is skipped,
        // rather than copy megabytes back and render them.
        const keep = Math.min(COLLAPSE_KEEP, Math.floor(collapseOver / 2));
        const kept = text.slice(0, keep) + joiner + text.slice(text.length - keep);
        blocks.push({ tag: 'equal', left: kept, right: kept, omitted: text.length - 2 * keep });
      } else {
        blocks.push({ tag: 'equal', left: text, right: rightText(run.b, run.length) });
      }
      continue;
    }
    // A deletion next to an insertion, in either order, is one replacement.
    const next = runs[i + 1];
    if (next && next.op !== 'equal' && next.op !== run.op) {
      const deleted = run.op === 'delete' ? run : next;
      const inserted = run.op === 'insert' ? run : next;
      removed += deleted.length;
      added += inserted.length;
      blocks.push({ tag: 'replace', left: leftText(deleted.a, deleted.length), right: rightText(inserted.b, inserted.length) });
      i++;
    } else if (run.op === 'delete') {
      removed += run.length;
      blocks.push({ tag: 'delete', left: leftText(run.a, run.length), right: '' });
    } else {
      added += run.length;
      blocks.push({ tag: 'insert', left: '', right: rightText(run.b, run.length) });
    }
  }
  return {
    mode,
    blocks,
    added,
    removed,
    unchanged,
    similarity: total ? Math.round((2 * unchanged / total) * 10000) / 10000 : 1,
    identical: left === right,
    simplified,
  };
}
