import { useState } from "react";

import { api } from "./api";
import { when } from "./format";
import { PowerIcon } from "./icons";
import type { KillSwitch as State } from "./types";
import { usePolling } from "./usePolling";

/** The global kill switch. Turning it on needs a second, explicit confirmation. Its state is refreshed every
 * 10 seconds, so a change made elsewhere (the CLI, another operator) shows up here. */
export function KillSwitch() {
  const polled = usePolling(api.killSwitch);
  const [changed, setChanged] = useState<{ state: State; at: Date } | null>(null);
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // whichever is newer: our own change, or the last poll (which may show a change made elsewhere)
  const state =
    changed && (!polled.updatedAt || changed.at >= polled.updatedAt) ? changed.state : polled.data;

  async function change(on: boolean) {
    setBusy(true);
    setError(null);
    try {
      setChanged({ state: await api.setKillSwitch(on), at: new Date() });
      setConfirming(false);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  const problem = error ?? polled.error;
  if (!state) return <div className="kill">{problem ? `Kill switch: ${problem}` : "Kill switch…"}</div>;
  return (
    <div className={`kill ${state.on ? "on" : ""}`}>
      {state.on ? (
        <>
          <p>
            <strong>Kill switch ON</strong>: all model calls are refused
            {state.changed_by && (
              <span className="small">
                {" "}
                (by {state.changed_by}, {when(state.changed_at)})
              </span>
            )}
          </p>
          <button disabled={busy} onClick={() => change(false)}>
            Turn off
          </button>
        </>
      ) : confirming ? (
        <>
          <p>Stop every model call now? Working runs move to Needs human.</p>
          <button className="danger solid" disabled={busy} onClick={() => change(true)}>
            Yes, stop everything
          </button>
          <button disabled={busy} onClick={() => setConfirming(false)}>
            Cancel
          </button>
        </>
      ) : (
        <button className="kill-button" onClick={() => setConfirming(true)}>
          <PowerIcon /> Kill switch
        </button>
      )}
      {problem && (
        <p className="error small" role="alert">
          {problem}
        </p>
      )}
    </div>
  );
}
