import { useEffect, useState } from "react";

import { api } from "./api";
import { Approvals } from "./Approvals";
import { CheckCircleIcon, PlayIcon, SlidersIcon } from "./icons";
import { KillSwitch } from "./KillSwitch";
import { Rules } from "./Rules";
import { RunDetail } from "./RunDetail";
import { Runs } from "./Runs";
import type { Approval } from "./types";
import { type Polled, usePolling } from "./usePolling";

export type Route =
  | { page: "approvals"; id?: string }
  | { page: "runs" }
  | { page: "run"; id: string }
  | { page: "rules" };

const RUN_ID = "(R-\\d+)";

export function parseRoute(hash: string): Route {
  const path = hash.replace(/^#/, "");
  const run = new RegExp(`^/runs/${RUN_ID}$`).exec(path);
  if (run?.[1]) return { page: "run", id: run[1] };
  const approval = new RegExp(`^/approvals/${RUN_ID}$`).exec(path);
  if (approval?.[1]) return { page: "approvals", id: approval[1] };
  if (path === "/runs") return { page: "runs" };
  if (path === "/rules") return { page: "rules" };
  return { page: "approvals" };
}

function useRoute(): Route {
  const [route, setRoute] = useState(() => parseRoute(window.location.hash));
  useEffect(() => {
    const onChange = () => setRoute(parseRoute(window.location.hash));
    window.addEventListener("hashchange", onChange);
    return () => window.removeEventListener("hashchange", onChange);
  }, []);
  return route;
}

export function App() {
  const route = useRoute();
  const approvals = usePolling(api.approvals); // one poll for the sidebar count and the queue
  const [actor, setActor] = useState<string>("");
  useEffect(() => {
    api.me().then(
      (me) => setActor(me.actor),
      () => setActor(""),
    );
  }, []);

  return (
    <div className="shell">
      <a className="skip" href="#content">
        Skip to content
      </a>
      <Sidebar route={route} approvals={approvals} actor={actor} />
      <main id="content" tabIndex={-1}>
        {route.page === "approvals" && <Approvals poll={approvals} selectedId={route.id} />}
        {route.page === "runs" && <Runs />}
        {route.page === "run" && <RunDetail runId={route.id} />}
        {route.page === "rules" && <Rules />}
      </main>
    </div>
  );
}

export function Sidebar({ route, approvals, actor }: { route: Route; approvals: Polled<Approval[]>; actor: string }) {
  const count = approvals.data?.length ?? 0;
  const current = (page: Route["page"] | "run") => (route.page === page || (page === "runs" && route.page === "run") ? "page" : undefined);
  return (
    <aside className="sidebar">
      <div className="brand">
        <span className="logo" aria-hidden="true">
          R
        </span>
        <span>
          <strong>Rezerv</strong>
          <span className="block">Agent Console</span>
        </span>
      </div>
      <nav aria-label="Main">
        <a href="#/approvals" aria-current={current("approvals")}>
          <CheckCircleIcon /> Approvals
          {count > 0 && (
            <span className="count" aria-label={`${count} waiting`}>
              {count}
            </span>
          )}
        </a>
        <a href="#/runs" aria-current={current("runs")}>
          <PlayIcon /> Runs
        </a>
        <a href="#/rules" aria-current={current("rules")}>
          <SlidersIcon /> Rules
        </a>
      </nav>
      <div className="sidebar-foot">
        <p className="local" title={actor ? `Acting as ${actor}` : undefined}>
          <span className="dot" aria-hidden="true" /> Local console
          {actor && <span className="visually-hidden">, acting as {actor}</span>}
        </p>
        <KillSwitch />
      </div>
    </aside>
  );
}
