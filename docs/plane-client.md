# Plane client and automatic acceptance

Simple PM provides a standalone CE v1 Plane client and an MCP stdio server. The public package requires no external my-plane executable. Configure the HTTPS origin and workspace explicitly. The legacy external source string `my-plane-plan` remains stable so existing publications can be recovered without duplicate cards.

## Configure and run

For the MCP server use `python -m simple_pm.plane_client --client codex --workspace WORKSPACE --origin https://plane.example`. The origin is a placeholder; use the operator-approved endpoint. Use `--read-only` for read-only sessions. Set the token through the operator's protected environment, or pass a directory containing Windows CurrentUser DPAPI protected client files with `--credential-dir`. Environment tokens are bound to `SIMPLE_PM_PLANE_URL`; they are never accepted as positional arguments. The default journal is under the user's Simple PM state directory, separated by origin; `--journal` can select an existing trusted journal for migration.

Integrators can create `Plane(workspace, token, origin=origin)` and call `request` or `listing`. Publication accepts `publish(plane, client, plan, binding=operator_binding)`. The optional trusted alias mapping contains plane_url, workspace, identifier, uuid, display_name, publication_name. It must be validated by the integrating operator and matches a single live project. The original approved payload stays unchanged.

The MCP server accepts the existing publication, queue and handoff tool schemas. A managed integration can supply additional tools and an explicit `managed_read_only` whitelist. Read-only sessions reject direct calls to unlisted or mutating tools. Executor sessions marked SIMPLE_PM_EXECUTOR=1 (or the compatibility flag CC_RULES_EXECUTOR=1) expose no Plane tools and reject direct requests before obtaining credentials.

## Automatic acceptance

The default acceptance mode is `manual_plane`. Existing `confirmed_merge` remains available. To opt into automatic acceptance, the owner explicitly sets `acceptance: auto` in the project passport and creates a trusted policy JSON outside the checkout, selected by `SIMPLE_PM_AUTO_POLICY`. Owner identities come from `SIMPLE_PM_OWNER_ACTORS`. The policy fields are:

- acceptance, owner, project_digest (fingerprint of the passport);
- repository, project, plane_url, workspace, identifier and optional display_name;
- plan_path, plan_revision, confirmation (the exact approved key and version);
- target_ref, set to refs/heads/main;
- merge, enabled only by explicit owner authorization;
- merger_ids, numeric Gitea user IDs;
- developers and reviewers, separate identity-to-client mappings;
- dispatch, optional object containing enabled and client.

The policy can additionally be signed by an external trusted owner with SSH namespace `simple-pm-auto-policy`. Configure the detached signature file using `SIMPLE_PM_AUTO_POLICY_SIGNATURE` and the trusted signers file using `SIMPLE_PM_AUTO_OWNER_SIGNERS`.

The independently verified QA protocol is a separate Git commit descended from the checked revision. The attestation JSON binds confirmation, repository, project, task, plane_item, plan_revision, checked_revision, outcome PASS, run_id, run_version, developer, reviewer, pr, report and report_digest. The report includes passed, task, task_digest, reviewer, verified_revision, all planned checks and committed evidence paths. The attestation must correspond to the completed tester handoff. If tester and developer operate through the same client, the attestation must also have an independently verified SSH signature. Configure `SIMPLE_PM_AUTO_QA_SIGNERS`; sign the JSON bytes without a trailing newline using namespace `simple-pm-auto-qa`.

Example operator command:

    python -m simple_pm auto-accept --task TASK --checked-revision CHECKED_SHA --protocol QA_SHA --qa pm/reports/qa.json --pr 42 --continue

Use `--signature pm/reports/qa.sig` for signed QA, and `--merge` only when authorized by the policy. The configured Gitea token needs access to the specific repository and the corresponding operation. The route verifies the exact merged PR head, destination, permitted merging identity and main ancestry. It refuses ordinary network acceptance for an auto project.

A verified transition records an intent in the handoff database, updates only the identified card and reads back Done. Repeating the same intent does not close another card. With `--continue` the route returns a confirmed queue and, when explicitly enabled by policy, reserves one next available card and starts it through native handoff. `--dispatch-dry-run` prevents the next-card start; automatic acceptance itself can still change the accepted card.

See THIRD_PARTY_NOTICES.md for code attribution.
