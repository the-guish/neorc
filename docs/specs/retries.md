# Retries

A task a worker runs is tried again when it fails, a few times, waiting longer
each time. When its retries are used up its run fails, as before, and a person
may retry the run's failed tasks by hand: they start over as new tasks, with
all of their retries.

## In a flow file

A task is retried 3 times by default: one attempt, then up to 3 retries.
`retries` says otherwise.

```yaml
upload:
  handler: myapp.tasks:upload
  retries: 5               # 5 retries; 0 fails at the first error
```

```yaml
upload:
  handler: myapp.tasks:upload
  retries:
    limit: 5               # 3 when not given
    delay: 2               # seconds: the longest wait before the first retry, 10 when not given
    max_delay: 120         # seconds: the longest wait before any retry, 300 when not given
```

- `limit` is a whole number from 0 to 100.
- `delay` and `max_delay` are seconds, from 0 to 86400, one day. `max_delay`
  is at least `delay`. With `delay` alone, `max_delay` is 300, or `delay`
  when that is more.
- A flow stored before tasks had `retries` is read with the defaults.

## The backoff

Before retry *n*, counted from 1, a task waits a capped exponential backoff
with jitter:

    ceiling = min(max_delay, delay × 2^(n − 1))
    wait    = a random time between ceiling / 2 and ceiling

With the defaults the three retries wait 5 to 10, 10 to 20 and 20 to 40
seconds. The jitter keeps the tasks that failed together, as when a service
they call went down, from all coming back at the same moment. Half the ceiling
is always waited, so each retry waits longer than the one before it might
have.

## What is a failure

An attempt fails when the worker reports an error: the handler raised, an
executable exited with an error, the handler was refused, or the result was
not a value neorc carries. The manager also takes a result it refuses as a
failed attempt.

These are not retries, and use none of them:

- A lease that lapses, as when the worker dies. The task is received again
  once its lease lapses, as before, and the attempt counts in `attempts`.
- A claim refused because the run is no longer active. The task fails at once.
- A completion with an error, on any queue. A person or a system decided; the
  task fails at once. A task of an external queue is never retried by itself.

A failure is not retried either once the run is no longer active: the task
fails, as nothing of the run runs again.

## A task waiting for its retry

The manager records a failed attempt with retries left in one step, the way
it records any report:

- The task is `pending` again, with no lease.
- `error` holds the error of the attempt that failed; `retries` counts the
  retries used; `retry_at` is when the task may be received again.
- The event log has `task_retrying` for the run. The scheduler plans nothing
  for it: the step is still running, and the run goes on waiting for it.

A worker receives the task once `retry_at` has passed, as any pending task,
oldest first. Until then a responder may complete it, as any pending task of
its queue (see [task-completion.md](task-completion.md)). The manager wakes the workers waiting on the queue then. That
wakeup is a hint, as every wakeup is: one lost in a restart of the manager
leaves the task to the workers' next poll.

The task's attempt that succeeds ends it as before; the one that fails with no
retry left fails it, and its run fails.

Every task keeps the retry policy its step had when the task was published.
A new version of the flow changes the tasks published after it.

`neorc.attempts`, which a handler may ask for, counts every time a worker
received the task: 1 for the first attempt, 2 for the first retry, and up
again for a lapsed lease.

## Retrying a run by hand

A failed run can be retried by hand, from the web UI, with
`POST /runs/{run_id}/retry`, or `ManagerClient.retry_run`. It needs the
permission `neorc/runs:retry` (see [roles.md](roles.md)), which the role
`user` holds.

The manager retries the whole run tree in one step:

- Every failed task of every failed run of the tree is `pending` again, as a
  new task is: its retries are back to 0, its backoff starts over from
  `delay`, and it has no error, result, lease or `retry_at`. Its `attempts`
  keep counting, and it keeps when it first started.
- Every failed run of the tree is `active` again, with no reason and no end.
  The event log has `run_retried` for each. The scheduler plans each from its
  state, as for any event, and the run goes on where it stopped: what
  succeeded stays succeeded, and tasks still pending are taken as they were.

The run named may be any run of the tree: a sub-flow run, or its root.

Every failed task is retried, not one: a failed task left failed would fail
the run again. That includes the tasks whose claim was refused when the run
failed, and a task completed with an error, which waits for its completion
again.

A run is retried only when its tree failed. The manager refuses:

- a run that is active, succeeded or cancelled, with `RunStateError` (409);
- a tree of which a failed run is no longer on its flow's latest version, with
  `FlowVersionError` (409): an active run is on the latest version, since an
  upload cancels the others. Start a new run instead.

## Not in scope

- Retrying a run that was cancelled, or one task alone.
- Telling retryable errors from others: every failed attempt is retried while
  retries are left.
- A limit on lapsed leases. A task whose handler takes its worker down is
  received again for as long as it does.
- A history of the attempts. A task keeps the error of the last.
