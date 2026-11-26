"""Pure-Python helpers for Multi-Tenancy v1.

No Django imports — importable by standalone tests via importlib.
"""

import re
from datetime import datetime, time, timezone


# Quota kind constants
QUOTA_KIND_CONCURRENT_JOBS = 'concurrent_jobs'
QUOTA_KIND_DAILY_LAUNCHES = 'daily_launches'
QUOTA_KIND_HOSTS = 'hosts'
QUOTA_KIND_STORAGE_MB = 'storage_mb'

QUOTA_KINDS = (
    QUOTA_KIND_CONCURRENT_JOBS,
    QUOTA_KIND_DAILY_LAUNCHES,
    QUOTA_KIND_HOSTS,
    QUOTA_KIND_STORAGE_MB,
)

DECISION_ALLOWED = 'allowed'
DECISION_BLOCKED = 'blocked'

_HEX_COLOR_RE = re.compile(r'^#[0-9a-fA-F]{6}$')


def check_quota_value(current, limit):
    """Return True if current < limit. None or 0 limit means unlimited."""
    if limit is None or limit == 0:
        return True
    try:
        return int(current) < int(limit)
    except (TypeError, ValueError):
        return True


def is_window_expired(window_start, now):
    """Return True if the window_start is on a different UTC calendar day
    than now. If window_start is None, consider the window expired."""
    if window_start is None:
        return True
    ws = window_start
    n = now
    # Normalize to UTC date
    if hasattr(ws, 'astimezone'):
        try:
            ws = ws.astimezone(timezone.utc)
        except Exception:
            pass
    if hasattr(n, 'astimezone'):
        try:
            n = n.astimezone(timezone.utc)
        except Exception:
            pass
    return ws.date() != n.date()


def reset_daily_window(now):
    """Return (top_of_day_utc, 0) tuple. Caller stores both."""
    if hasattr(now, 'astimezone'):
        try:
            now = now.astimezone(timezone.utc)
        except Exception:
            pass
    top = datetime.combine(now.date(), time(0, 0, 0), tzinfo=timezone.utc)
    return (top, 0)


_QUOTA_KIND_LABELS = {
    QUOTA_KIND_CONCURRENT_JOBS: 'Concurrent jobs',
    QUOTA_KIND_DAILY_LAUNCHES: 'Daily launches',
    QUOTA_KIND_HOSTS: 'Hosts',
    QUOTA_KIND_STORAGE_MB: 'Storage (MB)',
}


def format_quota_message(kind, current, limit):
    label = _QUOTA_KIND_LABELS.get(kind, str(kind))
    lim = 'unlimited' if (limit is None or limit == 0) else int(limit)
    return f'{label} quota exceeded ({int(current)}/{lim})'


def normalize_host(host):
    """Lowercase, strip whitespace, strip :port suffix, strip trailing dot."""
    if host is None:
        return ''
    s = str(host).strip().lower()
    if not s:
        return ''
    # Strip :port (only for non-bracketed hosts)
    if ':' in s and not s.startswith('['):
        s = s.split(':', 1)[0]
    # Strip trailing dot
    if s.endswith('.'):
        s = s[:-1]
    return s


def is_valid_hex_color(s):
    if not s or not isinstance(s, str):
        return False
    return bool(_HEX_COLOR_RE.match(s))


# ---------------------------------------------------------------------------
# Strict Isolation — v2
# ---------------------------------------------------------------------------

# Paths that are always exempt from cross-tenant checks (public, auth, meta).
ISOLATION_EXEMPT_PATH_PREFIXES = (
    '/api/v2/config/',
    '/api/v2/ping/',
    '/api/v2/me/',
    '/api/v2/auth/',
    '/api/v2/tokens/',
    '/api/v2/branding/',
    '/api/v2/tenants/',
    '/api/v2/tenant_quota_events/',
    '/api/v2/tenant_isolation_events/',
    '/api/login/',
    '/sso/',
)


def should_exempt_isolation(path):
    """Return True if the request path should skip isolation checks."""
    if not path:
        return True
    for prefix in ISOLATION_EXEMPT_PATH_PREFIXES:
        if path.startswith(prefix):
            return True
    return False


def make_isolation_decision(user_org_strict, global_strict_enabled, is_cross_tenant):
    """Determine the isolation action for a request.

    Returns a tuple ``(should_block, should_audit)``.

    - If the request is not cross-tenant: ``(False, False)``
    - If cross-tenant and strict on both levels: ``(True, True)``
    - If cross-tenant but either strict flag is off: ``(False, True)``
    """
    if not is_cross_tenant:
        return (False, False)
    # Always audit cross-tenant access.
    should_block = bool(user_org_strict and global_strict_enabled)
    return (should_block, True)


