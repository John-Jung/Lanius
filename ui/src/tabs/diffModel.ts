/**
 * Text comparison for the Diff tab, run in a Web Worker.
 *
 * Myers' O(ND) difference algorithm in linear space (the "middle snake"
 * bisection), so the cost follows how much the texts differ rather than
 * the square of their length. Two similar responses of a megabyte compare in
 * milliseconds. When the texts differ too much to finish within the time
 * budget, the unresolved part is reported as one replacement and the result
 * is marked simplified, instead of running for minutes.
 */

export type CompareMode = 'word' | 'byte';

export interface CompareBlock {
  tag: 'equal' | 'insert' | 'delete' | 'replace';
  left: string;
  right: string;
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

export const DEFAULT_BUDGET_MS = 2000;

type Op = 'equal' | 'delete' | 'insert';
interface Run { op: Op; a: number; b: number; length: number }

/** Words split on whitespace, or characters by code point (not UTF-16 unit). */
function tokenize(text: string, mode: CompareMode): string[] {
  return mode === 'word' ? text.split(/\s+/).filter(Boolean) : Array.from(text);
}

/** Map tokens to small integers so the inner loops compare numbers. */
function encode(left: string[], right: string[]): [Int32Array, Int32Array] {
  const ids = new Map<string, number>();
  const code = (tokens: string[]) => {
    const out = new Int32Array(tokens.length);
    for (let i = 0; i < tokens.length; i++) {
      let id = ids.get(tokens[i]);
      if (id === undefined) { id = ids.size; ids.set(tokens[i], id); }
      out[i] = id;
    }
    return out;
  };
  return [code(left), code(right)];
}

class Differ {
  simplified = false;
  private readonly runs: Run[] = [];

  private readonly a: Int32Array;
  private readonly b: Int32Array;
  private readonly deadline: number;

  constructor(a: Int32Array, b: Int32Array, deadline: number) {
    this.a = a;
    this.b = b;
    this.deadline = deadline;
  }

  run(): Run[] {
    this.diff(0, this.a.length, 0, this.b.length);
    return this.runs;
  }

  private push(op: Op, a: number, b: number, length: number): void {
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
  private diff(aStart: number, aEnd: number, bStart: number, bEnd: number): void {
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
      const snake = this.middleSnake(aStart, aStart + n, bStart, bStart + m);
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
   * 'timeout' when the deadline passes first.
   */
  private middleSnake(
    aStart: number, aEnd: number, bStart: number, bEnd: number,
  ): [number, number] | 'disjoint' | 'timeout' {
    const { a, b } = this;
    const n = aEnd - aStart;
    const m = bEnd - bStart;
    const maxD = Math.ceil((n + m) / 2);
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
      if ((d & 15) === 0 && Date.now() > this.deadline) return 'timeout';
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
    // The paths never met: no token of one range occurs in the other.
    return 'disjoint';
  }
}

export function compareTexts(
  left: string,
  right: string,
  mode: CompareMode = 'word',
  budgetMs: number = DEFAULT_BUDGET_MS,
): CompareResult {
  const leftTokens = tokenize(left, mode);
  const rightTokens = tokenize(right, mode);
  const [a, b] = encode(leftTokens, rightTokens);
  const differ = new Differ(a, b, Date.now() + budgetMs);
  const runs = differ.run();
  const joiner = mode === 'word' ? ' ' : '';
  const text = (tokens: string[], start: number, length: number) => tokens.slice(start, start + length).join(joiner);

  const blocks: CompareBlock[] = [];
  let added = 0, removed = 0, unchanged = 0;
  for (let i = 0; i < runs.length; i++) {
    const run = runs[i];
    if (run.op === 'equal') {
      unchanged += run.length;
      blocks.push({ tag: 'equal', left: text(leftTokens, run.a, run.length), right: text(rightTokens, run.b, run.length) });
      continue;
    }
    // A deletion next to an insertion is one replacement, as before.
    const next = runs[i + 1];
    if (run.op === 'delete' && next?.op === 'insert') {
      removed += run.length;
      added += next.length;
      blocks.push({ tag: 'replace', left: text(leftTokens, run.a, run.length), right: text(rightTokens, next.b, next.length) });
      i++;
    } else if (run.op === 'delete') {
      removed += run.length;
      blocks.push({ tag: 'delete', left: text(leftTokens, run.a, run.length), right: '' });
    } else {
      added += run.length;
      blocks.push({ tag: 'insert', left: '', right: text(rightTokens, run.b, run.length) });
    }
  }
  const total = leftTokens.length + rightTokens.length;
  return {
    mode,
    blocks,
    added,
    removed,
    unchanged,
    similarity: total ? Math.round((2 * unchanged / total) * 10000) / 10000 : 1,
    identical: left === right,
    simplified: differ.simplified,
  };
}
