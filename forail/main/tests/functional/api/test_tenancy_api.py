"""Multi-tenancy API: provisioning, quotas, branding and the audit logs.

Tenants are a platform-level construct -- an organization marked as a
tenant root, with quotas and its own branding -- so the whole surface
belongs to superusers (system auditors read it). It was guarded by DRF's IsAdminUser, which checks
``is_staff``: a superuser created through the API (which never sets
is_staff) got a 403, while a non-superuser with is_staff set from the
Django shell could create and delete tenants.
"""

import pytest

from forail.main.models import Organization
from forail.main.models.tenancy import TenantIsolationEvent, TenantQuotaEvent

pytestmark = pytest.mark.django_db


def _payload(**extra):
    p = {
        'name': 'Acme', 'admin_username': 'acme-admin', 'admin_email': 'admin@acme.example', 'admin_password': 'correct-horse-1',
        'quota': {'max_concurrent_jobs': 5, 'max_hosts': 100}, 'branding': {'primary_color': '#112233', 'custom_domain': 'acme.example.com'},
    }
    p.update(extra)
    return p


@pytest.fixture
def tenant(post, admin):
    return Organization.objects.get(pk=post('/api/v2/tenants/', _payload(), admin, expect=201).data['id'])


@pytest.fixture
def staff_only(user):
    u = user('staff-not-superuser')
    u.is_staff = True
    u.save()
    return u


# ---------------------------------------------------------------- who


def test_superuser_without_is_staff_manages_tenants(get, post, admin):
    assert admin.is_superuser and not admin.is_staff
    get('/api/v2/tenants/', user=admin, expect=200)
    post('/api/v2/tenants/', _payload(), admin, expect=201)


def test_is_staff_alone_is_not_enough(get, post, staff_only, tenant):
    get('/api/v2/tenants/', user=staff_only, expect=403)
    post('/api/v2/tenants/', _payload(name='Evil', admin_username='evil-admin'), staff_only, expect=403)
    get('/api/v2/tenants/%s/' % tenant.pk, user=staff_only, expect=403)


@pytest.mark.parametrize('url', ['/api/v2/tenants/', '/api/v2/tenant_quota_events/', '/api/v2/tenant_isolation_events/'])
def test_auditor_reads_and_nobody_else_sees_tenancy(get, url, org_admin, system_auditor, rando):
    get(url, user=system_auditor, expect=200)
    for u in (org_admin, rando):
        get(url, user=u, expect=403)


def test_auditor_cannot_provision(post, system_auditor):
    post('/api/v2/tenants/', _payload(), system_auditor, expect=403)


def test_tenant_admin_cannot_manage_their_own_tenant(get, patch, tenant):
    from django.contrib.auth.models import User

    tenant_admin = User.objects.get(username='acme-admin')
    get('/api/v2/tenants/%s/' % tenant.pk, user=tenant_admin, expect=403)
    patch('/api/v2/tenants/%s/' % tenant.pk, {'quota': {'max_hosts': 100000}}, tenant_admin, expect=403)


# ---------------------------------------------------------- provisioning


def test_provisioning_creates_org_admin_team_and_usage(tenant):
    from django.contrib.auth.models import User

    assert tenant.is_tenant_root
    assert tenant.tenant_max_concurrent_jobs == 5
    assert tenant.tenant_max_hosts == 100
    assert tenant.tenant_primary_color == '#112233'
    admin = User.objects.get(username='acme-admin')
    assert admin in tenant.admin_role
    assert admin.check_password('correct-horse-1')
    assert tenant.teams.filter(name='Acme Default Team').exists()
    assert tenant.tenant_usage is not None


def test_provisioning_refuses_to_reuse_an_account(post, admin, tenant):
    r = post('/api/v2/tenants/', _payload(name='Other', branding={}), admin, expect=400)
    assert 'already exists' in str(r.data)


@pytest.mark.parametrize(
    'bad',
    [
        {'admin_password': 'short'},
        {'admin_email': 'not-an-email'},
        {'quota': {'max_hosts': -1}},
        {'quota': {'max_hosts': 'lots'}},
        {'branding': {'primary_color': 'red'}},
        {'branding': {'logo_url': 'javascript:alert(1)'}},
    ],
)
def test_provisioning_validates(post, admin, bad):
    post('/api/v2/tenants/', _payload(**bad), admin, expect=400)
    assert not Organization.objects.filter(name='Acme').exists()


def test_custom_domain_is_stored_normalised(post, get, admin):
    post('/api/v2/tenants/', _payload(branding={'custom_domain': 'Acme.Example.COM.'}), admin, expect=201)
    # The branding lookup normalises the Host header; a domain stored as
    # typed never matched it.
    assert get('/api/v2/branding/?host=acme.example.com:443', user=None, expect=200).data['name'] == 'Acme'


def test_custom_domain_belongs_to_one_tenant(post, admin, tenant):
    payload = _payload(name='Copycat', admin_username='copycat-admin', branding={'custom_domain': 'ACME.example.com'})
    post('/api/v2/tenants/', payload, admin, expect=400)


# -------------------------------------------------------------- updating


