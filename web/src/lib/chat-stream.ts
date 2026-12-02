/**
 * The chat's pure logic: reading agent-service's server-sent events and folding them into one
 * assistant turn. No DOM and no network here (chat-client.ts wires those), so it is tested on its own.
 * Event contract: agent-service/src/agent_service/app.py (meta, router, provider, tool, map, delta, usage, error,
 * done). `map` is not folded into the turn: chat-client.ts hands it to the map panel as it arrives.
 */

export interface StreamEvent { event: string; data: Record<string, unknown> }

/**
 * Splits buffered stream text into complete events plus the unfinished tail (M11: a reader buffers half
 * lines). Network chunks end anywhere, even inside a multi-byte character, so the caller decodes with
 * TextDecoder({ stream: true }) and passes the text here; an event is complete only at a blank line.
 */
export function parseEvents(buffer: string): { events: StreamEvent[]; rest: string } {
  const normalized = buffer.replace(/\r\n/g, '\n');
  const blocks = normalized.split('\n\n');
  const rest = blocks.pop() ?? '';
  const events: StreamEvent[] = [];
  for (const block of blocks) {
    let event = 'message';
    const data: string[] = [];
    for (const line of block.split('\n')) {
      if (line.startsWith('event:')) event = line.slice(6).trim();
      else if (line.startsWith('data:')) data.push(line.slice(5).replace(/^ /, ''));
    }
    if (data.length === 0) continue;
    try {
      events.push({ event, data: JSON.parse(data.join('\n')) });
    } catch {
      // A malformed event is a contract break; surface it as an error rather than dropping it silently.
      events.push({ event: 'error', data: { code: 'bad_event', message: 'The assistant sent a malformed event.' } });
    }
  }
  return { events, rest };
}

/** source 'unavailable': the decision model gave no decision, so the LLM was not called (in_scope is null). */
export interface RouterInfo {
  in_scope: boolean | null; p_in_scope: number | null; choice: string | null;
  source: 'decision' | 'unavailable'; latency_ms: number; error: string | null;
}
export interface ProviderInfo { name: string; model: string; skipped: [string, string][] }
export interface UsageInfo { input_tokens: number; output_tokens: number }
/** One tool call; status and ms arrive with its "end" event. */
export interface ToolInfo {
  id: string; name: string; status: string | null; ms: number | null;
  /** How the tool read its arguments, e.g. "Metrotown → Waterfront · now" (debug drawer). */
  args: string | null;
}

/** [2026-12-01] One line from the arguments the service echoes on the end event. */
export function describeArgs(args: unknown): string | null {
  if (!args || typeof args !== 'object') return null;
  const a = args as Record<string, unknown>;
  if (typeof a.origin !== 'string' || typeof a.destination !== 'string') return null;
  const when = typeof a.depart_at === 'string' ? a.depart_at : 'now';
  return `${a.origin} → ${a.destination} · ${when}`;
}

export interface AssistantTurn {
  text: string;
  /** Set once `done` arrives: answered, out_of_scope or error. */
  reason: string | null;
  error: { code: string; message: string } | null;
  requestId: string | null;
  router: RouterInfo | null;
  provider: ProviderInfo | null;
  usage: UsageInfo | null;
  tools: ToolInfo[];
}

export function emptyTurn(): AssistantTurn {
  return { text: '', reason: null, error: null, requestId: null, router: null, provider: null, usage: null, tools: [] };
}

function applyTool(tools: ToolInfo[], data: Record<string, unknown>): ToolInfo[] {
  const id = String(data.id);
  if (data.phase === 'start') return [...tools, { id, name: String(data.name), status: null, ms: null, args: null }];
  return tools.map((t) => (t.id === id ? { ...t, status: String(data.status), ms: Number(data.ms), args: describeArgs(data.args) } : t));
}

const TOOL_LABELS: Record<string, string> = { plan_trip: 'Finding routes…' };

/**
 * What to show while no answer text has arrived: the running tool's label, else "Thinking…". Null once
 * text streams or the turn ends. Labels follow the server's events, never a guess about progress.
 */
export function statusLine(turn: AssistantTurn): string | null {
  if (turn.text || turn.reason !== null || turn.error) return null;
  const running = turn.tools.findLast((t) => t.status === null);
  return running ? (TOOL_LABELS[running.name] ?? 'Working…') : 'Thinking…';
}

/** Folds one event into the turn. Unknown events are ignored, so the server can add events first. */
export function applyEvent(turn: AssistantTurn, { event, data }: StreamEvent): AssistantTurn {
  switch (event) {
    case 'meta': return { ...turn, requestId: String(data.request_id) };
    case 'router': return { ...turn, router: data as unknown as RouterInfo };
    case 'provider': return { ...turn, provider: data as unknown as ProviderInfo };
    case 'tool': return { ...turn, tools: applyTool(turn.tools, data) };
    case 'delta': return { ...turn, text: turn.text + String(data.text ?? '') };
    case 'usage': return { ...turn, usage: data as unknown as UsageInfo };
    case 'error': return { ...turn, error: { code: String(data.code), message: String(data.message ?? '') } };
    case 'done': return { ...turn, reason: String(data.reason) };
    default: return turn;
  }
}

/**
 * Evidence markers [2026-11-30]: the system prompt asks the model to wrap what it takes from the delay
 * snapshot in ⟦ ⟧ (agent-service prompts.py, EVIDENCE_OPEN/CLOSE). They are rare in ordinary text.
 */
export const EVIDENCE_OPEN = '\u27e6';
export const EVIDENCE_CLOSE = '\u27e7';

export interface Segment { text: string; evidence: boolean }

/**
 * The answer as plain and evidence segments, markers removed. Works on a half-streamed answer: an open
 * marker without its close marks the rest as evidence until the close arrives; a stray close is dropped.
 * The chat shows plain text, so Markdown the model emits despite the prompt is stripped rather than
 * printed (M5: the prompt only asks): bold and italic asterisks or underscores, heading hashes,
 * backticks.
 */
export function segments(text: string): Segment[] {
  const clean = text
    .replace(/\*\*|__/g, '')
    .replace(/^#{1,6}\s+/gm, '')
    .replace(/`/g, '');
  const out: Segment[] = [];
  let evidence = false;
  let current = '';
  const push = () => {
    if (current) out.push({ text: current, evidence });
    current = '';
  };
  for (const char of clean) {
    if (char === EVIDENCE_OPEN && !evidence) { push(); evidence = true; }
    else if (char === EVIDENCE_CLOSE) { if (evidence) { push(); evidence = false; } }
    else if (char === EVIDENCE_OPEN) { /* nested open: ignore */ }
    else current += char;
  }
  push();
  return out;
}

export interface HistoryTurn { role: 'user' | 'assistant'; content: string }

/** The newest `max` messages; the server cuts to the same number (MAX_HISTORY_MESSAGES). */
export function recentHistory(turns: HistoryTurn[], max = 10): HistoryTurn[] {
  return turns.filter((t) => t.content.trim() !== '').slice(-max);
}
