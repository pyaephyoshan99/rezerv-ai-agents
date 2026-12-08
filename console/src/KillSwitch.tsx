import { useEffect, useState } from "react";

import { api } from "./api";
import { when } from "./format";
import type { KillSwitch as State } from "./types";

/** The global kill switch. Turning it on needs a second, explicit confirmation. */
export function KillSwitch() {
  const [state, setState] = useState<State | null>(null);
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    api.killSwitch().then(setState, (e: Error) => setError(e.message));
  }, []);

  async function change(on: boolean) {
    setBusy(true);
    setError(null);
    try {
      setState(await api.setKillSwitch(on));
      setConfirming(false);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  if (!state) return <div className="kill">{error ? `Kill switch: ${error}` : "Kill switch…"}</div>;
  return (
    <div className={`kill ${state.on ? "on" : ""}`}>
      {state.on ? (
        <>
          <strong>Kill switch ON</strong>: all model calls are refused
          {state.changed_by && (
            <span className="muted">
              {" "}
              (by {state.changed_by}, {when(state.changed_at)})
            </span>
          )}{" "}
          <button disabled={busy} onClick={() => change(false)}>
            Turn off
          </button>
        </>
      ) : confirming ? (
        <>
          Stop every model call now? Working runs move to Needs human.{" "}
          <button className="danger" disabled={busy} onClick={() => change(true)}>
            Yes, stop everything
          </button>{" "}
          <button disabled={busy} onClick={() => setConfirming(false)}>
            Cancel
          </button>
        </>
      ) : (
        <button className="danger" onClick={() => setConfirming(true)}>
          Kill switch
        </button>
      )}
      {error && <span className="error"> {error}</span>}
    </div>
  );
}
