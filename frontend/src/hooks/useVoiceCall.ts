import { useCallback, useEffect, useRef, useState } from 'react';
import { getFrappeErrorMessage } from '@/lib/frappe-error';
import { endHufSession, startHufSession, type VoiceSessionActions, type VoiceStartSessionResult } from './voice/sessionActions';
import { openSidecarSocket } from '@/voice/voiceSidecarSocket';
import {
  parseRealtimeFrame,
  playedAudioMs,
  REALTIME_PCM_RATE,
  reserveUserTurn,
  resolveUserTurn,
} from '@/lib/realtimeFrames';

export type VoiceCallStatus = 'idle' | 'connecting' | 'live' | 'error' | 'ended';

export interface TranscriptTurn {
  id: string;
  role: 'user' | 'agent';
  text: string;
  /** True once the turn is known-final (no more deltas will arrive for it). */
  final: boolean;
}

export interface UseVoiceCallResult {
  status: VoiceCallStatus;
  error: string | null;
  start: () => Promise<void>;
  stop: () => Promise<void>;
  mute: () => void;
  unmute: () => void;
  isMuted: boolean;
  transcript: TranscriptTurn[];
}

// PCM16 mono @ 16kHz is ElevenLabs' documented default input format for the
// browser Conversational AI WebSocket path. If a deployment overrides the
// agent's input audio format, this capture rate would need to follow suit.
const CAPTURE_SAMPLE_RATE = 16000;

/**
 * Downsample/convert a Float32 audio buffer (native AudioContext sample rate)
 * into 16-bit PCM at CAPTURE_SAMPLE_RATE, little-endian, mono. Conservative,
 * dependency-free implementation — good enough for a mic capture path, not a
 * general-purpose resampler.
 */
function floatTo16kPcm16(
  input: Float32Array,
  inputSampleRate: number,
  targetSampleRate = CAPTURE_SAMPLE_RATE,
): ArrayBuffer {
  const ratio = inputSampleRate / targetSampleRate;
  const outLength = Math.floor(input.length / ratio);
  const out = new Int16Array(outLength);
  for (let i = 0; i < outLength; i += 1) {
    const srcIndex = Math.floor(i * ratio);
    const sample = Math.max(-1, Math.min(1, input[srcIndex]));
    out[i] = sample < 0 ? sample * 0x8000 : sample * 0x7fff;
  }
  return out.buffer;
}

let transcriptIdCounter = 0;

/** Dependency-free id generator — good enough for keying local transcript turns. */
function nextTranscriptId(): string {
  transcriptIdCounter += 1;
  return `turn-${Date.now()}-${transcriptIdCounter}`;
}

function base64FromArrayBuffer(buffer: ArrayBuffer): string {
  let binary = '';
  const bytes = new Uint8Array(buffer);
  for (let i = 0; i < bytes.byteLength; i += 1) {
    binary += String.fromCharCode(bytes[i]);
  }
  return btoa(binary);
}

/**
 * useVoiceCall — opens a live voice call against an Agent's configured voice
 * engine, per the contract in huf/ai/voice/api.py and huf/ai/voice/README.md.
 *
 * Deliberately framework-agnostic in its internals (no JSX): this is meant to
 * be a clean reference for the wire protocol even for callers that don't use
 * React.
 *
 * Known assumptions (flagged, not silently guessed):
 * - ElevenLabs: sends `conversation_initiation_client_data` as the first
 *   WebSocket message when `dynamic_variables` are present, per ElevenLabs'
 *   documented Conversational AI WebSocket client-data message shape.
 * - ElevenLabs: captures mic audio as PCM16 mono @ 16kHz, base64-encoded into
 *   `{"user_audio_chunk": "<base64>"}` messages — ElevenLabs' documented
 *   default input format for the browser client path.
 * - litellm_realtime: the sidecar is assumed reverse-proxied at the SAME
 *   origin as the frontend under `sidecar_ws_path`. If no separate sidecar
 *   origin is configured for a given deployment, this constructs
 *   `wss://<current host><sidecar_ws_path>`. No frontend env var for a
 *   sidecar base URL was found in this repo at implementation time — if one
 *   is added later (e.g. VITE_REALTIME_WS_BASE), this should read it first.
 *
 * Transcript event shapes (NOT re-verified against live provider docs in
 * this pass — same "flagged, not silently guessed" convention as above):
 * - ElevenLabs: `{type: "user_transcript", user_transcription_event:
 *   {user_transcript}}` for recognized user speech, and `{type:
 *   "agent_response", agent_response_event: {agent_response}}` for the
 *   agent's spoken response — both arrive as single, already-final frames
 *   (no delta/done split, per ElevenLabs' documented Conversational AI
 *   WebSocket event shapes). An `interruption` event type likely also
 *   exists but was not observed in this pass, so it is not handled.
 * - litellm_realtime: `response.audio_transcript.delta` (`{delta}`, partial)
 *   and `response.audio_transcript.done` (`{transcript}`, final) for the
 *   agent's spoken text — this matches exactly what the sidecar itself
 *   parses in `_persist_completed_turn` (huf/ai/voice/sidecar/app.py), so
 *   confidence here is high. User-side transcription
 *   (`conversation.item.input_audio_transcription.completed`) is NOT
 *   implemented: the sidecar never sends a `session.update` enabling input
 *   transcription, so there is no evidence the provider ever emits it for
 *   these sessions — left as a documented gap rather than fabricated.
 */
