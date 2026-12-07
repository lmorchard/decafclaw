import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import { it, expect, vi } from 'vitest';
import './tool-message.js';

const { copyToClipboard } = vi.hoisted(() => ({ copyToClipboard: vi.fn().mockResolvedValue(undefined) }));
vi.mock('../../lib/utils.js', async (importOriginal) => {
    /** @type {Record<string, unknown>} */
    const actual = await importOriginal();
    return { ...actual, copyToClipboard };
});

it('shows a shell command and its output together when expanded', async () => {
    const el = document.createElement('tool-message');
    el.tool = 'shell';
    el.command = 'echo <hello>';
    el.content = '<hello>';
    document.body.append(el);
    await el.updateComplete;
    el.querySelector('.tool-result-header').click();
    await el.updateComplete;
    expect(el.textContent).toContain('echo <hello>');
    expect(el.querySelector('.tool-result-detail').textContent).toContain('<hello>');
    expect(el.querySelector('hello')).toBeNull();
    el.remove();
});

it('marks a timed-out tool loudly and auto-expands the error', async () => {
    const el = document.createElement('tool-message');
    el.tool = 'slow_tool';
    el.content = '[error: tool slow_tool timed out after 180s]';
    el.isError = true;
    el.timedOut = true;
    el.timeoutSec = 180;
    document.body.append(el);
    await el.updateComplete;

    expect(el.querySelector('.message.tool').classList.contains('tool-timeout')).toBe(true);
    expect(el.querySelector('.tool-badge').textContent).toBe('Timed Out (180s)');
    expect(el.querySelector('.tool-result-detail').textContent).toContain('timed out after 180s');
    el.remove();
});

it('marks a failed tool and auto-expands the error text', async () => {
    const el = document.createElement('tool-message');
    el.tool = 'web_search';
    el.content = '[error: search backend unavailable]';
    el.isError = true;
    document.body.append(el);
    await el.updateComplete;

    expect(el.querySelector('.message.tool').classList.contains('tool-error')).toBe(true);
    expect(el.querySelector('.tool-badge').textContent).toBe('Error');
    expect(el.querySelector('.tool-result-detail').textContent).toContain('search backend unavailable');
    el.remove();
});

it('renders purpose and approval details when present', async () => {
    const el = document.createElement('tool-message');
    el.tool = 'shell';
    el.command = 'git status';
    el.content = 'clean';
    el.details = {
        purpose: 'check <tree>',
        approval: { decision: 'allow', tier: 'read_only', reason: 'read-only command' },
    };
    document.body.append(el);
    await el.updateComplete;
    el.querySelector('.tool-result-header').click();
    await el.updateComplete;

    const details = el.querySelector('.tool-details');
    expect(details).not.toBeNull();
    expect(details.textContent).toContain('check <tree>');
    expect(details.textContent).toContain('allow');
    expect(details.textContent).toContain('read_only');
    expect(details.textContent).toContain('read-only command');
    expect(el.querySelector('tree')).toBeNull();
    el.remove();
});

it('keeps the row compact when no details are present', async () => {
    const el = document.createElement('tool-message');
    el.tool = 'web_fetch';
    el.content = 'ok';
    document.body.append(el);
    await el.updateComplete;
    el.querySelector('.tool-result-header').click();
    await el.updateComplete;

    expect(el.querySelector('.tool-details')).toBeNull();
    el.remove();
});

it('renders workspace and vault links in the expanded row', async () => {
    const el = document.createElement('tool-message');
    el.tool = 'workspace_write';
    el.content = 'Wrote 5 characters to notes.md';
    el.links = [
        { kind: 'workspace', path: 'notes.md', label: 'notes.md' },
        { kind: 'vault', page: 'agent/pages/Notes', label: 'Notes' },
    ];
    document.body.append(el);
    await el.updateComplete;
    el.querySelector('.tool-result-header').click();
    await el.updateComplete;

    const workspace = el.querySelector('a.workspace-link');
    expect(workspace.getAttribute('data-workspace-path')).toBe('notes.md');
    expect(workspace.getAttribute('href')).toContain('notes.md');
    const wiki = el.querySelector('a.wiki-link');
    expect(wiki.getAttribute('data-wiki-page')).toBe('agent/pages/Notes');
    expect(wiki.getAttribute('href')).toBe('/vault/agent/pages/Notes');
    el.remove();
});

