import { describe, expect, it } from 'vitest';

import type { RunResult, RunSummary, FlowDetail, FlowSummary } from '../api/types';
import {
  OPEN_MARKER,
  CLOSE_MARKER,
  addMarker,
  clearMarkers,
  countPositions,
  estimateRequests,
  getRunProgress,
  markOutliers,
  mergeResults,
  parsePayloads,
  requiredSets,
  templateFromFlow,
} from './fuzzerModel';

const O = OPEN_MARKER;
const C = CLOSE_MARKER;

function result(index: number, length: number): RunResult {
  return {
    index,
    payloads: [`p${index}`],
    status_code: 200,
    length,
    duration_ms: 1,
    error: null,
    flow_id: `f${index}`,
  };
}

describe('countPositions', () => {
  it('counts balanced marker pairs', () => {
    expect(countPositions(`GET /?a=${O}1${C}&b=${O}2${C} HTTP/1.1`)).toBe(2);
    expect(countPositions('GET / HTTP/1.1')).toBe(0);
  });

  it('reports unbalanced markers as -1', () => {
    expect(countPositions(`GET /?a=${O}1 HTTP/1.1`)).toBe(-1);
    expect(countPositions(`GET /?a=${O}1${O}2${C}${C} HTTP/1.1`)).toBe(-1);
  });

  it('treats a close outside a marker as text', () => {
    expect(countPositions(`POST /?q=${O}x${C} HTTP/1.1\n\n{"a":{"b":1}}`)).toBe(1);
    expect(countPositions(`GET /?a=1${C} HTTP/1.1`)).toBe(0);
  });
});

describe('getRunProgress', () => {
  const run: RunSummary = {
    id: 'run', mode: 'single_position', url: 'https://example.test',
    status: 'running', total: 100, completed: 20,
    started_at: 100, finished_at: null, error: null,
  };

  it('shows a useful average speed and estimated remaining time', () => {
    expect(getRunProgress(run, 110)).toEqual({
      percent: 20, rate: 2, remainingSeconds: 40,
    });
  });

  it('waits for enough results and never estimates after a run stops', () => {
    expect(getRunProgress({ ...run, completed: 2 }, 110).remainingSeconds).toBeNull();
    expect(getRunProgress({ ...run, total: 1000, completed: 999 }, 110).percent).toBe(99);
    expect(getRunProgress({ ...run, status: 'stopped' }, 110)).toEqual({
      percent: 20, rate: null, remainingSeconds: null,
    });
  });
});

describe('addMarker', () => {
  it('wraps the selected range', () => {
    expect(addMarker('GET /a?q=word HTTP/1.1', 9, 13)).toBe(
      `GET /a?q=${O}word${C} HTTP/1.1`,
    );
  });

  it('ignores empty selections', () => {
    expect(addMarker('abc', 1, 1)).toBe('abc');
  });
});

describe('clearMarkers', () => {
  it('removes every marker but keeps the values', () => {
    expect(clearMarkers(`GET /?a=${O}1${C} HTTP/1.1`)).toBe(
      'GET /?a=1 HTTP/1.1',
    );
  });

  it('keeps nested JSON braces intact', () => {
    expect(clearMarkers(`POST /?q=${O}x${C} HTTP/1.1\n\n{"a":{"b":1}}`)).toBe(
      'POST /?q=x HTTP/1.1\n\n{"a":{"b":1}}',
    );
  });
});

describe('parsePayloads', () => {
  it('splits lines and drops blanks', () => {
    expect(parsePayloads('a\n\n b \nc\n')).toEqual(['a', 'b', 'c']);
  });

  it('handles an empty wordlist', () => {
    expect(parsePayloads('   ')).toEqual([]);
  });
});

