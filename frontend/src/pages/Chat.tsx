
import { useEffect, useRef, useState } from "react";
import {
  ArrowUp,
  Bot,
  Check,
  Copy,
  MessageSquare,
  Plus,
  RefreshCw,
  Sparkles,
  UserRound,
  X,
} from "lucide-react";

import { chatApi, meetingsApi, speakersApi } from "../api";
import { CitationList } from "../components/CitationList";
import { Markdown } from "../components/Markdown";
import type {
  ChatCitation,
  ChatResponse,
  Meeting,
  SpeakerListEntry,
} from "../types";

const SUGGESTED_PROMPTS = [
  {
    title: "Meeting summary",
    description: "Give me the key takeaways from my meetings.",
    prompt: "Summarize the meeting and highlight the key takeaways.",
  },
  {
    title: "Action items",
    description: "What needs to happen next?",
    prompt: "What action items were assigned and who owns them?",
  },
  {
    title: "Important decisions",
    description: "Find the decisions made during discussions.",
    prompt: "What important decisions were made during the meeting?",
  },
  {
    title: "Deadlines",
    description: "Find dates, commitments and deliverables.",
    prompt: "What deadlines and deliverables were discussed?",
  },
];

interface Message {
  id: string;
  role: "user" | "assistant";
  content: string;
  citations?: ChatCitation[];
  createdAt: Date;
}

function formatTime(date: Date): string {
  return date.toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
  });
}

