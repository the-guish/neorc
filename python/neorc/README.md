# neorc

A next generation orchestration system: flows of tasks, defined in YAML files,
run by workers wherever the work is. This is the reference implementation on
top of [`neorc-core`](https://pypi.org/project/neorc-core/) — a manager
service, the scheduler and worker commands, and adapters for HTTP, Postgres
and SQLite.

Every dependency is optional, so a host installs only what its role needs:

    pip install neorc                       # nothing extra
    pip install 'neorc[http]'               # scheduler and worker hosts
    pip install 'neorc[manager,postgres]'   # the manager host

## Running it

Try a directory of flow files in one process, with nothing to deploy:

    neorc run examples/wordplay --flow word_picker \
        --inputs '{"sentence": "potato tomate", "preferred_letter": "t"}'

A deployment runs a manager, a scheduler, and a worker per queue wherever the
work is:

    neorc policy --queue default > policy.csv    # then who holds each role
    export NEORC_DATABASE_URL=postgresql://localhost/neorc
    export NEORC_ACCESS_CONFIG=access.toml       # public URL, providers, policy
    neorc manager start --create-schema
    neorc queues declare default --kind worker

    export NEORC_MANAGER_ADDRESS=https://manager.internal
    export NEORC_TOKEN_URL=...                   # the provider's token endpoint
    export NEORC_CLIENT_ID=... NEORC_CLIENT_SECRET=...   # each host's own client
    neorc flows upload myapp/flows
    neorc scheduler start
    neorc worker start --code-location myapp

The manager signs people in and checks tokens with
[oneberth-access](https://github.com/the-guish/oneberth/blob/main/docs/specs/access.md).
A request needs a signed-in person or an access token of the identity provider
behind it. A token is sent only over HTTPS or to a loopback address. A role
must allow the request, and the policy file says what each role may do and who
holds it: `neorc/ci`, `neorc/scheduler`, `neorc/external-trigger`,
`neorc/user`, and `neorc/worker/<queue>` or `neorc/responder/<queue>` for one
queue. A service is a client of the provider, with the client credentials
grant: the commands ask the provider for its token and renew it. A token in
hand goes in `NEORC_API_TOKEN` instead. The manager's API is under `/neorc/`
at its address.

A manager on one machine keeps its data in a SQLite file with `neorc manager
start --database-file neorc.db`. The file is created at the first start.
`--local` needs no configuration and no sign-in: every request to its loopback
address may do everything, and it prints `open` with the address of the UI.

Each task in a flow file names its handler by import path, `module:function`,
resolved from the worker's code location first. Handlers are plain or `async`
functions taking the task's inputs as keyword arguments; plain ones run in a
thread, and they need not import neorc.

## What is in it

- `neorc` — `Scheduler`, `Worker` and friends, re-exported from `neorc-core`;
  `default_policy(queues)`, the start of a policy file as text, which a host
  reads without building a manager
- `neorc.http` — `HttpManagerClient` and `HttpQueueClient`, the
  long-polling clients the scheduler and workers use; `ClientCredentials`, a
  service's client of the identity provider, which either takes as
  `credentials=`
- `neorc.manager` — `new_manager_webapp`, the manager for a FastAPI application
  that oneberth-access guards; `build_app` and `run`, standalone neorc, which
  composes it alone; `local_access`, the configuration of the local mode
- `neorc.postgres` — the store, the LISTEN/NOTIFY notifier, and the schema
- `neorc.sqlite` — the store in one SQLite file, on the standard library

See the [repository](https://github.com/open-shipyard/neorc) for the full
picture, and
[CONTRIBUTING.md](https://github.com/open-shipyard/neorc/blob/main/CONTRIBUTING.md)
to get started.
