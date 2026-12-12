"""Policy decisions: who may read what a launch was checked against.

A decision stores the OPA input for the launch -- the job's extra_vars,
inventory, limit and who launched it. The API filtered decisions by
organization membership, and a decision with no organization was visible
to every user. They now follow the job, like job output does in AWX.

Policy CRUD and toggling are covered with the other configuration objects
in test_forail_config_rbac.py.
"""

import pytest

from forail.main.models import JobTemplate, Organization, Project
from forail.main.models.policy import Policy, PolicyDecision

pytestmark = pytest.mark.django_db


@pytest.fixture
def jt(organization):
    project = Project.objects.create(name='p', organization=organization, scm_type='git', scm_url='localhost')
    return JobTemplate.objects.create(name='deploy', project=project, playbook='site.yml')


@pytest.fixture
def decision(organization, jt):
    policy = Policy.objects.create(name='no-prod-fridays', organization=organization, rego_module='package forail.x')
    return PolicyDecision.objects.create(
        policy=policy, policy_name=policy.name, decision='deny', unified_job=jt.create_unified_job(),
        unified_job_template=jt, organization=organization, message='denied',
        context={'extra_vars': {'api_token': 'abc123'}},
    )


@pytest.fixture
def template_reader(user, organization, jt):
    u = user('template-reader')
    organization.member_role.members.add(u)
    jt.read_role.members.add(u)
    return u


@pytest.fixture
def outsider(user):
    u = user('outsider')
    Organization.objects.create(name='other-org').member_role.members.add(u)
    return u


def _ids(response):
    return [o['id'] for o in response.data['results']]


def test_decisions_follow_the_job(get, admin, system_auditor, org_admin, template_reader, org_member, outsider, decision):
    for u in (admin, system_auditor, org_admin, template_reader):
        assert _ids(get('/api/v2/policy_decisions/', user=u, expect=200)) == [decision.pk]
        get('/api/v2/policy_decisions/%s/' % decision.pk, user=u, expect=200)
    for u in (org_member, outsider):
        assert _ids(get('/api/v2/policy_decisions/', user=u, expect=200)) == []
        get('/api/v2/policy_decisions/%s/' % decision.pk, user=u, expect=404)


def test_decision_with_no_organization_is_not_public(get, org_member, outsider):
    orphan = PolicyDecision.objects.create(policy_name='global', decision='allow', context={'extra_vars': {'k': 'v'}})
    for u in (org_member, outsider):
        get('/api/v2/policy_decisions/%s/' % orphan.pk, user=u, expect=404)


def test_blocked_launch_follows_the_template(get, template_reader, org_member, organization, jt):
    blocked = PolicyDecision.objects.create(policy_name='x', decision='deny', unified_job_template=jt, organization=organization)
    assert _ids(get('/api/v2/policy_decisions/', user=template_reader, expect=200)) == [blocked.pk]
    assert _ids(get('/api/v2/policy_decisions/', user=org_member, expect=200)) == []


def test_decision_filters(get, admin, decision, organization):
    PolicyDecision.objects.create(policy_name='other', decision='allow', organization=organization)
    assert len(_ids(get('/api/v2/policy_decisions/', user=admin, expect=200))) == 2
    assert _ids(get('/api/v2/policy_decisions/?decision=deny', user=admin, expect=200)) == [decision.pk]
    assert _ids(get('/api/v2/policy_decisions/?policy=%s' % decision.policy_id, user=admin, expect=200)) == [decision.pk]
