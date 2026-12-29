// @vitest-environment jsdom
import { act } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createHufVoiceCall, supportsSessionActions, type HufVoiceCall, type HufVoiceSnapshot } from './huf-realtime-voice';

const post = vi.hoisted(() => vi.fn());
vi.mock('@/lib/frappe-sdk', () => ({ call: { post } }));

const session = {
  message: { engine: 'litellm_realtime', session_id: 'test-session', sidecar_ws_path: '/voice/test' },
};

class Socket extends EventTarget {
  static readonly OPEN = 1;
  static instances: Socket[] = [];
  readyState = 0;
  onopen: ((event: Event) => void) | null = null;
  onclose: ((event: Event) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  send = vi.fn();
  close = vi.fn(() => {
    const event = new Event('close');
    this.dispatchEvent(event);
    this.onclose?.(event);
  });

  constructor(readonly url: string) {
    super();
    Socket.instances.push(this);
  }

  open() {
    this.readyState = Socket.OPEN;
    const event = new Event('open');
    this.dispatchEvent(event);
    this.onopen?.(event);
  }

  message(data: unknown) {
    const event = new MessageEvent('message', { data: JSON.stringify(data) });
    this.dispatchEvent(event);
    this.onmessage?.(event);
  }
}

class Audio {
  static contexts: Audio[] = [];
  close = vi.fn(async () => {});
  constructor() { Audio.contexts.push(this); }
}

const mounted: HufVoiceCall[] = [];
const media = { getUserMedia: vi.fn() };

function mount(onChange: (snapshot: HufVoiceSnapshot) => void = vi.fn()) {
  let client!: HufVoiceCall;
  act(() => { client = createHufVoiceCall({ agentName: 'Test Agent', conversationId: 'test-chat', onChange }); });
  mounted.push(client);
  return client;
}

beforeEach(() => {
  Socket.instances = [];
  Audio.contexts = [];
  media.getUserMedia.mockReset();
  post.mockReset().mockResolvedValueOnce(session).mockResolvedValue({});
  vi.stubGlobal('WebSocket', Socket);
  vi.stubGlobal('AudioContext', Audio);
  vi.stubGlobal('navigator', { mediaDevices: media });
});

afterEach(() => {
  act(() => mounted.splice(0).forEach((client) => client.dispose()));
  vi.unstubAllGlobals();
});

describe('the authenticated voice call embed', () => {
  it('starts and ends through the supplied scope-checking actions', async () => {
    expect(supportsSessionActions).toBe(true);
    const startSession = vi.fn().mockResolvedValue(session.message);
    const endSession = vi.fn().mockResolvedValue(undefined);
    let client!: HufVoiceCall;
    act(() => {
      client = createHufVoiceCall({
        agentName: 'Test Agent', conversationId: 'test-chat', onChange: vi.fn(), startSession, endSession,
      });
    });
    mounted.push(client);

    await act(async () => { await client.start(); });
    expect(startSession).toHaveBeenCalledWith('Test Agent', 'test-chat');
    expect(Socket.instances).toHaveLength(1);
    await act(async () => { await client.stop(); });
    expect(endSession).toHaveBeenCalledWith('Test Agent', 'test-session');
    expect(post).not.toHaveBeenCalled();
  });

  it('reports live transcripts and mute state and releases the private session on stop', async () => {
    const snapshots: HufVoiceSnapshot[] = [];
    const client = mount((snapshot) => snapshots.push(snapshot));
    // Keep permission pending while exercising control frames and transcript delivery.
    media.getUserMedia.mockReturnValue(new Promise(() => {}));
    await act(async () => { await client.start(); });
    expect(post).toHaveBeenCalledWith('huf.ai.voice.api.start_session', {
      agent: 'Test Agent', conversation_id: 'test-chat',
    });

    const socket = Socket.instances[0];
    expect(socket.url).toBe(`ws://${window.location.host}/voice/test?frames=json`);
    await act(async () => {
      socket.open();
      socket.message({ type: 'response.audio_transcript.delta', delta: 'Hello' });
      socket.message({ type: 'response.audio_transcript.done', transcript: 'Hello.' });
      client.mute();
    });
    expect(snapshots.at(-1)).toMatchObject({
      status: 'live', isMuted: true, transcript: [{ role: 'agent', text: 'Hello.', final: true }],
    });

    await act(async () => { client.unmute(); });
    expect(snapshots.at(-1)?.isMuted).toBe(false);
    await act(async () => { await client.stop(); });
    expect(snapshots.at(-1)?.status).toBe('ended');
    expect(socket.close).toHaveBeenCalledOnce();
    expect(post).toHaveBeenCalledWith('huf.ai.voice.api.end_session', {
      agent: 'Test Agent', session_id: 'test-session',
    });
  });

  it('releases a server session created after disposal without opening a WebSocket or reporting stale state', async () => {
    let complete!: (value: typeof session) => void;
    post.mockReset().mockReturnValueOnce(
      new Promise<typeof session>((resolve) => { complete = resolve; }),
    ).mockResolvedValue({});
    const onChange = vi.fn();
    const beforeMount = document.body.childElementCount;
    const client = mount(onChange);
    const host = document.body.lastElementChild;
    expect(host?.hasAttribute('hidden')).toBe(true);
    let starting!: Promise<void>;
    await act(async () => { starting = client.start(); });
    act(() => client.dispose());
    const reports = onChange.mock.calls.length;
    expect(document.body.childElementCount).toBe(beforeMount);

    await act(async () => { complete(session); await starting; });
    expect(Socket.instances).toHaveLength(0);
    expect(onChange).toHaveBeenCalledTimes(reports);
    expect(post).toHaveBeenLastCalledWith('huf.ai.voice.api.end_session', {
      agent: 'Test Agent', session_id: 'test-session',
    });
  });

  it('stops a microphone stream delivered after the user has stopped the call', async () => {
    let grant!: (stream: { getTracks: () => { stop: () => void }[] }) => void;
    media.getUserMedia.mockReturnValue(new Promise((resolve) => { grant = resolve; }));
    const client = mount();
    await act(async () => { await client.start(); });
    await act(async () => { Socket.instances[0].open(); });
    await act(async () => { await client.stop(); });

    const stopTrack = vi.fn();
    await act(async () => { grant({ getTracks: () => [{ stop: stopTrack }] }); });
    expect(stopTrack).toHaveBeenCalledOnce();
    expect(Audio.contexts).toHaveLength(1);
    expect(Audio.contexts[0].close).toHaveBeenCalledOnce();
  });
});
