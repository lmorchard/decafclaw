import { useState, useEffect, useRef, useCallback } from 'react';
import { AppState, AppStateStatus } from 'react-native';
import AsyncStorage from '@react-native-async-storage/async-storage';

import { parseConfirmRequest, PendingApproval } from '../utils/approval';

interface UseWebSocketOptions {
  host: string;
  token: string;
  customLobbyConvId?: string;
  onChunk: (text: string) => void;
  onTurnComplete: () => void;
  onError: (message: string) => void;
  onHistoryRecovered: (text: string) => void;
  onConversationSwitched?: (convId: string, title: string) => void;
  /** The server confirmation timeout elapsed without a decision. */
  onApprovalTimedOut?: () => void;
}

// Type alias (not interface) so it stays assignable to the parser's
// index-signature event type; wire payloads carry extra fields.
type ServerMessage = {
  type?: string;
  text?: string;
  tool?: string;
  message?: string;
  conv_id?: string;
  target_conv_id?: string;
  title?: string;
  reason?: string;
  messages?: unknown[];
  confirmation_id?: string;
  action_type?: string;
  timeout?: number;
};

interface QueuedTurn {
  convId: string;
  text: string;
}

const RECONNECT_BASE_MS = 2_000;
const RECONNECT_MAX_MS = 10_000;
const TURN_TIMEOUT_MS = 45_000;
const HISTORY_LIMIT = 8;
const AUTH_FAILURE_CLOSE_CODE = 4001;
const STORAGE_KEY_CONV_ID = '@decafclaw_conv_id';
const STORAGE_KEY_CONV_TITLE = '@decafclaw_conv_title';

interface RNWebSocketOptions {
  headers: Record<string, string>;
}

interface RNWebSocketConstructor {
  new (
    url: string,
    protocols?: string[] | null,
    options?: RNWebSocketOptions
  ): WebSocket;
}

function toWsUrl(host: string): string {
  return host.replace(/^http/, 'ws').replace(/\/+$/, '') + '/ws/chat';
}

function clearTimeoutRef(ref: { current: ReturnType<typeof setTimeout> | null }) {
  if (ref.current) {
    clearTimeout(ref.current);
    ref.current = null;
  }
}

function lastAssistantText(messages: unknown[]): string {
  let lastUserIndex = -1;
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    const entry = messages[i] as { role?: unknown } | null;
    if (entry?.role === 'user') {
      lastUserIndex = i;
      break;
    }
  }
  for (let i = messages.length - 1; i > lastUserIndex; i -= 1) {
    const entry = messages[i] as { role?: unknown; content?: unknown } | null;
    if (entry?.role === 'assistant' && typeof entry.content === 'string' && entry.content.trim()) {
      return entry.content;
    }
  }
  return '';
}

