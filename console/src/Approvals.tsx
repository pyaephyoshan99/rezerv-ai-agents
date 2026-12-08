import { useState } from "react";

import { api } from "./api";
import { ErrorNote, ExternalLink, PlanView, StateBadge, Text } from "./components";
import { usd, when } from "./format";
import type { Approval } from "./types";
import { usePolling } from "./usePolling";

export function Approvals() {
  const { data, error, reload } = usePolling(api.approvals);
  if (!data) return error ? <ErrorNote error={error} /> : <p>Loading…</p>;
  return (
    <section>
      <h2>Waiting for approval ({data.length})</h2>
      <ErrorNote error={error} />
      {data.length === 0 && <p className="muted">No plans are waiting for approval.</p>}
      {data.map((item) => (
        <ApprovalCard key={item.run.id} item={item} onDone={reload} />
      ))}
    </section>
  );
}

type Mode = "idle" | "revise" | "cancel";

export function ApprovalCard({ item, onDone }: { item: Approval; onDone: () => void | Promise<void> }) {
  const { run, plan } = item;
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
      setDone(`Done: ${run.id} is now ${result.run.status}.${saved}`);
      setMode("idle");
      await onDone();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <article className="card" aria-label={`Approval ${run.id}`}>
      <header>
        <h3>
          <a href={`#/runs/${run.id}`}>{run.id}</a> {run.title}
        </h3>
        <StateBadge state={run.state} status={run.status} />
      </header>
      <p className="meta">
        {run.repo} · {run.task_type} · risk {run.risk ?? "?"} · by {run.owner} · {usd(run.cost_usd)} so far ·{" "}
        {when(run.updated_at)}
        {run.asana_url && (
          <>
            {" "}
            · <ExternalLink href={run.asana_url}>Asana task</ExternalLink>
          </>
        )}
      </p>
      {plan ? (
        <>
          <p className="meta">Plan version {plan.version}</p>
          <PlanView plan={plan.plan} />
        </>
      ) : (
        <Text>No plan recorded yet.</Text>
      )}

      {done && <p className="ok">{done}</p>}
      <ErrorNote error={error} />

      {mode === "idle" && !done && (
        <div className="actions">
          <button className="primary" disabled={busy || !plan} onClick={() => act(() => api.approve(run.id))}>
            Approve
          </button>
          <button disabled={busy} onClick={() => setMode("revise")}>
            Request changes
          </button>
          <button className="danger" disabled={busy} onClick={() => setMode("cancel")}>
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
            void act(() => api.revise(run.id, feedback.trim(), ruleText));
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
          <div className="actions">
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
        <div className="actions">
          Cancel {run.id}? It stops here and nothing is written.{" "}
          <button className="danger" disabled={busy} onClick={() => act(() => api.stop(run.id))}>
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