it('renders image media at message level without expanding', async () => {
    const el = document.createElement('tool-message');
    el.tool = 'file_share';
    el.content = 'Sharing chart.png';
    el.media = [
        {
            type: 'image',
            filename: 'chart.png',
            content_type: 'image/png',
            path: 'sessions/conv1/uploads/chart-20260327.png',
            size: 2048,
        },
    ];
    document.body.append(el);
    await el.updateComplete;

    const img = el.querySelector('.tool-media img');
    expect(img).not.toBeNull();
    expect(img.getAttribute('src')).toBe('/api/workspace/sessions/conv1/uploads/chart-20260327.png');
    expect(img.getAttribute('alt')).toBe('chart.png');
    el.remove();
});

it('renders non-image media as a download link with the filename', async () => {
    const el = document.createElement('tool-message');
    el.tool = 'file_share';
    el.content = 'Sharing report.pdf';
    el.media = [
        {
            type: 'file',
            filename: 'report.pdf',
            content_type: 'application/pdf',
            path: 'sessions/conv1/uploads/report-20260327.pdf',
            size: 4096,
        },
    ];
    document.body.append(el);
    await el.updateComplete;

    expect(el.querySelector('.tool-media img')).toBeNull();
    const link = el.querySelector('.tool-media-file');
    expect(link).not.toBeNull();
    expect(link.getAttribute('href')).toBe('/api/workspace/sessions/conv1/uploads/report-20260327.pdf');
    expect(link.getAttribute('download')).toBe('report.pdf');
    expect(link.textContent).toContain('report.pdf');
    expect(link.textContent).toContain('4.0 KB');
    el.remove();
});

it('renders image media with view and download actions', async () => {
    const el = document.createElement('tool-message');
    el.tool = 'file_share';
    el.content = 'Sharing chart.png';
    el.media = [
        {
            type: 'image',
            filename: 'chart.png',
            content_type: 'image/png',
            path: 'nested folder/chart.png',
            size: 2048,
        },
    ];
    document.body.append(el);
    await el.updateComplete;

    const img = el.querySelector('.tool-media img');
    expect(img.getAttribute('src')).toBe('/api/workspace/nested%20folder/chart.png');

    const view = el.querySelector('.tool-media-view');
    expect(view).not.toBeNull();
    expect(view.getAttribute('data-workspace-path')).toBe('nested folder/chart.png');
    expect(new URL(view.href).searchParams.get('file')).toBe('nested folder/chart.png');

    const download = el.querySelector('.tool-media-download');
    expect(download.getAttribute('href')).toBe('/api/workspace/nested%20folder/chart.png');
    expect(download.getAttribute('download')).toBe('chart.png');
    expect(download.textContent).toContain('2.0 KB');
    el.remove();
});

it('opens the workspace file editor from a media view link', async () => {
    const el = document.createElement('tool-message');
    el.tool = 'file_share';
    el.content = 'Sharing report.pdf';
    el.media = [
        {
            type: 'file',
            filename: 'report.pdf',
            content_type: 'application/pdf',
            path: 'reports/report.pdf',
            size: 4096,
        },
    ];
    document.body.append(el);
    await el.updateComplete;

    /** @type {string[]} */
    const opened = [];
    const listener = (/** @type {CustomEvent} */ e) => opened.push(e.detail.path);
    document.addEventListener('file-open', listener);
    el.querySelector('.tool-media-view').click();
    document.removeEventListener('file-open', listener);

    expect(opened).toEqual(['reports/report.pdf']);
    el.remove();
});

it('embeds audio and video media with download actions', async () => {
    const el = document.createElement('tool-message');
    el.tool = 'file_share';
    el.content = 'Sharing media';
    el.media = [
        {
            type: 'audio',
            filename: 'clip.mp3',
            content_type: 'audio/mpeg',
            path: 'media/clip.mp3',
            size: 1024,
        },
        {
            type: 'video',
            filename: 'clip.mp4',
            content_type: 'video/mp4',
            path: 'media/clip.mp4',
            size: 2048,
        },
    ];
    document.body.append(el);
    await el.updateComplete;

    const audio = el.querySelector('audio.tool-media-audio');
    expect(audio).not.toBeNull();
    expect(audio.getAttribute('src')).toBe('/api/workspace/media/clip.mp3');
    expect(audio.hasAttribute('controls')).toBe(true);

    const video = el.querySelector('video.tool-media-video');
    expect(video).not.toBeNull();
    expect(video.getAttribute('src')).toBe('/api/workspace/media/clip.mp4');
    expect(video.hasAttribute('controls')).toBe(true);

    const downloads = el.querySelectorAll('.tool-media-download');
    expect(downloads).toHaveLength(2);
    expect(downloads[0].getAttribute('download')).toBe('clip.mp3');
    expect(downloads[1].getAttribute('download')).toBe('clip.mp4');
    el.remove();
});

