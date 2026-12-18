# Voice Self-Hearing (TTS Echo) — Hands-Free Precondition

Status: spike complete, mitigation deferred by documented constraint. Tracked by issue #1709; verified against package sources on 2026-12-16.

If the microphone is open while TTS is playing, the recognizer can hear the phone's own speaker output, classify it as user speech, fire `onInterrupted`, and dispatch `cancel_turn` — repeatedly, mid-sentence. The turn never completes and the failure reads as a server fault. This page records what the current Android voice client proves, why the preferred fix (acoustic echo cancellation) is not reachable from the JS stack today, and the constraint that governs when hands-free listening may be enabled.

Reference: [*Rebuilding my voice assistant pipeline*](https://blog.platypush.tech/article/Rebuilding-my-voice-assistant-pipeline) names the same failure and solves it by pausing wake-word detection during playback — correct for a wake-word assistant, wrong for barge-in, because pausing removes the ability to interrupt. Any solution here must keep detection live while suppressing self-hearing.

## How it works

The spike verified in code that the platform's acoustic echo cancellation is not reachable from this deployment, so self-hearing is not a live defect. A documented constraint governs when hands-free mode may be enabled, and the measurement protocol defines how to re-verify on new hardware.

## Current state: not a live defect, verified in code

The push-to-talk paths cannot self-hear today:

1. **PTT closes the mic before sending.** `finalizeLongSession()` in [contrib/android/src/hooks/useVoiceRecognition.ts](../../contrib/android/src/hooks/useVoiceRecognition.ts) calls `resetSession()` before `onFinalResult` → `sendTurn()`, so no recognizer session is live while TTS speaks.
2. **Listening only starts from a user gesture.** Both entry points (`toggleListening`, `startLongListening`) invoke `onInterrupted` from a tap/long-press handler — never from a recognition event. App.tsx's `handleInterruption` then stops TTS (`Speech.stop()`, `suppressSpeechRef`) and, when Server Barge-In is enabled, sends `cancel_turn`. That is intended barge-in, not echo.

So the echo loop becomes reachable the moment any of these land:

- Hands-free / always-listening activation
- Silero VAD-driven endpointing (the #1282 VAD child)
- Voice-triggered barge-in during playback without a button press
- A foreground service keeping the mic live with the screen off (#1676)

## Spike: is AcousticEchoCanceler reachable?

Verified by reading the shipped sources of `expo-speech-recognition@58.0.1` and `expo-speech@58.0.4` (npm tarballs, 2026-12-16):

- On Android 13+ with `continuous: true` — which both PTT modes use — the module owns the microphone itself: `ExpoAudioRecorder` opens an `AudioRecord` on the hardcoded `MediaRecorder.AudioSource.VOICE_RECOGNITION` and pipes raw PCM into the system recognizer through `RecognizerIntent.EXTRA_AUDIO_SOURCE`.
- `AcousticEchoCanceler` attaches to an app-owned `AudioRecord` session (`AcousticEchoCanceler.create(audioRecord.audioSessionId)`, gated by `isAvailable`). Because the module owns the `AudioRecord`, AEC is **architecturally attachable — but only inside that native module**. The JS API exposes neither the recorder nor its audio session id, and there is no option to select a different mic source (e.g. `VOICE_COMMUNICATION`, which the platform typically applies AEC/NS to).
- **Verdict: not reachable from this JS-only stack.** Reaching AEC requires a native change — forking `expo-speech-recognition` (or injecting code via a config plugin) to attach `AcousticEchoCanceler` before `startRecording()`. That is a native dependency change and is out of scope here; the issue's scope says to document the limitation rather than replace the audio stack.
- Footnote for completeness: on iOS the equivalent is exposed (`iosVoiceProcessingEnabled` → `AVAudioSession.setVoiceProcessingEnabled`), but the target hardware is the Pixel 10 Pro (Android 15), so the Android verdict governs.

## Options and trade-offs

| # | Option | Reachable today? | Trade-off if chosen |
| --- | --- | --- | --- |
| 1 | AEC via a native patch to `expo-speech-recognition` | No — requires a native fork/patch, not a JS change | None functionally (no dead zone), but needs per-device/per-engine on-device verification, and a fork adds maintenance surface |
| 2 | Duck TTS and raise the detection threshold during playback | Partially — `expo-speech` passes `KEY_PARAM_VOLUME` on Android (engine-dependent; verify on device), but `expo-speech-recognition` exposes no detection threshold, VAD, or sensitivity option | Cheap but imperfect; fails the worst case (headset mic inches from a headset speaker); cannot be fully implemented without a threshold API |
| 3 | Suppress detection for a short window after TTS starts (not the entire playback) | Yes, in JS — but there is no always-on listener consumer yet, so shipping it now is dead code | Creates a dead zone where genuine interruptions are ignored; the trade-off must be agreed in the issue before implementation |

All three are deferred for now: option 1 needs a native dependency decision, option 2 lacks the recognition-side API, and option 3 has no consumer and an unagreed trade-off. The constraint below keeps hands-free honest until one lands.

## Constraint: when hands-free mode may be enabled

Hands-free / always-listening mode, VAD-driven endpointing, voice-triggered barge-in, and foreground-service mic work (#1676) **must not ship** until one of these holds, recorded on the issue:

1. A native AEC patch ships, and on-device measurement on speaker **and** Bluetooth headset shows no self-hearing (protocol below); or
2. The option-3 suppression window ships with its dead-zone trade-off agreed in the issue, and measurement shows no cancel storms; or
3. On-device measurement on speaker and headset proves the shipped listening path cannot fire `onInterrupted` / `cancel_turn` from the phone's own output (i.e. the mic is provably closed during TTS), recorded per the protocol below.

## Measurement protocol

Requires a physical device with `adb` (wireless adb to the Pixel 10 Pro). **Cannot verify here: this environment has no `adb` or connected Android device**, so no measurement is recorded from the spike session. Run on a device-attached session and append results to issue #1709:

```sh
export PATH=$HOME/Library/Android/sdk/platform-tools:/opt/homebrew/bin:$PATH
adb devices   # the Pixel must be listed; if not, establish wireless adb first
adb logcat -c
adb shell am force-stop com.lmorchard.decafclawvoice
adb shell am start -n com.lmorchard.decafclawvoice/.MainActivity
```

1. **Speaker test.** Send a turn that produces a long spoken reply (web UI or Mattermost); let TTS play to completion with the phone on speaker. Then:

   ```sh
   adb logcat -d -t 500 | grep -iE 'ReactNativeJS|ExpoSpeech|SpeechRecognizer|FATAL'
   ssh decafclaw 'journalctl --user -u decafclaw.service --since "-3 min" --no-pager | grep -E "cancel_turn|WebSocket (connected|disconnected)"'
   ```

   Pass criteria: no `cancel_turn` dispatched while TTS plays, no interruption haptic, the reply transcript streams to completion.
2. **Headset worst case.** Pair a Bluetooth headset (mic and speaker on the same device), repeat step 1. Same pass criteria.
3. **Future always-on builds.** Repeat both tests with the always-on listener live during playback. Pass criteria: no cancel storm (repeated `cancel_turn` within seconds), no self-triggered `onInterrupted`. Record device model, Android version, TTS engine, and headset model with each result.

## Related

- #1282 — native transceiver epic (parent; the VAD child depends on this constraint)
- #1676 — foreground service mic (same precondition)
- #1677 — Bluetooth/headset audio routing (overlapping hardware surface; coordinate, do not merge)
- [contrib/android README](../../contrib/android/README.md) — voice client architecture and runbook

## Configuration

No runtime configuration; the hands-free constraint is a deployment decision documented above. See the [Configuration Reference](../setup/config.md).

## See also

- [Web UI](web-ui.md)
- [Configuration Reference](../setup/config.md)
