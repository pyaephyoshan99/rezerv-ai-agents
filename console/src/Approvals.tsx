import { useRef, useState } from "react";

import { api, ApiError } from "./api";
import { ErrorNote, ExternalLink, Loading, PageHeader, RiskBadge, Scroll, StateBadge, Text } from "./components";
import { usd, when } from "./format";
import { ExternalIcon } from "./icons";
import type { Approval, Plan } from "./types";
import type { Polled } from "./usePolling";

export function Approvals({ poll, selectedId }: { poll: Polled<Approval[]>; selectedId?: string }) {
  const [notice, setNotice] = useState<string | null>(null);
  const header = (
    <PageHeader title="Approvals" subtitle="Review agent plans before tests and code begin." poll={poll} />
  );
  if (!poll.data) {
    return (
      <>
        {header}
        <Loading error={poll.error} />
      </>
    );
  }
  const queue = poll.data;
  const selected = queue.find((item) => item.run.id === selectedId) ?? queue[0];
  const gone = selectedId !== undefined && !queue.some((item) => item.run.id === selectedId);

  async function done(message: string) {
    setNotice(message);
    await poll.reload();
  }

  return (
    <>
      {header}
      <p className="notice" role="status">
        {notice}
      </p>
      <div className="approvals">
        <section className="queue panel" aria-labelledby="queue-title">
          <h2 id="queue-title">
            Review queue <span className="count-pill">{queue.length}</span>
          </h2>
          {queue.length === 0 ? (
            <p className="muted">No plans are waiting for approval.</p>
          ) : (
            <ul>
              {queue.map(({ run }) => (
                <li key={run.id}>
                  <a
                    className="queue-item"
                    href={`#/approvals/${run.id}`}
                    aria-current={run.id === selected?.run.id ? "true" : undefined}
                  >
                    <strong>{run.id}</strong>
                    <span className="queue-title">{run.title}</span>
                    <span className="repo">{run.repo}</span>
                    <StateBadge state={run.state} status={run.status} />
                  </a>
                </li>
              ))}
            </ul>
          )}
        </section>
        <section className="detail panel" aria-label="Plan">
          {gone && <p className="muted">{selectedId} is no longer waiting for approval.</p>}
          {selected ? (
            <ApprovalCard key={selected.run.id} item={selected} onDone={done} onRefused={() => poll.reload()} />
          ) : (
            <p className="muted">Nothing to review. New plans appear here when the Planner finishes.</p>
          )}
        </section>
      </div>
    </>
  );
}

type Mode = "idle" | "revise" | "cancel";