it('renders no media region when the tool produced none', async () => {
    const el = document.createElement('tool-message');
    el.tool = 'shell';
    el.content = 'ok';
    document.body.append(el);
    await el.updateComplete;

    expect(el.querySelector('.tool-media')).toBeNull();
    el.remove();
});

it('copies the raw result from the expanded row', async () => {
    const el = document.createElement('tool-message');
    el.tool = 'workspace_preview_markdown';
    el.content = '# Brief\ncopy me';
    document.body.append(el);
    await el.updateComplete;
    el.querySelector('.tool-result-header').click();
    await el.updateComplete;

    const btn = el.querySelector('.tool-result-detail .copy-btn');
    expect(btn).not.toBeNull();
    btn.click();
    await vi.waitFor(() => expect(copyToClipboard).toHaveBeenCalledWith('# Brief\ncopy me'));
    el.remove();
});

it('copies the raw result from a widget raw pane', async () => {
    const el = document.createElement('tool-message');
    el.tool = 'workspace_preview_markdown';
    el.content = 'raw prompt body';
    el.widget = { widget_type: 'unknown_widget', data: {} };
    document.body.append(el);
    await el.updateComplete;

    const btn = el.querySelector('.tool-result-raw .copy-btn');
    expect(btn).not.toBeNull();
    btn.click();
    await vi.waitFor(() => expect(copyToClipboard).toHaveBeenCalledWith('raw prompt body'));
    el.remove();
});

it('offers Dissect on a failed tool call and forwards its id', async () => {
    const el = document.createElement('tool-message');
    el.tool = 'shell';
    el.toolCallId = 'call-1';
    el.content = '[error: command failed]';
    el.isError = true;
    const dissectConversation = vi.fn();
    el.closest = () => /** @type {any} */ ({ store: { dissectConversation } });
    document.body.append(el);
    await el.updateComplete;

    // #2205: the button lives in the result header beside the badge and
    // stays a real <button> so its click behavior (and keyboard access)
    // survive the restyle.
    const header = el.querySelector('.tool-result-header');
    const btn = header?.querySelector('button.dissect-btn');
    expect(btn).not.toBeNull();
    expect(btn.getAttribute('type')).toBe('button');
    btn.click();
    expect(dissectConversation).toHaveBeenCalledWith('call-1');
    el.remove();
});

it('hides Dissect on successful tool calls', async () => {
    const el = document.createElement('tool-message');
    el.tool = 'shell';
    el.toolCallId = 'call-1';
    el.content = 'ok';
    document.body.append(el);
    await el.updateComplete;
    expect(el.querySelector('.dissect-btn')).toBeNull();
    el.remove();
});

// #2205: the Dissect button sat in the error/timeout header wearing Pico's
// full-size button defaults (1rem font, 0.75rem/1rem padding), towering over
// the badge beside it. It must render at badge proportions. Load the real
// stylesheet so the computed sizes come from chat.css.
it('styles Dissect at badge proportions in the header (#2205)', async () => {
    const stylesDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../styles');
    const styleEl = document.createElement('style');
    styleEl.textContent = fs.readFileSync(path.join(stylesDir, 'chat.css'), 'utf8');
    document.head.append(styleEl);

    const wrapper = document.createElement('chat-message');
    const el = document.createElement('tool-message');
    el.tool = 'shell';
    el.toolCallId = 'call-1';
    el.content = '[error: command failed]';
    el.isError = true;
    wrapper.append(el);
    document.body.append(wrapper);
    try {
        await el.updateComplete;

        const btn = wrapper.querySelector('.tool-result-header button.dissect-btn');
        expect(btn).not.toBeNull();
        const style = getComputedStyle(btn);
        expect(style.fontSize).toBe('0.7rem');
        expect(style.lineHeight).toBe('1.2');
        expect(style.paddingTop).toBe('0.1rem');
        expect(style.paddingRight).toBe('0.4rem');
        expect(style.paddingBottom).toBe('0.1rem');
        expect(style.paddingLeft).toBe('0.4rem');
        expect(style.marginTop).toBe('0px');
        expect(style.borderRadius).toBe('4px');
    } finally {
        wrapper.remove();
        styleEl.remove();
    }
});
