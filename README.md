# neorc

A next generation orchestration system: flows of tasks, defined in YAML files
under version control, run by workers wherever the work is.

This repository is a monorepo. The packages it publishes:

| Package                           | Description                             |
| --------------------------------- | --------------------------------------- |
| [`neorc`](python/neorc)           | Manager service, scheduler and worker commands, Postgres, SQLite and HTTP adapters |
| [`neorc-core`](python/neorc-core) | The mechanism: flow definitions, the planner, ports, and the manager, scheduler and worker logic |

## How it works

A flow file names its tasks, the queue each runs on, the function that runs it,
and where its inputs come from: the flow's inputs, or other tasks' results. A
**manager** service holds the flows and their runs. A **scheduler** moves runs
forward as tasks finish. **Workers** on other hosts receive the next task on
their queue by long-polling the manager, claim it, run its handler, and report
back.

    scheduler > http > manager > database
    worker    > http > manager > database

Receiving a task takes a *lease*, and the worker claims the task before running
it: the worker heartbeats while it runs, and a task whose lease lapses goes back
to the queue, so nothing is lost when a worker dies. Delivery is at-least-once, so handlers should be idempotent.

## Quick start

Try a directory of flow files in one process, with nothing to deploy:

    uv run neorc run examples/wordplay --flow word_picker \
        --inputs '{"sentence": "potato tomate berry watermelon", "preferred_letter": "t"}'

A deployment installs what each host needs — the base install pulls in nothing:

    pip install 'neorc[manager,postgres]'   # the manager host
    pip install 'neorc[http]'               # scheduler and worker hosts

