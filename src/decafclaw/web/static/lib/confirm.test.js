import { afterEach, describe, expect, it } from 'vitest';

import { showConfirm, showPrompt } from './confirm.js';

afterEach(() => {
  document.body.replaceChildren();
});

describe('showConfirm', () => {
  it('renders a branded dialog with the message and OK/Cancel buttons', async () => {
    const done = showConfirm('Delete "notes.md"?');
    const dialog = document.querySelector('.dc-confirm-dialog');
    expect(dialog).toBeTruthy();
    expect(dialog.getAttribute('role')).toBe('dialog');
    expect(dialog.getAttribute('aria-modal')).toBe('true');
    expect(dialog.querySelector('.dc-confirm-message')?.textContent).toBe(
      'Delete "notes.md"?',
    );
    expect(dialog.querySelector('.dc-confirm-ok')?.textContent).toBe('OK');
    expect(dialog.querySelector('.dc-confirm-cancel')?.textContent).toBe(
      'Cancel',
    );
    expect(dialog.querySelector('.dc-confirm-input')).toBeNull();
    // The OK button receives focus so Enter confirms.
    expect(document.activeElement).toBe(dialog.querySelector('.dc-confirm-ok'));
    dialog.querySelector('.dc-confirm-ok')?.click();
    await expect(done).resolves.toBe(true);
  });

  it('resolves true when OK is clicked and removes the dialog', async () => {
    const done = showConfirm('Delete?');
    document.querySelector('.dc-confirm-ok')?.click();
    await expect(done).resolves.toBe(true);
    expect(document.querySelector('.dc-confirm-backdrop')).toBeNull();
  });

  it('resolves false when Cancel is clicked', async () => {
    const done = showConfirm('Delete?');
    document.querySelector('.dc-confirm-cancel')?.click();
    await expect(done).resolves.toBe(false);
    expect(document.querySelector('.dc-confirm-backdrop')).toBeNull();
  });

  it('resolves false on Escape', async () => {
    const done = showConfirm('Delete?');
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
    await expect(done).resolves.toBe(false);
  });

  it('resolves false when the backdrop itself is clicked', async () => {
    const done = showConfirm('Delete?');
    document.querySelector('.dc-confirm-backdrop')?.click();
    await expect(done).resolves.toBe(false);
  });

  it('ignores clicks inside the card', async () => {
    const done = showConfirm('Delete?');
    document.querySelector('.dc-confirm-message')?.click();
    expect(document.querySelector('.dc-confirm-backdrop')).toBeTruthy();
    document.querySelector('.dc-confirm-cancel')?.click();
    await expect(done).resolves.toBe(false);
  });

  it('uses custom button labels', async () => {
    const done = showConfirm('Reset?', { confirmLabel: 'Reset', cancelLabel: 'Keep' });
    const dialog = document.querySelector('.dc-confirm-dialog');
    expect(dialog?.querySelector('.dc-confirm-ok')?.textContent).toBe('Reset');
    expect(dialog?.querySelector('.dc-confirm-cancel')?.textContent).toBe(
      'Keep',
    );
    dialog?.querySelector('.dc-confirm-ok')?.click();
    await expect(done).resolves.toBe(true);
  });

  it('restores focus to the previously focused element', async () => {
    const trigger = document.createElement('button');
    document.body.append(trigger);
    trigger.focus();
    const done = showConfirm('Delete?');
    document.querySelector('.dc-confirm-cancel')?.click();
    await done;
    expect(document.activeElement).toBe(trigger);
  });
});

describe('showPrompt', () => {
  it('renders an input pre-filled with the default value, focused', async () => {
    const done = showPrompt('Rename folder:', 'Work');
    const input = document.querySelector('.dc-confirm-input');
    expect(input).toBeTruthy();
    expect(/** @type {HTMLInputElement} */ (input).value).toBe('Work');
    expect(document.activeElement).toBe(input);
    document.querySelector('.dc-confirm-cancel')?.click();
    await expect(done).resolves.toBeNull();
  });

  it('resolves the trimmed input when OK is clicked', async () => {
    const done = showPrompt('New folder name:');
    /** @type {HTMLInputElement} */ (document.querySelector('.dc-confirm-input')).value =
      '  Renamed #1  ';
    document.querySelector('.dc-confirm-ok')?.click();
    await expect(done).resolves.toBe('Renamed #1');
  });

  it('submits on Enter in the input', async () => {
    const done = showPrompt('New folder name:');
    document.querySelector('.dc-confirm-input')?.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Enter' }),
    );
    await expect(done).resolves.toBeNull(); // empty input -> null, like native prompt('')
  });

  it('resolves the typed value on Enter', async () => {
    const done = showPrompt('New folder name:');
    /** @type {HTMLInputElement} */ (document.querySelector('.dc-confirm-input')).value =
      'Typed';
    document.querySelector('.dc-confirm-input')?.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Enter' }),
    );
    await expect(done).resolves.toBe('Typed');
  });

  it('resolves null on Escape and on backdrop click', async () => {
    const done = showPrompt('New folder name:');
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
    await expect(done).resolves.toBeNull();

    const done2 = showPrompt('New folder name:');
    document.querySelector('.dc-confirm-backdrop')?.click();
    await expect(done2).resolves.toBeNull();
  });

  it('removes the dialog after settling', async () => {
    const done = showPrompt('New folder name:');
    document.querySelector('.dc-confirm-cancel')?.click();
    await done;
    expect(document.querySelector('.dc-confirm-backdrop')).toBeNull();
  });
});
