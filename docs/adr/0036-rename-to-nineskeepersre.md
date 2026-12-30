# 0036. The product is named NinesKeeperSRE

- **Status:** accepted (2026-12-30, the maintainer's choice)
- **Date:** 2026-12-30
- **Spec sections changed:** the name throughout; no rule changes

## Context

"SupportAgent" is generic, and the product is growing from application support into site reliability engineering (SRE). v1.0.0 is the first release that people outside the project are expected to install, so the name changes before it. "Nines" are uptime nines, as in 99.99%.

## Decision

1. **One name everywhere.** `NinesKeeperSRE` in prose and the UI; `nineskeepersre` for the package, command, image, Helm chart, config file and sign-in realm; `NINESKEEPERSRE_` for environment variables. There are no aliases for the old command or variables.
2. **The two key-derivation labels keep the old name:** `supportagent/credential-vault/v1` and `supportagent/audit-report/v1/`. They are inputs to HKDF. Changing them would make stored credentials unreadable and change the audit signing key. `test_key_derivation_labels_never_change` guards them.
3. **A laptop install upgrades itself.** `./install.sh` renames the files and settings in `local/` and keeps a copy of each file it edits. The Compose project, the database, and the realm keep the names they were created with: the first two hold the data, and a new realm would give each person a new account without their role.
4. **Released migrations are not edited** (06 §2). Some import `supportagent.domain.*`, so `adapters/db/released_names.py` maps those four module names to the renamed ones when migrations load. New migrations import `nineskeepersre`.
5. **Published history stays as published:** the 0.x release notes, and the recorded onboarding fixtures.

## Consequences

- **Better:** the name says SRE, and no v1.0.0 user has to migrate later.
- **Worse:** 0.x installs that aren't run by `./install.sh` need the manual steps in the [1.0.0 release notes](../releases/1.0.0.md#upgrading-from-supportagent-0x). An upgraded install still shows `supportagent` in its database URL and sign-in address.
- **Watch:** links use the repository's old address until the repository is renamed. The address in the `cosign verify` command must match the repository's name when the release is built.
