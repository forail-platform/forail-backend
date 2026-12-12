"""Self-service portal: submitting, approving and seeing service requests.

A catalog item lets members of an organization launch a template they
have no role on, optionally after an approver signs off. The cast:

- ``requester`` and ``colleague``: plain members of the organization;
- ``approver``: on the item's approver team, not an org admin;
- ``org_admin``: approves when the item names no team;
- ``outsider``: in another organization.

A request carries the requester's answers, survey passwords included, so
who may read one matters as much as who may approve it.
"""

import pytest

from forail.main.models import JobTemplate, Organization, Project, Team, UnifiedJob
from forail.main.models.service_catalog import ServiceCatalogItem, ServiceRequest

pytestmark = pytest.mark.django_db

SURVEY = {
    'name': 'db', 'description': '',
    'spec': [
        {'type': 'text', 'variable': 'db_name', 'question_name': 'Name', 'required': True, 'default': ''},
        {'type': 'password', 'variable': 'db_password', 'question_name': 'Password', 'required': True, 'default': ''},
    ],
}


@pytest.fixture(autouse=True)
def no_dispatch(mocker):
    # Launching goes as far as creating the job; nothing is dispatched.
    return mocker.patch.object(UnifiedJob, 'signal_start', return_value=True)


@pytest.fixture
def jt(organization):
    project = Project.objects.create(name='portal', organization=organization, scm_type='git', scm_url='localhost')
    return JobTemplate.objects.create(name='new-database', project=project, playbook='db.yml', survey_enabled=True, survey_spec=SURVEY)


@pytest.fixture
def approver_team(organization):
    return Team.objects.create(name='dba', organization=organization)


@pytest.fixture
def item(organization, jt, approver_team):
    return ServiceCatalogItem.objects.create(
        name='Database', organization=organization, job_template=jt, requires_approval=True, approver_team=approver_team
    )


@pytest.fixture
def instant_item(organization, jt):
    return ServiceCatalogItem.objects.create(name='Database now', organization=organization, job_template=jt)


def _member(user, organization, name):
    u = user(name)
    organization.member_role.members.add(u)
    return u


@pytest.fixture
def requester(user, organization):
    return _member(user, organization, 'requester')


@pytest.fixture
def colleague(user, organization):
    return _member(user, organization, 'colleague')


@pytest.fixture
def approver(user, organization, approver_team):
    u = _member(user, organization, 'approver')
    approver_team.member_role.members.add(u)
    return u


@pytest.fixture
def outsider(user):
    u = user('outsider')
    Organization.objects.create(name='other-org').member_role.members.add(u)
    return u


def _submit(post, item, user, expect=201, **extra):
    payload = {'extra_vars': {'db_name': 'orders', 'db_password': 'hunter2'}, 'justification': 'new service'}
    payload.update(extra)
    return post('/api/v2/service_catalog_items/%s/submit/' % item.pk, payload, user, expect=expect)


@pytest.fixture
def pending(post, item, requester):
    return ServiceRequest.objects.get(pk=_submit(post, item, requester).data['id'])


def _ids(response):
    return [o['id'] for o in response.data['results']]


# ------------------------------------------------------------------- submit


def test_member_submits_and_waits_for_approval(post, item, requester):
    data = _submit(post, item, requester).data
    assert data['status'] == 'pending_approval'
    assert data['requested_by'] == requester.pk
    assert data['unified_job'] is None


def test_item_without_approval_launches_at_once(post, instant_item, requester, no_dispatch):
    data = _submit(post, instant_item, requester).data
    assert data['status'] == 'running'
    job = UnifiedJob.objects.get(pk=data['unified_job'])
    assert job.created_by == requester
    assert no_dispatch.called


def test_outsider_and_disabled_items_are_404(post, item, requester, outsider):
    _submit(post, item, outsider, expect=404)
    item.enabled = False
    item.save()
    _submit(post, item, requester, expect=404)


def test_launch_data_shows_the_survey(get, item, requester, outsider):
    data = get('/api/v2/service_catalog_items/%s/launch_data/' % item.pk, user=requester, expect=200).data
    assert data['survey_enabled'] is True
    assert [q['variable'] for q in data['survey_spec']['spec']] == ['db_name', 'db_password']
    get('/api/v2/service_catalog_items/%s/launch_data/' % item.pk, user=outsider, expect=404)


# ------------------------------------------------------------------ approve


