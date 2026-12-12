"""Drift detection API: who sees fact snapshots and detections, and who acts on them.

A fact snapshot is a copy of everything Ansible gathered about a host --
packages, users, mounts, environment variables. In AWX those facts are
visible to whoever can read the host's inventory, and nobody else. The drift
views used to filter by organization membership instead, so any member of
the organization read the facts of every host in it, including inventories
they had no role on.

The cast: ``org_member`` belongs to the organization but has no role on the
inventory; ``reader`` can read the inventory; ``updater`` can update it;
``outsider`` is in another organization.
"""

import csv
import io
from datetime import timedelta

import pytest
from django.utils.timezone import now

from forail.main.models import Organization
from forail.main.models.drift import DriftAlert, DriftAlertRule, DriftDetection, HostFactSnapshot

pytestmark = pytest.mark.django_db


@pytest.fixture
def reader(user, organization, inventory):
    u = user('inventory-reader')
    organization.member_role.members.add(u)
    inventory.read_role.members.add(u)
    return u


@pytest.fixture
def updater(user, organization, inventory):
    u = user('inventory-updater')
    organization.member_role.members.add(u)
    inventory.update_role.members.add(u)
    return u


@pytest.fixture
def outsider(user):
    org = Organization.objects.create(name='other-org')
    u = user('outsider')
    org.member_role.members.add(u)
    return u


def _snapshot(host, facts):
    return HostFactSnapshot.objects.create(
        host=host, inventory=host.inventory, organization=host.inventory.organization, facts=facts
    )


@pytest.fixture
def snapshots(host):
    before = _snapshot(host, {'ansible_distribution': 'Ubuntu', 'packages': {'openssl': '3.0.2'}})
    after = _snapshot(host, {'ansible_distribution': 'Ubuntu', 'packages': {'openssl': '3.0.13'}, 'secret_env': 'x'})
    return before, after


@pytest.fixture
def detection(host, snapshots):
    before, after = snapshots
    return DriftDetection.objects.create(
        host=host,
        inventory=host.inventory,
        organization=host.inventory.organization,
        snapshot_before=before,
        snapshot_after=after,
        category='packages',
        severity='high',
        fact_path='packages.openssl',
        summary='openssl 3.0.2 -> 3.0.13',
        detail={'diff_type': 'changed'},
    )


def _ids(response):
    return [o['id'] for o in response.data['results']]


# ---------------------------------------------------------------- snapshots


def test_snapshots_follow_inventory_read_access(get, admin, system_auditor, reader, org_member, outsider, snapshots):
    pks = sorted(s.pk for s in snapshots)
    for u in (admin, system_auditor, reader):
        assert sorted(_ids(get('/api/v2/fact_snapshots/', user=u, expect=200))) == pks
        get('/api/v2/fact_snapshots/%s/' % pks[0], user=u, expect=200)
    for u in (org_member, outsider):
        assert _ids(get('/api/v2/fact_snapshots/', user=u, expect=200)) == []
        get('/api/v2/fact_snapshots/%s/' % pks[0], user=u, expect=404)


def test_org_admin_sees_snapshots_through_the_inventory(get, org_admin, snapshots):
    assert len(_ids(get('/api/v2/fact_snapshots/', user=org_admin, expect=200))) == 2


def test_snapshot_detail_carries_the_facts(get, reader, snapshots):
    data = get('/api/v2/fact_snapshots/%s/' % snapshots[1].pk, user=reader, expect=200).data
    assert data['facts']['packages']['openssl'] == '3.0.13'


def test_snapshot_filters(get, admin, host, inventory, snapshots):
    other_host = inventory.hosts.create(name='other-host')
    _snapshot(other_host, {})
    assert len(_ids(get('/api/v2/fact_snapshots/', user=admin, expect=200))) == 3
    assert len(_ids(get('/api/v2/fact_snapshots/?host=%s' % host.pk, user=admin, expect=200))) == 2
    assert len(_ids(get('/api/v2/fact_snapshots/?inventory=%s' % inventory.pk, user=admin, expect=200))) == 3


def test_snapshots_are_read_only(post, patch, delete, admin, snapshots):
    post('/api/v2/fact_snapshots/', {'facts': {}}, admin, expect=405)
    patch('/api/v2/fact_snapshots/%s/' % snapshots[0].pk, {'facts': {}}, admin, expect=405)
    delete('/api/v2/fact_snapshots/%s/' % snapshots[0].pk, user=admin, expect=405)


