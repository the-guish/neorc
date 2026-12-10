import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { detailOf } from "../request";
import type { Run } from "../api";
import { useApi } from "../context";
import { keys, refresh } from "../queries";

/**
 * Retry a failed root run by hand, after saying what that does: every failed
 * task of its tree starts over with all of its retries, and the run goes on
 * where it stopped. Only a root, as for cancelling: the manager retries a
 * whole tree from any run in it.
 */
export function RetryRun({ run }: { run: Run }) {
  const client = useQueryClient();
  const api = useApi();
  const [confirming, setConfirming] = useState(false);
  const retry = useMutation({
    mutationFn: () => api.retryRun(run.id),
    onSettled: () => {
      setConfirming(false);
      void refresh(client, { queryKey: keys.run(run.id) });
      void refresh(client, { queryKey: ["runs"] });
    },
  });
  const refused = retry.error === null ? null : detailOf(retry.error);

  return (
    <div className="neorc-retry-run">
      {confirming ? (
        <p role="group" aria-label="Confirm retrying">
          This retries every failed task of the run and of its sub-runs, each with
          all of its retries again, and the run goes on where it stopped. What
          succeeded is kept.{" "}
          <button type="button" onClick={() => retry.mutate()} disabled={retry.isPending}>
            {retry.isPending ? "Retrying…" : "Retry it"}
          </button>{" "}
          <button type="button" onClick={() => setConfirming(false)} disabled={retry.isPending}>
            Leave it
          </button>
        </p>
      ) : (
        <button type="button" onClick={() => setConfirming(true)}>
          Retry run
        </button>
      )}
      {refused && <p role="alert">Could not retry: {refused}</p>}
    </div>
  );
}