export function Chat() {
  const [question, setQuestion] = useState("");
  const [meetingId, setMeetingId] = useState("");
  const [meetings, setMeetings] = useState<Meeting[]>([]);
  const [messages, setMessages] = useState<Message[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [copiedId, setCopiedId] = useState<string | null>(null);
  const [speakers, setSpeakers] = useState<SpeakerListEntry[]>([]);
  const [selectedSpeaker, setSelectedSpeaker] = useState("");

  const messagesRef = useRef<HTMLDivElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const sendInFlight = useRef(false);

  useEffect(() => {
    let cancelled = false;

    meetingsApi
      .list({ limit: 100 })
      .then((response) => {
        if (!cancelled) setMeetings(response.items);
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
      setSelectedSpeaker("");
      return;
    }

    let cancelled = false;

    speakersApi
      .list(meetingId)
      .then((response) => {
        if (!cancelled) setSpeakers(response.items);
      })
      .catch(() => {
        if (!cancelled) setSpeakers([]);
      });

    return () => {
      cancelled = true;
    };
  }, [meetingId]);

  useEffect(() => {
    if (messagesRef.current) {
      messagesRef.current.scrollTop = messagesRef.current.scrollHeight;
    }
  }, [messages, loading]);

  async function submit(value?: string) {
    const text = (value ?? question).trim();

    if (!text || loading || sendInFlight.current) return;

    sendInFlight.current = true;
    setError(null);
    setQuestion("");

    if (textareaRef.current) {
      textareaRef.current.style.height = "auto";
    }

    const userMessage: Message = {
      id: `user-${Date.now()}`,
      role: "user",
      content: text,
      createdAt: new Date(),
    };

    setMessages((current) => [...current, userMessage]);
    setLoading(true);

    try {
      const history = messages.slice(-8).map((message) => ({
        role: message.role,
        content: message.content,
      }));

      const payload = {
        question: text,
        ...(meetingId ? { meeting_id: meetingId } : {}),
        ...(selectedSpeaker ? { speaker_label: selectedSpeaker } : {}),
        ...(history.length ? { history } : {}),
      };

      const response: ChatResponse = await chatApi.ask(payload);

      const assistantMessage: Message = {
        id: `assistant-${Date.now()}`,
        role: "assistant",
        content: response.answer,
        citations: response.citations,
        createdAt: new Date(),
      };

      setMessages((current) => [...current, assistantMessage]);
    } catch (e: any) {
      const status = e?.response?.status;
      const code = e?.response?.data?.error?.code;

      if (status === 503 && code === "OLLAMA_UNAVAILABLE") {
        setError(
          e?.response?.data?.error?.message ??
            "The AI service is currently unavailable. Please try again later.",
        );
      } else if (status === 400) {
        setError("Please enter a non-empty question.");
      } else {
        setError(e?.message ?? "The message could not be sent.");
      }
    } finally {
      setLoading(false);
      sendInFlight.current = false;
    }
  }

  async function copyMessage(message: Message) {
    try {
      await navigator.clipboard.writeText(message.content);
      setCopiedId(message.id);
      window.setTimeout(() => setCopiedId(null), 2000);
    } catch {
      setError("Could not access the clipboard.");
    }
  }

  function regenerateLast() {
    const lastUserMessage = [...messages]
      .reverse()
      .find((message) => message.role === "user");

    if (lastUserMessage) submit(lastUserMessage.content);
  }

  function handleKeyDown(e: React.KeyboardEvent<HTMLTextAreaElement>) {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      submit();
    }
  }

  function autoResize(e: React.ChangeEvent<HTMLTextAreaElement>) {
    e.target.style.height = "auto";
    e.target.style.height = `${Math.min(e.target.scrollHeight, 180)}px`;
  }

  function startNewConversation() {
    if (loading) return;
    setMessages([]);
    setError(null);
    setQuestion("");
  }

  const selectedMeeting = meetings.find((meeting) => meeting.id === meetingId);

  return (
    <div className="innaika-chat-page">
      <header className="innaika-chat-header">
        <div className="innaika-chat-heading">
          <div className="innaika-chat-heading__icon">
            <Sparkles size={19} />
          </div>

          <div>
            <div className="innaika-eyebrow">
              MEETING INTELLIGENCE
            </div>
            <h1>Ask Innaika</h1>
            <p>
              Your conversations hold the answers. Let's find them.
            </p>
          </div>
        </div>

        <button
          className="innaika-secondary-button"
          onClick={startNewConversation}
          disabled={loading || messages.length === 0}
        >
          <Plus size={16} />
          New conversation
        </button>
      </header>

      <div className="innaika-chat-filters">
        <label>
          <span>Meeting context</span>
          <select
            value={meetingId}
            onChange={(e) => {
              setMeetingId(e.target.value);
              setMessages([]);
              setError(null);
            }}
          >
            <option value="">All meetings</option>
            {meetings.map((meeting) => (
              <option key={meeting.id} value={meeting.id}>
                {meeting.title}
              </option>
            ))}
          </select>
        </label>

        {meetingId && speakers.length > 0 && (
          <label>
            <span>Speaker</span>
            <select
              value={selectedSpeaker}
              onChange={(e) => {
                setSelectedSpeaker(e.target.value);
                setMessages([]);
                setError(null);
              }}
            >
              <option value="">All speakers</option>
              {speakers.map((speaker) => (
                <option
                  key={speaker.speaker_label}
                  value={speaker.speaker_label}
                >
                  {speaker.participant_name ?? speaker.speaker_label}
                </option>
              ))}
            </select>
          </label>
        )}

        <div className="innaika-chat-context">
          <span className="innaika-chat-context__dot" />
          {selectedMeeting ? selectedMeeting.title : "Searching all meetings"}
        </div>
      </div>

      {error && (
        <div className="innaika-inline-error" role="alert">
          <span>{error}</span>
          <button onClick={() => setError(null)} aria-label="Dismiss error">
            <X size={15} />
          </button>
        </div>
      )}

      <section className="innaika-chat-workspace">
        <div
          className="innaika-chat-messages"
          ref={messagesRef}
          aria-live="polite"
        >
          {messages.length === 0 && !loading && (
            <div className="innaika-chat-welcome">
              <div className="innaika-chat-welcome__symbol">
                <Sparkles size={25} />
              </div>

              <span className="innaika-eyebrow">YOUR MEETING ASSISTANT</span>

              <h2>
                Good conversations.
                <br />
                <span>Better answers.</span>
              </h2>

              <p>
                Ask about decisions, people, deadlines or anything discussed
                in your meetings. Innaika will search the available meeting
                context and show supporting citations.
              </p>

              <div className="innaika-prompt-grid">
                {SUGGESTED_PROMPTS.map((item) => (
                  <button
                    key={item.title}
                    className="innaika-prompt-card"
                    onClick={() => submit(item.prompt)}
                    disabled={loading}
                  >
                    <span className="innaika-prompt-card__title">
                      {item.title}
                    </span>
                    <span className="innaika-prompt-card__description">
                      {item.description}
                    </span>
                    <ArrowUp className="innaika-prompt-card__arrow" size={15} />
                  </button>
                ))}
              </div>
            </div>
          )}

          {messages.map((message) => (
            <article
              key={message.id}
              className={`innaika-chat-message innaika-chat-message--${message.role}`}
            >
              <div className="innaika-chat-message__avatar">
                {message.role === "assistant" ? (
                  <Sparkles size={16} />
                ) : (
                  <UserRound size={16} />
                )}
              </div>

              <div className="innaika-chat-message__body">
                <div className="innaika-chat-message__topline">
                  <strong>
                    {message.role === "assistant" ? "Innaika" : "You"}
                  </strong>
                  <span>{formatTime(message.createdAt)}</span>
                </div>

                <div className="innaika-chat-message__content">
                  {message.role === "assistant" ? (
                    <Markdown>{message.content}</Markdown>
                  ) : (
                    <p>{message.content}</p>
                  )}
                </div>

                {message.role === "assistant" &&
                  message.citations &&
                  message.citations.length > 0 && (
                    <div className="innaika-chat-citations">
                      <CitationList citations={message.citations} />
                    </div>
                  )}

                {message.role === "assistant" && (
                  <div className="innaika-chat-message__actions">
                    <button
                      onClick={() => copyMessage(message)}
                      title="Copy answer"
                      aria-label="Copy answer"
                    >
                      {copiedId === message.id ? (
                        <Check size={14} />
                      ) : (
                        <Copy size={14} />
                      )}
                      {copiedId === message.id ? "Copied" : "Copy"}
                    </button>

                    <button
                      onClick={regenerateLast}
                      title="Regenerate answer"
                      aria-label="Regenerate answer"
                      disabled={loading}
                    >
                      <RefreshCw size={13} />
                      Regenerate
                    </button>
                  </div>
                )}
              </div>
            </article>
          ))}

          {loading && (
            <div className="innaika-chat-message innaika-chat-message--assistant">
              <div className="innaika-chat-message__avatar">
                <Sparkles size={16} />
              </div>
              <div className="innaika-chat-message__body">
                <div className="innaika-chat-message__topline">
                  <strong>Innaika</strong>
                  <span>Thinking</span>
                </div>
                <div className="innaika-thinking">
                  <span />
                  <span />
                  <span />
                </div>
              </div>
            </div>
          )}
        </div>

        <div className="innaika-chat-composer-wrap">
          <div className="innaika-chat-composer">
            <textarea
              ref={textareaRef}
              value={question}
              onChange={(e) => {
                setQuestion(e.target.value);
                autoResize(e);
              }}
              onKeyDown={handleKeyDown}
              placeholder="Ask anything about your meetings..."
              rows={1}
              aria-label="Ask Innaika a question"
            />

            <div className="innaika-chat-composer__bottom">
              <span>
                <MessageSquare size={13} />
                Enter to send · Shift + Enter for a new line
              </span>

              <button
                className="innaika-chat-send"
                onClick={() => submit()}
                disabled={!question.trim() || loading}
                aria-label="Send message"
              >
                <ArrowUp size={18} />
              </button>
            </div>
          </div>

          <p className="innaika-chat-disclaimer">
            Answers are generated from your meeting context. Verify important
            details against the cited sources.
          </p>
        </div>
      </section>
    </div>
  );
}