def test_anonymous_gets_nothing(get, snapshots):
    get('/api/v2/fact_snapshots/', user=None, expect=401)
    get('/api/v2/drift_detections/', user=None, expect=401)


# --------------------------------------------------------------- detections


def test_detections_follow_inventory_read_access(get, admin, reader, org_member, outsider, detection):
    for u in (admin, reader):
        assert _ids(get('/api/v2/drift_detections/', user=u, expect=200)) == [detection.pk]
        get('/api/v2/drift_detections/%s/' % detection.pk, user=u, expect=200)
    for u in (org_member, outsider):
        assert _ids(get('/api/v2/drift_detections/', user=u, expect=200)) == []
        get('/api/v2/drift_detections/%s/' % detection.pk, user=u, expect=404)


def test_detection_filters(get, admin, host, detection):
    DriftDetection.objects.create(host=host, inventory=host.inventory, organization=host.inventory.organization,
                                  snapshot_after=detection.snapshot_after, category='users', severity='low', fact_path='users.bob')

    def count(query):
        return len(_ids(get('/api/v2/drift_detections/?%s' % query, user=admin, expect=200)))

    assert count('') == 2
    assert count('category=packages') == 1
    assert count('severity=low') == 1
    assert count('search=openssl') == 1
    assert count('acknowledged=false') == 2
    assert count('acknowledged=true') == 0
    assert count('host=%s' % host.pk) == 2


def test_host_drift_history_is_scoped(get, admin, reader, org_member, host, detection):
    url = '/api/v2/hosts/%s/drift/' % host.pk
    assert _ids(get(url, user=admin, expect=200)) == [detection.pk]
    assert _ids(get(url, user=reader, expect=200)) == [detection.pk]
    assert _ids(get(url, user=org_member, expect=200)) == []


# -------------------------------------------------------------- acknowledge


def test_acknowledge_needs_update_on_the_inventory(post, reader, updater, outsider, detection):
    url = '/api/v2/drift_detections/%s/acknowledge/' % detection.pk
    post(url, {}, outsider, expect=404)
    # Reading the inventory is not enough to clear a drift someone else must look at.
    post(url, {}, reader, expect=403)
    detection.refresh_from_db()
    assert detection.acknowledged is False

    r = post(url, {}, updater, expect=200)
    assert r.data == {'acknowledged': True}
    detection.refresh_from_db()
    assert detection.acknowledged is True
    assert detection.acknowledged_by == updater
    assert detection.acknowledged_at is not None


def test_org_admin_and_superuser_acknowledge(post, admin, org_admin, detection):
    post('/api/v2/drift_detections/%s/acknowledge/' % detection.pk, {}, org_admin, expect=200)
    post('/api/v2/drift_detections/%s/acknowledge/' % detection.pk, {}, admin, expect=200)


def test_system_auditor_cannot_acknowledge(post, system_auditor, detection):
    post('/api/v2/drift_detections/%s/acknowledge/' % detection.pk, {}, system_auditor, expect=403)


# ------------------------------------------------------------------ summary


def test_summary_counts_what_the_user_can_see(get, admin, reader, org_member, host, detection):
    DriftDetection.objects.create(host=host, inventory=host.inventory, organization=host.inventory.organization,
                                  snapshot_after=detection.snapshot_after, category='users', severity='low',
                                  fact_path='users.bob', acknowledged=True)
    data = get('/api/v2/drift_detections/summary/', user=reader, expect=200).data
    assert data['total_drift_items'] == 2
    assert data['unacknowledged_count'] == 1
    assert data['total_hosts_with_drift'] == 1
    assert data['by_category'] == {'packages': 1, 'users': 1}
    assert data['by_severity'] == {'high': 1, 'low': 1}
    assert get('/api/v2/drift_detections/summary/', user=org_member, expect=200).data['total_drift_items'] == 0


def test_summary_window(get, admin, detection):
    DriftDetection.objects.filter(pk=detection.pk).update(detected_at=now() - timedelta(days=10))
    assert get('/api/v2/drift_detections/summary/', user=admin, expect=200).data['total_drift_items'] == 0
    assert get('/api/v2/drift_detections/summary/?days=30', user=admin, expect=200).data['total_drift_items'] == 1


@pytest.mark.parametrize('days', ['abc', '-1', '0', '100000'])
def test_summary_rejects_a_bad_window(get, admin, detection, days):
    # Used to be int() on the raw parameter: a 500 for anything but a number.
    get('/api/v2/drift_detections/summary/?days=%s' % days, user=admin, expect=400)


# ------------------------------------------------------------------ compare


