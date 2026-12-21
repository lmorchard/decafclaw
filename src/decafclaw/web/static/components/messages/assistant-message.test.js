import { afterEach, describe, expect, it } from 'vitest';
import './assistant-message.js';

describe('assistant-message', () => {
  let el;

  afterEach(() => {
    el?.remove();
    document.body.innerHTML = '';
  });

  async function mount(props = {}) {
    el = document.createElement('assistant-message');
    Object.assign(el, props);
    document.body.appendChild(el);
    await el.updateComplete;
    return el;
  }

  it('renders markdown content and no thought block (#1627)', async () => {
    const msg = await mount({ content: 'Final **answer**.', thinking: 'Legacy thinking field.' });
    const content = msg.querySelector('.content');
    expect(content.textContent).toContain('Final answer.');
    expect(content.querySelector('strong')).toBeTruthy();
    expect(msg.querySelector('.thought-block')).toBeNull();
  });

  it('shows a streaming indicator on the response while streaming', async () => {
    const msg = await mount({ content: 'Partial answer', streaming: true });
    expect(msg.querySelector('.streaming-indicator')).toBeTruthy();
  });

  it('renders a terminal LLM failure with error emphasis (#2336)', async () => {
    const msg = await mount({ content: '[error: LLM returned no usable output after retry.]', isError: true });
    const bubble = msg.querySelector('.message.assistant.error');
    expect(bubble).toBeTruthy();
    expect(bubble.textContent).toContain('[error: LLM returned no usable output after retry.]');
  });

  it('renders the provenance capsule row above the response (#1563)', async () => {
    const msg = await mount({
      content: 'Final answer',
      provenance: { facts: [{ fact: 'User prefers espresso.' }, { fact: 'User is in Pacific time.' }] },
    });

    const row = msg.querySelector('turn-provenance-row');
    expect(row).toBeTruthy();
    expect(/** @type {any} */ (row).provenance.facts).toHaveLength(2);

    const content = msg.querySelector('.content');
    expect(row.compareDocumentPosition(content) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it('renders no provenance row for an empty payload (#1563)', async () => {
    const msg = await mount({ content: 'Answer', provenance: {} });
    const row = /** @type {any} */ (msg.querySelector('turn-provenance-row'));
    await row.updateComplete;
    expect(row.querySelector('.turn-provenance')).toBeNull();
  });

  it('renders last-call TTFT and tok/s in the footer on settled turns (#2253)', async () => {
    const msg = await mount({
      content: 'Final answer.',
      usage: { prompt_tokens: 1234, completion_tokens: 56 },
      lastCall: { ttft_ms: 320.4, completion_tps: 45.27, model: 'gemini-flash' },
    });
    const info = msg.querySelector('.usage-info');
    expect(info).toBeTruthy();
    expect(info.textContent).toContain('1,234 in / 56 out');
    expect(info.textContent).toContain('320 ms ttft');
    expect(info.textContent).toContain('45.3 tok/s');
    expect(info.querySelector('.llm-perf')).toBeTruthy();
  });

  it('renders — for TTFT on non-streaming calls and keeps tok/s (#2253)', async () => {
    const msg = await mount({
      content: 'Answer',
      usage: { prompt_tokens: 10, completion_tokens: 25 },
      lastCall: { ttft_ms: null, completion_tps: 25.0, model: 'm' },
    });
    const info = msg.querySelector('.usage-info');
    expect(info.textContent).toContain('— ms ttft');
    expect(info.textContent).toContain('25.0 tok/s');
  });

  it('renders — for both values when the call reported neither (#2253)', async () => {
    const msg = await mount({
      content: 'Answer',
      usage: { prompt_tokens: 10, completion_tokens: 0 },
      lastCall: { ttft_ms: null, completion_tps: null, model: '' },
    });
    const info = msg.querySelector('.usage-info');
    expect(info.textContent).toContain('— ms ttft');
    expect(info.textContent).toContain('— tok/s');
  });

  it('treats a zero TTFT as a real measurement, not a missing one (#2253)', async () => {
    const msg = await mount({
      content: 'Answer',
      usage: { prompt_tokens: 1, completion_tokens: 2 },
      lastCall: { ttft_ms: 0, completion_tps: null, model: 'm' },
    });
    const info = msg.querySelector('.usage-info');
    expect(info.textContent).toContain('0 ms ttft');
    expect(info.textContent).toContain('— tok/s');
  });

  it('shows no performance segment without last_call (#2253)', async () => {
    const msg = await mount({ content: 'Answer', usage: { prompt_tokens: 1, completion_tokens: 2 } });
    expect(msg.querySelector('.llm-perf')).toBeNull();
    expect(msg.querySelector('.usage-info').textContent).toContain('1 in / 2 out');
  });

  it('labels a fallback reply in the footer (#2737)', async () => {
    const msg = await mount({
      content: 'Answer',
      lastCall: { ttft_ms: 100, completion_tps: 20.0, model: 'backup-model', fallback: true },
    });
    const badge = msg.querySelector('.llm-fallback');
    expect(badge).toBeTruthy();
    expect(badge.textContent).toContain('backup-model');
    expect(badge.getAttribute('title')).toContain('fallback model');
  });

  it('shows no fallback badge for a primary reply (#2737)', async () => {
    const msg = await mount({
      content: 'Answer',
      lastCall: { ttft_ms: 100, completion_tps: 20.0, model: 'primary-model', fallback: false },
    });
    expect(msg.querySelector('.llm-fallback')).toBeNull();
    expect(msg.querySelector('.llm-perf')).toBeTruthy();
  });

  it('shows no fallback badge when last_call omits the flag (#2737)', async () => {
    const msg = await mount({
      content: 'Answer',
      lastCall: { ttft_ms: 100, completion_tps: 20.0, model: 'some-model' },
    });
    expect(msg.querySelector('.llm-fallback')).toBeNull();
  });

  it('renders grounded sources as links (#2255)', async () => {
    const msg = await mount({
      content: 'Grounded answer',
      citations: [
        { uri: 'https://example.com/a', title: 'Example A' },
        { uri: 'javascript:alert(1)', title: 'Bad' },
      ],
    });
    const block = msg.querySelector('.citations');
    expect(block).toBeTruthy();
    const links = block.querySelectorAll('a');
    expect(links).toHaveLength(1);
    expect(links[0].getAttribute('href')).toBe('https://example.com/a');
    expect(links[0].textContent).toBe('Example A');
  });

  it('renders no sources block without citations (#2255)', async () => {
    const msg = await mount({ content: 'Plain answer' });
    expect(msg.querySelector('.citations')).toBeNull();
  });

  it('shows the performance footer even when usage is absent (#2253)', async () => {
    const msg = await mount({ content: 'Answer', lastCall: { ttft_ms: 120, completion_tps: 30.5, model: 'm' } });
    const info = msg.querySelector('.usage-info');
    expect(info).toBeTruthy();
    expect(info.textContent).toContain('120 ms ttft');
    expect(info.textContent).toContain('30.5 tok/s');
    expect(info.textContent).not.toContain('in /');
  });
});
