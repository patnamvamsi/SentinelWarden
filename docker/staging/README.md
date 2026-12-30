# Staging on the LAN host

Runbook step 3 (06 §6 exit demo, BL-023): NinesKeeperSRE in shadow mode on a LAN host,
against a ServiceNow developer instance, with Keycloak as a real OIDC provider and Qwen on
LM Studio as the classify model. Replace `staging.example.internal` with your host's name
or address and `dev000000` with your developer instance in `compose.yaml`,
`nineskeepersre.yaml`, `catalog.yaml` and `keycloak-setup.sh` before the first start.

| Service | URL | Notes |
|---|---|---|
| NinesKeeperSRE | http://staging.example.internal:8800/ui | API, admin UI and worker in one container |
| Keycloak | http://staging.example.internal:8880 | realm `nineskeepersre`; users `ada` (admin on first login) and `bob` |
| Postgres 16 | internal | volume `pgdata` |

## First start

Copy the repo to `~/nineskeepersre-staging` on the host (no `.env` files), then:

```bash
cd ~/nineskeepersre-staging/docker/staging
cp staging.env.example .env && chmod 600 .env    # fill it in; single-quote special values
docker compose --env-file .env up -d postgres keycloak
./keycloak-setup.sh                              # realm, client, users; writes OIDC_CLIENT_SECRET
docker compose --env-file .env run --rm app migrate --config docker/staging/nineskeepersre.yaml
docker compose --env-file .env run --rm app doctor --config docker/staging/nineskeepersre.yaml
docker compose --env-file .env up -d app
```

Sign in at `/ui/login` as `ada` and approve the default T1 grants at `/ui/setup`.
Sign `bob` in from a private window, because logout doesn't end the Keycloak
session yet (BL-046). Then make him an approver at `/ui/users`.

## Notes

- Sync starts at "now minus `overlap_s`", so existing incidents are not
  replayed. Create or update an incident as a person: records the integration
  user writes are ignored as the agent's own.
- The catalog lists the developer instance's CIs by name (`resources`) and by
  sys_id (`cmdb_ci`). An incident without a CI safe-defaults as
  `unresolved-service` before any LLM call (ARCH §4).
- Docker Desktop leaves `"credsStore": "desktop"` in `~/.docker/config.json`.
  With the plain engine, image pulls fail until that line is removed.
