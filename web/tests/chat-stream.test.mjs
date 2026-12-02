import test from 'node:test';
import assert from 'node:assert/strict';
import { parseEvents, applyEvent, emptyTurn, historyContent, plainText, recentHistory, statusLine } from '../src/lib/chat-stream.ts';
import { decodePolyline, highlightSchedule, labelPoint } from '../src/lib/route-overlay.ts';

const sse = (event, data) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;

test('complete events are parsed and an unfinished tail is kept for the next chunk', () => {
  const text = sse('meta', { request_id: 'r1' }) + sse('delta', { text: '你好' }) + 'event: delta\ndata: {"te';
  const { events, rest } = parseEvents(text);
  assert.deepEqual(events, [
    { event: 'meta', data: { request_id: 'r1' } },
    { event: 'delta', data: { text: '你好' } },
  ]);
  assert.equal(rest, 'event: delta\ndata: {"te');
  const next = parseEvents(rest + 'xt": "!"}\n\n');
  assert.deepEqual(next, { events: [{ event: 'delta', data: { text: '!' } }], rest: '' });
});

test('an event split at every possible point parses the same', () => {
  const whole = sse('router', { in_scope: true, p_in_scope: 0.9 }) + sse('done', { reason: 'answered' });
  for (let cut = 1; cut < whole.length; cut += 1) {
    const first = parseEvents(whole.slice(0, cut));
    const second = parseEvents(first.rest + whole.slice(cut));
    assert.deepEqual([...first.events, ...second.events].map((e) => e.event), ['router', 'done'], `cut at ${cut}`);
  }
});

test('CRLF line endings are accepted', () => {
  const { events } = parseEvents('event: done\r\ndata: {"reason":"answered"}\r\n\r\n');
  assert.deepEqual(events, [{ event: 'done', data: { reason: 'answered' } }]);
});

test('a malformed event becomes an error event instead of disappearing', () => {
  const { events } = parseEvents('event: delta\ndata: {not json}\n\n');
  assert.equal(events[0].event, 'error');
  assert.equal(events[0].data.code, 'bad_event');
});

test('events fold into one assistant turn with its debug information', () => {
  const stream = [
    { event: 'meta', data: { request_id: 'r1' } },
    { event: 'router', data: { in_scope: true, p_in_scope: 0.95, choice: 'transit', source: 'decision', latency_ms: 900, error: null } },
    { event: 'provider', data: { name: 'siliconflow', model: 'm', skipped: [['experiential-free', 'HTTP 429']] } },
    { event: 'delta', data: { text: 'I can' } },
    { event: 'delta', data: { text: "'t yet." } },
    { event: 'usage', data: { input_tokens: 221, output_tokens: 8 } },
    { event: 'future', data: { anything: 1 } },
    { event: 'done', data: { reason: 'answered' } },
  ];
  const turn = stream.reduce(applyEvent, emptyTurn());
  assert.equal(turn.text, "I can't yet.");
  assert.equal(turn.reason, 'answered');
  assert.equal(turn.requestId, 'r1');
  assert.equal(turn.router.choice, 'transit');
  assert.deepEqual(turn.provider.skipped, [['experiential-free', 'HTTP 429']]);
  assert.deepEqual(turn.usage, { input_tokens: 221, output_tokens: 8 });
  assert.equal(turn.error, null);
});

test('an error keeps the partial text and the done reason', () => {
  const turn = [
    { event: 'delta', data: { text: 'half' } },
    { event: 'error', data: { code: 'interrupted', message: 'The answer was cut off. Please try again.' } },
    { event: 'done', data: { reason: 'error' } },
  ].reduce(applyEvent, emptyTurn());
  assert.equal(turn.text, 'half');
  assert.deepEqual(turn.error, { code: 'interrupted', message: 'The answer was cut off. Please try again.' });
  assert.equal(turn.reason, 'error');
});

