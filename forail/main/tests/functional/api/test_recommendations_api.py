"""Recommendations: platform-wide advice, for the people who run the platform.

The engine counts things across the whole installation -- every
organization's projects (by name), every tenant's quota usage, whether the
``admin`` account still has the password ``admin`` -- and the endpoint
handed the result to any authenticated user. Telling every user of the
platform that admin/admin works is the opposite of the advice itself.
"""

import pytest

from forail.main.models import Organization, Project
from forail.main.recommendations import engine

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def fresh_context():
    engine._CACHE.update(ts=0.0, ctx=None)
    yield
    engine._CACHE.update(ts=0.0, ctx=None)


@pytest.fixture
def default_admin(user):
    u = user('admin', True)
    u.set_password('admin')
    u.save()
    return u


def _ids(response):
    return [r['id'] for r in response.data['results']]


def test_superuser_and_auditor_get_recommendations(get, default_admin, system_auditor):
    for u in (default_admin, system_auditor):
        assert 'default_admin_password' in _ids(get('/api/v2/recommendations/', user=u, expect=200))


def test_everyone_else_gets_none(get, default_admin, org_admin, rando):
    for u in (org_admin, rando):
        r = get('/api/v2/recommendations/', user=u, expect=200)
        # An empty list rather than a 403: the dashboard widget asks for
        # every user and simply shows nothing.
        assert r.data == {'count': 0, 'results': []}


def test_anonymous_is_refused(get):
    get('/api/v2/recommendations/', user=None, expect=401)


def test_scope_filter(get, default_admin):
    results = get('/api/v2/recommendations/?scope=dashboard', user=default_admin, expect=200).data['results']
    assert results and {r['scope'] for r in results} == {'dashboard'}


def test_tenant_near_its_job_quota(get, admin):
    from forail.main.models.tenancy import TenantUsage

    tenant = Organization.objects.create(name='Acme', is_tenant_root=True, tenant_max_concurrent_jobs=10)
    TenantUsage.objects.create(organization=tenant, concurrent_jobs_count=9)
    # The engine read an attribute that does not exist on Organization, so
    # usage was always 0 and this never fired.
    assert 'tenant_near_quota' in _ids(get('/api/v2/recommendations/?scope=tenancy', user=admin, expect=200))


def test_project_names_do_not_reach_other_organizations(get, rando):
    Project.objects.create(name='secret-merger-playbooks', organization=Organization.objects.create(name='hq'), scm_type='git', scm_url='localhost')
    r = get('/api/v2/recommendations/', user=rando, expect=200)
    assert 'secret-merger-playbooks' not in str(r.data)
