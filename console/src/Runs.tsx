import { api } from "./api";
import { ErrorNote, StateBadge } from "./components";
import { usd, when } from "./format";
import { usePolling } from "./usePolling";

export function Runs() {
  const { data, error } = usePolling(api.runs);
  if (!data) return error ? <ErrorNote error={error} /> : <p>Loading…</p>;
  return (
    <section>
      <h2>Runs</h2>
      <ErrorNote error={error} />
      {data.length === 0 ? (
        <p className="muted">No runs yet.</p>
      ) : (
        <table className="runs">
          <thead>
            <tr>
              <th>Run</th>
              <th>Task</th>
              <th>Stage</th>
              <th>Owner</th>
              <th className="num">Cost</th>
              <th>Updated</th>
            </tr>
          </thead>
          <tbody>
            {data.map((run) => (
              <tr key={run.id}>
                <td>
                  <a href={`#/runs/${run.id}`}>{run.id}</a>
                </td>
                <td>
                  {run.title}
                  <div className="muted small">{run.repo}</div>
                </td>
                <td>
                  <StateBadge state={run.state} status={run.status} />
                  <div className="muted small">{run.state}</div>
                </td>
                <td>
                  {run.owner.startsWith("eval:") && (
                    <span className="badge muted" title="Started by an eval run (rezerv-agents eval)">
                      eval
                    </span>
                  )}{" "}
                  {run.owner}
                </td>
                <td className="num">{usd(run.cost_usd)}</td>
                <td>{when(run.updated_at)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}