def test_compare_two_snapshots(post, reader, snapshots):
    before, after = snapshots
    data = post('/api/v2/drift_detections/compare/', {'snapshot_a': before.pk, 'snapshot_b': after.pk}, reader, expect=200).data
    assert data['diff_count'] == len(data['diffs']) >= 1
    # Top-level keys only: nested volatile data would be noise.
    assert {d['fact_path'] for d in data['diffs']} == {'packages', 'secret_env'}


def test_compare_needs_both(post, reader, snapshots):
    post('/api/v2/drift_detections/compare/', {'snapshot_a': snapshots[0].pk}, reader, expect=400)


@pytest.mark.parametrize('bad', ['abc', '1.5', [1]])
def test_compare_rejects_a_bad_id(post, reader, snapshots, bad):
    post('/api/v2/drift_detections/compare/', {'snapshot_a': snapshots[0].pk, 'snapshot_b': bad}, reader, expect=400)


def test_compare_cannot_reach_another_inventory(post, org_member, outsider, snapshots):
    payload = {'snapshot_a': snapshots[0].pk, 'snapshot_b': snapshots[1].pk}
    post('/api/v2/drift_detections/compare/', payload, org_member, expect=404)
    post('/api/v2/drift_detections/compare/', payload, outsider, expect=404)


# ------------------------------------------------------------------- export


def _rows(response):
    return list(csv.reader(io.StringIO(response.content.decode())))


def test_export_csv(get, reader, detection):
    r = get('/api/v2/drift_detections/export/', user=reader, expect=200)
    assert r['Content-Type'].startswith('text/csv')
    rows = _rows(r)
    assert rows[0][:3] == ['ID', 'Host', 'Detected At']
    assert rows[1][0] == str(detection.pk)
    assert rows[1][1] == 'single-host'
    assert rows[1][7] == 'changed'
    assert rows[1][8] == 'No'


def test_export_is_scoped(get, org_member, detection):
    assert len(_rows(get('/api/v2/drift_detections/export/', user=org_member, expect=200))) == 1  # header only


def test_export_neutralises_spreadsheet_formulas(get, admin, host, detection):
    # A fact path or summary comes from the managed host. Opened in a
    # spreadsheet, a cell starting with = + - @ is a formula.
    DriftDetection.objects.filter(pk=detection.pk).update(summary='=HYPERLINK("http://evil/","x")', fact_path='+cmd')
    row = _rows(get('/api/v2/drift_detections/export/', user=admin, expect=200))[1]
    assert row[5] == "'+cmd"
    assert row[6].startswith("'=")


@pytest.mark.parametrize('param', ['date_from', 'date_to'])
def test_export_rejects_a_bad_date(get, admin, detection, param):
    get('/api/v2/drift_detections/export/?%s=yesterday' % param, user=admin, expect=400)


def test_list_rejects_a_bad_date(get, admin, detection):
    get('/api/v2/drift_detections/?detected_at__gte=yesterday', user=admin, expect=400)


# ------------------------------------------------------------------- alerts


@pytest.fixture
def rule(organization):
    return DriftAlertRule.objects.create(name='openssl-watch', organization=organization)


def test_alerts_about_a_host_follow_the_host(get, admin, reader, org_member, outsider, host, rule):
    alert = DriftAlert.objects.create(alert_rule=rule, alert_rule_name=rule.name, host=host,
                                      organization=host.inventory.organization, drift_count=3)
    for u in (admin, reader):
        assert _ids(get('/api/v2/drift_alerts/', user=u, expect=200)) == [alert.pk]
        get('/api/v2/drift_alerts/%s/' % alert.pk, user=u, expect=200)
    for u in (org_member, outsider):
        assert _ids(get('/api/v2/drift_alerts/', user=u, expect=200)) == []
        get('/api/v2/drift_alerts/%s/' % alert.pk, user=u, expect=404)


def test_rule_level_alerts_follow_the_organization(get, org_member, outsider, organization, rule):
    alert = DriftAlert.objects.create(alert_rule=rule, alert_rule_name=rule.name, organization=organization)
    assert _ids(get('/api/v2/drift_alerts/', user=org_member, expect=200)) == [alert.pk]
    assert _ids(get('/api/v2/drift_alerts/', user=outsider, expect=200)) == []


