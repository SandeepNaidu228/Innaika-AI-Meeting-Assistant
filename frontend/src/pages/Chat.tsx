import { useEffect, useRef, useState } from 'react';
import { chatApi, meetingsApi, speakersApi } from '../api';
import { CitationList } from '../components/CitationList';
import { Markdown } from '../components/Markdown';
import type { ChatCitation, ChatResponse, Meeting, SpeakerListEntry } from '../types';

const SUGGESTED_PROMPTS = [
  'Summarize the meeting.',
  'What action items were assigned?',
  'What deadlines were discussed?',
  'Who will prepare the report?',
  'What decisions were taken?',
];

interface Message {
  id: string;
  role: 'user' | 'assistant';
  content: string;
  citations?: ChatCitation[];
  createdAt: Date;
}

const Icons = {
  send: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="m22 2-7 20-4-9-9-4Z" />
      <path d="M22 2 11 13" />
    </svg>
  ),
  copy: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <rect x="9" y="9" width="13" height="13" rx="2" />
      <path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1" />
    </svg>
  ),
  refresh: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M21 12a9 9 0 1 1-9-9c2.52 0 4.93 1 6.74 2.74L21 8" />
      <path d="M21 3v5h-5" />
    </svg>
  ),
  spark: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M13 2 3 14h9l-1 8 10-12h-9l1-8z" />
    </svg>
  ),
};

function formatTime(d: Date): string {
  return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
}

