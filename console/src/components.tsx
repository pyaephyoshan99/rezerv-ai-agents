import type { ReactNode } from "react";

import { ago, safeHref, when } from "./format";
import { RefreshIcon } from "./icons";
import type { Plan, RunState } from "./types";
import { useNow } from "./usePolling";

const TONE: Partial<Record<RunState, string>> = {
  AWAITING_APPROVAL: "attention",
  NEEDS_HUMAN: "bad",
  FAILED: "bad",
  MANUAL_ONLY: "bad",
  DONE: "good",
  PR_OPEN: "good",
  CANCELLED: "muted",
};

export function StateBadge({ state, status }: { state: RunState; status: string }) {
  return (
    <span className={`badge ${TONE[state] ?? "active"}`} title={state}>
      {status}
    </span>
  );
}

export function ExternalLink({ href, children }: { href: string | null; children: ReactNode }) {
  const safe = safeHref(href);
  if (!safe) return <span>{children}</span>;
  return (
    <a href={safe} target="_blank" rel="noopener noreferrer">
      {children}
    </a>
  );
}

/** Untrusted text (task, plan, agent output) is only ever rendered as text, never as HTML. */
export function Text({ children }: { children: string }) {
  return <div className="text">{children}</div>;
}

export function ErrorNote({ error }: { error: string | null }) {
  return error ? (
    <p className="error" role="alert">
      {error}
    </p>
  ) : null;
}

export function PlanView({ plan }: { plan: Plan }) {
  return (
    <div className="plan">
      <h4>Summary</h4>
      <Text>{plan.summary}</Text>
      {plan.root_cause && (
        <>
          <h4>Root cause</h4>
          <Text>{plan.root_cause.statement}</Text>
          <ul>
            {plan.root_cause.evidence.map((e, i) => (
              <li key={i}>{e}</li>
            ))}
          </ul>
        </>
      )}
      <h4>Steps</h4>
      <ol>
        {plan.steps.map((step) => (
          <li key={step.id}>
            {step.description}
            {step.files.length > 0 && <span className="files"> ({step.files.join(", ")})</span>}
          </li>
        ))}
      </ol>
      <h4>Acceptance criteria</h4>
      <ul>
        {plan.acceptance_criteria.map((ac) => (
          <li key={ac.id}>
            <strong>{ac.id}</strong> {ac.description}
          </li>
        ))}
      </ul>
      {plan.files.length > 0 && (
        <>
          <h4>Files</h4>
          <Scroll>
          <table>
            <thead>
              <tr>
                <th>Path</th>
                <th>Change</th>
                <th>Risk</th>
              </tr>
            </thead>
            <tbody>
              {plan.files.map((f) => (
                <tr key={f.path}>
                  <td className="mono">{f.path}</td>
                  <td>{f.change}</td>
                  <td>{f.risk}</td>
                </tr>
              ))}
            </tbody>
          </table>
          </Scroll>
        </>
      )}
      {plan.similar_patterns.length > 0 && (
        <>
          <h4>Same pattern elsewhere</h4>
          <ul>
            {plan.similar_patterns.map((p) => (
              <li key={p.path}>
                <span className="mono">{p.path}</span>: {p.action} ({p.reason})
              </li>
            ))}
          </ul>
        </>
      )}
      {plan.risks.length > 0 && (
        <>
          <h4>Risks</h4>
          <ul>
            {plan.risks.map((r, i) => (
              <li key={i}>{r}</li>
            ))}
          </ul>
        </>
      )}
      {plan.out_of_scope.length > 0 && (
        <>
          <h4>Out of scope</h4>
          <ul>
            {plan.out_of_scope.map((o, i) => (
              <li key={i}>{o}</li>
            ))}
          </ul>
        </>
      )}
    </div>
  );
}

/** Wide tables scroll sideways inside this instead of pushing the page wider than the screen. */
export function Scroll({ children, label }: { children: ReactNode; label?: string }) {
  return (
    <div className="scroll" role={label ? "region" : undefined} aria-label={label} tabIndex={label ? 0 : undefined}>
      {children}
    </div>
  );
}

const RISK_TONE: Record<string, string> = { low: "good", medium: "attention", high: "bad" };

export function RiskBadge({ risk }: { risk: string | null }) {
  if (!risk) return <span className="badge muted">Risk not assessed</span>;
  const label = risk.charAt(0).toUpperCase() + risk.slice(1);
  return <span className={`badge ${RISK_TONE[risk.toLowerCase()] ?? "attention"}`}>{label} risk</span>;
}

interface Freshness {
  error: string | null;
  updatedAt: Date | null;
  reload: () => Promise<void>;
}

/** The top of every page: title, subtitle, Refresh, and how fresh the data is. */
export function PageHeader({ title, subtitle, poll }: { title: string; subtitle?: string; poll?: Freshness }) {
  const now = useNow();
  return (
    <header className="page-header">
      <div>
        <h1>{title}</h1>
        {subtitle && <p className="subtitle">{subtitle}</p>}
      </div>
      {poll && (
        <div className="freshness">
          <button className="refresh" onClick={() => void poll.reload()}>
            <RefreshIcon /> Refresh
          </button>
          <span className="muted small">Updated {ago(poll.updatedAt, now)}</span>
        </div>
      )}
      {poll?.error && poll.updatedAt && (
        <p className="stale" role="alert">
          Couldn’t refresh: {poll.error}. Showing data from {when(poll.updatedAt.toISOString())}.
        </p>
      )}
    </header>
  );
}

/** While the first load is in flight, or it failed. */
export function Loading({ error }: { error: string | null }) {
  return error ? <ErrorNote error={error} /> : <p className="muted">Loading…</p>;
}
