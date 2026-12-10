import { createElement, useEffect, useLayoutEffect } from 'react';
import { flushSync } from 'react-dom';
import { createRoot } from 'react-dom/client';
import { useVoiceCall, type UseVoiceCallResult } from '@/hooks/useVoiceCall';
import type { VoiceSessionActions } from '@/hooks/voice/sessionActions';

export type { VoiceStartSessionResult } from '@/hooks/voice/sessionActions';

export const supportsSessionActions = true;

export type HufVoiceSnapshot = Pick<UseVoiceCallResult, 'status' | 'error' | 'isMuted' | 'transcript'>;

export interface HufVoiceCallOptions extends VoiceSessionActions {
  agentName: string;
  conversationId?: string;
  onChange: (snapshot: HufVoiceSnapshot) => void;
}

export type HufVoiceCall = Pick<UseVoiceCallResult, 'start' | 'stop' | 'mute' | 'unmute'> & {
  dispose: () => void;
};

function VoiceHost({ agentName, conversationId, onChange, bind, startSession, endSession }: HufVoiceCallOptions & {
  bind: (call: UseVoiceCallResult) => void;
}) {
  const call = useVoiceCall(agentName, conversationId, { startSession, endSession });
  const { status, error, isMuted, transcript } = call;
  useLayoutEffect(() => { bind(call); });
  useEffect(() => {
    onChange({ status, error, isMuted, transcript: transcript.map((turn) => ({ ...turn })) });
  }, [status, error, isMuted, transcript, onChange]);
  return null;
}

/** Mount the authenticated Huf transport without rendering a call interface. */
export function createHufVoiceCall(options: HufVoiceCallOptions): HufVoiceCall {
  const configuredUrl = import.meta.env.VITE_FRAPPE_URL;
  if (configuredUrl && new URL(configuredUrl, window.location.href).origin !== window.location.origin) {
    throw new Error('Huf voice calls require the authenticated site origin');
  }

  const host = document.createElement('div');
  host.hidden = true;
  document.body.append(host);
  const root = createRoot(host);
  let current: UseVoiceCallResult | undefined;
  let disposed = false;

  const onChange = (snapshot: HufVoiceSnapshot) => {
    queueMicrotask(() => {
      if (!disposed) options.onChange(snapshot);
    });
  };

  flushSync(() => root.render(createElement(VoiceHost, {
    ...options,
    onChange,
    bind: (call) => { current = call; },
  })));

  return {
    start: () => current?.start() ?? Promise.resolve(),
    stop: () => current?.stop() ?? Promise.resolve(),
    mute: () => current?.mute(),
    unmute: () => current?.unmute(),
    dispose: () => {
      if (disposed) return;
      disposed = true;
      current = undefined;
      root.unmount();
      host.remove();
    },
  };
}