export function Chat() {
  const [question, setQuestion] = useState('');
  const [meetingId, setMeetingId] = useState<string>('');
  const [meetings, setMeetings] = useState<Meeting[]>([]);
  const [messages, setMessages] = useState<Message[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [copiedId, setCopiedId] = useState<string | null>(null);
  const [speakers, setSpeakers] = useState<SpeakerListEntry[]>([]);
  const [selectedSpeaker, setSelectedSpeaker] = useState('');
  const messagesRef = useRef<HTMLDivElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  // Synchronous duplicate-send guard: covers rapid Enter presses /
  // clicks that land before the `loading` state re-render.
  const sendInFlight = useRef(false);

  useEffect(() => {
    let cancelled = false;
    meetingsApi
      .list({ limit: 100 })
      .then((r) => {
        if (!cancelled) setMeetings(r.items);
      })
      .catch(() => {
        if (!cancelled) setMeetings([]);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    if (!meetingId) {
      setSpeakers([]);
      setSelectedSpeaker('');
      return;
    }
    // Ignore stale responses when switching meetings quickly.
    let cancelled = false;
    speakersApi
      .list(meetingId)
      .then((r) => {
        if (!cancelled) setSpeakers(r.items);
      })
      .catch(() => {
        if (!cancelled) setSpeakers([]);
      });
    return () => {
      cancelled = true;
    };
  }, [meetingId]);

  // Auto-scroll to bottom on new messages
  useEffect(() => {
    if (messagesRef.current) {
      messagesRef.current.scrollTop = messagesRef.current.scrollHeight;
    }
  }, [messages, loading]);

  async function submit(q?: string) {
    const text = (q ?? question).trim();
    if (!text || loading || sendInFlight.current) return;
    sendInFlight.current = true;
    setError(null);
    setQuestion('');
    if (textareaRef.current) textareaRef.current.style.height = 'auto';

    const userMsg: Message = {
      id: `user-${Date.now()}`,
      role: 'user',
      content: text,
      createdAt: new Date(),
    };
    setMessages((cur) => [...cur, userMsg]);
    setLoading(true);

    try {
      // Multi-turn support: send the most recent turns as history so
      // follow-ups keep context. Retrieval still re-runs per turn
      // against the current question. Omitted when empty (single-shot
      // behaves exactly as before).
      const history = messages.slice(-8).map((m) => ({
        role: m.role,
        content: m.content,
      }));
      const payload = {
        question: text,
        ...(meetingId ? { meeting_id: meetingId } : {}),
        ...(selectedSpeaker ? { speaker_label: selectedSpeaker } : {}),
        ...(history.length ? { history } : {}),
      };
      const r: ChatResponse = await chatApi.ask(payload);
      const assistantMsg: Message = {
        id: `assistant-${Date.now()}`,
        role: 'assistant',
        content: r.answer,
        citations: r.citations,
        createdAt: new Date(),
      };
      setMessages((cur) => [...cur, assistantMsg]);
    } catch (e: any) {
      const status = e?.response?.status;
      const code = e?.response?.data?.error?.code;
      if (status === 503 && code === 'OLLAMA_UNAVAILABLE') {
        // Prefer the backend's provider-neutral message; fall back to
        // a generic one if the response has no message.
        setError(
          e?.response?.data?.error?.message ??
            'LLM is not reachable. Try again later.',
        );
      } else if (status === 400) {
        setError('Please enter a non-empty question.');
      } else {
        setError(e?.message ?? 'Chat request failed.');
      }
    } finally {
      setLoading(false);
      sendInFlight.current = false;
    }
  }

  async function copyMessage(msg: Message) {
    try {
      await navigator.clipboard.writeText(msg.content);
      setCopiedId(msg.id);
      setTimeout(() => setCopiedId(null), 2000);
    } catch {
      /* clipboard unavailable */
    }
  }

  function regenerateLast() {
    const lastUser = [...messages].reverse().find((m) => m.role === 'user');
    if (lastUser) submit(lastUser.content);
  }

  function handleKeyDown(e: React.KeyboardEvent<HTMLTextAreaElement>) {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      submit();
    }
  }

  function autoResize(e: React.ChangeEvent<HTMLTextAreaElement>) {
    e.target.style.height = 'auto';
    e.target.style.height = `${Math.min(e.target.scrollHeight, 180)}px`;
  }

  return (
    <div className="chat-page fade-in">
      {/* Header */}
      <div className="chat-header">
        <div className="row wrap" style={{ justifyContent: 'space-between' }}>
          <div>
            <h2 className="chat-header__title">AI Chat</h2>
            <p className="chat-header__subtitle">
              Ask questions about your meetings. Answers are grounded in your meeting transcripts.
            </p>
          </div>
          <select
            className="input"
            value={meetingId}
            onChange={(e) => setMeetingId(e.target.value)}
            style={{ maxWidth: 320 }}
            aria-label="Filter by meeting"
          >
            <option value="">All meetings</option>
            {meetings.map((m) => (
              <option key={m.id} value={m.id}>
                {m.title}
              </option>
            ))}
          </select>
          {meetingId && speakers.length > 0 && (
            <select
              className="input"
              value={selectedSpeaker}
              onChange={(e) => setSelectedSpeaker(e.target.value)}
              style={{ maxWidth: 320, marginTop: 8 }}
              aria-label="Filter by speaker"
            >
              <option value="">All speakers</option>
              {speakers.map((sp) => (
                <option key={sp.speaker_label} value={sp.speaker_label}>
                  {sp.participant_name ?? sp.speaker_label}
                </option>
              ))}
            </select>
          )}
        </div>
      </div>

      {error && (
        <div style={{ padding: '0 40px', marginTop: 16 }}>
          <div className="error-banner">{error}</div>
        </div>
      )}

      {/* Messages */}
      <div className="chat-messages" ref={messagesRef} aria-live="polite">
        {messages.length === 0 && !loading && (
          <div className="empty-state" style={{ margin: '0 auto', maxWidth: 520 }}>
            <div className="empty-state__icon">{Icons.spark}</div>
            <div className="empty-state__title">Ask anything about your meetings</div>
            <p className="empty-state__text">
              Try one of the suggested prompts below, or type your own question about any meeting.
            </p>
          </div>
        )}

        {messages.map((msg) => (
          <div
            key={msg.id}
            className={`chat-message chat-message--${msg.role}`}
          >
            <div className="chat-message__avatar" aria-hidden="true">
              {msg.role === 'assistant' ? 'AI' : 'You'}
            </div>
            <div className="chat-message__bubble">
              {msg.role === 'assistant' ? (
                <Markdown>{msg.content}</Markdown>
              ) : (
                <div className="chat-message__text">{msg.content}</div>
              )}

              {msg.role === 'assistant' && msg.citations && msg.citations.length > 0 && (
                <CitationList citations={msg.citations} />
              )}

              <div className="chat-message__meta">
                <span>{formatTime(msg.createdAt)}</span>
                {msg.role === 'assistant' && (
                  <div className="chat-message__actions">
                    <button
                      className="chat-message__action-btn"
                      onClick={() => copyMessage(msg)}
                      aria-label="Copy response"
                      title="Copy response"
                    >
                      {Icons.copy}
                    </button>
                    <button
                      className="chat-message__action-btn"
                      onClick={regenerateLast}
                      aria-label="Regenerate response"
                      title="Regenerate"
                    >
                      {Icons.refresh}
                    </button>
                  </div>
                )}
                {copiedId === msg.id && (
                  <span style={{ fontSize: 11, color: 'var(--success)' }}>Copied!</span>
                )}
              </div>
            </div>
          </div>
        ))}

        {loading && (
          <div className="chat-message chat-message--assistant">
            <div className="chat-message__avatar" aria-hidden="true">AI</div>
            <div className="chat-message__bubble">
              <div className="chat-typing" aria-label="AI is typing">
                <span /><span /><span />
              </div>
            </div>
          </div>
        )}
      </div>

      {/* Suggested prompts */}
      {messages.length === 0 && (
        <div className="chat-suggestions">
          {SUGGESTED_PROMPTS.map((p) => (
            <button
              key={p}
              className="chat-suggestion-chip"
              onClick={() => submit(p)}
              disabled={loading}
            >
              {p}
            </button>
          ))}
        </div>
      )}

      {/* Composer */}
      <div className="chat-composer">
        <div className="chat-composer__inner">
          <textarea
            ref={textareaRef}
            value={question}
            onChange={(e) => {
              setQuestion(e.target.value);
              autoResize(e);
            }}
            onKeyDown={handleKeyDown}
            placeholder="Ask a question about your meetings…"
            rows={1}
            aria-label="Chat message"
          />
          <div className="chat-composer__actions">
            <span className="chat-composer__hint">
              Enter to send · Shift+Enter for new line
            </span>
            <button
              className="chat-send-btn"
              onClick={() => submit()}
              disabled={!question.trim() || loading}
              aria-busy={loading || undefined}
              aria-label={loading ? 'Sending message' : 'Send message'}
            >
              {loading ? (
                <span className="spinner btn-spinner" aria-hidden="true" />
              ) : (
                Icons.send
              )}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}