/**
 * Branded modal dialogs — replacements for the native `confirm()` and
 * `prompt()`, which are blocking, unbranded, and invisible to browser tests.
 *
 * Each call appends a fixed backdrop with a `role="dialog"` card to
 * `document.body` and returns a promise that settles when the user answers:
 *
 * - {@link showConfirm} resolves `true` on OK, `false` on Cancel / Escape /
 *   backdrop click.
 * - {@link showPrompt} resolves the trimmed input on OK, or `null` when the
 *   user cancels (Escape / backdrop click) or submits an empty value — the
 *   same falsy contract native `prompt()` gives its callers.
 *
 * The card is removed and focus restored to the previously focused element
 * when it settles. Styles live in `styles/confirm-dialog.css`.
 */

/** @typedef {{ confirmLabel?: string, cancelLabel?: string }} ConfirmOptions */

/**
 * Open a two-button confirmation dialog.
 * @param {string} message The question shown in the card.
 * @param {ConfirmOptions} [options] Button labels (default OK / Cancel).
 * @returns {Promise<boolean>} `true` when the user confirms.
 */
export function showConfirm(message, options = {}) {
  // With `input: false`, openDialog only ever settles with `true` (OK) or
  // `false` (Cancel / Escape / backdrop), so the union narrows to boolean.
  return /** @type {Promise<boolean>} */ (openDialog({
    message,
    input: false,
    confirmLabel: options.confirmLabel || 'OK',
    cancelLabel: options.cancelLabel || 'Cancel',
  }));
}

/**
 * Open a text-input dialog.
 * @param {string} message The prompt shown above the input.
 * @param {string} [defaultValue] Initial input value (e.g. the current name).
 * @returns {Promise<string|null>} The trimmed input, or `null` on cancel/empty.
 */
export function showPrompt(message, defaultValue = '') {
  // With `input: true`, openDialog only ever settles with the trimmed input
  // or `null` (Cancel / Escape / backdrop / empty), so the union narrows to
  // string | null — the same falsy contract native prompt() gives callers.
  return /** @type {Promise<string|null>} */ (openDialog({
    message,
    input: true,
    initialValue: defaultValue,
    confirmLabel: 'OK',
    cancelLabel: 'Cancel',
  }));
}

/**
 * Build and mount the dialog; resolve when it settles.
 * @param {{ message: string, input: boolean, initialValue?: string,
 *   confirmLabel: string, cancelLabel: string }} spec
 * @returns {Promise<string|boolean|null>}
 */
function openDialog(spec) {
  const previousFocus = document.activeElement;

  const backdrop = document.createElement('div');
  backdrop.className = 'dc-confirm-backdrop';

  const dialog = document.createElement('div');
  dialog.className = 'dc-confirm-dialog';
  dialog.setAttribute('role', 'dialog');
  dialog.setAttribute('aria-modal', 'true');
  dialog.setAttribute('aria-label', spec.message);

  const messageEl = document.createElement('div');
  messageEl.className = 'dc-confirm-message';
  messageEl.textContent = spec.message;
  dialog.append(messageEl);

  /** @type {HTMLInputElement | null} */
  let input = null;
  if (spec.input) {
    input = document.createElement('input');
    input.type = 'text';
    input.className = 'dc-confirm-input';
    input.value = spec.initialValue || '';
    dialog.append(input);
  }

  const buttons = document.createElement('div');
  buttons.className = 'dc-confirm-buttons';

  const cancelBtn = document.createElement('button');
  cancelBtn.type = 'button';
  cancelBtn.className = 'dc-confirm-cancel secondary';
  cancelBtn.textContent = spec.cancelLabel;

  const okBtn = document.createElement('button');
  okBtn.type = 'button';
  okBtn.className = 'dc-confirm-ok';
  okBtn.textContent = spec.confirmLabel;

  buttons.append(cancelBtn, okBtn);
  dialog.append(buttons);
  backdrop.append(dialog);

  // Cancel means `false` for a confirm and `null` for a prompt — the same
  // falsy contract native confirm()/prompt() give their callers.
  const cancelValue = spec.input ? null : false;

  return new Promise((resolve) => {
    /** @param {string|boolean|null} result */
    function settle(result) {
      document.removeEventListener('keydown', onKeydown, true);
      backdrop.remove();
      if (previousFocus instanceof HTMLElement && previousFocus.isConnected) {
        previousFocus.focus();
      }
      resolve(result);
    }

    /** @param {KeyboardEvent} e */
    function onKeydown(e) {
      if (e.key === 'Escape') {
        e.preventDefault();
        settle(cancelValue);
      } else if (e.key === 'Enter' && input) {
        e.preventDefault();
        settle(input.value.trim() || null);
      }
    }

    cancelBtn.addEventListener('click', () => settle(cancelValue));
    okBtn.addEventListener('click', () =>
      settle(input ? (input.value.trim() || null) : true));
    // Backdrop click cancels; clicks inside the card do not.
    backdrop.addEventListener('click', (e) => {
      if (e.target === backdrop) settle(cancelValue);
    });
    // Capture phase so the dialog wins over any ancestor keydown handler.
    document.addEventListener('keydown', onKeydown, true);

    document.body.append(backdrop);
    (input || okBtn).focus();
  });
}
