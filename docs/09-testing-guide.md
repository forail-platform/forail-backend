# 09 — Testing Guide

How to run tests, what to test, and where tests live.

---

## Test Suite Overview

| Suite                                                                      | Tool       | Count | Location                               |
| -------------------------------------------------------------------------- | ---------- | ----- | -------------------------------------- |
| Python unit                                                                | pytest     | 1083  | `forail/main/tests/unit/`               |
| Python functional (API)                                                    | pytest     | 989   | `forail/main/tests/functional/`         |
| Standalone (EDA, drift, service catalog, webauthn, policy, scanner, audit) | unittest   | 154+  | `tests_standalone/`                    |
| Python lint                                                                | flake8     | —     | `forail/`                               |

### Standalone Tests (no Django required)

```bash
# Run EDA tests (condition engine, HMAC, throttling, dedup)
python -m unittest tests_standalone.test_eda -v

# Run drift detection tests (compute_drift, hashing, classification, severity)
python -m unittest tests_standalone.test_drift -v

# Run Self-Service Portal lifecycle tests (submit/approve/reject/sync)
python -m unittest tests_standalone.test_service_catalog -v

# Run WebAuthn pure-logic tests (policy resolver, replay guard, helpers)
python -m unittest tests_standalone.test_webauthn -v

# Run Policy-as-Code (OPA) tests (enforcement matrix, fail-mode, parse_decision)
python -m unittest tests_standalone.test_policy -v

# Run IaC scanner tests (severity ordering, enforcement, aggregate_status,
# fail_mode_decision, ansible-lint / checkov / pip-audit adapter parsers)
python -m unittest tests_standalone.test_scanner -v

# Run Observability tests (OTel helpers: resource attribute parser, sampler
# ratio validation, endpoint parsing, grpc/http detection, cached health
# aggregation)
python -m unittest tests_standalone.test_observability -v

# Run Multi-Tenancy tests (quota helpers, window rollover, branding host
# normalization, hex color validation, QuotaResult aggregation, provisioning
# payload validation)
python -m unittest tests_standalone.test_tenancy -v

# Run all standalone tests
python -m unittest discover tests_standalone -v
```

---

## Functional tests for Forail's own features

The standalone tests above cover pure logic -- a diff, a severity order, a
quota window. What they cannot show is who may see and change what through the
API, which is where the bugs were. Since 2026-11 every feature Forail adds on
top of AWX also has functional tests that go through the real views, access
classes and serializers against a database:

| Feature | Functional tests | What they pin down |
| --- | --- | --- |
| Drift detection | `functional/api/test_drift_api.py` | Facts and detections follow inventory read access; acknowledging needs update; summary, compare and CSV export (formula cells neutralised); alert visibility; a rule's inventory and notifier must be usable by its author |
| IaC scanner | `functional/api/test_scanner_api.py` | Results follow the scanned job (or template, when the launch was blocked); filters; read-only results |
| Policy as code | `functional/api/test_policy_decisions_api.py` | Decisions (with their OPA input) follow the job |
| Self-service portal | `functional/api/test_service_catalog_api.py` | Submit, approve, reject; four eyes; who reads, lists and deletes a request; survey passwords encrypted at rest and never returned |
| WebAuthn | `functional/api/test_webauthn_api.py` | Keys are private; registration and passwordless sign-in through a real session; challenge binding; the organization requirement actually blocks |
| Multi-tenancy | `functional/api/test_tenancy_api.py` | Superusers manage, system auditors read; provisioning and update validation; custom domains; deletion; audit logs; public branding |
| Recommendations | `functional/api/test_recommendations_api.py` | Platform advice for superusers and auditors only |
| EDA | `functional/eda/`, `functional/api/test_eda_api.py` | The public receiver (size, signature, GitLab token, source IP, dedup, throttle); action variables vs. launch prompts; outbound destinations, headers and signing key; event-log visibility |
| Configuration objects | `functional/api/test_forail_config_rbac.py` | Org reads, org admins change, for rules, webhooks, policies, scanners and catalog items |
| Query parameters | `functional/api/test_forail_list_params.py` | View-specific filters reach their view; bad ids and dates are a 400 |

Run them the way CI does, inside the published image (the script copies this
checkout's `forail/` over the image's):

