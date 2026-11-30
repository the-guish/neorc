// neorc's root component: the whole application, with its left panel and its
// pages, on the manager's API at `api`.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useMemo, useState, type ReactNode } from "react";

import { createApi } from "./api";
import { ErrorBoundary } from "./components/ErrorBoundary";
import { Layout } from "./components/Layout";
import { NeorcContext, type Neorc } from "./context";
import { FlowPage } from "./pages/FlowPage";
import { FlowsPage } from "./pages/FlowsPage";
import { QueuePage } from "./pages/QueuePage";
import { QueuesPage } from "./pages/QueuesPage";
import { RunPage } from "./pages/RunPage";
import { RunsPage } from "./pages/RunsPage";
import { useLiveEvents } from "./queries";
import { NavContext, navOf, parseRoute, useNav, type Route } from "./router";
import "./tokens.css";
import "./neorc.css";

export interface NeorcAppProps {
  /** The route, what follows `#` in the hash. */
  route: string;
  navigate: (route: string, options?: { replace?: boolean }) => void;
  href: (route: string) => string;
  /** The address of neorc's API on this origin: `/neorc/`. */
  api: string;
  /** The person signed in, and the way to sign out, at the end of the panel. */
  account?: ReactNode;
}

/** The query client's defaults: the event poll says what to fetch again. */
function newQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: {
      queries: {
        // The event poll says when a run's data is to be refetched; the flow
        // queries, which no event covers, set a stale time of their own.
        staleTime: Infinity,
        refetchOnWindowFocus: false,
        retry: 1,
      },
    },
  });
}

/** The whole neorc application: its left panel of runs, flows and queues, and its pages. */
export function NeorcApp({ route, navigate, href, api, account }: NeorcAppProps) {
  const [client] = useState(newQueryClient);
  const neorc = useMemo<Neorc>(() => ({ api: createApi(api) }), [api]);
  const nav = useMemo(() => navOf({ href, navigate }), [href, navigate]);
  const shown = parseRoute(route);
  return (
    <div className="neorc-app">
      <NavContext.Provider value={nav}>
        <NeorcContext.Provider value={neorc}>
          <QueryClientProvider client={client}>
            <ErrorBoundary>
              <Live />
              <Layout route={shown} account={account}>
                <Page route={shown} />
              </Layout>
            </ErrorBoundary>
          </QueryClientProvider>
        </NeorcContext.Provider>
      </NavContext.Provider>
    </div>
  );
}

/** The event poll. */
function Live() {
  useLiveEvents();
  return null;
}

function Page({ route }: Readonly<{ route: Route }>) {
  const { href } = useNav();
  switch (route.name) {
    case "runs":
      return <RunsPage flow={route.flow} status={route.status} tags={route.tags} />;
    case "flows":
      return <FlowsPage />;
    // Keyed, so nothing typed or half-confirmed on one page carries to another.
    case "flow":
      return (
        <FlowPage
          key={`${route.flow}@${route.version ?? "latest"}`}
          flow={route.flow}
          version={route.version}
        />
      );
    case "run":
      return <RunPage key={route.id} id={route.id} view={route.view} />;
    case "queues":
      return <QueuesPage kind={route.kind} />;
    case "queue":
      return <QueuePage {...route} />;
    case "unknown":
      return (
        <p role="alert">
          Nothing at <code>{href(route)}</code>.{" "}
          <a href={href({ name: "runs" })}>Runs</a>
        </p>
      );
  }
}
