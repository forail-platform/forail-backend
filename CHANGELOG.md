# Changelog

All notable changes to the Forail Backend will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and the project adheres to CalVer (`YYYY.MM.PATCH`).

## [Unreleased]

Every feature Forail adds on top of AWX now has functional tests through the
real API (see docs/09-testing-guide.md). Writing them found the following.

### Security
- **A required security key was never enforced.** The WebAuthn MFA middleware
  flagged the session and let every request through, and nothing in the UI
  acted on the flag. It now answers 403 `{"mfa_required": true}` until the
  assertion succeeds; completing it sticks; org admins are covered by the
  "admins only" setting. HTTP Basic auth is refused for users who need a key
  (it was a way around the middleware); passwordless sign-in requires user
  verification (PIN or biometric).
- **Drift facts, scan results, policy decisions, service requests and event
  payloads were readable by every member of the organization.** Facts and
  detections now follow inventory read access; scan results and policy
  decisions follow the job; service requests are visible to the requester,
  approvers and the organization's admins and auditors; event-log payloads to
  admins and auditors.
- **Survey passwords in service requests were stored in plaintext** and
  returned by the API. Encrypted at rest, decrypted only at launch, shown as
  `$encrypted$`.
- Service requests: any member could delete another's request, a system
  auditor anyone's, and an approver could approve their own (now four eyes).
- **Tenancy checked `is_staff` instead of superuser**: API-created superusers
  were locked out, `is_staff` alone could provision and delete tenants.
- **Recommendations told every user whether `admin`/`admin` works**, and
  listed every organization's project names. Superusers and system auditors
  only.
- Outbound webhooks could target link-local (cloud metadata), loopback and
  other internal addresses, followed redirects, used environment proxies,
  could be DNS-rebound between check and connect, and let custom headers set
  `Host`; their header values were shown to every member and could be
  redirected to a new host. Sends now connect to the checked address. See
  `OUTBOUND_WEBHOOK_BLOCK_PRIVATE_NETWORKS`.
