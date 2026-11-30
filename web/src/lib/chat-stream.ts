/**
 * The chat's pure logic: reading agent-service's server-sent events and folding them into one
 * assistant turn. No DOM and no network here (chat-client.ts wires those), so it is tested on its own.
 * Event contract: agent-service/src/agent_service/app.py (meta, router, provider, delta, usage, error, done).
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

export interface AssistantTurn {
  text: string;
  /** Set once `done` arrives: answered, out_of_scope or error. */
  reason: string | null;
  error: { code: string; message: string } | null;
  requestId: string | null;
  router: RouterInfo | null;
  provider: ProviderInfo | null;
  usage: UsageInfo | null;
}

export function emptyTurn(): AssistantTurn {
  return { text: '', reason: null, error: null, requestId: null, router: null, provider: null, usage: null };
}

/** Folds one event into the turn. Unknown events are ignored, so the server can add events first. */
export function applyEvent(turn: AssistantTurn, { event, data }: StreamEvent): AssistantTurn {
  switch (event) {
    case 'meta': return { ...turn, requestId: String(data.request_id) };
    case 'router': return { ...turn, router: data as unknown as RouterInfo };
    case 'provider': return { ...turn, provider: data as unknown as ProviderInfo };
    case 'delta': return { ...turn, text: turn.text + String(data.text ?? '') };
    case 'usage': return { ...turn, usage: data as unknown as UsageInfo };
    case 'error': return { ...turn, error: { code: String(data.code), message: String(data.message ?? '') } };
    case 'done': return { ...turn, reason: String(data.reason) };
    default: return turn;
  }
}

export interface HistoryTurn { role: 'user' | 'assistant'; content: string }

/** The newest `max` messages; the server cuts to the same number (MAX_HISTORY_MESSAGES). */
export function recentHistory(turns: HistoryTurn[], max = 10): HistoryTurn[] {
  return turns.filter((t) => t.content.trim() !== '').slice(-max);
}