export function useVoiceCall(
  agentName: string,
  conversationId: string | undefined,
  { startSession = startHufSession, endSession = endHufSession }: VoiceSessionActions = {},
): UseVoiceCallResult {
  const [status, setStatus] = useState<VoiceCallStatus>('idle');
  const [error, setError] = useState<string | null>(null);
  const [isMuted, setIsMuted] = useState(false);
  const [transcript, setTranscript] = useState<TranscriptTurn[]>([]);

  const wsRef = useRef<WebSocket | null>(null);
  const audioContextRef = useRef<AudioContext | null>(null);
  const playbackContextRef = useRef<AudioContext | null>(null);
  const mediaStreamRef = useRef<MediaStream | null>(null);
  const processorRef = useRef<ScriptProcessorNode | null>(null);
  const sourceNodeRef = useRef<MediaStreamAudioSourceNode | null>(null);
  const sessionIdRef = useRef<string | null>(null);
  const currentCallRef = useRef<AbortController | null>(null);
  const isMutedRef = useRef(false);
  const playbackTimeRef = useRef(0);
  // Barge-in: every scheduled output chunk, so it can be cut when the caller speaks,
  // plus the output item being played and when/how much of it was scheduled.
  const activeSourcesRef = useRef<Set<AudioBufferSourceNode>>(new Set());
  const outputItemRef = useRef<{ id: string; startedAt: number; scheduledMs: number } | null>(null);
  // litellm_realtime streams the agent's transcript as delta/done events
  // with no turn id of its own to key off — this tracks the in-progress
  // turn's locally-generated id so successive deltas update the same entry,
  // and is cleared on "done" so the next response starts a fresh turn.
  const streamingAgentTurnIdRef = useRef<string | null>(null);

  const teardownAudio = useCallback(() => {
    if (processorRef.current) {
      processorRef.current.disconnect();
      processorRef.current.onaudioprocess = null;
      processorRef.current = null;
    }
    if (sourceNodeRef.current) {
      sourceNodeRef.current.disconnect();
      sourceNodeRef.current = null;
    }
    if (mediaStreamRef.current) {
      for (const track of mediaStreamRef.current.getTracks()) {
        track.stop();
      }
      mediaStreamRef.current = null;
    }
    if (audioContextRef.current) {
      void audioContextRef.current.close().catch(() => undefined);
      audioContextRef.current = null;
    }
    if (playbackContextRef.current) {
      void playbackContextRef.current.close().catch(() => undefined);
      playbackContextRef.current = null;
    }
    playbackTimeRef.current = 0;
    activeSourcesRef.current.clear();
    outputItemRef.current = null;
  }, []);

  const closeSocket = useCallback(() => {
    if (wsRef.current) {
      const ws = wsRef.current;
      wsRef.current = null;
      // Detach handlers before a deliberate close.
      ws.onopen = null;
      ws.onclose = null;
      ws.onerror = null;
      ws.onmessage = null;
      try {
        ws.close();
      } catch {
        // Already closed/closing — nothing to do.
      }
    }
  }, []);

  const playIncomingPcm16 = useCallback((buffer: ArrayBuffer, sampleRate = CAPTURE_SAMPLE_RATE) => {
    if (!playbackContextRef.current) {
      return;
    }
    const ctx = playbackContextRef.current;
    const pcm16 = new Int16Array(buffer);
    const float32 = new Float32Array(pcm16.length);
    for (let i = 0; i < pcm16.length; i += 1) {
      float32[i] = pcm16[i] / 0x8000;
    }
    const audioBuffer = ctx.createBuffer(1, float32.length, sampleRate);
    audioBuffer.copyToChannel(float32, 0);
    const source = ctx.createBufferSource();
    source.buffer = audioBuffer;
    source.connect(ctx.destination);
    const startAt = Math.max(ctx.currentTime, playbackTimeRef.current);
    source.start(startAt);
    activeSourcesRef.current.add(source);
    source.onended = () => activeSourcesRef.current.delete(source);
    playbackTimeRef.current = startAt + audioBuffer.duration;
  }, []);

  /**
   * Barge-in: the caller started speaking, so stop whatever the agent is
   * still saying (already-scheduled chunks included) and tell the provider how
   * much of the answer was actually heard.
   */
  const interruptPlayback = useCallback((ws: WebSocket | null) => {
    const ctx = playbackContextRef.current;
    const item = outputItemRef.current;
    for (const source of activeSourcesRef.current) {
      source.onended = null;
      try {
        source.stop();
      } catch {
        // Already finished.
      }
    }
    activeSourcesRef.current.clear();
    if (ctx) {
      playbackTimeRef.current = ctx.currentTime;
    }
    if (item && ctx && ws && ws.readyState === WebSocket.OPEN) {
      ws.send(
        JSON.stringify({
          type: 'conversation.item.truncate',
          item_id: item.id,
          content_index: 0,
          audio_end_ms: playedAudioMs(item.startedAt, ctx.currentTime, item.scheduledMs),
        }),
      );
    }
    outputItemRef.current = null;
  }, []);

  /**
   * Insert or update one transcript turn by id. `append: true` concatenates
   * onto the existing turn's text (streaming deltas); otherwise `text`
   * replaces it outright (a final/complete transcript).
   */
  const upsertTranscriptTurn = useCallback(
    (id: string, role: TranscriptTurn['role'], text: string, final: boolean, append = false) => {
      setTranscript((prev) => {
        const index = prev.findIndex((turn) => turn.id === id);
        if (index === -1) {
          return [...prev, { id, role, text, final }];
        }
        const next = [...prev];
        const existing = next[index];
        next[index] = { ...existing, text: append ? existing.text + text : text, final };
        return next;
      });
    },
    [],
  );

  const startMicCapture = useCallback(
    async (signal: AbortSignal, onFrame: (pcm16: ArrayBuffer) => void, targetSampleRate = CAPTURE_SAMPLE_RATE) => {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      if (signal.aborted) {
        stream.getTracks().forEach((track) => track.stop());
        return;
      }
      mediaStreamRef.current = stream;

      const AudioContextCtor = window.AudioContext || (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
      const audioContext = new AudioContextCtor();
      audioContextRef.current = audioContext;

      const source = audioContext.createMediaStreamSource(stream);
      sourceNodeRef.current = source;

      // ScriptProcessorNode is deprecated but remains the most broadly
      // supported low-latency capture path across browsers without shipping
      // a separate AudioWorklet module; kept deliberately simple here.
      const bufferSize = 4096;
      const processor = audioContext.createScriptProcessor(bufferSize, 1, 1);
      processorRef.current = processor;

      processor.onaudioprocess = (event) => {
        if (isMutedRef.current) {
          return;
        }
        const input = event.inputBuffer.getChannelData(0);
        const pcm16 = floatTo16kPcm16(input, audioContext.sampleRate, targetSampleRate);
        onFrame(pcm16);
      };

      source.connect(processor);
      // Some browsers require the processor to be connected to a
      // destination to keep firing onaudioprocess; route to a silent gain
      // so we don't actually play the mic back to the user.
      const silentGain = audioContext.createGain();
      silentGain.gain.value = 0;
      processor.connect(silentGain);
      silentGain.connect(audioContext.destination);
    },
    [],
  );

  const releaseSession = useCallback(async (sessionId: string | null) => {
    if (!sessionId) return;
    try {
      await endSession(agentName, sessionId);
    } catch {
      // Local resources have already been released.
    }
  }, [agentName, endSession]);

  const releaseCall = useCallback(() => {
    currentCallRef.current?.abort();
    currentCallRef.current = null;
    const sessionId = sessionIdRef.current;
    sessionIdRef.current = null;
    closeSocket();
    teardownAudio();
    return releaseSession(sessionId);
  }, [closeSocket, releaseSession, teardownAudio]);

  const stop = useCallback(async () => {
    const released = releaseCall();
    isMutedRef.current = false;
    setIsMuted(false);
    setStatus('ended');
    await released;
  }, [releaseCall]);

  const handleTransportError = useCallback((connection: AbortController, message: string) => {
    if (connection.signal.aborted) return;
    void releaseCall();
    setError(message);
    setStatus('error');
  }, [releaseCall]);

  const start = useCallback(async () => {
    if (currentCallRef.current) return;
    const connection = new AbortController();
    currentCallRef.current = connection;
    isMutedRef.current = false;
    setIsMuted(false);
    setError(null);
    setStatus('connecting');
    setTranscript([]);
    streamingAgentTurnIdRef.current = null;

    let result: VoiceStartSessionResult;
    try {
      result = await startSession(agentName, conversationId);
    } catch (err) {
      handleTransportError(connection, getFrappeErrorMessage(err) || 'Failed to start voice call');
      return;
    }

    if (connection.signal.aborted) {
      if (result?.engine === 'litellm_realtime') await releaseSession(result.session_id);
      return;
    }
    if (result?.engine === 'litellm_realtime') sessionIdRef.current = result.session_id;

    try {
      // Playback context is created up front so incoming frames can be
      // scheduled as soon as they arrive, independent of mic capture.
      const AudioContextCtor = window.AudioContext || (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
      playbackContextRef.current = new AudioContextCtor();

      if (result.engine === 'elevenlabs_convai') {
        const ws = new WebSocket(result.signed_url);
        wsRef.current = ws;

        ws.onopen = () => {
          if (result.dynamic_variables) {
            // ElevenLabs Conversational AI: the client-data message must be
            // the first frame sent after the socket opens.
            ws.send(
              JSON.stringify({
                type: 'conversation_initiation_client_data',
                dynamic_variables: result.dynamic_variables,
              }),
            );
          }

          startMicCapture(connection.signal, (pcm16) => {
            if (ws.readyState !== WebSocket.OPEN) {
              return;
            }
            ws.send(
              JSON.stringify({
                user_audio_chunk: base64FromArrayBuffer(pcm16),
              }),
            );
          }).catch((err) => {
            handleTransportError(connection, err instanceof Error ? err.message : 'Microphone access failed');
          });

          setStatus('live');
        };

        ws.onmessage = (event) => {
          if (typeof event.data !== 'string') {
            return;
          }
          try {
            const parsed = JSON.parse(event.data) as {
              type?: string;
              audio_event?: { audio_base_64?: string };
              user_transcription_event?: { user_transcript?: string };
              agent_response_event?: { agent_response?: string };
            };
            const base64Audio = parsed?.audio_event?.audio_base_64;
            if (parsed?.type === 'audio' && base64Audio) {
              const binary = atob(base64Audio);
              const bytes = new Uint8Array(binary.length);
              for (let i = 0; i < binary.length; i += 1) {
                bytes[i] = binary.charCodeAt(i);
              }
              playIncomingPcm16(bytes.buffer);
            } else if (parsed?.type === 'user_transcript') {
              const text = parsed.user_transcription_event?.user_transcript;
              if (text) {
                upsertTranscriptTurn(nextTranscriptId(), 'user', text, true);
              }
            } else if (parsed?.type === 'agent_response') {
              const text = parsed.agent_response_event?.agent_response;
              if (text) {
                upsertTranscriptTurn(nextTranscriptId(), 'agent', text, true);
              }
            }
            // Other control frames (interruption, ping, etc.) are still
            // ignored — this hook only handles audio + transcript text.
          } catch {
            // Malformed/non-JSON frames are ignored.
          }
        };

        ws.onclose = () => {
          handleTransportError(connection, 'Voice call connection closed unexpectedly');
        };
        ws.onerror = () => {
          handleTransportError(connection, 'Voice call connection error');
        };
      } else {
        // No frontend env var for a sidecar base URL exists in this repo at
        // the time this was written — assumes the sidecar is reverse-proxied
        // at the same origin as the frontend. Adjust per-deployment if the
        // sidecar is hosted separately.
        const wsProtocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
        const ws = openSidecarSocket(wsProtocol, window.location.host, result, true);
        wsRef.current = ws;

        ws.onopen = () => {
          startMicCapture(connection.signal, (pcm16) => {
            if (ws.readyState !== WebSocket.OPEN) {
              return;
            }
            ws.send(pcm16);
          }, REALTIME_PCM_RATE).catch((err) => {
            handleTransportError(connection, err instanceof Error ? err.message : 'Microphone access failed');
          });

          setStatus('live');
        };

        ws.onmessage = (event) => {
          if (event.data instanceof ArrayBuffer) {
            playIncomingPcm16(event.data);
            return;
          }
          if (event.data instanceof Blob) {
            void event.data.arrayBuffer().then((buffer) => {
              if (!connection.signal.aborted) playIncomingPcm16(buffer);
            });
            return;
          }
          if (typeof event.data !== 'string') {
            return;
          }
          // String frames are the provider's JSON realtime events relayed by
          // the sidecar. Audio arrives as base64 PCM16 deltas (not binary
          // frames); transcripts as agent delta/done and the user's
          // transcribed turn (enabled by the sidecar's session.update).
          const frame = parseRealtimeFrame(event.data);
          if (frame.kind === 'audio') {
            const binary = atob(frame.base64);
            const bytes = new Uint8Array(binary.length);
            for (let i = 0; i < binary.length; i += 1) {
              bytes[i] = binary.charCodeAt(i);
            }
            const ctx = playbackContextRef.current;
            if (ctx && frame.itemId) {
              const current = outputItemRef.current;
              const startAt = Math.max(ctx.currentTime, playbackTimeRef.current);
              const chunkMs = (bytes.byteLength / 2 / REALTIME_PCM_RATE) * 1000;
              outputItemRef.current =
                current && current.id === frame.itemId
                  ? { ...current, scheduledMs: current.scheduledMs + chunkMs }
                  : { id: frame.itemId, startedAt: startAt, scheduledMs: chunkMs };
            }
            playIncomingPcm16(bytes.buffer, REALTIME_PCM_RATE);
          } else if (frame.kind === 'speech_started') {
            interruptPlayback(ws);
            // The agent line being spoken is cut short: close it, so the next response starts fresh.
            if (streamingAgentTurnIdRef.current) {
              const cutId = streamingAgentTurnIdRef.current;
              streamingAgentTurnIdRef.current = null;
              setTranscript((prev) => prev.map((turn) => (turn.id === cutId ? { ...turn, final: true } : turn)));
            }
            if (frame.id) {
              const userId = frame.id;
              setTranscript((prev) => reserveUserTurn(prev, userId));
            }
          } else if (frame.kind === 'agent_delta') {
            const id = frame.id ?? streamingAgentTurnIdRef.current ?? nextTranscriptId();
            streamingAgentTurnIdRef.current = id;
            upsertTranscriptTurn(id, 'agent', frame.text, false, true);
          } else if (frame.kind === 'agent_done') {
            const id = frame.id ?? streamingAgentTurnIdRef.current ?? nextTranscriptId();
            upsertTranscriptTurn(id, 'agent', frame.text, true, false);
            streamingAgentTurnIdRef.current = null;
          } else if (frame.kind === 'user_done') {
            const userId = frame.id ?? nextTranscriptId();
            setTranscript((prev) => resolveUserTurn(prev, userId, frame.text));
          } else if (frame.kind === 'error') {
            if (frame.fatal) {
              handleTransportError(connection, frame.message);
            } else {
              // Recoverable provider notice: the socket stays open, so keep the call.
              console.warn('Realtime provider error (non-fatal):', frame.code, frame.message);
            }
          }
        };

        ws.onclose = () => {
          handleTransportError(connection, 'Voice call connection closed unexpectedly');
        };
        ws.onerror = () => {
          handleTransportError(connection, 'Voice call connection error');
        };
      }
    } catch {
      handleTransportError(connection, 'Failed to open voice call');
    }
  }, [
    agentName, conversationId, handleTransportError, interruptPlayback, playIncomingPcm16, releaseSession,
    startMicCapture, startSession, upsertTranscriptTurn,
  ]);

  const mute = useCallback(() => {
    isMutedRef.current = true;
    setIsMuted(true);
  }, []);
  const unmute = useCallback(() => {
    isMutedRef.current = false;
    setIsMuted(false);
  }, []);

  useEffect(() => () => { void releaseCall(); }, [releaseCall]);

  return { status, error, start, stop, mute, unmute, isMuted, transcript };
}
