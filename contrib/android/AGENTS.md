# Agent Runbook & Engineering Guidelines: decafclaw-voice

This document guides autonomous coding agents (Claude Code, OpenCode, Aider, etc.) operating inside `~/devel/decafclaw/contrib/android` on `mordecai`.

---

## 1. System Topology & Environment

* **Host Machine**: `mordecai` (Apple Silicon Mac, macOS).
* **Target Hardware**: Google Pixel 10 Pro (Android 15 / API 35) connected via **wireless `adb`** (`replicant26:37003`).
* **Framework**: React Native 0.88 + Expo SDK 58 (TypeScript blank template with Continuous Native Generation / prebuild).
* **Backend Server**: Canonical DecafClaw Starlette daemon running on VM 302 at `http://decafclaw:18880` (accessible via Tailscale MagicDNS).

### Build Toolchain Invariants
* **Java**: System default Java on `mordecai` is JDK 27, but **Gradle 9.4 requires JDK 17**. Homebrew's `openjdk@17` is installed at `/opt/homebrew/opt/openjdk@17`.
* **Android SDK**: Located at `$HOME/Library/Android/sdk` (`platform-tools`, `platforms;android-35`, `build-tools;35.0.0`).
* **Build Launcher**: **ALWAYS use `./run-android.sh`** (directly or through the npm scripts) to compile native builds. It automatically exports `JAVA_HOME`, `ANDROID_HOME`, and sets up the correct PATH before calling `npx expo run:android`. Never run bare `gradlew` or `npx expo run:android` without these environment variables.
* **Two variants**: `app.config.js` switches on `APP_VARIANT`. `development` is `com.lmorchard.decafclawvoice.dev` (debug + Metro); anything else is `com.lmorchard.decafclawvoice` (production release). Use `npm run android:dev` / `npm run android:dev:install` + `npm run start:dev`, and `npm run android:prod`. Variant switches run `expo prebuild --clean`, regenerating the ignored `android/` folder; installed APKs stay put. The dev variant uses the debug keystore; production uses the dedicated release keystore described by the gitignored `keystore.properties` (injected by `plugins/with-release-signing.js`, which survives prebuild; without the file both variants fall back to debug signing). `app.config.js` also sets `android.versionCode` (env `ANDROID_VERSION_CODE`, else wall-clock seconds) so successive production builds update in place. See `contrib/android/README.md` § Release Signing.

---

## 2. Hard Invariants & Guardrails

1. **New Architecture Only (Bridgeless JSI)**:
   * React Native 0.88 / Expo SDK 58 has New Architecture (`newArchEnabled=true`) and Bridgeless mode enabled by default.
   * **DO NOT install or use `expo-av`**: It contains legacy C++ JSI bindings that fail on startup with `UnsatisfiedLinkError: dlopen failed: cannot locate symbol "_ZNKR8facebook3jsi5Value8asObjectERNS0_7RuntimeE"`.
   * For speech input: use `expo-speech-recognition`.
   * For speech output: use `expo-speech`.
2. **WebSocket Closure Safety**:
   * DecafClaw's WebSocket (`/ws/chat`) stays open continuously across turns.
   * **Never pass state variables directly into WebSocket message callbacks**. Always read speech parameters (selected voice, pitch, rate, mute state) through a React ref (`settingsRef.current`). This prevents stale closure bugs and avoids closing/re-opening the socket on every setting change.
   * Every socket handler must check `wsRef.current === ws` before touching state. Before replacing or closing a socket, null its handlers; otherwise the stale socket's `close` event schedules a reconnect that kills the healthy replacement.
   * Never reconnect after unmount. The hook uses `stoppedRef` plus a nulled-handler close in the effect cleanup.
   * Turns spoken while the socket is down are queued and flushed on `open`; they are not dropped.
   * Host and token are user-configurable; changing either starts a fresh conversation on the new server.
   * **Never commit a session token.** `DEFAULT_TOKEN` stays empty; tokens live only in Settings/AsyncStorage.
