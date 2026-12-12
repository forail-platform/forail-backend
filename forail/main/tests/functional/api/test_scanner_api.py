"""IaC scanner API: scan results and who may read them.

A scan result belongs to a job: the scanner ran over that job's project
before it launched, and its findings and raw output quote the project's
files line by line. In AWX a job and its output are visible to whoever can
read its template. Scan results were filtered by organization membership
instead, and a result with no organization was visible to every user.

Scanner CRUD and toggling are covered with the other configuration objects
in test_forail_config_rbac.py.
"""

import pytest

from forail.main.models import JobTemplate, Organization, Project
from forail.main.models.scanner import ScanFinding, ScanResult, Scanner

pytestmark = pytest.mark.django_db


@pytest.fixture
def jt(organization):
    project = Project.objects.create(name='iac', organization=organization, scm_type='git', scm_url='localhost')
    return JobTemplate.objects.create(name='deploy', project=project, playbook='site.yml')


@pytest.fixture
def job(jt):
    return jt.create_unified_job()


@pytest.fixture
def scanner(organization):
    return Scanner.objects.create(name='lint', organization=organization, tool='ansible-lint')


@pytest.fixture
def result(scanner, jt, job, organization):
    sr = ScanResult.objects.create(
        scanner=scanner, scanner_name=scanner.name, unified_job=job, unified_job_template=jt,
        organization=organization, status='blocked', finding_count=1, highest_severity='high',
        raw_output='roles/db/tasks/main.yml:12: password: hunter2',
    )
    ScanFinding.objects.create(scan_result=sr, rule_id='no-plain-secrets', severity='high',
                               file_path='roles/db/tasks/main.yml', line=12, message='plaintext password')
    return sr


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


def test_results_follow_the_jobs_read_access(get, admin, system_auditor, org_admin, template_reader, org_member, outsider, result):
    for u in (admin, system_auditor, org_admin, template_reader):
        assert _ids(get('/api/v2/scan_results/', user=u, expect=200)) == [result.pk]
        get('/api/v2/scan_results/%s/' % result.pk, user=u, expect=200)
    for u in (org_member, outsider):
        assert _ids(get('/api/v2/scan_results/', user=u, expect=200)) == []
        get('/api/v2/scan_results/%s/' % result.pk, user=u, expect=404)


def test_result_with_no_organization_is_not_public(get, admin, org_member, outsider, scanner):
    orphan = ScanResult.objects.create(scanner=scanner, status='ok', raw_output='from a template with no organization')
    assert _ids(get('/api/v2/scan_results/', user=admin, expect=200)) == [orphan.pk]
    for u in (org_member, outsider):
        assert _ids(get('/api/v2/scan_results/', user=u, expect=200)) == []
        get('/api/v2/scan_results/%s/' % orphan.pk, user=u, expect=404)


def test_blocked_launch_result_follows_the_template(get, template_reader, org_member, scanner, jt, organization):
    # Enforcement can stop the launch, leaving a result with no job.
    blocked = ScanResult.objects.create(scanner=scanner, unified_job_template=jt, organization=organization, status='blocked')
    assert _ids(get('/api/v2/scan_results/', user=template_reader, expect=200)) == [blocked.pk]
    assert _ids(get('/api/v2/scan_results/', user=org_member, expect=200)) == []


def test_detail_carries_findings(get, template_reader, result):
    data = get('/api/v2/scan_results/%s/' % result.pk, user=template_reader, expect=200).data
    assert data['finding_count'] == 1
    assert data['highest_severity'] == 'high'


def test_result_filters(get, admin, scanner, result, organization):
    ScanResult.objects.create(scanner=scanner, organization=organization, status='ok')

    def count(query):
        return len(_ids(get('/api/v2/scan_results/?%s' % query, user=admin, expect=200)))

    assert count('') == 2
    assert count('status=blocked') == 1
    assert count('scanner=%s' % scanner.pk) == 2
    assert count('unified_job=%s' % result.unified_job_id) == 1


def test_result_since_rejects_a_bad_date(get, admin, result):
    get('/api/v2/scan_results/?since=yesterday', user=admin, expect=400)


def test_results_are_read_only(post, patch, delete, admin, result):
    post('/api/v2/scan_results/', {'status': 'ok'}, admin, expect=405)
    patch('/api/v2/scan_results/%s/' % result.pk, {'status': 'ok'}, admin, expect=405)
    delete('/api/v2/scan_results/%s/' % result.pk, user=admin, expect=405)


def test_scanner_filters(get, admin, organization, scanner):
    Scanner.objects.create(name='checkov', organization=organization, tool='checkov', enabled=False, applies_to=['job_template'])

    def names(query):
        return sorted(o['name'] for o in get('/api/v2/scanners/?%s' % query, user=admin, expect=200).data['results'])

    assert names('') == ['checkov', 'lint']
    assert names('enabled=false') == ['checkov']
    assert names('tool=ansible-lint') == ['lint']
    assert names('search=chec') == ['checkov']
    # applies_to uses a JSON contains lookup, which the SQLite test database
    # does not support; it runs on PostgreSQL only.


def test_toggle_unknown_scanner_is_404(post, org_admin):
    post('/api/v2/scanners/9999/enable/', {}, org_admin, expect=404)
