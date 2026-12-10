
import { useEffect, useState } from "react";
import {
  AlertTriangle,
  ArrowRight,
  CheckCircle2,
  FileText,
  Info,
  RefreshCw,
  Sparkles,
  Target,
  Lightbulb,
  ListChecks,
} from "lucide-react";
import { summaryApi } from "../api";
import type { SummaryResponse } from "../types";

interface Props {
  meetingId: string;
  initial: SummaryResponse | null;
  loadStatus: "ok" | "not_found" | "not_ready" | "unavailable" | "error";
  loadError?: string;
  onRefresh: () => void;
}

function SummarySection({
  title,
  icon,
  items,
  variant,
}: {
  title: string;
  icon: React.ReactNode;
  items: string[] | null | undefined;
  variant: string;
}) {
  if (!items || items.length === 0) return null;

  return (
    <section className="innaika-summary-section">
      <header className="innaika-summary-section__header">
        <span className={`innaika-summary-section__icon ${variant}`}>
          {icon}
        </span>
        <h3>{title}</h3>
        <span className="innaika-summary-section__count">
          {items.length}
        </span>
      </header>

      <ul className="innaika-summary-section__list">
        {items.map((item, index) => (
          <li key={`${title}-${index}`}>{item}</li>
        ))}
      </ul>
    </section>
  );
}

function EmptyState({
  icon,
  title,
  description,
  actionLabel,
  onAction,
  busy,
}: {
  icon: React.ReactNode;
  title: string;
  description: string;
  actionLabel: string;
  onAction: () => void;
  busy: boolean;
}) {
  return (
    <div className="innaika-summary-empty">
      <span className="innaika-summary-empty__icon">{icon}</span>
      <h3>{title}</h3>
      <p>{description}</p>
      <button
        className="innaika-button innaika-button--primary"
        onClick={onAction}
        disabled={busy}
      >
        {busy ? (
          <RefreshCw size={15} className="innaika-spin" />
        ) : (
          <Sparkles size={15} />
        )}
        {busy ? "Working…" : actionLabel}
      </button>
    </div>
  );
}

export function SummaryPanel({
  meetingId,
  initial,
  loadStatus,
  loadError,
  onRefresh,
}: Props) {
  const [summary, setSummary] = useState<SummaryResponse | null>(initial);
  const [regenLoading, setRegenLoading] = useState(false);
  const [regenError, setRegenError] = useState<string | null>(null);

  useEffect(() => {
    if (initial) setSummary(initial);
  }, [initial]);

  async function regenerate() {
    setRegenLoading(true);
    setRegenError(null);

    try {
      const fresh = await summaryApi.regenerate(meetingId);
      setSummary(fresh);
      onRefresh();
    } catch (error: any) {
      setRegenError(error?.message ?? "Failed to regenerate summary");
    } finally {
      setRegenLoading(false);
    }
  }

  if (loadStatus === "not_ready") {
    return (
      <EmptyState
        icon={<FileText size={22} />}
        title="Summary is not ready"
        description="The meeting is still being processed. Your summary will appear here when processing is complete."
        actionLabel="Check again"
        onAction={onRefresh}
        busy={false}
      />
    );
  }

  if (loadStatus === "unavailable") {
    return (
      <div className="innaika-summary-state">
        <div className="innaika-inline-alert">
          <AlertTriangle size={17} />
          <span>
            <strong>AI service unavailable.</strong> The language model
            service could not be reached. Try again later.
          </span>
        </div>

        <button
          className="innaika-button innaika-button--secondary"
          onClick={regenerate}
          disabled={regenLoading}
        >
          <RefreshCw size={15} />
          {regenLoading ? "Retrying…" : "Retry"}
        </button>

        {regenError && <p className="error-banner">{regenError}</p>}
      </div>
    );
  }

  if (loadStatus === "error") {
    return (
      <div className="innaika-summary-state">
        <div className="innaika-inline-alert">
          <AlertTriangle size={17} />
          <span>{loadError ?? "Failed to load the summary."}</span>
        </div>

        <button
          className="innaika-button innaika-button--secondary"
          onClick={onRefresh}
        >
          <RefreshCw size={15} />
          Retry
        </button>
      </div>
    );
  }

  if (loadStatus === "not_found" || !summary) {
    return (
      <EmptyState
        icon={<Sparkles size={22} />}
        title="No summary yet"
        description="The AI summary is generated after meeting processing. You can also trigger generation manually."
        actionLabel="Generate summary"
        onAction={regenerate}
        busy={regenLoading}
      />
    );
  }

  return (
    <div className="innaika-summary">
      {summary.needs_manual_review && (
        <div className="innaika-inline-alert innaika-inline-alert--warning">
          <Info size={17} />
          <span>
            <strong>Manual review recommended.</strong> The AI output could
            not be parsed cleanly, so some sections may be incomplete.
          </span>
        </div>
      )}

      {summary.executive_summary && (
        <section className="innaika-summary-overview">
          <div className="innaika-summary-overview__heading">
            <span className="innaika-summary-overview__icon">
              <Sparkles size={17} />
            </span>
            <div>
              <span>AI GENERATED</span>
              <h3>Executive summary</h3>
            </div>
          </div>

          <p>{summary.executive_summary}</p>
        </section>
      )}

      <div className="innaika-summary-grid">
        <SummarySection
          title="Key points"
          icon={<Lightbulb size={16} />}
          items={summary.key_points}
          variant="blue"
        />

        <SummarySection
          title="Decisions"
          icon={<CheckCircle2 size={16} />}
          items={summary.decisions}
          variant="green"
        />

        <SummarySection
          title="Risks"
          icon={<AlertTriangle size={16} />}
          items={summary.risks}
          variant="amber"
        />

        <SummarySection
          title="Next steps"
          icon={<ListChecks size={16} />}
          items={summary.next_steps}
          variant="purple"
        />
      </div>

      <footer className="innaika-summary-footer">
        <div className="innaika-summary-footer__metadata">
          <span>Generated by {summary.model ?? "AI model"}</span>
          {summary.generated_at && (
            <span>
              {new Date(summary.generated_at).toLocaleString()}
            </span>
          )}
        </div>

        <button
          className="innaika-button innaika-button--secondary"
          onClick={regenerate}
          disabled={regenLoading}
          aria-busy={regenLoading || undefined}
        >
          <RefreshCw
            size={14}
            className={regenLoading ? "innaika-spin" : ""}
          />
          {regenLoading ? "Regenerating…" : "Regenerate"}
          <ArrowRight size={14} />
        </button>
      </footer>

      {regenError && (
        <p className="error-banner" style={{ marginTop: 12 }}>
          {regenError}
        </p>
      )}
    </div>
  );
}