# ---------------------------------------------------------------------------
# Per-tenant API Rate Limiting — v2
# ---------------------------------------------------------------------------

# Lua token-bucket script for Redis.
# KEYS[1] = bucket key, ARGV[1] = max_tokens (burst), ARGV[2] = refill_rate
# (tokens/sec), ARGV[3] = now (epoch float), ARGV[4] = requested (always 1).
# Returns {allowed (0/1), tokens_remaining}.
TOKEN_BUCKET_LUA = """
local key = KEYS[1]
local max_tokens = tonumber(ARGV[1])
local refill_rate = tonumber(ARGV[2])
local now = tonumber(ARGV[3])
local requested = tonumber(ARGV[4])

local bucket = redis.call('HMGET', key, 'tokens', 'last_refill')
local tokens = tonumber(bucket[1])
local last_refill = tonumber(bucket[2])

if tokens == nil then
    tokens = max_tokens
    last_refill = now
end

local elapsed = math.max(0, now - last_refill)
tokens = math.min(max_tokens, tokens + elapsed * refill_rate)
last_refill = now

local allowed = 0
if tokens >= requested then
    tokens = tokens - requested
    allowed = 1
end

redis.call('HMSET', key, 'tokens', tostring(tokens), 'last_refill', tostring(last_refill))
redis.call('EXPIRE', key, math.ceil(max_tokens / refill_rate) + 10)

return {allowed, math.floor(tokens)}
"""


def compute_token_bucket_params(rate_limit, burst_multiplier=2):
    """Return ``(max_tokens, refill_rate)`` for a given requests/sec limit.

    ``max_tokens`` is ``rate_limit * burst_multiplier`` to allow short bursts.
    ``refill_rate`` equals the rate_limit (tokens per second).
    Returns ``(0, 0)`` if rate_limit is None/0 (unlimited).
    """
    if not rate_limit:
        return (0, 0)
    rate = int(rate_limit)
    if rate <= 0:
        return (0, 0)
    return (rate * int(burst_multiplier), rate)


# ---------------------------------------------------------------------------
# Per-tenant Celery Queues — v2
# ---------------------------------------------------------------------------

TENANT_QUEUE_PREFIX = 'tenant-'


def tenant_queue_name(org_id):
    """Return the Celery queue name for a tenant organization.

    Convention: ``tenant-{org_id}``, e.g. ``tenant-42``.
    Returns ``''`` if org_id is None/falsy.
    """
    if not org_id:
        return ''
    return f'{TENANT_QUEUE_PREFIX}{int(org_id)}'


# ---------------------------------------------------------------------------
# Row-Level Security (RLS) — v2
# ---------------------------------------------------------------------------

# Each entry is (db_table, org_column).  ``org_column`` is the column name
# that references Organization.id — directly ('organization_id') for most
# tables or via a subquery for indirect relationships.
#
# Tables with nullable organization_id are included. Whether a NULL organization
# means "shared with the whole platform" or "nobody set it" is decided per table
# by RLS_GLOBAL_NULL_ORG_TABLES below -- it used to be assumed to mean the first
# for every table, which is what made a single missed assignment enough to turn
# a tenant-owned row into cross-tenant data (see needtofix M5, Codex M6).
#
# Coverage note (needtofix M4): several models that *look* org-scoped
# (Project, WorkflowJobTemplate, Schedule, workflow nodes, job events) do not
# carry their own organization_id column — AWX 3.7 (migration 0109) moved it
# onto the shared parent main_unifiedjobtemplate / main_unifiedjob, both of
# which ARE covered below. Django multi-table inheritance always joins that
# parent when querying the child, so those rows are filtered by the parent
# policy. Only tables with their own organization_id column belong here.