- Event rule `extra_vars` bypassed the template's launch prompts and survey.
- The public EDA receiver stored the GitLab token (the rule's key), trusted
  `X-Forwarded-For`, and stored the full body of every failed signature.
  GitHub signatures with an unknown prefix were checked as SHA-1.
- Service request survey answers submitted already "encrypted" were trusted;
  workflow node survey passwords were stored in plaintext.
- A drift alert rule could send through another organization's notification
  template or watch an inventory its author cannot read.
- Drift CSV export: cells from managed hosts are neutralised as spreadsheet
  formulas.

### Fixed
- Passwordless WebAuthn sign-in never worked: options crashed for users with a
  key (webauthn 2.x descriptors), the login used a backend not in
  `AUTHENTICATION_BACKENDS`, and challenges were global rather than per session.
- `?mine=` (My requests), `?since=`, `?applies_to=` and tenant deletion's
  `?confirm=` were rejected with 400 by the generic field filter before the
  view read them.
- A non-numeric id or date in any Forail list filter was a 500; now a 400.
- Tenant PATCH skipped validation (a string quota was a 500); custom domains
  were stored un-normalised and never matched; two tenants could share one.
- The tenant-near-quota recommendation read a field that does not exist.
- Two events at once could both get past an event rule's throttle; a
  redelivery queued behind the first copy fired twice; a lost dispatch made
  every redelivery of an event be ignored; long GUIDs were never deduplicated.
- Outbound webhooks could not be saved from the UI (forail-frontend).
- An org admin through a team could see a service request but not act on it;
  re-saving a drift rule with an unchanged notifier was a 403.
- An outbound webhook's signing key could not be retrieved, so no receiver
  could verify a signature: `GET/POST /api/v2/outbound_webhooks/{id}/webhook_key/`.
- Drift summary `?days=abc`, compare with a non-numeric id, and malformed EDA
  receiver payloads returned 500.

## [2026.11.0] - 2026-11-20

### Security
- **Organization members could rewrite Forail's configuration objects.** Event
  rules, outbound webhooks, drift alert rules, policies, scanners and service
  catalog items now have access classes: the organization reads, its admins
  change. An event rule's author must be able to start every template its
  actions launch; a catalog item's publisher must be able to execute its
  template. Before, a plain member could disable a policy, retarget a webhook
  or an event rule across organizations, and read or rotate the inbound
  webhook key. Objects in another organization now answer 403, not 404.
- Secrets no longer reach the activity stream: outbound-webhook HMAC key and
  headers, WebAuthn key material, service-request survey answers.
- Outbound webhooks only receive their own organization's job events.

### Fixed
- **Event-driven automation and drift detection did not run at all**: their
  tasks imported `celery`, which is not installed. Ported to the dispatcher.
- **Outbound webhooks were never sent**: nothing dispatched them, and the
  sender imported `httpx`, which is not installed. Now sent on job and
  workflow start / success / failure / cancel, signed, via `requests`.
- **WebAuthn**: `py_webauthn` was missing from `requirements.txt`; pinned 2.4.0
  (2.5 needs cryptography>=44).
- Only superusers could create the configuration objects above (creator-role
  crash); DELETE failed for everyone (no access class).
- Saving any of eight Forail models failed with the activity stream enabled
  (migration `0212` adds the missing relations).
- Saving or deleting a policy failed while OPA was unreachable.
- `import_from_awx`: a re-run erased injectors an admin had re-approved.
- SSO login landed on the never-built legacy UI; the browsable API's logo and
  favicon 404'd; non-API paths reaching the backend returned 500.

### Added
- **Monitored servers** (forail-mobile#52): `/api/v2/monitored_servers/`.
  Any user registers their own server running `forail-agent`; its owner,
  the admins of its organization and superusers manage it, and only the
  organization's admins and superusers grant or revoke access. Anyone else
  gets `404`. One-time enrollment codes and token rotation go through the
  Forail Mobile service API; no long-lived agent token is ever shown.
  Service endpoints let the mobile backend ask who may read what. Per-user
  quota `MONITORED_SERVERS_PER_USER` (10). `import_monitored_servers` brings
  servers registered in Forail Mobile before this under platform RBAC.
  See docs/26-monitored-servers.md.
- `import_from_awx --report-file` (JSON plan/result) and a report that prints
  every warning, grouped by what to do about it.
- Drift snapshot cleanup runs every six hours.
- CI runs the Django functional suite (~2,300 tests) on every pull request,
  and a test fails when Forail's code imports a package the image lacks.

### Removed
- The legacy AWX React UI source (`forail/ui/src`, ~16 MB per image) and the
  `forail.ui_next` catch-all.

## [2026.07.1] - 2026-07-26

### Fixed
- **The task pod stopped resetting how jobs are executed on every start.** Its
  Kubernetes self-registration hardcoded `node_type='control'` and re-registered
  the `default` queue as a ContainerGroup, and both calls overwrite what is
  already in the database — so every restart, eviction and rolling upgrade undid
  whatever the installer had configured. Upgrading from 2026.06.0 left the
  `default` group without an execution-capable member, and every launch then sat
  in `pending` with only *"not enough available capacity"* to explain it.
  Registration now takes its intent from `FORAIL_NODE_TYPE`, which the Helm chart
  and the Compose stack already set, and derives the default queue from it: an
  execution-capable pod gets a regular instance group containing itself, a
  control-only pod keeps the ContainerGroup. Both defaults are unchanged when the
  variable is unset.

## [2026.07.0] - 2026-07-25

### Added
- **AWX → Forail migration importer** (`forail-manage import_from_awx`): a
  one-shot, idempotent importer that pulls Organizations, Users, Teams,
  Credential Types, Credentials, Projects, Inventories (groups + hierarchy +
  hosts) and Job Templates from an existing AWX/AAP install via its REST API.
  Supports `--dry-run`, `--resource` filtering, token or basic auth, and
  `--insecure`. Secret credential inputs are not exported by AWX, so the
  importer reports how many secret fields must be re-entered. (Workflows,
  schedules, notification templates, inventory sources and RBAC role
  assignments are planned follow-ups.)

### Security
- **Audit superuser grant/revoke** to the dedicated `AuditEvent` log
  (`log_permission_change`), independently of the activity stream (which can be
  disabled) — privilege changes are now always captured.
- **Hash `actor_session_id`** in audit records (SHA-256) instead of storing the
  raw Django session key, so audit-log readers cannot hijack live sessions.
- **Trusted-proxy `X-Forwarded-For`**: the audit `actor_ip` now honors
  `X-Forwarded-For` only when the direct peer is in `PROXY_IP_ALLOWED_LIST`,
  preventing source-IP spoofing.
- **Censor OAuth `refresh_token`** (in addition to `token`) in activity-stream
  create and delete entries.
- **Fail loud on tenant quota errors**: the per-tenant concurrency-quota
  decrement is no longer swallowed by a bare `except` — failures are logged.
- **BREAKING — enforce SAML signing + SHA-256 by default**:
  `SOCIAL_AUTH_SAML_SECURITY_CONFIG` now defaults to `wantMessagesSigned` /
  `wantAssertionsSigned`, replay protection, and `rsa-sha256` / `sha256`.
  IdPs sending unsigned or SHA-1 assertions must be reconfigured (or the setting
  relaxed). See the 2026.07 release notes for upgrade guidance.
- **BREAKING — SAML role attribute requires a value**: granting
  `is_superuser` / `is_system_auditor` from a SAML attribute now requires a
  non-empty `is_*_value`; configuring only `is_*_attr` no longer escalates every
  user presenting the attribute (fails safe + warns).
- Removed dead, unregistered `ForailOIDCAuth` backend to avoid implying a second
  active OIDC backend. OIDC is handled by `social_core`'s `OpenIdConnectAuth`,
  whose requests honor `SOCIAL_AUTH_OIDC_VERIFY_SSL` (verified).
- **Tenant isolation fails closed**: the RLS middleware now aborts a request
  (HTTP 500) if it cannot install the tenant scope, instead of proceeding with
  global row visibility. The strict-isolation gate resolves the target org with
  the caller's RLS scope removed (so cross-tenant objects are actually visible)
  and defaults to deny when a covered resource's org cannot be determined.
- **RLS coverage + robustness**: added a policy for `main_eventlog` (it carries
  its own `organization_id`); RLS policies now cast the tenant GUC via
  `NULLIF(current_setting(...), '')::int` so the empty "no scope" sentinel can't
  raise. New migrations `0209`, `0210` (idempotent).
- **`import_from_awx` trust boundary**: superuser / system-role promotion from
  the source is gated behind `--grant-superusers` (off by default, logged);
  custom credential-type injectors are dropped for admin re-approval unless
  `--trust-injectors` is given; secrets are read from `AWX_TOKEN` / `AWX_PASSWORD`
  in preference to argv.
- **SSO account-takeover fix**: `associate_by_email` removed from the auth
  pipeline — accounts associate by provider UID, not by matching email address.
- **Tenant provisioning** refuses to silently reuse an existing username (which
  discarded the supplied password and cross-linked accounts) unless
  `attach_existing_admin` is set.
- **IaC scanner path traversal**: a job template's `playbook` field can no
  longer point the scanner outside the project checkout (absolute / `..`).
- **Rate limiter** logs Redis outages loudly and honours a new
  `TENANCY_RATE_LIMIT_FAIL_CLOSED` setting (default open for availability).

### Fixed
- **Tenancy audit events could never be written.** Migration `0205` declares a
  `NOT NULL description` column on `TenantQuotaEvent` and `TenantIsolationEvent`,
  but both models extend `CreatedModifiedModel`, which does not provide that
  field — so every insert raised `IntegrityError` and the event was lost. The
  field is now declared on both models (matching the existing migration state; no
  new migration). Surfaced once the strict isolation gate started actually
  blocking cross-tenant reads and tried to record them.
- `pytest.ini` pointed `DJANGO_SETTINGS_MODULE` at the pre-rename
  `awx.main.tests.settings_for_test`, which no longer exists — the test suite
  could not start. Corrected to `forail.main.tests.settings_for_test`.
- `TenantQueueRouter.ROUTABLE_TASKS` still referenced the pre-rename
  `awx.main.tasks.*` task names; corrected to `forail.main.tasks.*`.

## [2026.06.0] - 2026-06-14

### Changed
- **Renamed `forge` → `forail`** across the entire project (organization `forgeplatform` → `forail-platform`): the `forail` Python package, image references (`ghcr.io/forail-platform/forail-*`), CLI, and all documentation/URLs. The GitHub organization and repositories were renamed to match.
- Versioning unified across all platform components to CalVer `2026.06.0`.


## [2026.05.0] - 2026-05-22

### Fixed
- `DriftAlertRule` rows could not be cascade-deleted from an
  Organization: the original `0198_drift_models` migration omitted
  the `created_by` / `modified_by` FK columns inherited from
  `PrimordialModel`, so any ORM query that joined the audit columns
  blew up with `psycopg.UndefinedColumn`. Symptom in the wild was
  `DELETE /api/v2/organizations/{id}/` returning HTTP 500 and the
  forail-operator finalizer hanging. Migration `0208` backfills both
  columns nullable + SET_NULL; a schema-level regression test in
  `tests_standalone/test_drift_audit_fields_schema.py` keeps the
  same gap from re-opening.

## [2026.04.0] - 2026-04-17

### Added
- Multi-Tenancy v2: per-tenant Celery queue routing and per-tenant
  API rate limiting (token bucket via Redis)
- Recommendations engine with 12 rules and REST API
- Standalone tests separated from the AWX-inherited test suite
- Podman installed in the runtime image for EE container isolation
- `23-recommendations` API reference doc
- Assistant API surface for the Ollama+RAG chat sidecar

### Changed
- Renamed all `awx-*` references to `forail-*` in user-facing strings,
  CLI commands (`forail-manage`), Django app labels, and docs
- Cleaned up legacy AWX docs and updated README links

### Fixed
- psycopg 3.2 API break in `PubSub.current_notifies`
- Migration ordering for fresh installs against existing AWX databases
