import type { ReactNode } from "react";

import { safeHref } from "./format";
import type { Plan, RunState } from "./types";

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
