# manager

The sign-in of a neorc manager on this machine, for the other examples.

| file | what it holds |
|---|---|
| `oneberth.toml` | oneberth-access's configuration: the public URL, the identity provider, the roles file, the title, the icon and the callers |
| `roles.toml` | the roles, the permissions of each, and the callers that hold each |
| `demo.env` | the secrets the two files name, for a demo on this machine |

Start a manager on it, from the repository root:

    set -a; . examples/manager/demo.env; set +a
    uv run neorc manager start --config examples/manager/oneberth.toml \
        --create-schema --no-ui

- Each program calls as a caller of `oneberth.toml`. It sends its secret in
  `NEORC_API_TOKEN`, such as `NEORC_API_TOKEN=$NEORC_CALLER_CI_SECRET` for CI.
- `ci` uploads, `scheduler` schedules, `worker` serves `default`,
  `scoring-worker` serves `scoring`, `inbox` answers `editors`, and `starter`
  starts runs.
- A person signs in to the UI at the identity provider of
  `[identity_provider]`. The callers need no identity provider running.
- A secret is sent over plain `http` only to a loopback address, as here.

[docs/specs/roles.md](../../docs/specs/roles.md) describes the roles.
