/** Time the Diff tab's comparison on response-sized inputs.
 *
 * Runs diffModel.ts directly (Node 22.18+ strips TypeScript types) on two
 * kinds of pairs: "similar" responses that differ in 20 places, as when an
 * id or timestamp changes, and pairs with 2% of characters changed in
 * scattered places. Each comes as multi-line text and as one minified line.
 *
 *   node scripts/benchmark-diff.mjs
 */

import { compareTexts } from '../src/tabs/diffModel.ts';

function makePair(size, minified, edits) {
  let state = 1;
  const rnd = () => ((state = (state * 1103515245 + 12345) % 2147483648) / 2147483648);
  const words = ['<div class="item">', '</div>', '<span>', '</span>', 'token', 'value', 'user', 'id',
    '"name":', '"price":', '12345', 'lorem', 'ipsum', 'dolor', 'sit', 'amet'];
  const parts = [];
  let length = 0;
  while (length < size) {
    const word = words[Math.floor(rnd() * words.length)];
    parts.push(word);
    length += word.length + 1;
    if (!minified && rnd() < 0.08) parts.push('\n');
  }
  const left = parts.join(' ').slice(0, size);
  const right = left.split('');
  const count = edits ?? Math.max(1, Math.floor(size / 50));
  for (let i = 0; i < count; i++) right[Math.floor(rnd() * right.length)] = 'abcdefXYZ0123'[Math.floor(rnd() * 13)];
  return [left, right.join('')];
}

const cases = [
  ['similar', 5_000, 20], ['similar', 20_000, 20], ['similar', 100_000, 20], ['similar', 1_000_000, 20],
  ['2% changed', 5_000, null], ['2% changed', 20_000, null], ['2% changed', 100_000, null],
];
for (const minified of [false, true]) {
  for (const [label, size, edits] of cases) {
    const [left, right] = makePair(size, minified, edits);
    for (const mode of ['byte', 'word']) {
      const started = performance.now();
      const result = compareTexts(left, right, mode);
      const elapsed = performance.now() - started;
      console.log(
        `${(minified ? 'minified' : 'multi-line').padEnd(10)} ${label.padEnd(10)} ${String(size / 1000).padStart(5)} KB`
        + ` ${mode.padEnd(4)} | ${elapsed.toFixed(1).padStart(8)} ms${result.simplified ? ' (simplified)' : ''}`,
      );
    }
  }
}