def test_alert_filters(get, admin, host, rule):
    a = DriftAlert.objects.create(alert_rule=rule, host=host, organization=host.inventory.organization, notification_status='sent')
    DriftAlert.objects.create(alert_rule=rule, host=host, organization=host.inventory.organization, notification_status='failed')
    assert len(_ids(get('/api/v2/drift_alerts/?alert_rule=%s' % rule.pk, user=admin, expect=200))) == 2
    assert _ids(get('/api/v2/drift_alerts/?notification_status=sent', user=admin, expect=200)) == [a.pk]


def test_toggle_unknown_rule_is_404(post, org_admin):
    post('/api/v2/drift_alert_rules/9999/disable/', {}, org_admin, expect=404)


def test_toggle_flips_enabled(post, get, org_admin, rule):
    assert post('/api/v2/drift_alert_rules/%s/disable/' % rule.pk, {}, org_admin, expect=200).data == {'enabled': False}
    rule.refresh_from_db()
    assert rule.enabled is False
    post('/api/v2/drift_alert_rules/%s/enable/' % rule.pk, {}, org_admin, expect=200)
    rule.refresh_from_db()
    assert rule.enabled is True


# ------------------------------------------------------------- rule targets


@pytest.fixture
def foreign_inventory():
    return Organization.objects.create(name='elsewhere').inventories.create(name='foreign-inv')


@pytest.fixture
def foreign_notification_template():
    from forail.main.models import NotificationTemplate

    org = Organization.objects.create(name='notify-elsewhere')
    return NotificationTemplate.objects.create(
        name='their-slack', organization=org, notification_type='webhook',
        notification_configuration={'url': 'https://hooks.example/them', 'username': '', 'password': '', 'headers': {}},
    )


def test_rule_cannot_watch_an_inventory_its_author_cannot_read(post, patch, organization, org_admin, rule, foreign_inventory):
    payload = {'name': 'peek', 'organization': organization.pk, 'inventory': foreign_inventory.pk}
    post('/api/v2/drift_alert_rules/', payload, org_admin, expect=403)
    patch('/api/v2/drift_alert_rules/%s/' % rule.pk, {'inventory': foreign_inventory.pk}, org_admin, expect=403)


def test_rule_can_watch_its_own_inventory(post, organization, org_admin, inventory):
    post('/api/v2/drift_alert_rules/', {'name': 'mine', 'organization': organization.pk, 'inventory': inventory.pk}, org_admin, expect=201)


def test_rule_cannot_send_through_another_organizations_notifier(post, patch, organization, org_admin, rule, foreign_notification_template):
    # The template carries the other organization's webhook URL or SMTP
    # credentials; attaching it would send through them.
    payload = {'name': 'noisy', 'organization': organization.pk, 'notification_template': foreign_notification_template.pk}
    post('/api/v2/drift_alert_rules/', payload, org_admin, expect=403)
    patch('/api/v2/drift_alert_rules/%s/' % rule.pk, {'notification_template': foreign_notification_template.pk}, org_admin, expect=403)


def test_rule_can_send_through_its_own_notifier(post, organization, org_admin):
    from forail.main.models import NotificationTemplate

    nt = NotificationTemplate.objects.create(
        name='our-slack', organization=organization, notification_type='webhook',
        notification_configuration={'url': 'https://hooks.example/us', 'username': '', 'password': '', 'headers': {}},
    )
    post('/api/v2/drift_alert_rules/', {'name': 'ok', 'organization': organization.pk, 'notification_template': nt.pk}, org_admin, expect=201)


def test_resaving_a_rule_with_its_notifier_unchanged(put, get, organization, org_admin, admin, foreign_notification_template):
    # A superuser attached another organization's notifier. The org admin
    # editing the rule sends it back unchanged; that is not a new choice.
    rule = DriftAlertRule.objects.create(name='kept', organization=organization, notification_template=foreign_notification_template)
    data = get('/api/v2/drift_alert_rules/%s/' % rule.pk, user=org_admin, expect=200).data
    payload = {k: data[k] for k in ('name', 'organization', 'notification_template', 'severity_min', 'categories')}
    payload['description'] = 'edited'
    put('/api/v2/drift_alert_rules/%s/' % rule.pk, payload, org_admin, expect=200)


def test_notifier_without_an_organization_is_a_403_not_a_500(post, organization, org_admin):
    from forail.main.models import NotificationTemplate

    nt = NotificationTemplate.objects.create(name='orphan', organization=None, notification_type='webhook',
                                             notification_configuration={'url': 'https://h.example/', 'username': '', 'password': '', 'headers': {}})
    post('/api/v2/drift_alert_rules/', {'name': 'x', 'organization': organization.pk, 'notification_template': nt.pk}, org_admin, expect=403)