3. **Pipelined TTS & Markdown Normalization**:
   * Token streams are sentence-buffered and every complete boundary (`[.?!]\n` followed by whitespace or end of buffer) is spoken as soon as it arrives.
   * Never feed raw Markdown to `Speech.speak()`. Always run text through `cleanMarkdownForSpeech()` in `src/utils/speech.ts` to strip code fences, wiki links, asterisks, and list/table syntax.
   * Streaming text is batched into the transcript every 50 ms; do not append per-token in `setMessages`.
4. **Barge-In / Instant Mute**:
   * Whenever speech recognition begins or the user taps the speak button, immediately call `Speech.stop()` to silence ongoing assistant playback.
   * The footer exposes a `■` stop button while TTS utterances are queued; keep the utterance counter in sync via `onDone`/`onStopped`/`onError`.
5. **Hands-Free Precondition (TTS Self-Hearing)**:
   * The PTT paths are safe from echo only because the mic closes before each turn is sent. Never enable always-on listening, VAD endpointing, voice-triggered barge-in, or a foreground-service mic until the constraint in `docs/interfaces/voice-self-hearing.md` (#1709) is satisfied and recorded on the issue.
   * `AcousticEchoCanceler` is not reachable from the JS stack: `expo-speech-recognition` owns the `AudioRecord` natively with a hardcoded `VOICE_RECOGNITION` source and exposes no session id or mic-source option. Do not attempt a JS-only AEC workaround; a native patch needs an explicit product decision first.

---

## 3. Architecture & Modular Structure

Keep modules small and single-purpose. Do not dump features into `App.tsx`:

* **`App.tsx`**: Top-level coordinator. Wires hooks (`useDecafClawWebSocket`, `useVoiceRecognition`), manages `messages[]` transcript, maintains `settingsRef`, loads/saves preferences (host, token, voice, pitch, rate, TTS, stars, barge-in, lobby) via `AsyncStorage`, batches streamed text, tracks TTS utterances, handles server barge-in (cancel + suppress TTS until the next turn), clears state on conversation switches, speaks the pending-approval cue (#1675: "Approval needed" once per confirmation, foreground-gated; "Approval timed out" on expiry), and floats the Home/Web buttons above the footer once `convId` exists.
* **`app.config.js`**: Reads `app.json` and selects the app name/package for `APP_VARIANT` (`development` → `.dev`).
* **`src/types.ts`**: TypeScript definitions (`ChatMessage`, `VoiceItem`).
* **`src/config.ts`**: Default host (`DEFAULT_HOST`); `DEFAULT_TOKEN` must stay empty. The session token is entered in Settings and stored in `AsyncStorage` (`@decafclaw_host`, `@decafclaw_token`, `@decafclaw_conv_id`, `@decafclaw_conv_title`, `@decafclaw_lobby_conv_id`, `@decafclaw_barge_in`).
* **`src/utils/speech.ts`**: `cleanMarkdownForSpeech()` prose normalizer and `formatVoiceLabel()` Google model formatter.
* **`src/utils/connection.ts`**: `normalizeHost()` for user-entered server addresses and `conversationWebUrl()` for `/?conv=<conv_id>` deep links.
  * Never put the session token in the URL; the browser authenticates separately and re-selects the linked conversation after login.
* **`src/utils/approval.ts`**: `parseConfirmRequest()` reduces a `confirm_request` payload to `{ confirmationId, tool, actionType, message, timeoutSec }` (#1675). It deliberately never carries `command` or `action_data` into client state — the phone announces and hands off; it is not the place for a diff.
* **`src/utils/*.test.ts`**: Vitest coverage for the pure utilities.
* **`src/hooks/useDecafClawWebSocket.ts`**: Socket lifecycle, identity-guarded handlers, reconnect backoff, AppState foreground recovery, turn watchdog, queued turns, error surfacing, history resync, REST conversation creation, `cancelTurn`, `returnToHome`, and conversation persistence/switch handling (`select_conv`, `switch_conversation`, `@decafclaw_conv_id`, `@decafclaw_conv_title`). Returns both `convId` and `convTitle`.
  * Pending approvals (#1675): `confirm_request` sets `pendingApproval` and pauses the inactivity watchdog; `confirmation_response` or turn-resumption traffic (`chunk`/`tool_start`/`turn_complete`), `error`, conversation switch, and cancel clear it. A `timeout` that elapses undecided fires `onApprovalTimedOut`. Announce and hand off — never a native approve/deny form.
  * Starting to listen cancels the in-flight server turn when Server Barge-In is enabled; TTS stays suppressed until the next turn is sent.
  * A conversation switch or Home clears the local transcript, speech buffers, and in-flight turn state, and updates the persisted session title. `clearSavedConversation()` drops both conversation keys when host/token changes.
  * `conv_selected` is the authoritative title refresh on restore/reconnect; `switch_conversation` carries the target title for agent-driven switches; `conv_renamed` keeps auto-titled sessions current.
  * **Do not call `WebSocket.ping()` on Android.** RN implements it by sending `ByteString.EMPTY` — an empty *binary* frame, not a protocol ping. DecafClaw's `receive_text()` raises `KeyError: 'text'` and closes the socket, producing a reconnect every ping interval. Rely on the server's protocol ping/pong and the inactivity watchdog.
* **`src/hooks/useVoiceRecognition.ts`**: Android native `SpeechRecognizer` via `expo-speech-recognition` targeting the Pixel's offline Tensor TPU. Exposes one-shot `toggleListening` (tap) and `startLongListening` (long-press) modes; long sessions accumulate finalized segments and send once on finish.
  * Always start with `continuous: true`: it routes audio through `EXTRA_AUDIO_SOURCE`, suppressing Android's start/stop beeps. One-shot mode aborts on the first final result to preserve tap behavior and is bounded to 15s; long mode accumulates segments.
  * Continuous sessions restart up to 3 times on an unexpected engine `end`, keeping the accumulated buffer. `stop()` gets a 1.5s fallback that aborts and finalizes if no `end` arrives.
* **`src/components/Header.tsx`**: Insets-safe title bar; the subtitle is the active session title (or `No session`).
* **`src/components/TranscriptView.tsx`**: Memoized IM-style conversation thread with auto-scroll ref.
* **`src/components/PttFooter.tsx`**: Combined PTT / connection button with tap vs long-press handling, a status glyph (green connected, amber working, amber `⚠` approval pending, red offline/error, `♪` speaking), TTS stop button, settings hamburger (`☰`), and the pending-approval annunciator (#1675): a tappable amber banner that hands off to the web UI, never a native approve/deny form.
* **`src/components/VoiceSettingsModal.tsx`**: Slide-up sheet with DecafClaw host/token fields, Home Lobby override, server barge-in toggle, TTS toggle, pitch/speed controls, starred favorites, and inline audition `▶` buttons.
* **`eslint.config.js`**, **`vitest.config.mts`**: Lint and test configuration.

---

## 4. Verification Runbook for Agents

Before completing any task, execute these verification gates:

1. **Type Check, Lint, and Unit Tests**:
   ```bash
   export PATH=/opt/homebrew/bin:$PATH
   npx tsc --noEmit
   npm run lint
   npm test
   ```
   All three must exit 0. The utility tests cover markdown normalization, voice labels, and host normalization.
2. **Native Config Changes**:
   `app.json`/`app.config.js` use config plugins (`expo-build-properties` enables Android cleartext so the default `http://` host works in release builds; `plugins/with-release-signing.js` injects release signing from the gitignored `keystore.properties`). After changing plugins or variants, regenerate the ignored native folder:
   ```bash
   npx expo prebuild --platform android --clean --no-install
   ```
   Verify `android/app/src/main/AndroidManifest.xml` contains `android:usesCleartextTraffic="true"`. With a complete `keystore.properties`, `android/app/build.gradle` ends with the `decafclaw:release-signing` block; without it, there must be no such block (debug-signing fallback).
3. **Device Connection Verification**:
   ```bash
   export PATH=$HOME/Library/Android/sdk/platform-tools:/opt/homebrew/bin:$PATH
   adb devices
   ```
   Verify `replicant26:37003` is listed as `device`.
4. **App Restart & Logcat Inspection**:
   ```bash
   adb shell am force-stop com.lmorchard.decafclawvoice
   adb shell am start -n com.lmorchard.decafclawvoice/.MainActivity
   # Development build: com.lmorchard.decafclawvoice.dev
   sleep 2
   adb logcat -d -t 150 | grep -iE 'ReactNativeJS|FATAL|UnsatisfiedLinkError|com.lmorchard.decafclawvoice'
   ```
   Ensure no fatal crashes or link errors occur on launch.

---

## 5. On-Device Verification Recipes

Use these when the change is visual, gesture-driven, or depends on what the phone actually sends. Static checks cannot cover those.

### Stand up a testable session

* Start Metro in CI mode when you only need it to serve bundles:
  ```bash
  CI=1 npx expo start --port 8081
  ```
  A debug APK launched without Metro dies with `Unable to load script`. Start Metro before launching, and force-stop/start the app after a rebuild.
* Wire the port and rebuild/install without blocking on Metro:
  ```bash
  adb reverse tcp:8081 tcp:8081
  ./run-android.sh --no-bundler
  ```
* Clear logs before a scenario, then read only the current run:
  ```bash
  adb logcat -c
  adb shell am force-stop com.lmorchard.decafclawvoice
  adb shell am start -n com.lmorchard.decafclawvoice/.MainActivity
  sleep 5
  adb logcat -d -t 300 | grep -iE 'ReactNativeJS|FATAL|AndroidRuntime'
  ```

### Screenshots and taps

* Wake and dismiss the keyguard first; a fully black capture usually means the device is dozing:
  ```bash
  adb shell input keyevent KEYCODE_WAKEUP
  adb shell wm dismiss-keyguard
  ```
* Prefer on-device capture for transient states. `adb exec-out screencap` can take seconds and miss the state:
  ```bash
  adb shell screencap -p /sdcard/shot.png
  adb pull /sdcard/shot.png /tmp/shot.png
  ```
* `input tap` takes physical pixels (the PNG dimensions or `wm size`), not the size the image is displayed at.
* Get exact bounds instead of eyeballing:
  ```bash
  adb shell uiautomator dump /sdcard/ui.xml
  adb pull /sdcard/ui.xml /tmp/ui.xml
  python3 - <<'EOF'
  import xml.etree.ElementTree as ET
  for n in ET.parse('/tmp/ui.xml').getroot().iter('node'):
      text = n.get('text') or n.get('content-desc')
      if text:
          print(repr(text), n.get('clickable'), n.get('bounds'))
  EOF
  ```
* Simulate a long-press with a same-point swipe longer than `delayLongPress`:
  ```bash
  adb shell input swipe X Y X Y 800
  ```

### Verify app-owned state

* AsyncStorage lives in `RKStorage` (host/token/voice settings):
  ```bash
  adb shell run-as com.lmorchard.decafclawvoice cat databases/RKStorage > /tmp/rk.db
  sqlite3 /tmp/rk.db \
    "select key, value from catalystLocalStorage where key like '%decafclaw%' order by key;"
  ```
* Prove the running bundle contains an edit:
  ```bash
  curl -s 'http://localhost:8081/index.bundle?platform=android&dev=true&minify=false' \
    | grep -c 'Assistant'
  ```

### Correlate with the server

* WebSocket churn and turn delivery are in the daemon journal. The server logs each line twice; count distinct timestamps:
  ```bash
  ssh decafclaw 'journalctl --user -u decafclaw.service --since "-2 min" --no-pager \
    | grep -E "WebSocket (connected|disconnected|error)"'
  ```
* Live sockets from the phone:
  ```bash
  ssh decafclaw 'ss -tnp | grep 100.89.1.96'   # phone Tailscale IP
  ```
  This is how the ~27s reconnect loop was found: a 25s client ping plus 2s backoff.

### Read the native module when JS is surprising

`node_modules` is the source of truth for platform behavior:
* `react-native/ReactAndroid/.../WebSocketModule.kt` — `ping()` sends `ByteString.EMPTY`, an empty binary frame.
* `expo-speech-recognition/android/.../ExpoSpeechService.kt` — continuous/segmented recognition and `stop()`/`abort()` semantics.

`CI=1` Metro disables Fast Refresh. Use plain `npx expo start` for interactive development; stop a verification-only Metro when done.
