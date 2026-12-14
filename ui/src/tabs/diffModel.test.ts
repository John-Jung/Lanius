import { describe, expect, it } from 'vitest';

import { compareTexts, type CompareResult } from './diffModel';

const FULL = { collapseEqualOver: Infinity };

/** Rebuild both texts from the blocks (byte mode keeps every character). */
function rebuild(result: CompareResult): [string, string] {
  let left = '';
  let right = '';
  for (const block of result.blocks) {
    if (block.tag === 'equal') { left += block.left; right += block.right; continue; }
    left += block.left;
    right += block.right;
  }
  return [left, right];
}

function lcsLength(a: string[], b: string[]): number {
  let previous = new Array<number>(b.length + 1).fill(0);
  for (const token of a) {
    const current = new Array<number>(b.length + 1).fill(0);
    for (let j = 0; j < b.length; j++) {
      current[j + 1] = token === b[j] ? previous[j] + 1 : Math.max(previous[j + 1], current[j]);
    }
    previous = current;
  }
  return previous[b.length];
}

function random(seed: number) {
  let state = seed;
  return () => ((state = (state * 1103515245 + 12345) % 2147483648) / 2147483648);
}

describe('compareTexts', () => {
  it('finds word changes with the same block shape as before', () => {
    const result = compareTexts('the quick brown fox', 'the slow brown fox jumps', 'word');
    expect(result.blocks).toEqual([
      { tag: 'equal', left: 'the', right: 'the' },
      { tag: 'replace', left: 'quick', right: 'slow' },
      { tag: 'equal', left: 'brown fox', right: 'brown fox' },
      { tag: 'insert', left: '', right: 'jumps' },
    ]);
    expect(result).toMatchObject({ added: 2, removed: 1, unchanged: 3, identical: false, simplified: false });
    expect(result.similarity).toBe(0.6667);
  });

  it('reports identical and empty texts', () => {
    expect(compareTexts('same text', 'same text')).toMatchObject({ identical: true, added: 0, removed: 0, similarity: 1 });
    expect(compareTexts('', '')).toMatchObject({ identical: true, blocks: [], similarity: 1 });
    expect(compareTexts('', 'new', 'byte').blocks).toEqual([{ tag: 'insert', left: '', right: 'new' }]);
    expect(compareTexts('old', '', 'byte').blocks).toEqual([{ tag: 'delete', left: 'old', right: '' }]);
  });

  it('compares characters by code point', () => {
    const result = compareTexts('a😀b', 'a😃b', 'byte');
    expect(result.blocks).toEqual([
      { tag: 'equal', left: 'a', right: 'a' },
      { tag: 'replace', left: '😀', right: '😃' },
      { tag: 'equal', left: 'b', right: 'b' },
    ]);
  });

  it('treats texts with nothing in common as one replacement, not as simplified', () => {
    const result = compareTexts('abc', 'xyz', 'byte');
    expect(result.blocks).toEqual([{ tag: 'replace', left: 'abc', right: 'xyz' }]);
    expect(result.simplified).toBe(false);
  });

  it('is exact and minimal on random inputs', () => {
    const next = random(7);
    for (let round = 0; round < 400; round++) {
      const alphabet = 'abcd'.slice(0, 2 + Math.floor(next() * 3));
      const make = () => Array.from({ length: Math.floor(next() * 40) }, () => alphabet[Math.floor(next() * alphabet.length)]).join('');
      const left = make();
      const right = make();
      const result = compareTexts(left, right, 'byte', FULL);
      expect(rebuild(result)).toEqual([left, right]);
      expect(result.unchanged).toBe(lcsLength(Array.from(left), Array.from(right)));
      expect(result.added).toBe(right.length - result.unchanged);
      expect(result.removed).toBe(left.length - result.unchanged);
    }
  });

  it('compares two similar megabyte responses quickly', () => {
    const left = Array.from({ length: 50_000 }, (_, i) => `{"id":${i},"name":"user${i}"}`).join(',');
    const right = left.replace('"user123"', '"admin"').replace('"id":40000', '"id":4e4');
    const started = performance.now();
    const result = compareTexts(left, right, 'byte', FULL);
    expect(performance.now() - started).toBeLessThan(1500);
    expect(result.simplified).toBe(false);
    expect(rebuild(result)).toEqual([left, right]);
    // Two edits; at character level each may split around shared characters.
    const changed = result.blocks.filter((block) => block.tag !== 'equal');
    expect(changed.length).toBeGreaterThanOrEqual(2);
    expect(changed.length).toBeLessThanOrEqual(4);
    expect(result.unchanged).toBeGreaterThan(left.length - 20);
  });

  it('gives up on detail instead of running long when texts are too different', () => {
    const next = random(3);
    const make = () => Array.from({ length: 200_000 }, () => 'ab'[Math.floor(next() * 2)]).join('');
    const left = make();
    const right = make();
    const started = performance.now();
    const result = compareTexts(left, right, 'byte', { budgetMs: 50, collapseEqualOver: Infinity, chunkAbove: Infinity });
    expect(performance.now() - started).toBeLessThan(2000);
    expect(result.simplified).toBe(true);
    expect(rebuild(result)).toEqual([left, right]);
  });

  it('compares large texts by chunks first and still rebuilds them exactly', () => {
    const next = random(11);
    for (let round = 0; round < 200; round++) {
      const alphabet = 'ab,{}>\n'.slice(0, 2 + Math.floor(next() * 6));
      const make = () => Array.from({ length: Math.floor(next() * 300) }, () => alphabet[Math.floor(next() * alphabet.length)]).join('');
      const left = make();
      const right = next() < 0.5 ? make() : left.slice(0, 100) + 'X' + left.slice(101);
      const result = compareTexts(left, right, 'byte', { chunkAbove: 0, collapseEqualOver: Infinity });
      expect(rebuild(result)).toEqual([left, right]);
      expect(result.unchanged + result.removed).toBe(left.length);
      expect(result.unchanged + result.added).toBe(right.length);
    }
  });

  it('keeps chunk-level changes around characters outside the BMP', () => {
    const left = 'a,b,' + '😀'.repeat(3) + ',c';
    const right = 'a,b,' + '😃'.repeat(3) + ',c';
    const result = compareTexts(left, right, 'byte', { chunkAbove: 0, collapseEqualOver: Infinity });
    expect(rebuild(result)).toEqual([left, right]);
  });

  it('shortens long unchanged stretches instead of returning them whole', () => {
    const middle = 'x'.repeat(10_000);
    const result = compareTexts(`a${middle}b`, `c${middle}d`, 'byte');
    const equal = result.blocks.find((block) => block.tag === 'equal')!;
    expect(equal.omitted).toBe(8_000);
    expect(equal.left).toHaveLength(2_000);
    expect(result.unchanged).toBe(10_000);
  });

  it('finishes a 20 MB minified pair within a few seconds', () => {
    const unit = '{"id":12345,"name":"user","tags":["a","b"]},';
    const left = unit.repeat(Math.ceil(10_000_000 / unit.length));
    const chars = left.split('');
    for (let i = 0; i < 20; i++) chars[Math.floor((i + 0.5) * left.length / 20)] = 'X';
    const right = chars.join('');
    const started = performance.now();
    const result = compareTexts(left, right, 'byte');
    expect(performance.now() - started).toBeLessThan(4000);
    expect(result.removed).toBeLessThanOrEqual(20);
    expect(result.added).toBeLessThanOrEqual(20);
  });
});
