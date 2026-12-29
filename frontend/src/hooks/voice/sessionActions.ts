import { call } from '@/lib/frappe-sdk';

/**
 * Real response shapes returned by `huf.ai.voice.api.start_session`
 * (see huf/ai/voice/README.md — this is the frozen contract).
 */
interface ElevenLabsStartSessionResult {
  engine: 'elevenlabs_convai';
  signed_url: string;
  agent_id: string;
  conversation_id?: string;
  dynamic_variables?: Record<string, string>;
}

interface LitellmRealtimeStartSessionResult {
  engine: 'litellm_realtime';
  session_id: string;
  sidecar_ws_path: string;
  sidecar_ws_base_path?: string;
  sidecar_token?: string;
  conversation_id?: string;
}

export type VoiceStartSessionResult = ElevenLabsStartSessionResult | LitellmRealtimeStartSessionResult;

export interface VoiceSessionActions {
  startSession?: (agentName: string, conversationId?: string) => Promise<VoiceStartSessionResult>;
  endSession?: (agentName: string, sessionId: string) => Promise<void>;
}

export async function startHufSession(agentName: string, conversationId?: string): Promise<VoiceStartSessionResult> {
  const response = await call.post('huf.ai.voice.api.start_session', {
    agent: agentName,
    conversation_id: conversationId,
  });
  return (response?.message ?? response) as VoiceStartSessionResult;
}

export async function endHufSession(agentName: string, sessionId: string): Promise<void> {
  await call.post('huf.ai.voice.api.end_session', { agent: agentName, session_id: sessionId });
}
