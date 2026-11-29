# manager

The sign-in of a neorc manager on this machine, for the other examples.

| file | what it holds |
|---|---|
| `oneberth.toml` | oneberth-access's configuration: the public URL, the identity provider, the roles file, the title, the icon and the callers |
| `roles.toml` | the roles, the permissions of each, and the groups and callers that hold each |
| `demo.env` | the secrets the two files name, for a demo on this machine |

The identity provider is the Keycloak of
[examples/identity-provider](../identity-provider), on
`http://localhost:8080`. It needs Docker. Its secrets and passwords guard a
demo on this machine alone.

## Signing in to the UI

Run each step from the repository root, after `uv sync`.

1. The identity provider. Keycloak is ready when
   `http://localhost:8080/realms/neorc` answers:

       docker compose -f examples/identity-provider/compose.yaml up --detach

2. The web UI, built once. A checkout holds no built UI:

       (cd ts/neorc-ui && npm ci && npm run build)
       cp -r ts/neorc-ui/dist python/neorc-ui/src/neorc_ui/static

3. The manager, on a SQLite file:

       set -a; . examples/manager/demo.env; set +a
       uv run neorc manager start --config examples/manager/oneberth.toml \
           --host 127.0.0.1 --database-file neorc.db

4. Open `http://127.0.0.1:8420/ui/` and click "Sign in". Sign in at
   Keycloak's page as one of the people below. A password is the user name.

| person | user name | groups | role | may |
|---|---|---|---|---|
| Ada Lovelace | `ada` | `neorc-users` | `user` | read, start and cancel runs; complete tasks |
| Grace Hopper | `grace` | `neorc-readers` | `reader` | read flows, runs and queues |
| Alan Turing | `alan` | none | none | sign in, and nothing more |

- A group of Keycloak gives a role of `roles.toml`. The manager refuses a
  person whatever the roles do not give, with a 403.
- Grace sees the runs, and the manager refuses her a start or a cancel.
- Alan is signed in, and every page says the manager refused him.

`docker compose -f examples/identity-provider/compose.yaml down` stops
Keycloak.

## The programs

- Each program calls as a caller of `oneberth.toml`. It sends its secret in
  `NEORC_API_TOKEN`, such as `NEORC_API_TOKEN=$NEORC_CALLER_CI_SECRET` for CI.
- `ci` uploads, `scheduler` schedules, `worker` serves `default`,
  `scoring-worker` serves `scoring`, `inbox` answers `editors`, and `starter`
  starts runs.
- The callers need no identity provider running.
- A secret is sent over plain `http` only to a loopback address, as here.

[docs/specs/roles.md](../../docs/specs/roles.md) describes the roles.
