// neorc's routes: what follows `#` in the hash, such as `#/runs/7`.
import { createContext, useCallback, useContext, useSyncExternalStore } from "react";

/** How a run's steps are shown: the outline, or the graph. */
export type RunView = "outline" | "graph";

export type Route =
  | {
      name: "runs";
      flow?: string | undefined;
      status?: string | undefined;
      /** The tags every run listed has: `tag`, once for each. */
      tags?: readonly string[] | undefined;
    }
  | { name: "flows" }
  | { name: "flow"; flow: string; version?: string | undefined }
  | { name: "run"; id: string; view?: RunView | undefined }
  | { name: "queues"; kind?: string | undefined }
  | {
      name: "queue";
      queue: string;
      /** A task status, or "all"; pending when left out. */
      status?: string | undefined;
      flow?: string | undefined;
      /** How far back: one of the queue page's windows; 24 hours when left out. */
      window?: string | undefined;
      /** The task opened beside the list. */
      task?: string | undefined;
    }
  | { name: "unknown"; route: string };

/** The route a hash names, `#` left out: `""`, `/runs/7?view=graph` and so on. */
export function parseRoute(route: string): Route {
  const [path = "", query = ""] = route.split("?", 2);
  const params = new URLSearchParams(query);
  const option: Option = (key) => params.get(key) ?? undefined;
  const parts = path.split("/").filter((part) => part !== "").map(safeDecode);
  // The hash is the reader's to type: a bad escape is not a route, not a crash.
  if (parts.includes(undefined) || parts.length > 2) return { name: "unknown", route };
  const [section = "runs", id] = parts as string[];
  const parsed =
    id === undefined
      ? sectionRoute(section, option, params.getAll("tag"))
      : itemRoute(section, id, option);
  return parsed ?? { name: "unknown", route };
}

type Option = (key: string) => string | undefined;

/** A list: `/runs`, `/flows` or `/queues`. */
function sectionRoute(
  section: string,
  option: Option,
  tags: readonly string[],
): Route | undefined {
  switch (section) {
    case "runs":
      return {
        name: "runs",
        flow: option("flow"),
        status: option("status"),
        tags: tags.length > 0 ? tags : undefined,
      };
    case "flows":
      return { name: "flows" };
    case "queues":
      return { name: "queues", kind: option("kind") };
    default:
      return undefined;
  }
}

/** One of a list: `/runs/7`, `/flows/f` or `/queues/q`. */
function itemRoute(section: string, id: string, option: Option): Route | undefined {
  switch (section) {
    case "queues":
      return {
        name: "queue",
        queue: id,
        status: option("status"),
        flow: option("flow"),
        window: option("window"),
        task: option("task"),
      };
    case "flows":
      return { name: "flow", flow: id, version: option("version") };
    case "runs": {
      const view = option("view");
      // Any other value is not a view: the page falls back to its own choice.
      return { name: "run", id, view: view === "outline" || view === "graph" ? view : undefined };
    }
    default:
      return undefined;
  }
}

function safeDecode(part: string): string | undefined {
  try {
    return decodeURIComponent(part);
  } catch {
    return undefined;
  }
}

/** The hash of `route`, `#` left out: `/runs/7?view=graph`, as `parseRoute` reads it. */
export function routeOf(route: Route): string {
  switch (route.name) {
    case "runs": {
      const params = new URLSearchParams();
      if (route.flow) params.set("flow", route.flow);
      if (route.status) params.set("status", route.status);
      for (const tag of route.tags ?? []) params.append("tag", tag);
      const query = params.toString();
      return query ? `/runs?${query}` : "/runs";
    }
    case "flows":
      return "/flows";
    case "flow": {
      const base = `/flows/${encodeURIComponent(route.flow)}`;
      return route.version
        ? `${base}?version=${encodeURIComponent(route.version)}`
        : base;
    }
    case "run": {
      const base = `/runs/${encodeURIComponent(route.id)}`;
      return route.view ? `${base}?view=${route.view}` : base;
    }
    case "queues":
      return route.kind
        ? `/queues?kind=${encodeURIComponent(route.kind)}`
        : "/queues";
    case "queue": {
      const params = new URLSearchParams();
      if (route.status) params.set("status", route.status);
      if (route.flow) params.set("flow", route.flow);
      if (route.window) params.set("window", route.window);
      if (route.task) params.set("task", route.task);
      const query = params.toString();
      const base = `/queues/${encodeURIComponent(route.queue)}`;
      return query ? `${base}?${query}` : base;
    }
    case "unknown":
      return route.route;
  }
}

/** How neorc's pages link and move. */
export interface Nav {
  /** The `href` of a route, for a plain link. */
  href: (route: Route) => string;
  /** Go to a route; `replace` takes the place of the page shown in the history. */
  navigate: (route: Route, options?: { replace?: boolean }) => void;
}

/** The `href` of a hash route. */
export function hrefOf(route: string): string {
  return `#${route}`;
}

/** Go to a hash route; `replace` takes the place of the page shown in the history. */
export function navigateTo(route: string, options?: { replace?: boolean }): void {
  if (options?.replace) {
    history.replaceState(history.state, "", hrefOf(route));
    dispatchEvent(new HashChangeEvent("hashchange"));
  } else {
    location.hash = hrefOf(route);
  }
}

/** The hash routes' `href` and `navigate`, as neorc's `Nav`. */
export function navOf(shell: {
  href: (route: string) => string;
  navigate: (route: string, options?: { replace?: boolean }) => void;
}): Nav {
  return {
    href: (route) => shell.href(routeOf(route)),
    navigate: (route, options) => shell.navigate(routeOf(route), options),
  };
}

/** The routes on the window's hash. */
export const HASH_NAV: Nav = navOf({ href: hrefOf, navigate: navigateTo });

export const NavContext = createContext<Nav>(HASH_NAV);

function subscribeToHash(listener: () => void): () => void {
  addEventListener("hashchange", listener);
  return () => removeEventListener("hashchange", listener);
}

/** The route of the window's hash, `#` left out, kept up to date. */
export function useHashRoute(): string {
  const read = useCallback(() => location.hash.replace(/^#/, ""), []);
  return useSyncExternalStore(subscribeToHash, read, read);
}

export function useNav(): Nav {
  return useContext(NavContext);
}
