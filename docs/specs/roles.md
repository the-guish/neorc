# Roles and access control

## Who is asking

The manager signs people in with [oneberth-access](https://github.com/open-shipyard/oneberth/tree/main/python/oneberth-access). Its `oneberth.toml` names the identity provider, the roles file and the callers. [examples/manager](../../examples/manager) holds both files of a deployment.

- A person signs in with OpenID Connect, at Okta or Keycloak. The session lives in an encrypted cookie, and the manager's database keeps nothing of it.
- A program without a person calls as a caller of `oneberth.toml`, under `[callers.<name>]`. It sends `Authorization: Bearer <secret>`, and acts as the system user `<name>`.
- Every request has a person or a caller behind it. Every other request gets a 401.

The scheduler, a worker, CI, a responder and a webhook are callers. Each one has a secret of its own, in `NEORC_API_TOKEN` on its host.

## Permissions

Permissions described here are exhaustive: only these operations are allowed, and anything else is refused. `neorc-core` names them as plain data, in `Permission`.

| permission | what it allows |
|---|---|
| `neorc/flows:upload` | upload flows |
| `neorc/flows:read` | read flows and their versions |
| `neorc/runs:start` | start a run of any flow |
| `neorc/runs:read` | read runs, their tasks, sub-runs and state, and a task by id |
| `neorc/runs:cancel` | cancel a run |
| `neorc/runs:retry` | retry by hand the failed tasks of a failed run, see [retries.md](retries.md) |
| `neorc/runs:schedule` | the scheduler's requests: publish tasks, start sub-runs, end runs |
| `neorc/events:read` | read the events |
| `neorc/queues:read` | list the queues, and the tasks of any queue in any state |
| `neorc/queues:declare` | declare a new queue, or one again with its kind |
| `neorc/tasks:complete` | complete a pending task of any queue |
| `neorc/queues/<queue>:work` | the worker's requests on `<queue>`: its task definitions, receive, claim, heartbeat and finish |
| `neorc/queues/<queue>:respond` | the responder's requests on `<queue>`: list its pending tasks and complete them |

A permission on one queue names the queue. A worker holds the `work` permission of each queue it serves.

Every route of the manager names the one permission it needs. oneberth-access answers 403 to a principal without it.

## Roles

The roles are the deployment's, in its `roles.toml`. A role holds permissions, and the groups of the identity provider and the callers that hold the role.

```toml
default_role = "user"

[roles.user]
permissions = ["neorc/flows:read", "neorc/runs:start", "neorc/runs:read", "neorc/runs:cancel",
               "neorc/runs:retry", "neorc/events:read", "neorc/queues:read",
               "neorc/tasks:complete"]

[roles.worker-default]
permissions = ["neorc/queues/default:work"]
applications = ["worker-1"]
```

- A group of the identity provider gives the roles of people. `default_role` names a role of every person signed in, with no group.
- `applications` lists the callers of a role. A caller holds no default role.
- [examples/manager/roles.toml](../../examples/manager/roles.toml) holds the roles below, with no default role. The Keycloak of [examples/identity-provider](../../examples/identity-provider) holds the groups. An operator changes the roles in that file.

| role | held by | permissions |
|---|---|---|
| `user` | the group `neorc-users` | `flows:read`, `runs:start`, `runs:read`, `runs:cancel`, `runs:retry`, `events:read`, `queues:read`, `tasks:complete` |
| `reader` | the group `neorc-readers` | `flows:read`, `runs:read`, `events:read`, `queues:read` |
| `scheduler` | the scheduler | `flows:read`, `runs:read`, `runs:schedule`, `events:read` |
| `ci` | CI | `flows:upload`, `queues:declare` |
| `worker-<queue>` | the workers of a queue | `queues/<queue>:work` |
| `responder-<queue>` | the responders of a queue | `queues/<queue>:respond` |
| `external-trigger` | a webhook | `runs:start` |


### Workers

A worker serves the queues its `work` permissions name. The worker permissions allow fetching task definitions, receiving, claiming, heartbeat and reporting a task finished.

When a worker is started, it fetches the task definitions of the queue given at the start command, sending its secret. If the manager refuses it for that queue, the worker fails to start.

A task's id is a random UUID the manager creates when the scheduler publishes the task, so a worker cannot guess the id of a task it did not receive. It is provided to the worker on "receive", and the worker uses it through the task's lifecycle: claiming, heartbeat and reporting finished.

Claiming, heartbeating or finishing a task on a queue the worker does not serve answers as if the task did not exist.

The id belongs to the task, not to one delivery. A worker whose lease lapsed still holds a valid id after another worker receives the task; delivery is at-least-once, and handlers are idempotent (see [postgres-implementation.md](postgres-implementation.md)).

The manager serves no worker from an external queue (see [task-completion.md](task-completion.md)). A `work` permission on an external queue reaches nothing.


### Responders

A responder serves the queues its `respond` permissions name, of either kind. The responder permissions allow listing the pending tasks of the queue and completing them (see [task-completion.md](task-completion.md)).

Listing the pending tasks of another queue is refused. Completing a task on another queue answers as if the task did not exist.


### Scheduler

The scheduler has all it needs to carry its responsibilities:

- fetch flow definitions and poll events;
- read runs and their state, including task results;
- publish tasks and sub-runs;
- mark runs succeeded or failed.

It cannot create, modify or delete flows, start top-level runs or cancel runs.

### CI

CI posts new versions of a flow. It declares the queues those flows name, from `queues.toml` (see [task-completion.md](task-completion.md), "Declaring queues"). A queue declared already keeps its kind.
Uploading a new version cancels that flow's active runs (see [core.md](core.md), "Cancellation and failure"). CI has no permission to cancel runs otherwise.

### User

A person of `user` lists flows and reads their versions, starts runs, reads runs with their tasks and results, and cancels them. The UI reads events to refresh its pages.

A user lists the queues and the tasks of any queue, in any state. A user completes a pending task of any queue (see [task-completion.md](task-completion.md)).

A person's script calls as a caller of its own. Its role holds the permissions the script needs.


### External trigger

`external-trigger` starts runs of any flow. It reads nothing but the run it gets back when starting one.


## Who started a run

A run records who started it, as `started_by`: a person or a service.

- A person is the subject of the identity provider. The id is the subject, and the name is the person's name.
- A caller is a service. The id and the name are the caller's name, its system user.
- A caller that names a user, with `Oneberth-User: <subject>`, starts the run for that person. The id and the name are the subject.
- The record holds no secret and no email.
- A sub-flow run has the starter of its parent. The scheduler starts sub-flow runs and is never a starter.
- A run started in process, as `neorc run` does, has no starter.

A task's handler receives the starter when the task asks for `neorc.started_by`. A handler that acts for that person in a host, such as Robinauts, reads it there.


## Not in scope

At this version the following are not needed, and may be planned in future work.

- Personal tokens for a person's scripts. oneberth-access plans them.
- A check that a role's queue is declared. The manager answers a request on a queue nobody declared.
- Limiting the External trigger to specific flows: it waits for "flow" resources.