export function useDecafClawWebSocket(options: UseWebSocketOptions) {
  const { host, token, customLobbyConvId } = options;

  const [connected, setConnected] = useState(false);
  const [status, setStatus] = useState('Connecting...');
  const [conversationId, setConversationId] = useState<string | null>(null);
  const [conversationTitle, setConversationTitle] = useState<string | null>(null);
  const [pendingApproval, setPendingApproval] = useState<PendingApproval | null>(null);

  const callbacksRef = useRef(options);
  useEffect(() => {
    callbacksRef.current = options;
  });

  const wsRef = useRef<WebSocket | null>(null);
  const reconnectTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const watchdogRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const retryCountRef = useRef(0);
  const stoppedRef = useRef(false);
  const authFailedRef = useRef(false);
  const connectionInitializedRef = useRef(false);
  const connectRef = useRef<() => void>(() => {});

  const convIdRef = useRef<string | null>(null);
  const convPromiseRef = useRef<Promise<string> | null>(null);
  const pendingTurnsRef = useRef<QueuedTurn[]>([]);
  const turnsInFlightRef = useRef(0);
  const announceVoiceRef = useRef(true);
  const historyRequestConvRef = useRef<string | null>(null);
  const pendingApprovalRef = useRef<PendingApproval | null>(null);
  const approvalTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const approvalSeqRef = useRef(0);

  // Bumping the sequence invalidates any armed timeout timer, so a timer
  // from a superseded or resolved confirmation can never fire.
  const invalidateApprovalTimer = useCallback(() => {
    approvalSeqRef.current += 1;
    clearTimeoutRef(approvalTimerRef);
  }, []);

  const clearPendingApproval = useCallback(() => {
    invalidateApprovalTimer();
    pendingApprovalRef.current = null;
    setPendingApproval(null);
  }, [invalidateApprovalTimer]);

  const setApprovalTimeout = useCallback(
    (timeoutSec: number | undefined) => {
      invalidateApprovalTimer();
      if (timeoutSec === undefined) {
        return;
      }
      const seq = approvalSeqRef.current;
      approvalTimerRef.current = setTimeout(() => {
        approvalTimerRef.current = null;
        if (approvalSeqRef.current !== seq) {
          return;
        }
        pendingApprovalRef.current = null;
        setPendingApproval(null);
        callbacksRef.current.onApprovalTimedOut?.();
      }, timeoutSec * 1000);
    },
    [invalidateApprovalTimer]
  );

  const scheduleReconnect = useCallback(() => {
    if (stoppedRef.current || authFailedRef.current || reconnectTimerRef.current) {
      return;
    }
    const delay = Math.min(
      RECONNECT_BASE_MS * Math.pow(1.5, retryCountRef.current),
      RECONNECT_MAX_MS
    );
    retryCountRef.current += 1;
    setStatus(`Reconnect in ${Math.round(delay / 1000)}s...`);
    reconnectTimerRef.current = setTimeout(() => {
      reconnectTimerRef.current = null;
      connectRef.current();
    }, delay);
  }, []);

  const sendRaw = useCallback((ws: WebSocket, payload: Record<string, unknown>) => {
    if (ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify(payload));
    }
  }, []);

  const armWatchdog = useCallback((ws: WebSocket) => {
    clearTimeoutRef(watchdogRef);
    watchdogRef.current = setTimeout(() => {
      watchdogRef.current = null;
      if (wsRef.current !== ws || turnsInFlightRef.current === 0) {
        return;
      }
      callbacksRef.current.onError(
        'No response from DecafClaw for 45s. Reconnecting and reloading the turn.'
      );
      // Drop handlers so the stale socket cannot schedule its own reconnect.
      ws.onopen = null;
      ws.onmessage = null;
      ws.onerror = null;
      ws.onclose = null;
      wsRef.current = null;
      try {
        ws.close();
      } catch {
        // Already closing.
      }
      setConnected(false);
      connectRef.current();
    }, TURN_TIMEOUT_MS);
  }, []);

  const flushQueue = useCallback(
    (ws: WebSocket) => {
      const queued = pendingTurnsRef.current;
      pendingTurnsRef.current = [];
      for (const turn of queued) {
        sendRaw(ws, {
          type: 'send',
          conv_id: turn.convId,
          text: turn.text,
          attachments: [],
        });
      }
      if (queued.length > 0) {
        turnsInFlightRef.current += queued.length;
        setStatus('Thinking...');
        armWatchdog(ws);
      }
    },
    [armWatchdog, sendRaw]
  );

  const requestHistory = useCallback(
    (ws: WebSocket, convId: string) => {
      historyRequestConvRef.current = convId;
      sendRaw(ws, { type: 'select_conv', conv_id: convId });
      sendRaw(ws, { type: 'load_history', conv_id: convId, limit: HISTORY_LIMIT });
    },
    [sendRaw]
  );

  const persistConversation = useCallback((convId: string, title: string) => {
    AsyncStorage.multiSet([
      [STORAGE_KEY_CONV_ID, convId],
      [STORAGE_KEY_CONV_TITLE, title || convId],
    ]).catch(() => {});
  }, []);

  const switchConversation = useCallback(
    (targetConvId: string, title: string) => {
      const trimmedTitle = title.trim();
      const alreadySelected = convIdRef.current === targetConvId;

      convIdRef.current = targetConvId;
      setConversationId(targetConvId);
      if (trimmedTitle) {
        setConversationTitle(trimmedTitle);
        persistConversation(targetConvId, trimmedTitle);
      } else if (!alreadySelected) {
        // No title yet; show the id until conv_selected provides the real one.
        setConversationTitle(targetConvId);
        persistConversation(targetConvId, targetConvId);
      }

      if (alreadySelected) {
        // Same conversation: refresh the label but don't clear the transcript.
        setStatus('Ready');
        return;
      }

      pendingTurnsRef.current = [];
      turnsInFlightRef.current = 0;
      clearTimeoutRef(watchdogRef);
      // A confirmation belongs to the conversation being left behind.
      clearPendingApproval();
      historyRequestConvRef.current = null;
      const ws = wsRef.current;
      if (ws) {
        sendRaw(ws, { type: 'select_conv', conv_id: targetConvId });
      }
      setStatus(title ? `Switched: ${title}` : 'Switched');
      callbacksRef.current.onConversationSwitched?.(targetConvId, title);
    },
    [clearPendingApproval, persistConversation, sendRaw]
  );

  const clearSavedConversation = useCallback(() => {
    AsyncStorage.multiRemove([STORAGE_KEY_CONV_ID, STORAGE_KEY_CONV_TITLE]).catch(() => {});
  }, []);

  const handleServerMessage = useCallback(
    (event: ServerMessage) => {
      const callbacks = callbacksRef.current;
      const ws = wsRef.current;
      if (ws && turnsInFlightRef.current > 0 && pendingApprovalRef.current === null) {
        // Any server traffic resets the inactivity watchdog — except while
        // a confirmation is pending, where silence is expected and stray
        // background traffic must not re-arm the stall detector (#1675).
        armWatchdog(ws);
      }

      switch (event.type) {
        case 'chunk': {
          // Turn resumed: any server text clears a pending approval.
          clearPendingApproval();
          const text = typeof event.text === 'string' ? event.text : '';
          if (text) {
            callbacks.onChunk(text);
            setStatus('Speaking...');
          }
          return;
        }
        case 'tool_start': {
          clearPendingApproval();
          const tool = typeof event.tool === 'string' && event.tool ? event.tool : 'tool';
          setStatus(`Tool: ${tool}...`);
          return;
        }
        case 'tool_end':
          setStatus('Thinking...');
          return;
        case 'turn_complete':
          clearPendingApproval();
          turnsInFlightRef.current = Math.max(0, turnsInFlightRef.current - 1);
          clearTimeoutRef(watchdogRef);
          if (turnsInFlightRef.current > 0 && wsRef.current) {
            armWatchdog(wsRef.current);
          }
          callbacks.onTurnComplete();
          setStatus('Ready');
          return;
        case 'confirm_request': {
          // Announce-and-hand-off: track the approval, cue the user, and
          // pause the inactivity watchdog so the wait is not mistaken for
          // a stalled turn (#1675).
          const approval = parseConfirmRequest(event);
          pendingApprovalRef.current = approval;
          setPendingApproval(approval);
          clearTimeoutRef(watchdogRef);
          setApprovalTimeout(approval.timeoutSec);
          return;
        }
        case 'confirmation_response':
          // The decision landed (this tab, another tab, or a server-side
          // timeout): clear the pending approval. The turn resumption
          // traffic that follows resets the watchdog as usual.
          clearPendingApproval();
          return;
        case 'error': {
          clearPendingApproval();
          const message =
            typeof event.message === 'string' && event.message
              ? event.message
              : 'DecafClaw returned an error.';
          if (message.toLowerCase().includes('conversation not found')) {
            convIdRef.current = null;
            setConversationId(null);
            setConversationTitle(null);
            AsyncStorage.multiRemove([STORAGE_KEY_CONV_ID, STORAGE_KEY_CONV_TITLE]).catch(
              () => {}
            );
            announceVoiceRef.current = true;
          }
          turnsInFlightRef.current = 0;
          clearTimeoutRef(watchdogRef);
          callbacks.onError(message);
          setStatus('Error');
          return;
        }
        case 'conv_history': {
          if (!event.conv_id || historyRequestConvRef.current !== event.conv_id) {
            return;
          }
          historyRequestConvRef.current = null;
          const messages = Array.isArray(event.messages) ? event.messages : [];
          const text = lastAssistantText(messages);
          turnsInFlightRef.current = 0;
          clearTimeoutRef(watchdogRef);
          if (text) {
            callbacks.onHistoryRecovered(text);
            setStatus('Ready');
          } else {
            setStatus('Awaiting reply...');
          }
          return;
        }
        case 'conv_selected': {
          const selectedConvId =
            typeof event.conv_id === 'string' ? event.conv_id : '';
          const title = typeof event.title === 'string' ? event.title.trim() : '';
          if (!selectedConvId || (convIdRef.current && convIdRef.current !== selectedConvId)) {
            return;
          }
          convIdRef.current = selectedConvId;
          setConversationId(selectedConvId);
          if (title) {
            setConversationTitle(title);
            persistConversation(selectedConvId, title);
          }
          return;
        }
        case 'switch_conversation': {
          const targetConvId =
            typeof event.target_conv_id === 'string' ? event.target_conv_id : '';
          const title = typeof event.title === 'string' ? event.title : '';
          if (targetConvId) {
            switchConversation(targetConvId, title);
          }
          return;
        }
        case 'conv_renamed': {
          const renamedConvId =
            typeof event.conv_id === 'string' ? event.conv_id : '';
          const title = typeof event.title === 'string' ? event.title.trim() : '';
          if (renamedConvId && convIdRef.current === renamedConvId && title) {
            setConversationTitle(title);
            persistConversation(renamedConvId, title);
          }
          return;
        }
        default:
          return;
      }
    },
    [armWatchdog, clearPendingApproval, persistConversation, setApprovalTimeout, switchConversation]
  );

  const connect = useCallback(() => {
    if (stoppedRef.current) {
      return;
    }

    clearTimeoutRef(reconnectTimerRef);
    clearTimeoutRef(watchdogRef);

    // Detach handlers before closing so the replaced socket cannot schedule
    // a reconnect or clobber the state of the socket that replaces it.
    const previous = wsRef.current;
    wsRef.current = null;
    if (previous) {
      previous.onopen = null;
      previous.onmessage = null;
      previous.onerror = null;
      previous.onclose = null;
      try {
        previous.close();
      } catch {
        // Already closed.
      }
    }

    authFailedRef.current = false;
    setStatus('Connecting...');

    let ws: WebSocket;
    try {
      const RNWebSocket = WebSocket as unknown as RNWebSocketConstructor;
      ws = new RNWebSocket(toWsUrl(host), [], {
        headers: { Cookie: `decafclaw_session=${token}` },
      });
    } catch {
      setConnected(false);
      setStatus('Failed to connect');
      scheduleReconnect();
      return;
    }

    wsRef.current = ws;

    ws.onopen = () => {
      if (wsRef.current !== ws) {
        return;
      }
      retryCountRef.current = 0;
      setConnected(true);
      setStatus('Connected');

      const convId = convIdRef.current;
      if (convId) {
        sendRaw(ws, { type: 'select_conv', conv_id: convId });
      }
      const shouldRecover = Boolean(convId) && turnsInFlightRef.current > 0;
      flushQueue(ws);
      if (convId && shouldRecover) {
        requestHistory(ws, convId);
      }
    };

    ws.onmessage = (event) => {
      if (wsRef.current !== ws) {
        return;
      }
      const raw = typeof event.data === 'string' ? event.data : '';
      if (!raw) {
        return;
      }
      try {
        handleServerMessage(JSON.parse(raw) as ServerMessage);
      } catch (err) {
        console.warn('Failed to parse WS event', err);
      }
    };

    ws.onerror = (event) => {
      if (wsRef.current !== ws) {
        return;
      }
      console.debug('WebSocket error:', event.type);
    };

    ws.onclose = (event) => {
      if (wsRef.current !== ws) {
        return;
      }
      wsRef.current = null;
        clearTimeoutRef(watchdogRef);
      setConnected(false);

      if (event.code === AUTH_FAILURE_CLOSE_CODE) {
        authFailedRef.current = true;
        setStatus('Auth failed — check token');
        return;
      }

      setStatus('Disconnected');
      scheduleReconnect();
    };
  }, [
    host,
    token,
    scheduleReconnect,
    sendRaw,
    flushQueue,
    requestHistory,
    handleServerMessage,
  ]);

  useEffect(() => {
    connectRef.current = connect;
  }, [connect]);

  // A host or token change starts a fresh conversation on the new server.
  useEffect(() => {
    if (!connectionInitializedRef.current) {
      connectionInitializedRef.current = true;
      return;
    }
    convIdRef.current = null;
    convPromiseRef.current = null;
    pendingTurnsRef.current = [];
    turnsInFlightRef.current = 0;
    announceVoiceRef.current = true;
    historyRequestConvRef.current = null;
    clearPendingApproval();
    // Defer the state reset so the effect does not synchronously set state.
    const timer = setTimeout(() => {
      setConversationId(null);
      setConversationTitle(null);
    }, 0);
    return () => clearTimeout(timer);
  }, [clearPendingApproval, host, token]);

  // Connect on mount and whenever the connection target changes.
  useEffect(() => {
    stoppedRef.current = false;
    // Defer the first connect so the effect does not synchronously set state.
    const timer = setTimeout(connect, 0);
    return () => {
      clearTimeout(timer);
      stoppedRef.current = true;
      clearTimeoutRef(reconnectTimerRef);
        clearTimeoutRef(watchdogRef);
      clearTimeoutRef(approvalTimerRef);
      const ws = wsRef.current;
      wsRef.current = null;
      if (ws) {
        ws.onopen = null;
        ws.onmessage = null;
        ws.onerror = null;
        ws.onclose = null;
        try {
          ws.close();
        } catch {
          // Already closed.
        }
      }
    };
  }, [connect]);

  // Reconnect when returning to foreground.
  useEffect(() => {
    const subscription = AppState.addEventListener('change', (nextAppState: AppStateStatus) => {
      if (nextAppState !== 'active' || authFailedRef.current) {
        return;
      }
      if (!wsRef.current || wsRef.current.readyState !== WebSocket.OPEN) {
        retryCountRef.current = 0;
        connect();
      }
    });
    return () => subscription.remove();
  }, [connect]);

  useEffect(() => {
    Promise.all([
      AsyncStorage.getItem(STORAGE_KEY_CONV_ID),
      AsyncStorage.getItem(STORAGE_KEY_CONV_TITLE),
    ])
      .then(([saved, savedTitle]) => {
        if (saved && saved.trim() && !convIdRef.current) {
          const trimmed = saved.trim();
          convIdRef.current = trimmed;
          setConversationId(trimmed);
          setConversationTitle((savedTitle && savedTitle.trim()) || trimmed);
          if (wsRef.current && wsRef.current.readyState === WebSocket.OPEN) {
            sendRaw(wsRef.current, { type: 'select_conv', conv_id: trimmed });
          }
        }
      })
      .catch(() => {});
  }, [sendRaw]);

  const manualReconnect = useCallback(() => {
    authFailedRef.current = false;
    retryCountRef.current = 0;
    connect();
  }, [connect]);

  const ensureConversation = useCallback(async (): Promise<string> => {
    if (convIdRef.current) {
      return convIdRef.current;
    }
    if (!convPromiseRef.current) {
      convPromiseRef.current = (async () => {
        // 1. Try restoring from AsyncStorage
        try {
          const [[, saved], [, savedTitle]] = await AsyncStorage.multiGet([
            STORAGE_KEY_CONV_ID,
            STORAGE_KEY_CONV_TITLE,
          ]);
          if (saved && saved.trim()) {
            const trimmed = saved.trim();
            convIdRef.current = trimmed;
            setConversationId(trimmed);
            setConversationTitle((savedTitle && savedTitle.trim()) || trimmed);
            return trimmed;
          }
        } catch {
          // Fall through
        }

        // 2. Custom lobby if configured
        if (customLobbyConvId && customLobbyConvId.trim()) {
          const custom = customLobbyConvId.trim();
          convIdRef.current = custom;
          setConversationId(custom);
          setConversationTitle(custom);
          persistConversation(custom, custom);
          return custom;
        }

        // 3. Resolve Home Lobby from server
        try {
          const homeResp = await fetch(`${host}/api/conversations/home`, {
            headers: {
              Cookie: `decafclaw_session=${token}`,
            },
          });
          if (homeResp.ok) {
            const homeData = (await homeResp.json()) as {
              conv_id?: unknown;
              title?: unknown;
            };
            if (typeof homeData.conv_id === 'string' && homeData.conv_id) {
              const homeId = homeData.conv_id;
              const homeTitle =
                typeof homeData.title === 'string' && homeData.title.trim()
                  ? homeData.title.trim()
                  : homeId;
              convIdRef.current = homeId;
              setConversationId(homeId);
              setConversationTitle(homeTitle);
              persistConversation(homeId, homeTitle);
              announceVoiceRef.current = true;
              return homeId;
            }
          }
        } catch {
          // Fall through to session creation
        }

        // 4. Fallback: create fresh session
        const resp = await fetch(`${host}/api/conversations`, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            Cookie: `decafclaw_session=${token}`,
          },
          body: JSON.stringify({ title: 'Pixel Pocket Session' }),
        });
        if (!resp.ok) {
          throw new Error(`Session creation failed (HTTP ${resp.status})`);
        }
        const data = (await resp.json()) as { conv_id?: unknown; title?: unknown };
        if (typeof data.conv_id !== 'string' || !data.conv_id) {
          throw new Error('Session creation returned no conversation id');
        }
        const createdTitle =
          typeof data.title === 'string' && data.title.trim()
            ? data.title.trim()
            : data.conv_id;
        convIdRef.current = data.conv_id;
        setConversationId(data.conv_id);
        setConversationTitle(createdTitle);
        persistConversation(data.conv_id, createdTitle);
        announceVoiceRef.current = true;
        return data.conv_id;
      })().finally(() => {
        convPromiseRef.current = null;
      });
    }
    return convPromiseRef.current;
  }, [customLobbyConvId, host, persistConversation, token]);

  const cancelTurn = useCallback(() => {
    const convId = convIdRef.current;
    const ws = wsRef.current;
    if (ws && convId && turnsInFlightRef.current > 0) {
      sendRaw(ws, { type: 'cancel_turn', conv_id: convId });
      turnsInFlightRef.current = 0;
      clearTimeoutRef(watchdogRef);
      // The cancelled turn's pending confirmation is gone with it.
      clearPendingApproval();
      setStatus('Cancelled');
    }
  }, [clearPendingApproval, sendRaw]);

  const returnToHome = useCallback(async () => {
    let targetId = customLobbyConvId?.trim();
    if (!targetId) {
      try {
        const resp = await fetch(`${host}/api/conversations/home`, {
          headers: { Cookie: `decafclaw_session=${token}` },
        });
        if (resp.ok) {
          const data = (await resp.json()) as { conv_id?: unknown };
          if (typeof data.conv_id === 'string' && data.conv_id) {
            targetId = data.conv_id;
          }
        }
      } catch (err) {
        console.warn('Failed to fetch home conversation:', err);
      }
    }
    if (targetId) {
      switchConversation(targetId, 'Lobby');
      setStatus('Lobby');
    }
  }, [customLobbyConvId, host, switchConversation, token]);

  const sendTurn = useCallback(
    async (text: string) => {
      setStatus('Dispatching turn...');

      let convId: string;
      try {
        convId = await ensureConversation();
      } catch (err) {
        const message = err instanceof Error ? err.message : 'Could not create a session.';
        setStatus('Session failed');
        callbacksRef.current.onError(message);
        return;
      }

      let outgoing = text;
      if (announceVoiceRef.current) {
        announceVoiceRef.current = false;
        outgoing = `[Voice Session: Pixel 10 Pro Tensor STT] ${text}`;
      }

      const ws = wsRef.current;
      if (ws && ws.readyState === WebSocket.OPEN) {
        sendRaw(ws, { type: 'send', conv_id: convId, text: outgoing, attachments: [] });
        turnsInFlightRef.current += 1;
        setStatus('Thinking...');
        armWatchdog(ws);
      } else {
        pendingTurnsRef.current.push({ convId, text: outgoing });
        setStatus('Queued — reconnecting...');
        if (!ws || ws.readyState === WebSocket.CLOSED) {
          connectRef.current();
        }
      }
    },
    [armWatchdog, ensureConversation, sendRaw]
  );

  return {
    connected,
    status,
    convId: conversationId,
    convTitle: conversationTitle,
    pendingApproval,
    manualReconnect,
    sendTurn,
    cancelTurn,
    returnToHome,
    clearSavedConversation,
  };
}