```bash
tools/scripts/functional-tests-in-image.sh forail/main/tests/functional/api/test_drift_api.py
tools/scripts/functional-tests-in-image.sh forail/main/tests/functional/eda
tools/scripts/functional-tests-in-image.sh            # everything CI runs
```

Passing your own pytest options replaces the default paths, so name the paths
too: `tools/scripts/functional-tests-in-image.sh forail/main/tests/functional -x`.

---

## Running Backend Tests

### Inside Vagrant VM (recommended)

```bash
vagrant ssh
cd /forail_devel

# All unit tests
docker run --rm \
  -v /forail_devel:/forail_devel \
  -e DJANGO_SETTINGS_MODULE=forail.settings.defaults \
  --network docker-compose-prod_forail \
  --user 0 \
  forail-platform/forail:latest \
  bash -c "pip install pytest pytest-django pytest-mock drf-yasg -q && \
    cd /forail_devel && python -m pytest forail/main/tests/unit/ -q"
```

### Useful pytest flags

| Flag           | What it does                         |
| -------------- | ------------------------------------ |
| `-q`           | Quiet output (just pass/fail counts) |
| `-v`           | Verbose (show each test name)        |
| `-x`           | Stop on first failure                |
| `-k "pattern"` | Run only tests matching a pattern    |
| `--lf`         | Run only tests that failed last time |
| `--tb=short`   | Short tracebacks                     |
| `-s`           | Show print() output                  |

### Examples

```bash
# Only tests related to jobs
python -m pytest forail/main/tests/unit/ -k "test_job" -v

# Only one file
python -m pytest forail/main/tests/unit/test_models.py -v

# Stop on first failure with full traceback
python -m pytest forail/main/tests/unit/ -x --tb=long
```

---

## Running Frontend Tests

Frontend tests live in [forail-frontend](https://github.com/forail-platform/forail-frontend) — see its README.

---

## Where Tests Live

### Backend

```
forail/main/tests/
├── unit/                       # Pure unit tests (fast, no database)
│   ├── test_models.py
│   ├── test_tasks.py
│   ├── test_access.py          # RBAC permissions
│   ├── test_validators.py
│   └── ...
├── functional/                 # API tests (with database, HTTP requests)
│   ├── test_job_templates.py
│   ├── test_inventories.py
│   ├── test_credentials.py
│   ├── test_rbac.py
│   └── ...
└── conftest.py                 # Shared fixtures
```

### Frontend

Tests live alongside the components they test:

```
src/
├── stores/auth.test.ts         # Test for auth store
├── stores/theme.test.ts        # Test for theme store
├── lib/utils.test.ts           # Test for utility functions
├── lib/statusConfig.test.ts
├── components/
│   ├── ErrorBoundary.test.tsx
│   └── ui/
│       ├── badge.test.tsx
│       └── button.test.tsx
```

---

## What to Test

### When adding a new feature

- **Model:** Validation, computed fields, custom methods
- **API:** CRUD operations, permissions (admin vs regular user vs outsider)
- **Frontend:** Component renders, user can interact, error states

### When fixing a bug

- Write a **regression test** that reproduces the bug before the fix
- The test must fail without the fix and pass with it

### What NOT to test

- Django/DRF internals (already tested)
- Trivial getter/setter methods
- CSS styling

---

## Coverage

### Python

```bash
pip install pytest-cov
python -m pytest forail/main/tests/unit/ \
  --cov=forail \
  --cov-report=term-missing \
  --cov-report=html:htmlcov/
```

---

## Watch Out

1. **Tests use `forail.settings.defaults`**, not production settings.
   If a test passes locally but fails in CI, check if it depends on a
   production-only setting.

2. **Functional tests use a real database.** Each test runs in a transaction
   that is rolled back at the end. But if a test explicitly commits (uses
   `transaction.on_commit`), data may persist — watch for that.

3. **Frontend tests use jsdom** (a simulated browser). If you're testing something
   that depends on the real DOM (scroll, resize, canvas), use Playwright
   or Cypress instead of vitest.

4. **Fixtures in `conftest.py`** — use them for creating test data
   (organization, project, inventory, credentials, templates). Don't repeat
   setup in every test.