describe('estimateRequests', () => {
  const sets = [
    ['a', 'b'],
    ['x', 'y', 'z'],
  ];

  it('matches the engine for each run type', () => {
    expect(estimateRequests('single_position', 2, sets)).toBe(4);
    expect(estimateRequests('shared_payload', 3, sets)).toBe(2);
    expect(estimateRequests('lockstep', 2, sets)).toBe(2);
    expect(estimateRequests('cartesian', 2, sets)).toBe(6);
  });

  it('returns 0 without positions or sets', () => {
    expect(estimateRequests('single_position', 0, sets)).toBe(0);
    expect(estimateRequests('single_position', 2, [])).toBe(0);
  });

  it('returns 0 when multi-set modes lack sets', () => {
    expect(estimateRequests('cartesian', 2, [['a']])).toBe(0);
    expect(estimateRequests('lockstep', 3, sets)).toBe(0);
  });
});

describe('requiredSets', () => {
  it('single-set modes need one set', () => {
    expect(requiredSets('single_position', 3)).toBe(1);
    expect(requiredSets('shared_payload', 3)).toBe(1);
  });

  it('multi-set modes need one set per position', () => {
    expect(requiredSets('lockstep', 3)).toBe(3);
    expect(requiredSets('cartesian', 2)).toBe(2);
    expect(requiredSets('cartesian', 0)).toBe(1);
  });
});

describe('templateFromFlow', () => {
  const flow: FlowSummary = {
    id: 'f1',
    type: 'http',
    client_addr: null,
    server_addr: null,
    scheme: 'https',
    method: 'POST',
    host: 'api.test',
    port: 443,
    path: '/login',
    query: 'next=/a',
    http_version: 'HTTP/1.1',
    request_size: 0,
    started_at: 1,
    status_code: 200,
    reason: 'OK',
    response_size: 0,
    response_mime: null,
    completed_at: null,
    duration_ms: null,
    error: null,
    source: 'proxy',
    comment: null,
  };

  it('builds a raw template and origin', () => {
    const detail = {
      ...flow,
      request_headers: [['Host', 'api.test']],
      request_body: 'u=a',
      response_headers: null,
      response_body: null,
    } as unknown as FlowDetail;
    const built = templateFromFlow(flow, detail);
    expect(built.url).toBe('https://api.test');
    expect(built.template).toContain('POST /login?next=/a HTTP/1.1');
    expect(built.template.endsWith('u=a')).toBe(true);
  });

  it('works without detail', () => {
    expect(templateFromFlow(flow).template).toContain('Host: api.test');
  });
});

describe('markOutliers', () => {
  it('flags responses whose length differs from the majority', () => {
    const results = [
      result(0, 100),
      result(1, 100),
      result(2, 100),
      result(3, 250),
    ];
    expect([...markOutliers(results)]).toEqual([3]);
  });

  it('returns nothing when there is no dominant length', () => {
    expect(markOutliers([result(0, 1), result(1, 2), result(2, 3)]).size).toBe(
      0,
    );
  });

  it('needs at least three results', () => {
    expect(markOutliers([result(0, 1), result(1, 9)]).size).toBe(0);
  });
});

describe('mergeResults', () => {
  const result = (index: number, length = 10): RunResult => ({
    index, payloads: [`p${index}`], status_code: 200, length,
    duration_ms: 1, error: null, flow_id: `f${index}`,
  });

  it('appends results that arrive in order', () => {
    const merged = mergeResults([result(0), result(1)], [result(2), result(3)]);
    expect(merged.map((r) => r.index)).toEqual([0, 1, 2, 3]);
  });

  it('keeps index order when results complete out of order', () => {
    const merged = mergeResults([result(0), result(3)], [result(2), result(1), result(5)]);
    expect(merged.map((r) => r.index)).toEqual([0, 1, 2, 3, 5]);
  });

  it('ignores results it already has, including duplicates in one batch', () => {
    const existing = [result(0), result(1)];
    expect(mergeResults(existing, [result(1)])).toBe(existing);
    expect(mergeResults(existing, []).map((r) => r.index)).toEqual([0, 1]);
    expect(mergeResults([], [result(4), result(4)]).map((r) => r.index)).toEqual([4]);
  });

  it('keeps live results that a slower full read does not have yet', () => {
    const live = [result(0), result(1), result(2)];
    const staleRead = [result(0), result(1, 99)];
    const merged = mergeResults(staleRead, live);
    expect(merged.map((r) => r.index)).toEqual([0, 1, 2]);
    expect(merged[1].length).toBe(99); // what the read had wins for a shared index
  });
});
