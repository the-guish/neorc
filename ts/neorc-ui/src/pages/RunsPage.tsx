import { useState } from "react";

import { RUN_STATUSES, tagsOf, type Run, type RunStatus } from "../api";
import { Failed, Loading } from "../components/Layout";
import { StatusBadge } from "../components/StatusBadge";
import { Tags } from "../components/Tags";
import { formatDuration, formatTime, shortId } from "../format";
import { useFlows, useRuns } from "../queries";
import { useNav } from "../router";

function asStatus(value: string | undefined): RunStatus | undefined {
  return RUN_STATUSES.find((status) => status === value);
}

/** Runs newest first, a page at a time, filtered by flow, status and tags. */
export function RunsPage({
  flow,
  status,
  tags,
}: {
  flow?: string | undefined;
  status?: string | undefined;
  tags?: readonly string[] | undefined;
}) {
  const { href, navigate } = useNav();
  const filters = { flow, status: asStatus(status), tags };
  const flows = useFlows();
  const runs = useRuns(filters);
  const [tagProblem, setTagProblem] = useState<string | null>(null);
  const tagged = (tags ?? []).join(" ");
  // The Tag field is one element for as long as the page is shown: it keeps
  // its focus and what a person types while the listing changes under it.
  const [typed, setTyped] = useState(tagged);
  const [shownFor, setShownFor] = useState(tagged);
  // The tags this field last listed by, until the address has them.
  const [awaiting, setAwaiting] = useState<string | null>(null);
  if (shownFor !== tagged) {
    // The address changed, by a link or the back button: the field shows its
    // tags. Changed by this field, it already does, and keeps what is typed.
    setShownFor(tagged);
    setAwaiting(null);
    if (tagged !== awaiting) {
      setTyped(tagged);
      setTagProblem(null);
    }
  }

  /** List the runs with the tags typed, once they are tags. */
  function filterByTags(text: string) {
    const wanted = tagsOf(text);
    if ("problem" in wanted) {
      setTagProblem(wanted.problem);
      return;
    }
    setTagProblem(null);
    const listing = wanted.tags.join(" ");
    if (listing === tagged) {
      setTyped(tagged);
      return;
    }
    // The address changes at once, but the page hears of it only later: what
    // is typed in between stays typed when it does.
    setTyped(listing);
    setAwaiting(listing);
    navigate({
      name: "runs",
      flow,
      status,
      tags: wanted.tags.length > 0 ? wanted.tags : undefined,
    });
  }

  const listed = runs.data?.pages.flat() ?? [];
  const anyTags = listed.some((run) => run.tags.length > 0);
  return (
    <>
      <div className="neorc-page-head">
        <div>
          <h1>Latest runs</h1>
          <p className="neorc-muted neorc-subtitle">
            {runs.isSuccess &&
              `${listed.length}${runs.hasNextPage ? "+" : ""} run${listed.length === 1 ? "" : "s"}` +
                `${flow ? ` of ${flow}` : ""}${filters.status ? `, ${filters.status}` : ""}` +
                `${tagged ? `, tagged ${tagged}` : ""}, newest first`}
          </p>
        </div>
        <form
          className="neorc-filters"
          onSubmit={(event) => {
            event.preventDefault();
            filterByTags(typed);
          }}
          aria-label="Filters"
        >
          <label>
            Flow{" "}
            <select
              value={flow ?? ""}
              onChange={(event) =>
                navigate({
                  name: "runs",
                  flow: event.target.value || undefined,
                  status,
                  tags,
                })
              }
            >
              <option value="">all</option>
              {(flows.data ?? []).map((each) => (
                <option key={each.name} value={each.name}>
                  {each.name}
                </option>
              ))}
            </select>
          </label>
          <label>
            Status{" "}
            <select
              value={filters.status ?? ""}
              onChange={(event) =>
                navigate({
                  name: "runs",
                  flow,
                  status: event.target.value || undefined,
                  tags,
                })
              }
            >
              <option value="">all</option>
              {RUN_STATUSES.map((each) => (
                <option key={each} value={each}>
                  {each}
                </option>
              ))}
            </select>
          </label>
          <label>
            Tag{" "}
            <input
              type="search"
              name="tag"
              value={typed}
              placeholder="project:web"
              size={18}
              aria-invalid={tagProblem !== null}
              aria-describedby={tagProblem === null ? undefined : "neorc-tag-problem"}
              // Enter lists by the tags typed. Leaving the field does not: a
              // click on a link would find the listing gone from under it.
              onChange={(event) => {
                setTyped(event.target.value);
                // Emptied, by hand or by the field's own button: every run again.
                if (event.target.value === "") filterByTags("");
              }}
            />
          </label>
        </form>
      </div>
      {tagProblem !== null && (
        <p role="alert" id="neorc-tag-problem">
          {tagProblem}
        </p>
      )}
      {runs.isSuccess && listed.length > 0 && <Tiles runs={listed} partial={runs.hasNextPage} />}
      {runs.isPending && <Loading what="runs" />}
      {runs.isError && <Failed what="runs" error={runs.error} />}
      {runs.isSuccess && listed.length === 0 && (
        <p className="neorc-muted">
          {tagged ? `No runs tagged ${tagged}.` : "No runs yet."}
        </p>
      )}
      {listed.length > 0 && (
        <table className="neorc-runs">
          <thead>
            <tr>
              <th>Status</th>
              <th>Run</th>
              {anyTags && <th>Tags</th>}
              <th>Version</th>
              <th>Started</th>
              <th className="neorc-num">Took</th>
            </tr>
          </thead>
          <tbody>
            {listed.map((run) => (
              <tr key={run.id}>
                <td>
                  <StatusBadge status={run.status} />
                </td>
                <td>
                  <a className="neorc-run-name" href={href({ name: "run", id: run.id })}>
                    <strong>{run.flow}</strong>{" "}
                    <span className="neorc-mono neorc-muted">{shortId(run.id)}</span>
                  </a>
                </td>
                {anyTags && (
                  <td>
                    <Tags tags={run.tags} within={{ name: "runs", flow, status, tags }} />
                  </td>
                )}
                <td className="neorc-muted">{run.version}</td>
                <td>{formatTime(run.created_at)}</td>
                <td className="neorc-num neorc-mono">{formatDuration(run.created_at, run.finished_at)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {runs.hasNextPage && (
        <button
          type="button"
          // Not at the cost of a refetch an event started: see queries.ts.
          onClick={() => void runs.fetchNextPage({ cancelRefetch: false })}
          disabled={runs.isFetchingNextPage}
        >
          {runs.isFetchingNextPage ? "Loading…" : "Older runs"}
        </button>
      )}
    </>
  );
}

const TILES: { status: RunStatus; label: string }[] = [
  { status: "active", label: "Active" },
  { status: "succeeded", label: "Succeeded" },
  { status: "failed", label: "Failed" },
  { status: "cancelled", label: "Cancelled" },
];

/**
 * Counts by status among the runs loaded: the manager aggregates nothing,
 * so the tiles say what they count when more runs remain unloaded.
 */
function Tiles({ runs, partial }: { runs: Run[]; partial: boolean }) {
  return (
    <div className="neorc-tiles" aria-label={partial ? "Of the runs loaded" : "Of these runs"}>
      {TILES.map((tile) => (
        <div key={tile.status} className="neorc-tile">
          <span className="neorc-tile-label">
            {tile.label}
            {partial && <span className="neorc-muted"> of loaded</span>}
          </span>
          <span className="neorc-tile-figure neorc-mono">
            {runs.filter((run) => run.status === tile.status).length}
          </span>
        </div>
      ))}
    </div>
  );
}
