import { useCallback } from "react";

import { api } from "./api";
import { ExternalLink, Loading, PageHeader, PlanView, Scroll, StateBadge, Text } from "./components";
import { usd, when } from "./format";
import { usePolling } from "./usePolling";

export function RunDetail({ runId }: { runId: string }) {
  const load = useCallback(() => api.run(runId), [runId]);
  const poll = usePolling(load);
  const { data } = poll;
  const header = <PageHeader title={`Run ${runId}`} subtitle="Timeline, stages, plans and cost." poll={poll} />;
  if (!data) {
    return (
      <>
        {header}
        <Loading error={poll.error} />
      </>
    );
  }
  const { run, task } = data;
  const latestPlan = data.plans[data.plans.length - 1];

  return (
    <>
      {header}
      <section className="panel">
      <h2>
        {run.title} <StateBadge state={run.state} status={run.status} />
      </h2>
      <p className="meta">
        {run.state}: {run.reason}
      </p>
      <dl className="facts">
        <dt>Repo</dt>
        <dd>{run.repo}</dd>
        <dt>Type</dt>
        <dd>{run.task_type}</dd>
        <dt>Risk</dt>
        <dd>{run.risk ?? "not assessed yet"}</dd>
        <dt>Owner</dt>
        <dd>{run.owner}</dd>
        <dt>Branch</dt>
        <dd className="mono">{data.branch ?? "none yet"}</dd>
        <dt>Pull request</dt>
        <dd>{run.pr_number ? <ExternalLink href={run.pr_url}>#{run.pr_number}</ExternalLink> : "none"}</dd>
        <dt>Asana</dt>
        <dd>{run.asana_url ? <ExternalLink href={run.asana_url}>task</ExternalLink> : "none (CLI run)"}</dd>
        <dt>Cost</dt>
        <dd>{usd(run.cost_usd)}</dd>
      </dl>
      {run.state === "AWAITING_APPROVAL" && (
        <p className="attention">
          This plan is waiting for approval: <a href="#/approvals">open Approvals</a>.
        </p>
      )}

      <h3>Timeline</h3>
      <Scroll>
<table>
        <thead>
          <tr>
            <th>When</th>
            <th>From</th>
            <th>To</th>
            <th>By</th>
            <th>Reason</th>
          </tr>
        </thead>
        <tbody>
          {data.events.map((e, i) => (
            <tr key={i}>
              <td>{when(e.created_at)}</td>
              <td>{e.from_state ?? "(new)"}</td>
              <td>{e.to_state}</td>
              <td>{e.actor}</td>
              <td>{e.reason}</td>
            </tr>
          ))}
        </tbody>
      </table>
</Scroll>

      <h3>Cost per stage</h3>
      {Object.keys(data.cost_by_stage).length === 0 ? (
        <p className="muted">No model cost yet.</p>
      ) : (
        <Scroll>
<table>
          <tbody>
            {Object.entries(data.cost_by_stage).map(([stage, cost]) => (
              <tr key={stage}>
                <td>{stage}</td>
                <td className="num">{usd(cost)}</td>
              </tr>
            ))}
            <tr className="total">
              <td>Total</td>
              <td className="num">{usd(run.cost_usd)}</td>
            </tr>
          </tbody>
        </table>
</Scroll>
      )}

      <h3>Stages</h3>
      {data.stages.map((s, i) => (
        <details key={i} className={`stage ${s.status}`}>
          <summary>
            {s.stage}
            {s.attempt ? ` #${s.attempt}` : ""}: {s.status} · {usd(s.cost_usd)} · {s.turns} turns ·{" "}
            {when(s.started_at)}
            <span className="small block">{s.summary}</span>
          </summary>
          {s.output && <pre>{JSON.stringify(s.output, null, 2)}</pre>}
          {s.ground_truth && (
            <>
              <h4>Ground truth (run by the service)</h4>
              <pre>{JSON.stringify(s.ground_truth, null, 2)}</pre>
            </>
          )}
        </details>
      ))}

      {latestPlan && (
        <>
          <h3>
            Plan v{latestPlan.version}
            {latestPlan.approved_by && ` (approved by ${latestPlan.approved_by}, ${when(latestPlan.approved_at)})`}
          </h3>
          <PlanView plan={latestPlan.plan} />
          {data.plans
            .filter((p) => p.feedback)
            .map((p) => (
              <p key={p.version} className="muted">
                Feedback on v{p.version}: {p.feedback}
              </p>
            ))}
        </>
      )}

      <h3>Task</h3>
      <p className="meta">
        {task.task_type} · source {task.source}
      </p>
      <Text>{task.description}</Text>

      <h3>Model calls ({data.calls.length})</h3>
      {data.calls.length > 0 && (
        <Scroll>
<table>
          <thead>
            <tr>
              <th>When</th>
              <th>Stage</th>
              <th>Model</th>
              <th>Status</th>
              <th className="num">In</th>
              <th className="num">Out</th>
              <th className="num">Cost</th>
            </tr>
          </thead>
          <tbody>
            {data.calls.map((c, i) => (
              <tr key={i}>
                <td>{when(c.created_at)}</td>
                <td>{c.stage}</td>
                <td className="mono">{c.model}</td>
                <td>{c.status_code}</td>
                <td className="num">{c.input_tokens}</td>
                <td className="num">{c.output_tokens}</td>
                <td className="num">{usd(c.cost_usd)}</td>
              </tr>
            ))}
          </tbody>
        </table>
</Scroll>
      )}
    </section>
    </>
  );
}