test('history keeps the newest messages and drops empty ones', () => {
  const turns = Array.from({ length: 14 }, (_, n) => ({ role: n % 2 ? 'assistant' : 'user', content: `m${n}` }));
  turns.push({ role: 'assistant', content: '   ' });
  const kept = recentHistory(turns);
  assert.equal(kept.length, 10);
  assert.equal(kept.at(0).content, 'm4');
  assert.equal(kept.at(-1).content, 'm13');
});

test('tool events track each call, and the status line follows them until text arrives', () => {
  let turn = emptyTurn();
  assert.equal(statusLine(turn), 'Thinking…');
  turn = applyEvent(turn, { event: 'tool', data: { phase: 'start', id: 'c1', name: 'plan_trip' } });
  assert.equal(statusLine(turn), 'Finding routes…');
  turn = applyEvent(turn, { event: 'tool', data: { phase: 'end', id: 'c1', name: 'plan_trip', status: 'ok', ms: 812,
    args: { origin: 'Metrotown', destination: 'Waterfront', depart_at: null } } });
  assert.deepEqual(turn.tools, [
    { id: 'c1', name: 'plan_trip', status: 'ok', ms: 812, args: 'Metrotown → Waterfront · now' },
  ]);
  assert.equal(statusLine(turn), 'Thinking…');
  turn = applyEvent(turn, { event: 'delta', data: { text: 'Take the 99.' } });
  assert.equal(statusLine(turn), null);
});

test('stray Markdown is stripped from the answer', () => {
  assert.equal(plainText('## Routes\n**Route 2** via `Metrotown`'), 'Routes\nRoute 2 via Metrotown');
});

test('route cards fold into the turn, end the status line, and go into the history after the text', () => {
  const cards = { routes: [{ number: 1, title: 'Route 1', tags: [], summary: '08:05–08:30', legs: [],
    transfers: [], evidence: null }], history: '(The user was shown these route cards.)\nRoute 1: 99' };
  let turn = applyEvent(emptyTurn(), { event: 'cards', data: cards });
  assert.deepEqual(turn.cards, cards);
  assert.equal(statusLine(turn), null);
  turn = applyEvent(turn, { event: 'delta', data: { text: 'Take route 1.' } });
  assert.equal(historyContent(turn), 'Take route 1.\n\n(The user was shown these route cards.)\nRoute 1: 99');
  assert.equal(historyContent(applyEvent(emptyTurn(), { event: 'delta', data: { text: 'Hi' } })), 'Hi');
});

test('encoded polylines decode to coordinates, and a cut string stops at the last whole point', () => {
  // The worked example in Google's polyline format documentation.
  assert.deepEqual(decodePolyline('_p~iF~ps|U_ulLnnqC_mqNvxq`@'), [
    { lat: 38.5, lng: -120.2 }, { lat: 40.7, lng: -120.95 }, { lat: 43.252, lng: -126.453 },
  ]);
  assert.deepEqual(decodePolyline('_p~iF~ps|U_ulL'), [{ lat: 38.5, lng: -120.2 }]);
  assert.deepEqual(decodePolyline(''), []);
});

test('route labels sit at staggered points so overlapping routes do not stack them', () => {
  const path = Array.from({ length: 11 }, (_, i) => ({ lat: i, lng: 0 }));
  assert.deepEqual([1, 2, 3].map((n) => labelPoint(path, n).lat), [3, 5, 7]);
  assert.equal(labelPoint([], 1), null);
});

test('a highlighted route blinks three times and returns to normal; reduced motion only thickens it', () => {
  const blink = highlightSchedule(false);
  assert.equal(blink.filter(([, state]) => state === 'bold').length, 3);
  assert.deepEqual(blink.at(-1), [1800, 'normal']);
  assert.deepEqual(highlightSchedule(true), [[0, 'bold'], [1800, 'normal']]);
  // In time order, so a later step never runs before an earlier one.
  assert.deepEqual(blink.map(([at]) => at), [...blink.map(([at]) => at)].sort((a, b) => a - b));
});