RLS_TABLES_DIRECT = [
    # Core resources
    ('main_inventory', 'organization_id'),
    ('main_credential', 'organization_id'),
    ('main_label', 'organization_id'),
    ('main_executionenvironment', 'organization_id'),
    ('main_team', 'organization_id'),
    ('main_notificationtemplate', 'organization_id'),
    ('main_oauth2application', 'organization_id'),
    # Jobs
    ('main_unifiedjobtemplate', 'organization_id'),
    ('main_unifiedjob', 'organization_id'),
    # EDA
    ('main_eventrule', 'organization_id'),
    ('main_outboundwebhook', 'organization_id'),
    ('main_eventlog', 'organization_id'),  # needtofix M4: has own org column, was uncovered
    # Drift detection
    ('main_hostfactsnapshot', 'organization_id'),
    ('main_driftdetection', 'organization_id'),
    ('main_driftalertrule', 'organization_id'),
    ('main_driftalert', 'organization_id'),
    # Compliance
    ('main_policy', 'organization_id'),
    ('main_policydecision', 'organization_id'),
    ('main_scanner', 'organization_id'),
    ('main_scanresult', 'organization_id'),
    # Service catalog
    ('main_servicecatalogitem', 'organization_id'),
    # Monitored servers (forail-mobile#52)
    ('main_monitoredserver', 'organization_id'),
    # Audit
    ('main_auditevent', 'organization_id'),
]

# Tables created by a migration after the RLS ones (0206, 0210, 0211) that build
# their SQL from RLS_TABLES_DIRECT. Those migrations must not touch a table that
# does not exist yet when they run, so they take rls_tables_direct_until(their
# number); the table's own migration installs its policy. Number = the
# migration that creates the table.
RLS_TABLE_CREATED_IN = {
    'main_monitoredserver': 213,
}


def rls_tables_direct_until(migration_number):
    """RLS_TABLES_DIRECT as it stood for the migration numbered ``migration_number``."""
    return [(t, c) for t, c in RLS_TABLES_DIRECT if RLS_TABLE_CREATED_IN.get(t, 0) <= migration_number]


# Tables where the org relationship is indirect (via FK to another table).
# We handle these with a subquery-based policy, not listed in RLS_TABLES_DIRECT.
RLS_TABLES_INDIRECT = [
    # Host → Inventory → Organization
    ('main_host', 'inventory_id', 'main_inventory', 'organization_id'),
]


# Tables where `organization_id IS NULL` is a deliberate sharing or ownership
# mechanism inherited from AWX, and the row really is meant to be visible
# outside any one tenant:
#
#   main_credential           NULL org = a user-owned (personal) credential
#   main_oauth2application    NULL org = a user-owned application
#   main_executionenvironment NULL org = a globally shared execution environment
#   main_unifiedjobtemplate   system job templates carry no organization
#   main_unifiedjob           ...and neither do their runs
#
# Everything else is scoped strictly: a NULL organization there is an unset
# field, not a shared resource, and the row stays invisible to a tenant-scoped
# request. Hidden is the safe direction for an ambiguous row; visible-to-all is
# not. An unscoped request (superuser, or no tenant context) still sees it, so
# nothing becomes unreachable -- and every Forail-authored table is in this
# group, which is where an org is assigned by our own code rather than by AWX's
# long-standing conventions.
#
# Adding a table here is a decision that its NULL rows may be read by every
# tenant. Do not add one to silence a "resource disappeared" report; assign the
# organization instead.
RLS_GLOBAL_NULL_ORG_TABLES = frozenset(
    {
        'main_credential',
        'main_oauth2application',
        'main_executionenvironment',
        'main_unifiedjobtemplate',
        'main_unifiedjob',
    }
)


def null_org_is_global(table):
    """Whether rows of ``table`` with no organization are visible to every tenant."""
    return table in RLS_GLOBAL_NULL_ORG_TABLES


def build_rls_policy_sql(table, org_column='organization_id'):
    """Return (create_sql, drop_sql) for a permissive RLS policy.

    The policy allows the row when:
    1. ``organization_id`` matches ``forail.current_tenant_id``, OR
    2. ``organization_id`` IS NULL **and** this table is listed in
       ``RLS_GLOBAL_NULL_ORG_TABLES`` (a NULL org is a sharing mechanism there,
       not an unset field), OR
    3. The session variable is empty / unset (no tenant context — backwards
       compatible for non-tenant requests and superusers).
    """
    policy_name = f'tenant_isolation_{table}'
    # L6: wrap the GUC in NULLIF(...,'')::int rather than casting the raw
    # setting. An empty string ('' — the "no tenant scope" sentinel) would
    # raise on ::int; Postgres does not guarantee the '' guard short-circuits
    # before the cast is evaluated. NULLIF collapses '' to NULL, which casts
    # cleanly and is caught by the IS NULL branch (→ all rows visible).
    tenant = "NULLIF(current_setting('forail.current_tenant_id', true), '')"
    null_branch = f'OR {org_column} IS NULL ' if null_org_is_global(table) else ''
    create = (
        f'CREATE POLICY {policy_name} ON {table} '
        f'AS PERMISSIVE FOR ALL '
        f'USING ('
        f'{org_column} = {tenant}::int '
        f'{null_branch}'
        f'OR {tenant} IS NULL'
        f');'
    )
    drop = f'DROP POLICY IF EXISTS {policy_name} ON {table};'
    return (create, drop)