def test_approver_team_member_approves(post, pending, approver, no_dispatch):
    data = post('/api/v2/service_requests/%s/approve/' % pending.pk, {}, approver, expect=200).data
    assert data['status'] == 'running'
    assert data['approved_by'] == approver.pk
    assert no_dispatch.called


def test_org_admin_approves_when_no_team_is_named(post, item, requester, org_admin):
    item.approver_team = None
    item.save()
    sr = _submit(post, item, requester).data
    post('/api/v2/service_requests/%s/approve/' % sr['id'], {}, org_admin, expect=200)


def test_others_cannot_approve(post, pending, colleague, org_auditor):
    # A refusal used to be a 400 -- "bad request" -- for a request that was
    # fine; the user simply may not approve it. The org auditor reads the
    # request, so it is a 403; a colleague cannot see it at all.
    post('/api/v2/service_requests/%s/approve/' % pending.pk, {}, org_auditor, expect=403)
    post('/api/v2/service_requests/%s/reject/' % pending.pk, {'reason': 'no'}, org_auditor, expect=403)
    post('/api/v2/service_requests/%s/approve/' % pending.pk, {}, colleague, expect=404)
    pending.refresh_from_db()
    assert pending.status == 'pending_approval'


def test_outsider_cannot_even_find_the_request(post, pending, outsider):
    post('/api/v2/service_requests/%s/approve/' % pending.pk, {}, outsider, expect=404)
    post('/api/v2/service_requests/%s/reject/' % pending.pk, {}, outsider, expect=404)


def test_requester_cannot_approve_their_own_request(post, item, approver):
    # Four eyes: an approver who asks for something still needs someone else.
    sr = _submit(post, item, approver).data
    post('/api/v2/service_requests/%s/approve/' % sr['id'], {}, approver, expect=403)
    assert ServiceRequest.objects.get(pk=sr['id']).status == 'pending_approval'


def test_superuser_may_approve_anything(post, item, admin):
    sr = _submit(post, item, admin).data
    post('/api/v2/service_requests/%s/approve/' % sr['id'], {}, admin, expect=200)


def test_reject_records_the_reason(post, pending, approver):
    data = post('/api/v2/service_requests/%s/reject/' % pending.pk, {'reason': 'use the shared cluster'}, approver, expect=200).data
    assert data['status'] == 'rejected'
    assert data['rejection_reason'] == 'use the shared cluster'
    assert data['unified_job'] is None


def test_only_pending_requests_can_be_decided(post, pending, approver):
    post('/api/v2/service_requests/%s/reject/' % pending.pk, {}, approver, expect=200)
    post('/api/v2/service_requests/%s/approve/' % pending.pk, {}, approver, expect=400)


def test_pending_approvals_inbox(get, pending, approver, colleague, org_admin, admin):
    assert _ids(get('/api/v2/service_requests/pending_approvals/', user=approver, expect=200)) == [pending.pk]
    assert _ids(get('/api/v2/service_requests/pending_approvals/', user=admin, expect=200)) == [pending.pk]
    # The item names a team, so the org admin is not its approver.
    assert _ids(get('/api/v2/service_requests/pending_approvals/', user=org_admin, expect=200)) == []
    assert _ids(get('/api/v2/service_requests/pending_approvals/', user=colleague, expect=200)) == []


# ------------------------------------------------------------------ reading


def test_who_reads_a_request(get, pending, requester, approver, org_admin, org_auditor, system_auditor, colleague, outsider):
    url = '/api/v2/service_requests/%s/' % pending.pk
    for u in (requester, approver, org_admin, org_auditor, system_auditor):
        get(url, user=u, expect=200)
    # A colleague in the same organization has no business with my answers.
    for u in (colleague, outsider):
        get(url, user=u, expect=404)


def test_who_lists_requests(get, pending, requester, approver, org_admin, colleague, outsider, item):
    for u in (requester, approver, org_admin):
        assert _ids(get('/api/v2/service_requests/', user=u, expect=200)) == [pending.pk]
        assert _ids(get('/api/v2/service_catalog_items/%s/requests/' % item.pk, user=u, expect=200)) == [pending.pk]
    for u in (colleague, outsider):
        assert _ids(get('/api/v2/service_requests/', user=u, expect=200)) == []
        assert _ids(get('/api/v2/service_catalog_items/%s/requests/' % item.pk, user=u, expect=200)) == []


