"""EDA API: event logs, and bad input to the EDA list views.

Rule and webhook CRUD is covered with the other configuration objects in
test_forail_config_rbac.py; the public receiver in eda/test_receiver.py.
"""

import pytest

from forail.main.models import Organization
from forail.main.models.eda import EventLog, EventRule

pytestmark = pytest.mark.django_db


@pytest.fixture
def rule(organization):
    return EventRule.objects.create(name='alerts', organization=organization, webhook_path='alerts', actions=[], conditions=[])


@pytest.fixture
def event(rule):
    return EventLog.objects.create(event_rule=rule, event_type='alert', status='received',
                                   payload={'labels': {'db_password_hint': 'in vault'}}, headers={'X-Request-Id': 'r1'})


@pytest.fixture
def outsider(user):
    u = user('outsider')
    Organization.objects.create(name='other-org').member_role.members.add(u)
    return u


def _ids(r):
    return [o['id'] for o in r.data['results']]


def test_members_list_events_without_payloads(get, org_member, event):
    r = get('/api/v2/event_logs/', user=org_member, expect=200)
    assert _ids(r) == [event.pk]
    assert 'payload' not in r.data['results'][0]


def test_payload_is_for_admins_and_auditors(get, admin, system_auditor, org_admin, org_auditor, org_member, outsider, event):
    for u in (admin, system_auditor, org_admin, org_auditor):
        assert get('/api/v2/event_logs/%s/' % event.pk, user=u, expect=200).data['payload']['labels']
    for u in (org_member, outsider):
        get('/api/v2/event_logs/%s/' % event.pk, user=u, expect=404)


def test_other_organizations_list_nothing(get, outsider, event):
    assert _ids(get('/api/v2/event_logs/', user=outsider, expect=200)) == []


def test_event_log_filters(get, admin, rule, event):
    EventLog.objects.create(event_rule=rule, status='signature_failed')
    assert len(_ids(get('/api/v2/event_logs/?event_rule=%s' % rule.pk, user=admin, expect=200))) == 2
    assert _ids(get('/api/v2/event_logs/?status=received', user=admin, expect=200)) == [event.pk]
    assert len(_ids(get('/api/v2/event_logs/?created__gte=2020-01-01', user=admin, expect=200))) == 2


@pytest.mark.parametrize(
    'url',
    [
        '/api/v2/event_logs/?event_rule=abc',
        '/api/v2/event_logs/?created__gte=garbage',
        '/api/v2/event_rules/?organization=abc',
        '/api/v2/outbound_webhooks/?organization=abc',
        '/api/v2/fact_snapshots/?host=abc',
        '/api/v2/drift_alerts/?alert_rule=abc',
        '/api/v2/scan_results/?scanner=abc',
        '/api/v2/policy_decisions/?policy=abc',
        '/api/v2/service_requests/?catalog_item=abc',
        '/api/v2/tenant_isolation_events/?user=abc',
    ],
)
def test_a_non_numeric_id_is_a_400_not_a_500(get, admin, url):
    get(url, user=admin, expect=400)


@pytest.mark.parametrize('target', ['abc', [1], {'id': 1}, True, -3])
def test_an_action_target_that_is_not_an_id_is_a_400(post, organization, org_admin, target):
    # The access check looked the target up before the serializer ran, so
    # filter(pk='abc') raised and the create was a 500.
    payload = {'name': 'r', 'organization': organization.pk, 'webhook_path': 'r', 'source_type': 'webhook_generic',
               'actions': [{'action_type': 'launch_job_template', 'target_id': target}]}
    post('/api/v2/event_rules/', payload, org_admin, expect=400)


def test_action_extra_vars_must_be_an_object(post, organization, admin):
    from forail.main.models import JobTemplate, Project

    project = Project.objects.create(name='p', organization=organization, scm_type='git', scm_url='localhost')
    jt = JobTemplate.objects.create(name='jt', project=project, playbook='x.yml')
    payload = {'name': 'r', 'organization': organization.pk, 'webhook_path': 'r', 'source_type': 'webhook_generic',
               'actions': [{'action_type': 'launch_job_template', 'target_id': jt.pk, 'extra_vars': 'a=b'}]}
    post('/api/v2/event_rules/', payload, admin, expect=400)


def test_unicode_digits_are_not_ids(get, admin):
    # '²'.isdigit() is True and int('²') raises: a 500 that the first fix missed.
    get('/api/v2/fact_snapshots/?host=%C2%B2', user=admin, expect=400)
