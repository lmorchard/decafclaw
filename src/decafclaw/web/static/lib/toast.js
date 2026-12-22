/**
 * Show a transient toast message in the floating #toast-container region.
 * No-op if the container element isn't present.
 *
 * @param {string} message
 * @param {number} [duration] Milliseconds before the toast removes itself.
 * @param {{ label: string, convId: string }} [action] Optional one-click
 *   navigation action rendered as a conversation link inside the toast
 *   (#2668): a plain click is routed by app.js's shared conversation-link
 *   interceptor into the selected conversation, and a modified click falls
 *   through to the deep-link href. Focus only moves when the user asks.
 */
export function showToast(message, duration = 5000, action = null) {
  const container = document.getElementById('toast-container');
  if (!container) return;
  const toast = document.createElement('div');
  toast.className = 'toast';
  toast.textContent = message;
  if (action && action.convId) {
    const link = document.createElement('a');
    link.className = 'toast-action conversation-link';
    link.textContent = action.label;
    link.setAttribute('data-conv-id', action.convId);
    link.href = `?conv=${encodeURIComponent(action.convId)}`;
    toast.append(' ', link);
  }
  container.appendChild(toast);
  setTimeout(() => toast.remove(), duration);
}