def test_mine_filter(get, pending, post, item, colleague, approver):
    _submit(post, item, colleague)
    assert len(_ids(get('/api/v2/service_requests/', user=approver, expect=200))) == 2
    assert _ids(get('/api/v2/service_requests/?mine=1', user=colleague, expect=200)) != [pending.pk]


# ---------------------------------------------------------------- passwords


def test_survey_password_is_never_returned(get, post, item, requester, approver):
    sr = _submit(post, item, requester).data
    assert sr['extra_vars'] == {'db_name': 'orders', 'db_password': '$encrypted$'}
    for u in (requester, approver):
        assert get('/api/v2/service_requests/%s/' % sr['id'], user=u, expect=200).data['extra_vars']['db_password'] == '$encrypted$'


def test_survey_password_is_encrypted_at_rest(post, item, requester):
    sr = ServiceRequest.objects.get(pk=_submit(post, item, requester).data['id'])
    assert sr.extra_vars['db_name'] == 'orders'
    assert sr.extra_vars['db_password'].startswith('$encrypted$')
    assert 'hunter2' not in str(sr.extra_vars)


def test_job_still_gets_the_password(post, pending, approver):
    post('/api/v2/service_requests/%s/approve/' % pending.pk, {}, approver, expect=200)
    pending.refresh_from_db()
    job = pending.unified_job.get_real_instance()
    # The job keeps it the AWX way: encrypted in extra_vars, decrypted only
    # when the playbook runs.
    assert job.survey_passwords == {'db_password': '$encrypted$'}
    from forail.main.utils.encryption import decrypt_value, get_encryption_key
    import json

    stored = json.loads(job.extra_vars)['db_password']
    assert decrypt_value(get_encryption_key('value', pk=None), stored) == 'hunter2'


# ----------------------------------------------------------------- deleting


def test_requester_withdraws_a_pending_request(delete, pending, requester):
    delete('/api/v2/service_requests/%s/' % pending.pk, user=requester, expect=204)
    assert not ServiceRequest.objects.filter(pk=pending.pk).exists()


def test_org_admin_deletes_a_request(delete, pending, org_admin):
    delete('/api/v2/service_requests/%s/' % pending.pk, user=org_admin, expect=204)


def test_others_cannot_delete(delete, pending, colleague, system_auditor, outsider):
    delete('/api/v2/service_requests/%s/' % pending.pk, user=colleague, expect=404)
    delete('/api/v2/service_requests/%s/' % pending.pk, user=outsider, expect=404)
    # Read-only everywhere else; read-only here.
    delete('/api/v2/service_requests/%s/' % pending.pk, user=system_auditor, expect=403)
    assert ServiceRequest.objects.filter(pk=pending.pk).exists()


def test_running_request_cannot_be_deleted(delete, post, instant_item, requester):
    sr = _submit(post, instant_item, requester).data
    delete('/api/v2/service_requests/%s/' % sr['id'], user=requester, expect=400)


def test_an_answer_cannot_arrive_already_encrypted(post, item, requester):
    # Garbage made approve() crash with a 500; a real ciphertext lifted from
    # elsewhere would have been decrypted into the job.
    r = _submit(post, item, requester, expect=400, extra_vars={'db_name': 'x', 'db_password': '$encrypted$AESCBC$Z0FBQUFB'})
    assert 'already encrypted' in r.data['detail']
    assert not ServiceRequest.objects.exists()


def test_workflow_node_survey_passwords_are_protected(post, get, organization, requester, admin):
    from forail.main.models import WorkflowJobTemplate

    wfjt = WorkflowJobTemplate.objects.create(name='provision', organization=organization)
    node = wfjt.workflow_job_template_nodes.create(identifier='db', survey_enabled=True, survey_spec=SURVEY)
    wf_item = ServiceCatalogItem.objects.create(name='Stack', organization=organization, workflow_job_template=wfjt, requires_approval=True)
    data = _submit(post, wf_item, requester, extra_vars={}, node_survey_data={'db': {'db_name': 'o', 'db_password': 'hunter2'}}).data
    assert data['node_survey_data'] == {'db': {'db_name': 'o', 'db_password': '$encrypted$'}}
    stored = ServiceRequest.objects.get(pk=data['id']).node_survey_data
    assert stored['db']['db_password'].startswith('$encrypted$') and 'hunter2' not in str(stored)
    assert ServiceRequest.objects.get(pk=data['id']).decrypted_node_survey_data()['db']['db_password'] == 'hunter2'
    assert node.pk

