import { useEffect, useState } from "react";

import { api } from "./api";
import { Approvals } from "./Approvals";
import { KillSwitch } from "./KillSwitch";
import { Rules } from "./Rules";
import { RunDetail } from "./RunDetail";
import { Runs } from "./Runs";

export type Route = { page: "approvals" } | { page: "runs" } | { page: "run"; id: string } | { page: "rules" };

export function parseRoute(hash: string): Route {
  const path = hash.replace(/^#/, "");
  const run = /^\/runs\/(R-\d+)$/.exec(path);
  if (run?.[1]) return { page: "run", id: run[1] };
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
  const [actor, setActor] = useState<string>("");
  useEffect(() => {
    api.me().then(
      (me) => setActor(me.actor),
      () => setActor(""),
    );
  }, []);

  return (
    <>
      <header className="top">
        <h1>Rezerv Agent Console</h1>
        <nav>
          <a href="#/approvals" className={route.page === "approvals" ? "current" : ""}>
            Approvals
          </a>
          <a href="#/runs" className={route.page === "runs" || route.page === "run" ? "current" : ""}>
            Runs
          </a>
          <a href="#/rules" className={route.page === "rules" ? "current" : ""}>
            Rules
          </a>
        </nav>
        <KillSwitch />
        {actor && <span className="muted small">acting as {actor}</span>}
      </header>
      <main>
        {route.page === "approvals" && <Approvals />}
        {route.page === "runs" && <Runs />}
        {route.page === "run" && <RunDetail runId={route.id} />}
        {route.page === "rules" && <Rules />}
      </main>
    </>
  );
}