The manager signs people in, and checks the token of every service, with
[oneberth-access](https://github.com/the-guish/oneberth/blob/main/docs/specs/access.md).
A file names the manager's public URL, its identity providers and its policy
file, as below; `NEORC_ACCESS_CONFIG` names that file. The policy file says
what each role may do and who holds it. `neorc policy` prints the start of
one: neorc's roles, and for each queue named a role for its workers and one
for its responders:

    neorc policy --queue default > policy.csv

Each process that will reach the manager is a client of the identity
provider, with the client credentials grant. The policy file gives a role to
each group of people, and to the group, role or scope of each service there,
one line each:

    g, neorc-users, neorc/user
    g, github-actions, neorc/ci
    g, neorc-scheduler, neorc/scheduler
    g, neorc-worker-default, neorc/worker/default
    g, bookings-webhook, neorc/external-trigger

Start the manager, and declare the queues:

    export NEORC_DATABASE_URL=postgresql://localhost/neorc
    export NEORC_ACCESS_CONFIG=access.toml
    neorc manager start --create-schema
    neorc queues declare default --kind worker

Every request needs a role that allows it
([roles.md](docs/specs/roles.md)):

| Role                      | May                                                                        |
| ------------------------- | -------------------------------------------------------------------------- |
| `neorc/ci`                | upload flows; declare the queues they name                                 |
| `neorc/scheduler`         | read flows, runs and events; publish tasks, start sub-runs, end runs       |
| `neorc/worker/<queue>`    | fetch, receive, claim, heartbeat and finish the tasks of that queue        |
| `neorc/responder/<queue>` | list and complete the pending tasks of that queue                          |
| `neorc/user`              | read flows, runs, events and queues; start and cancel runs; complete tasks |
| `neorc/external-trigger`  | start runs                                                                 |

A person signed in to the UI holds the roles of their groups, and their
scripts send an access token of the provider, as from its device
authorization grant. A token is sent only over HTTPS, or to a loopback
address: serve the manager behind a proxy that terminates TLS. A change to
the policy file needs a restart of the manager. The manager has the address
of its backend, and serves its API under `/neorc/` there.

A manager on one machine can keep its data in a SQLite file instead of
Postgres. The file is created at the first start
([sqlite-implementation.md](docs/specs/sqlite-implementation.md)). `--local`
is the local mode, for one person at the machine: it needs no configuration
and no sign-in, listens on `127.0.0.1`, and prints `open` with the address of
the UI. Every request to that address may do everything, so a scheduler, a
worker and an upload on the same machine send no credentials.

    neorc manager start --database-file neorc.db --local
    neorc queues declare default --kind worker --database-file neorc.db

Write the work, as plain functions that need not import neorc:

```python
# myapp/tasks.py
def greet(name):
    print(f"hello {name}")
```

Describe it in a flow file:

```yaml
# flows/hello.yaml
name: hello
version: 1.0.0
inputs: {name: string}
steps:
  greet:
    handler: myapp.tasks:greet
    params: {name: inputs.name}
```

Upload the flows, start the scheduler, and a worker on any host that can reach
the manager, with the code the handlers import from. Each host names its own
client of the identity provider, and the command asks the provider for an
access token and renews it:

    export NEORC_MANAGER_ADDRESS=https://manager.internal
    export NEORC_TOKEN_URL=https://example.okta.com/oauth2/aus1/v1/token
    export NEORC_CLIENT_ID=<client id>
    export NEORC_CLIENT_SECRET=<client secret>

    neorc flows upload flows                # a client that holds neorc/ci
    neorc scheduler start                   # one that holds neorc/scheduler
    neorc worker start --code-location .    # one that holds neorc/worker/default

`NEORC_TOKEN_URL` is the provider's token endpoint. `NEORC_TOKEN_SCOPE` names
a scope to ask for, which Okta requires. A token already in hand goes in
`NEORC_API_TOKEN` instead, and expires when the provider says.

A `queues.toml` beside the flow files names each queue with its kind, and the
upload declares those queues first. A queue declared already keeps its kind
([task-completion.md](docs/specs/task-completion.md)):

```toml
[queues.editors]
kind = "external"
```

Start a run from anywhere, with an access token whose role may:

    curl -X POST https://manager.internal/neorc/flows/hello/runs \
        -H "authorization: Bearer <access token>" \
        -H 'content-type: application/json' -d '{"inputs": {"name": "world"}}'

Or from the web UI the manager serves at `https://manager.internal/ui/`:
the flows, each with its steps drawn as a graph, the runs and every task of
each, live, as an outline or as a zoomable graph of the run's steps, with a
form to start a run and a button to cancel one. People sign in to it with an
identity provider, as below.

A flow can give that form its own fields, a list of values, radio buttons, a
check box, laid out in rows and cards, in a file next to the flow's: [docs/architecture/forms.md](docs/architecture/forms.md),
and [examples/code_task](examples/code_task) to try one.

[examples/hello](examples/hello) and [examples/wordplay](examples/wordplay)
walk through both ways of running, step by step.

## Tasks for a person or another system

Some tasks are done outside a neorc worker: an approval a person gives, or
work another system does. Such a task waits on an *external* queue until a
*responder* completes it by its id, with no lease to keep
([task-completion.md](docs/specs/task-completion.md)).

Declare the queue external. `neorc policy --queue editors` prints the role of
its responders, and the policy file gives that role to a service:

    neorc queues declare editors --kind external

    p, neorc/responder/editors, neorc/queue/editors, respond
    g, inbox-app, neorc/responder/editors

A step names that queue. Its handler is a text for the responder:

```yaml
approve_draft:
  queue: editors
  handler: approve-draft
  params: {draft: tasks.write_draft}
```

The responder lists the pending tasks of its queue, each with its inputs
filled in, and completes one with a result, or with an error that fails it:

    curl https://manager.internal/neorc/queues/editors/tasks/pending \
        -H "authorization: Bearer <access token>"
    curl -X POST https://manager.internal/neorc/tasks/<task id>/complete \
        -H "authorization: Bearer <access token>" \
        -H 'content-type: application/json' -d '{"result": {"approved": true}}'

A task is completed once: a second completion answers 409. Workers are kept
off an external queue, whatever the policy file says. A responder of a worker
queue completes a task there until a worker receives it.

A person completes such a task on the queue's page of the web UI. A step can
name a form for it, as a flow does. The form can show the task's inputs, a
card for each item of a list in them with a choice in each, and buttons that
complete the task: [docs/architecture/forms.md](docs/architecture/forms.md),
and [examples/review_loop](examples/review_loop) to try one.

Every queue is declared before it is used, a worker queue with `--kind
worker`. An upload naming a queue nobody declared is refused. `neorc queues
list` shows the declared queues. `neorc run` declares the queues of its flow
files as worker queues and starts no responder, so a run with a task for a
person waits there.

## Signing in with Okta or Keycloak

The manager signs people in to the UI with OpenID Connect, and takes the
access tokens of the same providers from services and scripts. Describe the
providers in the file, and name the policy file there; secrets stay in the
environment:

```toml
# access.toml
public_url = "https://manager.internal"   # where people open the UI
policy = "policy.csv"                     # beside this file
session_secret_env = "NEORC_SESSION_SECRET"

[providers.okta]
title = "Okta"
issuer = "https://example.okta.com/oauth2/aus1"
client_id = "0oa1"
client_secret_env = "NEORC_OKTA_SECRET"
audience = "api://neorc"
roles_claim = ["groups", "scp"]
scopes = ["openid", "profile", "email", "groups", "offline_access"]
```

A Keycloak realm instead:

```toml
[providers.keycloak]
title = "Keycloak"
issuer = "https://keycloak.example.com/realms/apps"
client_id = "neorc"
client_secret_env = "NEORC_KEYCLOAK_SECRET"
audience = "neorc-api"
roles_claim = ["groups", "realm_access.roles"]
```

    export NEORC_SESSION_SECRET=... NEORC_OKTA_SECRET=...
    neorc manager start --config access.toml

Register `{public_url}/auth/callback/<provider id>` with each provider as the
redirect URI, here `https://manager.internal/auth/callback/okta`. The session
secret has 32 characters or more. `client_id` and its secret sign people in,
and `audience` is what an access token names for the manager to take it.
`roles_claim` says where a token keeps its groups, roles or scopes, and the
policy file gives each of them a role with a `g` line. Who may sign in is the
provider's assignment of people to the application.

The manager is served from the root of its origin; behind a proxy,
`public_url` is the address people type.
[oneberth-access's spec](https://github.com/the-guish/oneberth/blob/main/docs/specs/access.md)
describes both files in full, with notes on each provider.

## Documentation

- [docs/specs/core.md](docs/specs/core.md) — the components and what they owe
  each other
- [docs/specs/flows.md](docs/specs/flows.md) — flow files: tasks, loops,
  fan-outs, switches, sub-flows and references
- [docs/specs/switch.md](docs/specs/switch.md) — a switch runs one of several
  named cases; [examples/vip_booking](examples/vip_booking) to try one
- [docs/specs/task-completion.md](docs/specs/task-completion.md) — tasks a
  person or another system completes: queue kinds, pending tasks, responders
- [docs/specs/postgres-implementation.md](docs/specs/postgres-implementation.md)
- [docs/specs/sqlite-implementation.md](docs/specs/sqlite-implementation.md)
  — how the reference persistence layer receives, leases and recovers
- [docs/specs/roles.md](docs/specs/roles.md) — neorc's roles and permissions,
  and the policy file that gives them
- [docs/working-notes/web-ui-plan.md](docs/working-notes/web-ui-plan.md) — the
  web UI: what it shows, how it is built and shipped, and why
- [CONTRIBUTING.md](CONTRIBUTING.md) — repository layout and development setup

Licensed under the [Apache License 2.0](LICENSE).
