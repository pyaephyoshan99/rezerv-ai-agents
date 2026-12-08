import { useState } from "react";

import { api } from "./api";
import { ErrorNote, ExternalLink, Loading, PageHeader, Text } from "./components";
import { when } from "./format";
import type { RuleProposal, RuleStatus } from "./types";
import { usePolling } from "./usePolling";

const LABEL: Record<RuleStatus, string> = {
  proposed: "Drafting",
  drafted: "Ready for review",
  duplicate: "Possible duplicate",
  not_a_rule: "Not a rule",
  draft_failed: "Drafting failed",
  approved: "Approved: opening PR",
  pr_open: "Rules PR open",
  pr_failed: "PR failed",
  merged: "Merged",
  closed: "PR closed",
  rejected: "Rejected",
};

const TONE: Record<RuleStatus, string> = {
  proposed: "active",
  drafted: "attention",
  duplicate: "attention",
  not_a_rule: "muted",
  draft_failed: "bad",
  approved: "active",
  pr_open: "good",
  pr_failed: "bad",
  merged: "good",
  closed: "muted",
  rejected: "muted",
};

const SOURCE: Record<RuleProposal["source"], string> = {
  remember: "/remember",
  console: "Console “save as rule”",
  agent_fix: "/agent fix",
};

const OPEN: RuleStatus[] = ["proposed", "drafted", "duplicate", "not_a_rule", "draft_failed", "approved", "pr_failed"];
const REJECTABLE: RuleStatus[] = OPEN;

export function Rules() {
  const poll = usePolling(api.rules);
  const { data, reload } = poll;
  const [showAll, setShowAll] = useState(false);
  const header = (
    <PageHeader
      title="Rules"
      subtitle="Corrections people asked the agents to remember. Approving one opens a PR adding it to the repo’s .agents/rules; a human merges that PR."
      poll={poll}
    />
  );
  if (!data) {
    return (
      <>
        {header}
        <Loading error={poll.error} />
      </>
    );
  }
  const shown = showAll ? data : data.filter((r) => OPEN.includes(r.status));
  return (
    <>
      {header}
      <section>
      <h2>Rule proposals ({shown.length})</h2>
      <label className="inline">
        <input type="checkbox" checked={showAll} onChange={(e) => setShowAll(e.target.checked)} /> Show decided
        and merged proposals too
      </label>
      {shown.length === 0 && <p className="muted">No rule proposals need attention.</p>}
      {shown.map((rule) => (
        <RuleCard key={rule.id} rule={rule} onDone={reload} />
      ))}
    </section>
    </>
  );
}

export function RuleCard({ rule, onDone }: { rule: RuleProposal; onDone: () => void | Promise<void> }) {
  const [rejecting, setRejecting] = useState(false);
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [done, setDone] = useState<string | null>(null);

  async function act(action: () => Promise<RuleProposal>) {
    setBusy(true);
    setError(null);
    try {
      const result = await action();
      setDone(`Done: rule proposal #${result.id} is now ${LABEL[result.status].toLowerCase()}.`);
      setRejecting(false);
      await onDone();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  const draft = rule.draft;
  return (
    <article className="card" aria-label={`Rule proposal ${rule.id}`}>
      <header>
        <h3>
          #{rule.id} {draft?.is_rule ? draft.title : "Rule proposal"}
        </h3>
        <span className={`badge ${TONE[rule.status]}`} title={rule.status}>
          {LABEL[rule.status]}
        </span>
      </header>
      <p className="meta">
        {rule.repo} · from {SOURCE[rule.source]} by {rule.proposed_by}
        {rule.source_run_id && (
          <>
            {" "}
            on <a href={`#/runs/${rule.source_run_id}`}>{rule.source_run_id}</a>
          </>
        )}{" "}
        · {when(rule.created_at)}
        {draft?.is_rule && <> · area {draft.area}</>}
      </p>

      <h4>What they asked</h4>
      <Text>{rule.text}</Text>

      {draft && !draft.is_rule && (
        <p className="meta">
          The Rule Drafter thinks this is a one-off fix, not a lasting rule: <Text>{draft.reason}</Text>
        </p>
      )}
      {draft?.duplicate_of && (
        <p className="warn" role="note">
          Possible duplicate of the existing rule “{draft.duplicate_of}”. Compare before approving.
        </p>
      )}
      {rule.rule_markdown && (
        <>
          <h4>Rule to add to .agents/rules/{draft?.area ?? "general"}.md</h4>
          <pre>{rule.rule_markdown}</pre>
          {draft?.reason && <p className="meta">Drafter’s note: {draft.reason}</p>}
        </>
      )}
      {rule.last_error && <p className="error">Last error: {rule.last_error}</p>}
      {rule.eval_result && (
        <>
          <h4>Eval result</h4>
          <pre>{JSON.stringify(rule.eval_result, null, 2)}</pre>
        </>
      )}
      {rule.decided_by && (
        <p className="meta">
          Decided by {rule.decided_by} {when(rule.decided_at)}
          {rule.decision_note && <>: {rule.decision_note}</>}
        </p>
      )}
      {(rule.pr_url || rule.pr_branch) && (
        <p className="meta">
          {rule.pr_url ? (
            <ExternalLink href={rule.pr_url}>Rules PR #{rule.pr_number}</ExternalLink>
          ) : (
            <>Local branch {rule.pr_branch} (no PR for local repos)</>
          )}
        </p>
      )}

      {done && <p className="ok">{done}</p>}
      <ErrorNote error={error} />

      {!done && !rejecting && (rule.can_approve || REJECTABLE.includes(rule.status)) && (
        <div className="actions">
          {(rule.status === "drafted" || rule.status === "duplicate") && (
            <button
              className="primary"
              disabled={busy || !rule.can_approve}
              title={rule.approve_blocked ?? undefined}
              onClick={() => act(() => api.approveRule(rule.id))}
            >
              Approve and open PR
            </button>
          )}
          {REJECTABLE.includes(rule.status) && (
            <button disabled={busy} onClick={() => setRejecting(true)}>
              Reject
            </button>
          )}
          {rule.approve_blocked && <span className="muted small">{rule.approve_blocked}</span>}
        </div>
      )}

      {rejecting && (
        <form
          className="revise"
          onSubmit={(e) => {
            e.preventDefault();
            void act(() => api.rejectRule(rule.id, note.trim()));
          }}
        >
          <label>
            Why not? (optional)
            <textarea value={note} onChange={(e) => setNote(e.target.value)} rows={2} maxLength={4000} />
          </label>
          <div className="actions">
            <button className="danger" type="submit" disabled={busy}>
              Reject proposal
            </button>
            <button type="button" disabled={busy} onClick={() => setRejecting(false)}>
              Back
            </button>
          </div>
        </form>
      )}
    </article>
  );
}
