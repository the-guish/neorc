# Roles and access control

## Roles

Permissions described in these default roles are exhaustive: only these operations are allowed, and anything else is refused.

Today they can be granular on the "queue" resource. In future versions some users may have permissions on specific "flow" resources.

[oneberth-access](https://github.com/the-guish/oneberth/blob/main/docs/specs/access.md) signs people in, checks the tokens of services and decides a permission. The identity provider, Okta or Keycloak, issues every token: the manager keeps none, and no credential is in its database. `neorc-core` names neorc's permissions and default roles as plain data. A deployment's policy file says what each role may do and who holds it.

Every name starts with `neorc/`. A permission is `neorc/runs:start`: the resource `neorc/runs`, and the action `start`. A role is `neorc/user`.

| role | given to | resource |
|---|---|---|
| `neorc/user` | the people the policy names | every one of its kind |
| `neorc/worker/<queue>`, `neorc/responder/<queue>` | a service | one queue |
| `neorc/scheduler`, `neorc/ci`, `neorc/external-trigger` | a service | every one of its kind |

Every request has a signed-in person or a token of the identity provider behind it. In the local mode, every request is the person's at the machine.

Every route of the manager declares the one permission it needs, with `permit`. The policy decides before the route reads the request.


### The policy file

The policy file is a [Casbin](https://casbin.apache.org/) policy, read by oneberth-access. `neorc policy` prints its start: the default roles, and the roles of each queue named.

```
neorc policy --queue default --queue editors > policy.csv
```

```
# What each role of neorc may do.
p, neorc/user, neorc/runs, start
p, neorc/scheduler, neorc/runs, schedule
…

# The workers and the responders of each queue.
p, neorc/worker/default, neorc/queue/default, work
p, neorc/responder/editors, neorc/queue/editors, respond

# Who holds each role.
g, neorc-users, neorc/user
g, neorc-scheduler, neorc/scheduler
g, neorc-worker-default, neorc/worker/default
```

- A `p` line gives a role one permission: a resource and an action.
- A `g` line gives a role to a group of the identity provider, or to a service. The deployment writes these.
- A person's groups come from the ID token. A service's come from its access token: its groups or roles, its scopes, or its client id. The configuration's `roles_claim` says which claims are read.
- The identity provider decides who may sign in, by assigning people to the application. A person in no group the policy names signs in and may do nothing.
- A role the policy does not name gives nothing.
- A change to the file needs a restart of the manager.
- The roles are the deployment's to change. A deployment may split `neorc/user` into a role that reads and a role that starts runs, with the same permissions.

A permission on a queue is held on every queue, or on one.

- The resource `neorc/queue` is every queue. `neorc/user` holds `respond` on it.
- The resource `neorc/queue/<name>` is one queue. A worker's and a responder's role hold their permission on one.
- A caller may hold the roles of several queues.


### Workers

A queue's workers hold `neorc/worker/<queue>`, and its one permission, `neorc/queue:work`, applies only to that queue.

The permission allows fetching task definitions, receiving, claiming, heartbeat and reporting a task finished, for that queue.

When a worker is started, it fetches the task definitions of the queue given at the start command, sending its token. If the manager refuses the token for that queue, the worker fails to start.

A task's id is a random UUID the manager creates when the scheduler publishes the task, so a worker cannot guess the id of a task it did not receive. It is provided to the worker on "receive", and the worker uses it through the task's lifecycle: claiming, heartbeat and reporting finished.

Claiming, heartbeating or finishing a task on another queue than the caller's answers as if the task did not exist.

The id belongs to the task, not to one delivery. A worker whose lease lapsed still holds a valid id after another worker receives the task; delivery is at-least-once, and handlers are idempotent (see [postgres-implementation.md](postgres-implementation.md)).

An external queue has no workers (see [task-completion.md](task-completion.md)). The manager serves no worker from one, whatever the policy says.


### Responders

A queue's responders hold `neorc/responder/<queue>`, for a queue of either kind. Its one permission, `neorc/queue:respond`, applies only to that queue.

The permission allows listing the pending tasks of the queue and completing them (see [task-completion.md](task-completion.md)).

Listing the pending tasks of another queue than the caller's is refused. Completing a task on another queue answers as if the task did not exist.


### Scheduler

The scheduler, `neorc/scheduler`, will have a dedicated default role with all needed to carry its responsibilities:

- fetch flow definitions and poll events;
- read runs and their state, including task results;
- publish tasks and sub-runs;
- mark runs succeeded or failed.

It should not be able to create, modify or delete flows, start top-level runs or cancel runs.

### CI

The CI, `neorc/ci`, should be able to post new versions of a flow.
It declares the queues those flows name, from `queues.toml` (see [task-completion.md](task-completion.md), "Declaring queues"). A queue declared already keeps its kind.
Uploading a new version cancels that flow's active runs (see [core.md](core.md), "Cancellation and failure"). CI has no permission to cancel runs otherwise.

### User

A person who holds `neorc/user` will be able to list flows and read their versions, start new runs, read runs with their tasks and results, and cancel them. The UI reads events to refresh its pages.

A user lists the queues and the tasks of any queue, in any state. A user completes a pending task of any queue (see [task-completion.md](task-completion.md)).

A person's scripts send an access token of the identity provider, such as one from its device authorization grant. It has the groups of the person.


### External trigger

`neorc/external-trigger` can only start new runs, of any flow. It reads nothing but the run it gets back when starting one.


## Who started a run

A run records who started it, as `started_by`: a person or a service, with the id and the name the identity provider gives.

- A person is the same starter with a session or a token. The id is the person's subject at the provider, and the name is the person's name.
- A service is its client at the provider. The id is the token's subject, and the name is the client's.
- The record holds no secret and no email.
- A sub-flow run has the starter of its parent. The scheduler starts sub-flow runs and is never a starter.
- A run started in process, as `neorc run` does, has no starter.
- A run started in the local mode has the starter `local`.

A task's handler receives the starter when the task asks for `neorc.started_by`. A handler that acts for that person in a host, such as Robinauts, reads it there.


## Services

Each service is a client of the identity provider, with the client credentials grant. The provider creates, lists and revokes the clients: neorc has no command for it.

- The scheduler, each worker and CI name their client in `NEORC_CLIENT_ID`, `NEORC_CLIENT_SECRET` and `NEORC_TOKEN_URL`. The command asks the provider for an access token, and renews it as it ages.
- `NEORC_TOKEN_SCOPE` names the scope to ask for, which Okta requires.
- A token in hand goes in `NEORC_API_TOKEN` instead. It ends when the provider says.
- The policy file gives the service its role, by a `g` line that names its group, its scope or its client id.
- A token stays valid until it expires. A client removed at the provider stops within the life of its last token.

The queue is declared before a worker serves it, with `neorc queues declare` or `queues.toml`. The policy file names a queue's roles whether the queue is declared or not, and the manager refuses a worker a queue that is not declared.


## The local mode

`neorc manager start --local` is for one person at the machine. Nobody signs in, and no service sends a token.

- Every request holds the role `neorc/local`, which may do everything.
- The manager listens on a loopback address alone.
- A command names the manager by the address it listens on, `127.0.0.1:8420`. The name `localhost` is another host to it.
- A request whose `Host` is not the manager's address is refused, and so is a write that names another origin. A page of another site reaches nothing.


## Decisions

- **The identity provider issues every token.** The manager kept service tokens, personal tokens and linked devices in a store of its own. That store, its commands and its pages are gone. A deployment manages people and services in one place.
- **A queue's role is a line of the policy file.** A worker's token was bound to its queue when the operator created it. The binding is now `p, neorc/worker/<queue>, neorc/queue/<queue>, work`. oneberth-access needed no change for it: the manager asks its policy about the resource of one queue.
- **A worker has one permission, and a responder one.** The five operations of a worker were five permissions that every role held together. One line per queue is what an operator writes.
- **The roles are the deployment's.** The default roles were fixed in code. They are now the lines `neorc policy` prints, and a deployment may change them.
- **A worker's role may name an external queue.** The policy file and the declarations of queues are apart. The manager refuses a worker an external queue, as before.
- **A session's copy lives up to five minutes after sign-out.** The session is in the cookie, and the manager keeps none. Sign-out revokes the refresh token, and a copy of the cookie ends at its next check with the provider.
- **A write needs no JSON content type.** A write the browser sends with the session names the manager's own origin, or it is refused. A token is never sent by a browser of its own accord.
- **The local mode has no sign-in.** It had a ticket and a launch secret, for a desktop launcher. The loopback address, the `Host` check and the origin check stand in.


## Not in scope

At this version the following are not needed, and may be planned in future work.

- A page for editing roles. The policy file is edited by hand, and read at the start.
- UI for querying roles or users.
- Hiding in the UI what a person cannot do. The UI shows every action, and the manager refuses what the policy does not give.
- Limiting the External trigger to specific flows: it waits for "flow" resources.