def build_rls_policy_sql_indirect(table, fk_column, parent_table, parent_org_column):
    """Return (create_sql, drop_sql) for an indirect RLS policy.

    Uses a subquery to resolve the organization from a parent table. Whether a
    NULL organization on the *parent* is global is decided by the parent's entry
    in ``RLS_GLOBAL_NULL_ORG_TABLES``, since that is the row that carries it.

    ``{fk_column} IS NULL`` stays unconditionally: a row with no parent at all
    has no organization to compare against, and hiding it would make orphans
    unreachable rather than merely unscoped.
    """
    policy_name = f'tenant_isolation_{table}'
    tenant = "NULLIF(current_setting('forail.current_tenant_id', true), '')"
    parent_null_branch = f'OR {parent_org_column} IS NULL' if null_org_is_global(parent_table) else ''
    create = (
        f'CREATE POLICY {policy_name} ON {table} '
        f'AS PERMISSIVE FOR ALL '
        f'USING ('
        f'{fk_column} IN ('
        f'SELECT id FROM {parent_table} WHERE '
        f'{parent_org_column} = {tenant}::int '
        f'{parent_null_branch}'
        f') '
        f'OR {fk_column} IS NULL '
        f'OR {tenant} IS NULL'
        f');'
    )
    drop = f'DROP POLICY IF EXISTS {policy_name} ON {table};'
    return (create, drop)


def validate_provisioning_payload(payload):
    """Return a list of error strings; empty list means valid."""
    errors = []
    if not isinstance(payload, dict):
        return ['payload must be an object']

    name = payload.get('name')
    if not name or not str(name).strip():
        errors.append('name is required')

    admin_username = payload.get('admin_username')
    if not admin_username or len(str(admin_username)) < 3:
        errors.append('admin_username must be at least 3 characters')

    admin_email = payload.get('admin_email')
    if not admin_email or '@' not in str(admin_email):
        errors.append('admin_email must be a valid email address')

    admin_password = payload.get('admin_password')
    if not admin_password or len(str(admin_password)) < 8:
        errors.append('admin_password must be at least 8 characters')

    errors.extend(validate_quota(payload.get('quota') or {}))

    errors.extend(validate_branding(payload.get('branding') or {}))
    return errors


def validate_quota(quota):
    """Errors for a quota object; empty list means valid. None or 0 means unlimited."""
    if not isinstance(quota, dict):
        return ['quota must be an object']
    errors = []
    for q_field in ('max_concurrent_jobs', 'max_daily_launches', 'max_hosts', 'max_storage_mb', 'api_rate_limit'):
        if q_field in quota and quota[q_field] is not None:
            v = quota[q_field]
            if isinstance(v, bool):
                errors.append(f'{q_field} must be an integer')
                continue
            try:
                iv = int(v)
            except (TypeError, ValueError):
                errors.append(f'{q_field} must be an integer')
                continue
            if iv < 0:
                errors.append(f'{q_field} must be >= 0')
    return errors


def validate_branding(branding, tenant_pk=None):
    """Errors for a branding object; ``tenant_pk`` is the tenant being edited, if any.

    The logo is put on the public sign-in page, so it must be an http(s)
    URL. A custom domain picks the tenant whose branding that page shows,
    so two tenants cannot share one.
    """
    if not isinstance(branding, dict):
        return ['branding must be an object']
    errors = []
    for c_field in ('primary_color', 'secondary_color'):
        v = branding.get(c_field)
        if v and not is_valid_hex_color(v):
            errors.append(f'{c_field} must be a valid hex color like #RRGGBB')
    logo = branding.get('logo_url')
    if logo and not str(logo).lower().startswith(('https://', 'http://')):
        errors.append('logo_url must be an http:// or https:// URL')
    domain = normalize_host(branding.get('custom_domain'))
    if domain:
        from forail.main.models import Organization

        taken = Organization.objects.filter(is_tenant_root=True, tenant_custom_domain=domain)
        if tenant_pk is not None:
            taken = taken.exclude(pk=tenant_pk)
        if taken.exists():
            errors.append(f'custom_domain {domain} is already used by another tenant')
    return errors
