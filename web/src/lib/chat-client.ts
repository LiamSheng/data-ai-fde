/**
 * Wires the chat panel to POST /api/chat: sends a message with recent history, reads the event stream and
 * renders the answer as it arrives. In development a debug drawer shows each turn's router, provider,
 * tokens and timings. All parsing and state live in chat-stream.ts; this file only applies them to the page.
 * Text from the server is set with textContent, never innerHTML: it is model output.
 */
import {
  applyEvent, emptyTurn, historyContent, parseEvents, plainText, recentHistory, statusLine,
  type AssistantTurn, type HistoryTurn, type RouteCard,
} from './chat-stream';
import { FOCUS_EVENT, ROUTES_EVENT, type RouteFocus } from './route-overlay';

export const CHAT_URL = '/api/chat';

export function startChat(doc: Document, url = CHAT_URL): void {
  const root = doc.querySelector<HTMLElement>('[data-chat]');
  const log = root?.querySelector<HTMLElement>('[data-chat-log]');
  const form = root?.querySelector<HTMLFormElement>('[data-chat-form]');
  const input = root?.querySelector<HTMLTextAreaElement>('[data-chat-input]');
  const send = root?.querySelector<HTMLButtonElement>('[data-chat-send]');
  const stop = root?.querySelector<HTMLButtonElement>('[data-chat-stop]');
  if (!root || !log || !form || !input || !send || !stop) return;
  const debugList = root.querySelector<HTMLOListElement>('[data-chat-debug-list]');

  const history: HistoryTurn[] = [];
  // The answer whose routes are on the map: only its cards are linked to the map (FOCUS_EVENT).
  let onMap: string | null = null;
  let controller: AbortController | null = null;

  function bubble(role: 'user' | 'assistant', text = ''): HTMLElement {
    const el = doc.createElement('div');
    el.className = `chat-message chat-message--${role}`;
    el.textContent = text;
    log!.append(el);
    log!.scrollTop = log!.scrollHeight;
    return el;
  }

  function node<K extends keyof HTMLElementTagNameMap>(tag: K, className: string, text?: string) {
    const el = doc.createElement(tag);
    el.className = className;
    if (text !== undefined) el.textContent = text;
    return el;
  }

  /** One route card. Text only, never innerHTML; the number badge uses the map's colour for that route. */
  function card(route: RouteCard, answer: string | null): HTMLElement {
    const el = node('section', 'route-card');
    el.dataset.route = String(route.number);
    // A click (or Enter / Space) shows this route on the map, if the map shows this answer's routes.
    const focusMap = () => {
      if (!answer || answer !== onMap) return;
      const focus: RouteFocus = { answer, number: route.number, from: 'card' };
      doc.dispatchEvent(new CustomEvent(FOCUS_EVENT, { detail: focus }));
    };
    el.addEventListener('click', focusMap);
    el.addEventListener('keydown', (event) => {
      if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); focusMap(); }
    });
    const head = node('header', 'route-card__head');
    const badge = node('span', 'route-card__badge', String(route.number));
    head.append(badge, node('span', 'route-card__title', route.title));
    for (const tag of route.tags) head.append(node('span', 'route-card__tag', tag));
    el.append(head, node('p', 'route-card__summary', route.summary));
    // A list without numbers: "1. 2." on the legs read as route numbers (browser check 2026-12-02).
    const legs = node('ul', 'route-card__legs');
    for (const leg of route.legs) {
      const item = node('li', 'route-card__leg');
      // The headsign goes with the line, the direction with the stop: "(westbound) (towards …)" side by
      // side read as one muddle (browser check 2026-12-02).
      item.append(node('span', 'route-card__line', leg.line));
      if (leg.towards) item.append(node('span', 'route-card__towards', ` ${leg.towards}`));
      item.append(doc.createTextNode(
        ` · ${leg.board.time} ${leg.board.stop} → ${leg.alight.time} ${leg.alight.stop}`));
      legs.append(item);
    }
    el.append(legs);
    for (const transfer of route.transfers) el.append(node('p', 'route-card__transfer', transfer));
    if (route.evidence) {
      // Statements from the delay snapshot, set apart and attributed (user requirement, 2026-11-30).
      const evidence = node('div', 'route-card__evidence chat-evidence');
      evidence.append(node('p', 'route-card__source', route.evidence.source));
      const lines = node('ul', 'route-card__evidence-lines');
      for (const line of route.evidence.lines) lines.append(node('li', '', line));
      evidence.append(lines);
      el.append(evidence);
    }
    return el;
  }

  function render(el: HTMLElement, turn: AssistantTurn, note: string | null) {
    // Built from text nodes, never innerHTML: the answer is model output. The cards are kept across renders.
    const cards = el.querySelector<HTMLElement>(':scope > .route-cards');
    el.replaceChildren(doc.createTextNode(plainText(turn.text)));
    if (cards) el.append(cards);
    if (turn.cards) {
      // Rendered once per answer: re-rendering on every streamed delta would drop the cards' listeners
      // and restart a flash in progress.
      let list = el.querySelector<HTMLElement>(':scope > .route-cards');
      if (!list) {
        list = node('div', 'route-cards');
        if (turn.requestId) list.dataset.answer = turn.requestId;
        list.append(...turn.cards.routes.map((route) => card(route, turn.requestId)));
        el.append(list);
        // The map event comes just before the cards event: link the cards as soon as they exist.
        linkCards();
      }
      el.append(list);
    }
    // Plain for now; the animated thinking indicator comes later (docs/planning, 2026-11-30).
    const status = note ? null : statusLine(turn);
    if (status) {
      const line = doc.createElement('span');
      line.className = 'chat-message__status';
      line.textContent = status;
      el.append(line);
    }
    const message = note ?? turn.error?.message ?? null;
    if (message) {
      const line = doc.createElement('span');
      line.className = 'chat-message__error';
      line.textContent = (turn.text ? '\n' : '') + message;
      el.append(line);
    }
    el.dataset.state = turn.reason ?? (note ? 'error' : 'streaming');
    log!.scrollTop = log!.scrollHeight;
  }

  /** Marks which answer's cards are linked to the map, for the pointer cursor and keyboard focus. */
  function linkCards() {
    for (const list of log!.querySelectorAll<HTMLElement>('.route-cards')) {
      const linked = list.dataset.answer === onMap;
      list.classList.toggle('route-cards--linked', linked);
      for (const item of list.querySelectorAll<HTMLElement>('.route-card')) {
        if (linked) { item.tabIndex = 0; item.setAttribute('role', 'button'); }
        else { item.removeAttribute('tabindex'); item.removeAttribute('role'); }
      }
    }
  }

  /** A route clicked on the map: bring its card into view and flash it. */
  doc.addEventListener(FOCUS_EVENT, (event) => {
    const focus = (event as CustomEvent<RouteFocus>).detail;
    if (focus?.from !== 'map') return;
    const target = log.querySelector<HTMLElement>(
      `.route-cards[data-answer="${CSS.escape(focus.answer)}"] .route-card[data-route="${focus.number}"]`);
    if (!target) return;
    target.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
    target.classList.remove('route-card--flash');
    void target.offsetWidth; // restart the animation on a second click
    target.classList.add('route-card--flash');
  });

  function busy(on: boolean) {
    input!.disabled = on;
    send!.hidden = on;
    stop!.hidden = !on;
    if (!on) input!.focus();
  }

  async function ask(message: string) {
    bubble('user', message);
    const answer = bubble('assistant');
    let turn = emptyTurn();
    let note: string | null = null;
    const sentAt = performance.now();
    let firstTextAt: number | null = null;
    controller = new AbortController();
    busy(true);
    try {
      const response = await fetch(url, {
        method: 'POST',
        headers: { 'content-type': 'application/json', accept: 'text/event-stream' },
        body: JSON.stringify({ message, history: recentHistory(history) }),
        signal: controller.signal,
      });
      if (!response.ok || !response.body) throw new Error(`HTTP ${response.status}`);
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = '';
      for (;;) {
        const { value, done } = await reader.read();
        // stream: true keeps a character split across chunks until its last byte arrives.
        buffer += decoder.decode(value, { stream: !done });
        const parsed = parseEvents(buffer);
        buffer = parsed.rest;
        for (const event of parsed.events) {
          turn = applyEvent(turn, event);
          // Route geometry is for the map panel, which listens on the document (route-overlay.ts).
          if (event.event === 'map') {
            onMap = turn.requestId;
            linkCards();
            doc.dispatchEvent(new CustomEvent(ROUTES_EVENT, { detail: { ...event.data, answer: turn.requestId } }));
          }
          if (event.event === 'delta' && firstTextAt === null) firstTextAt = performance.now();
        }
        render(answer, turn, null);
        if (done) break;
      }
      // Every server path ends with `done`; a stream without it was cut, and must not look finished (M1).
      if (turn.reason === null) note = 'The connection closed before the answer finished.';
    } catch (error) {
      if (controller.signal.aborted) {
        note = 'Stopped.';
      } else {
        // Visitors get a plain message; the debug drawer and console get the cause (M1).
        const cause = error instanceof Error ? error.message : String(error);
        note = debugList ? `The assistant could not be reached (${cause}).` : 'The assistant could not be reached.';
        console.error('chat request failed', error);
      }
    } finally {
      controller = null;
      busy(false);
    }
    render(answer, turn, note);
    if (!note && (turn.reason === 'answered' || turn.reason === 'out_of_scope')) {
      history.push({ role: 'user', content: message }, { role: 'assistant', content: historyContent(turn) });
    }
    if (debugList) debugEntry(debugList, message, turn, note, {
      firstTextMs: firstTextAt === null ? null : Math.round(firstTextAt - sentAt),
      totalMs: Math.round(performance.now() - sentAt),
    });
  }

  function debugEntry(
    list: HTMLOListElement, message: string, turn: AssistantTurn, note: string | null,
    timing: { firstTextMs: number | null; totalMs: number },
  ) {
    const r = turn.router;
    const p = turn.provider;
    const lines: [string, string, string?][] = [
      ['message', message.length > 60 ? `${message.slice(0, 60)}…` : message],
      ['request', turn.requestId ?? '—'],
      ['router', r ? `${r.source} · ${r.choice ?? '—'} · p=${r.p_in_scope?.toFixed(2) ?? '—'} · ${r.latency_ms} ms${r.error ? ` · ${r.error}` : ''}` : '—',
        r?.source === 'unavailable' ? 'error' : undefined],
      ['provider', p ? `${p.name} · ${p.model}${p.skipped.length ? ` · skipped ${p.skipped.map(([n, why]) => `${n} (${why})`).join(', ')}` : ''}` : '—',
        p?.skipped.length ? 'warn' : undefined],
      ['tools', turn.tools.length
        ? turn.tools.map((t) => `${t.name} · ${t.status ?? 'running'}${t.ms === null ? '' : ` · ${t.ms} ms`}${t.args ? ` · ${t.args}` : ''}`).join('; ')
        : '—',
        turn.tools.some((t) => t.status !== null && !['ok', 'no_routes', 'out_of_area', 'place_not_found'].includes(t.status)) ? 'warn' : undefined],
      ['tokens', turn.usage ? `${turn.usage.input_tokens} in · ${turn.usage.output_tokens} out` : '—'],
      ['timing', `first text ${timing.firstTextMs ?? '—'} ms · total ${timing.totalMs} ms`],
      ['result', note ?? (turn.error ? `${turn.reason} · ${turn.error.code}` : turn.reason ?? '—'),
        note || turn.error ? 'error' : undefined],
    ];
    const item = doc.createElement('li');
    const table = doc.createElement('dl');
    for (const [label, value, tone] of lines) {
      const dt = doc.createElement('dt');
      dt.textContent = label;
      const dd = doc.createElement('dd');
      dd.textContent = value;
      if (tone) dd.dataset.tone = tone;
      table.append(dt, dd);
    }
    item.append(table);
    list.prepend(item);
  }

  form.addEventListener('submit', (event) => {
    event.preventDefault();
    const message = input.value.trim();
    if (!message || controller) return;
    input.value = '';
    void ask(message);
  });
  input.addEventListener('keydown', (event) => {
    // Enter sends, Shift+Enter breaks the line; never while an IME is composing (Chinese input).
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      form.requestSubmit();
    }
  });
  stop.addEventListener('click', () => controller?.abort());
}