def test_patch_quota_and_branding(patch, admin, tenant):
    data = patch('/api/v2/tenants/%s/' % tenant.pk, {'quota': {'max_hosts': 250}, 'branding': {'secondary_color': '#abcdef'}}, admin, expect=200).data
    assert data['quota']['max_hosts'] == 250
    assert data['quota']['max_concurrent_jobs'] == 5  # untouched
    assert data['branding']['secondary_color'] == '#abcdef'


@pytest.mark.parametrize(
    'bad',
    [
        {'quota': {'max_hosts': -5}},
        {'quota': {'max_hosts': 'lots'}},
        {'branding': {'primary_color': 'blue'}},
        {'branding': {'logo_url': 'javascript:alert(1)'}},
    ],
)
def test_patch_validates_like_provisioning(patch, admin, tenant, bad):
    # Update used to write whatever arrived: a string quota was a database
    # error (500), a negative one was stored.
    patch('/api/v2/tenants/%s/' % tenant.pk, bad, admin, expect=400)
    tenant.refresh_from_db()
    assert tenant.tenant_max_hosts == 100
    assert tenant.tenant_primary_color == '#112233'


def test_patch_cannot_take_another_tenants_domain(post, patch, admin, tenant):
    other = post('/api/v2/tenants/', _payload(name='Beta', admin_username='beta-admin', branding={}), admin, expect=201).data
    patch('/api/v2/tenants/%s/' % other['id'], {'branding': {'custom_domain': 'acme.example.com'}}, admin, expect=400)


def test_zero_quota_means_unlimited(patch, admin, tenant):
    patch('/api/v2/tenants/%s/' % tenant.pk, {'quota': {'max_hosts': 0}}, admin, expect=200)
    tenant.refresh_from_db()
    assert tenant.tenant_max_hosts is None


# -------------------------------------------------------------- deleting


def test_delete_needs_confirmation(delete, admin, tenant):
    delete('/api/v2/tenants/%s/' % tenant.pk, user=admin, expect=409)
    delete('/api/v2/tenants/%s/?confirm=true' % tenant.pk, user=admin, expect=204)
    assert not Organization.objects.filter(pk=tenant.pk).exists()


def test_delete_refuses_while_jobs_run(delete, admin, tenant):
    from forail.main.models import JobTemplate, Project

    project = Project.objects.create(name='p', organization=tenant, scm_type='git', scm_url='localhost')
    job = JobTemplate.objects.create(name='jt', project=project, playbook='x.yml').create_unified_job()
    job.status = 'running'
    job.save()
    delete('/api/v2/tenants/%s/?confirm=true' % tenant.pk, user=admin, expect=409)


def test_plain_organizations_are_not_tenants(get, delete, admin, organization):
    get('/api/v2/tenants/%s/' % organization.pk, user=admin, expect=404)
    delete('/api/v2/tenants/%s/?confirm=true' % organization.pk, user=admin, expect=404)
    assert organization.pk not in [t['id'] for t in get('/api/v2/tenants/', user=admin, expect=200).data['results']]


def test_recalculate(post, admin, tenant):
    data = post('/api/v2/tenants/%s/recalculate/' % tenant.pk, {}, admin, expect=200).data
    assert data['hosts_count'] == 0
    post('/api/v2/tenants/99999/recalculate/', {}, admin, expect=404)


# ------------------------------------------------------------ audit logs


def test_quota_events_filters(get, admin, tenant):
    TenantQuotaEvent.objects.create(organization=tenant, quota_kind='max_hosts', decision='deny', current_value=101, limit_value=100)
    TenantQuotaEvent.objects.create(organization=tenant, quota_kind='max_concurrent_jobs', decision='allow', current_value=1, limit_value=5)
    assert get('/api/v2/tenant_quota_events/?decision=deny', user=admin, expect=200).data['count'] == 1
    assert get('/api/v2/tenant_quota_events/?organization=%s' % tenant.pk, user=admin, expect=200).data['count'] == 2
    assert get('/api/v2/tenant_quota_events/?since=2020-01-01', user=admin, expect=200).data['count'] == 2
    get('/api/v2/tenant_quota_events/?since=yesterday', user=admin, expect=400)


def test_isolation_events_filters(get, admin, tenant, organization, rando):
    TenantIsolationEvent.objects.create(user=rando, user_organization=organization, accessed_organization=tenant, blocked=True)
    assert get('/api/v2/tenant_isolation_events/?blocked=true', user=admin, expect=200).data['count'] == 1
    assert get('/api/v2/tenant_isolation_events/?blocked=false', user=admin, expect=200).data['count'] == 0
    assert get('/api/v2/tenant_isolation_events/?since=2020-01-01', user=admin, expect=200).data['count'] == 1
    get('/api/v2/tenant_isolation_events/?since=yesterday', user=admin, expect=400)


# --------------------------------------------------------------- branding


def test_branding_is_public_and_minimal(get, tenant):
    data = get('/api/v2/branding/?host=acme.example.com', user=None, expect=200).data
    assert data['name'] == 'Acme' and data['primary_color'] == '#112233'
    # Nothing about quotas or the admin account leaks to the login page.
    assert set(data) <= {'tenant_id', 'name', 'logo_url', 'primary_color', 'secondary_color', 'contact_email'}


def test_branding_for_an_unknown_host(get, tenant):
    get('/api/v2/branding/?host=unknown.example.com', user=None, expect=404)
    get('/api/v2/branding/', user=None, expect=404)