export function ApprovalCard({
  item,
  onDone,
  onRefused,
}: {
  item: Approval;
  onDone: (message: string) => void | Promise<void>;
  /** The server refused the decision (409), for example because a newer plan exists: reload the queue. */
  onRefused?: () => void | Promise<void>;
}) {
  const { run, plan } = item;
  // The queue refreshes while the card is open. If a revision replaces the plan, say so: the person may
  // have read the old one.
  const firstVersion = useRef(plan?.version);
  const changed = plan !== null && firstVersion.current !== undefined && plan.version !== firstVersion.current;
  const [mode, setMode] = useState<Mode>("idle");
  const [feedback, setFeedback] = useState("");
  const [saveRule, setSaveRule] = useState(false);
  const [rule, setRule] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [done, setDone] = useState<string | null>(null);

  async function act(action: () => Promise<{ run: { status: string }; rule_proposal_id: number | null }>) {
    setBusy(true);
    setError(null);
    try {
      const result = await action();
      const saved = result.rule_proposal_id ? ` Rule proposal #${result.rule_proposal_id} saved.` : "";
      const message = `Done: ${run.id} is now ${result.run.status}.${saved}`;
      setDone(message);
      setMode("idle");
      await onDone(message);
    } catch (e) {
      setError((e as Error).message);
      if (e instanceof ApiError && e.status === 409) await onRefused?.();
    } finally {
      setBusy(false);
    }
  }

  return (
    <article className="approval" aria-label={`Approval ${run.id}`}>
      <div className="tags">
        <span className="badge id">{run.id}</span>
        {plan && <span className="badge plain">Plan v{plan.version}</span>}
        <RiskBadge risk={run.risk} />
        {run.asana_url && (
          <span className="asana">
            <ExternalLink href={run.asana_url}>
              Open Asana task <ExternalIcon />
            </ExternalLink>
          </span>
        )}
      </div>
      <h2 className="plan-title">{run.title}</h2>
      <p className="meta small">
        {run.repo} · {run.task_type} · by {run.owner} · {usd(run.cost_usd)} so far · {when(run.updated_at)} ·{" "}
        <a href={`#/runs/${run.id}`}>Run details</a>
      </p>

      {changed && (
        <p className="stale" role="alert">
          This plan changed to v{plan.version} while you had it open. Read it again before you decide.
        </p>
      )}
      {plan ? <PlanSections plan={plan.plan} feedback={item.requested_changes} /> : <Text>No plan recorded yet.</Text>}

      {done && <p className="ok">{done}</p>}
      <ErrorNote error={error} />

      {mode === "idle" && !done && (
        <div className="decide">
          <button className="primary" disabled={busy || !plan} onClick={() => plan && act(() => api.approve(run.id, plan.version))}>
            Approve plan
          </button>
          <button disabled={busy || !plan} onClick={() => setMode("revise")}>
            Request changes
          </button>
          <button className="link danger" disabled={busy} onClick={() => setMode("cancel")}>
            Cancel run
          </button>
        </div>
      )}

      {mode === "revise" && (
        <form
          className="revise"
          onSubmit={(e) => {
            e.preventDefault();
            const ruleText = saveRule ? (rule.trim() || feedback.trim()) : null;
            if (plan) void act(() => api.revise(run.id, plan.version, feedback.trim(), ruleText));
          }}
        >
          <label>
            What should the Planner change?
            <textarea value={feedback} onChange={(e) => setFeedback(e.target.value)} rows={4} maxLength={4000} />
          </label>
          <label className="inline">
            <input type="checkbox" checked={saveRule} onChange={(e) => setSaveRule(e.target.checked)} /> Save
            as a team rule proposal (reviewed before it becomes a rule)
          </label>
          {saveRule && (
            <label>
              Rule text (leave empty to use the feedback)
              <textarea value={rule} onChange={(e) => setRule(e.target.value)} rows={2} maxLength={4000} />
            </label>
          )}
          <div className="decide">
            <button className="primary" type="submit" disabled={busy || !feedback.trim()}>
              Send to Planner
            </button>
            <button type="button" disabled={busy} onClick={() => setMode("idle")}>
              Back
            </button>
          </div>
        </form>
      )}

      {mode === "cancel" && (
        <div className="decide confirm">
          <span>Cancel {run.id}? It stops here and nothing is written.</span>
          <button className="danger solid" disabled={busy} onClick={() => act(() => api.stop(run.id))}>
            Yes, cancel the run
          </button>
          <button disabled={busy} onClick={() => setMode("idle")}>
            Back
          </button>
        </div>
      )}
    </article>
  );
}

/** The plan as the mockup lays it out; risks stay visible, the rest is one click away. */
function PlanSections({ plan, feedback }: { plan: Plan; feedback: string | null }) {
  const more = plan.root_cause !== null || plan.files.length > 0 || plan.similar_patterns.length > 0 || plan.out_of_scope.length > 0;
  return (
    <div className="plan-sections">
      {feedback && (
        <div className="feedback">
          <h3>Changes requested for this version</h3>
          <Text>{feedback}</Text>
        </div>
      )}
      <h3>Summary</h3>
      <Text>{plan.summary}</Text>

      <h3>Plan steps</h3>
      <ol className="steps">
        {plan.steps.map((step, i) => (
          <li key={step.id}>
            <span className="step-number" aria-hidden="true">
              {i + 1}
            </span>
            <span>
              {step.description}
              {step.files.length > 0 && <span className="files block">{step.files.join(", ")}</span>}
            </span>
          </li>
        ))}
      </ol>

      <div className="criteria">
        <h3>Acceptance criteria</h3>
        <ul>
          {plan.acceptance_criteria.map((ac) => (
            <li key={ac.id}>
              {ac.description} <span className="ac-id">{ac.id}</span>
            </li>
          ))}
        </ul>
      </div>

      {plan.risks.length > 0 && (
        <div className="risks">
          <h3>Risks</h3>
          <ul>
            {plan.risks.map((r, i) => (
              <li key={i}>{r}</li>
            ))}
          </ul>
        </div>
      )}

      {more && (
        <details className="more">
          <summary>More plan details</summary>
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
        </details>
      )}
    </div>
  );
}
