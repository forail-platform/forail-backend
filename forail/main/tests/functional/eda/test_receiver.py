"""The public EDA webhook receiver: what an anonymous caller can make it do.

/api/v2/eda_webhooks/<path>/ takes no authentication -- the signature is
the authentication -- so everything before the signature check is open to
anyone who knows a rule's path, and the path is in every GitHub or GitLab
webhook configuration that points here.
"""

import hashlib
import hmac
import json

import pytest
from django.test import RequestFactory
from django.urls import resolve

from forail.main.models.eda import EventLog, EventRule
from forail.main.tasks import eda as eda_tasks

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def no_dispatch(mocker):
    return mocker.patch.object(eda_tasks.evaluate_event_rule, 'delay')


def _rule(organization, source_type='webhook_generic', path='hook'):
    return EventRule.objects.create(name=path, organization=organization, webhook_path=path, source_type=source_type,
                                    actions=[], conditions=[])


def _post(path, body, **meta):
    if not isinstance(body, bytes):
        body = json.dumps(body).encode()
    url = '/api/v2/eda_webhooks/%s/' % path
    request = RequestFactory().post(url, data=body, content_type='application/json', **meta)
    match = resolve(url)
    return match.func(request, *match.args, **match.kwargs)


def _signed(rule, payload, **meta):
    body = json.dumps(payload).encode() if not isinstance(payload, bytes) else payload
    sig = hmac.new(rule.webhook_key.encode(), body, hashlib.sha256).hexdigest()
    return _post(rule.webhook_path, body, HTTP_X_FORAIL_SIGNATURE='sha256=' + sig, **meta)


def test_signed_event_is_logged_and_queued(organization, no_dispatch):
    rule = _rule(organization)
    r = _signed(rule, {'event_type': 'deploy', 'event_id': 'e-1'}, REMOTE_ADDR='203.0.113.7')
    assert r.status_code == 202
    log = EventLog.objects.get(event_rule=rule)
    assert (log.status, log.event_type, log.event_guid, log.source_ip) == ('received', 'deploy', 'e-1', '203.0.113.7')
    no_dispatch.assert_called_once_with(log.pk)


def test_unknown_or_disabled_rule_is_403(organization):
    rule = _rule(organization)
    rule.enabled = False
    rule.save()
    assert _signed(rule, {}).status_code == 403
    assert _post('no-such-path', {}).status_code == 403


def test_bad_signature_logs_the_attempt_but_not_the_body(organization):
    rule = _rule(organization)
    r = _post(rule.webhook_path, {'junk': 'x' * 10000}, HTTP_X_FORAIL_SIGNATURE='sha256=deadbeef')
    assert r.status_code == 403
    log = EventLog.objects.get(event_rule=rule)
    assert log.status == 'signature_failed'
    # Anyone can post here; storing what they post let them fill the database.
    assert log.payload == {}


def test_oversized_body_is_refused_before_anything_is_stored(organization):
    rule = _rule(organization)
    r = _post(rule.webhook_path, b'{"a": "' + b'x' * 1_100_000 + b'"}', HTTP_X_FORAIL_SIGNATURE='sha256=deadbeef')
    assert r.status_code == 413
    assert not EventLog.objects.exists()


def test_gitlab_token_is_never_stored(organization):
    # For GitLab the "signature" is the rule's webhook key itself, and the
    # event logs are readable far more widely than the key.
    rule = _rule(organization, source_type='webhook_gitlab')
    for token in (rule.webhook_key, 'wrong-token'):
        _post(rule.webhook_path, {'object_kind': 'push'}, HTTP_X_GITLAB_TOKEN=token, HTTP_X_GITLAB_EVENT='Push Hook')
    logs = EventLog.objects.filter(event_rule=rule)
    assert {log.status for log in logs} == {'received', 'signature_failed'}
    for log in logs:
        assert 'X-Gitlab-Token' not in log.headers
        assert rule.webhook_key not in json.dumps(log.headers)


@pytest.mark.parametrize('forwarded', ['not-an-ip', '203.0.113.9', "1.2.3.4'; drop table"])
def test_caller_cannot_choose_the_recorded_address(organization, forwarded):
    # The first X-Forwarded-For entry was trusted: a fake address was
    # recorded as fact, and a non-address made the insert fail with a 500.
    rule = _rule(organization)
    r = _post(rule.webhook_path, {}, HTTP_X_FORAIL_SIGNATURE='sha256=bad', HTTP_X_FORWARDED_FOR=forwarded, REMOTE_ADDR='198.51.100.1')
    assert r.status_code == 403
    assert EventLog.objects.get(event_rule=rule).source_ip == '198.51.100.1'


@pytest.mark.parametrize('payload', [[1, 2, 3], 'just a string', 42])
def test_signed_non_object_payload_is_a_400(organization, payload):
    rule = _rule(organization)
    assert _signed(rule, payload).status_code == 400


def test_pagerduty_message_that_is_not_an_object(organization):
    rule = _rule(organization, source_type='pagerduty')
    assert _signed(rule, {'messages': ['not-a-dict']}).status_code == 202


def test_long_headers_are_cut_to_fit(organization):
    rule = _rule(organization)
    assert _signed(rule, {}, HTTP_X_REQUEST_ID='r' * 1000).status_code == 202
    assert len(EventLog.objects.get(event_rule=rule).event_guid) == 256


def test_redelivery_while_the_first_is_queued_is_not_fired_twice(organization, no_dispatch):
    rule = _rule(organization)
    assert _signed(rule, {'event_id': 'same'}, HTTP_X_REQUEST_ID='same').status_code == 202
    r = _signed(rule, {'event_id': 'same'}, HTTP_X_REQUEST_ID='same')
    assert r.status_code == 202 and r.data == {'message': 'Event previously received.'}
    assert EventLog.objects.filter(event_rule=rule).count() == 1
    assert no_dispatch.call_count == 1


def test_throttle_is_claimed_once_by_concurrent_events(organization):
    # Two workers evaluating two events at once both loaded the rule before
    # either had fired, both saw is_throttled() == False, and both fired.
    rule = _rule(organization)
    rule.throttle_seconds = 300
    rule.save()
    first, second = EventRule.objects.get(pk=rule.pk), EventRule.objects.get(pk=rule.pk)
    assert first.is_throttled() is False and second.is_throttled() is False
    assert first.claim_firing() is True
    assert second.claim_firing() is False


def test_unthrottled_rule_always_fires(organization):
    rule = _rule(organization)
    assert rule.claim_firing() is True
    assert rule.claim_firing() is True


def _github(rule, body, **headers):
    return _post(rule.webhook_path, body, HTTP_X_GITHUB_EVENT='push', HTTP_X_GITHUB_DELIVERY='d-%d' % len(headers), **headers)


def test_github_sha256_signature(organization):
    rule = _rule(organization, source_type='webhook_github')
    body = json.dumps({'ref': 'refs/heads/main'}).encode()
    sig = hmac.new(rule.webhook_key.encode(), body, hashlib.sha256).hexdigest()
    assert _github(rule, body, HTTP_X_HUB_SIGNATURE_256='sha256=' + sig).status_code == 202


def test_github_unknown_algorithm_is_not_treated_as_sha1(organization):
    rule = _rule(organization, source_type='webhook_github')
    body = json.dumps({'ref': 'refs/heads/main'}).encode()
    sha1_sig = hmac.new(rule.webhook_key.encode(), body, hashlib.sha1).hexdigest()
    # Any prefix but sha256 used to select SHA-1.
    assert _github(rule, body, HTTP_X_HUB_SIGNATURE='md5=' + sha1_sig).status_code == 403
    # Legacy sha1= is accepted only when no SHA-256 signature was sent.
    assert _github(rule, body, HTTP_X_HUB_SIGNATURE='sha1=' + sha1_sig).status_code == 202


def test_a_lost_dispatch_does_not_swallow_redeliveries_for_ever(organization, no_dispatch):
    from datetime import timedelta

    from django.utils.timezone import now

    rule = _rule(organization)
    _signed(rule, {'event_id': 'x'}, HTTP_X_REQUEST_ID='x')
    # The dispatcher never ran it: still 'received', an hour later.
    EventLog.objects.filter(event_rule=rule).update(created=now() - timedelta(hours=1))
    r = _signed(rule, {'event_id': 'x'}, HTTP_X_REQUEST_ID='x')
    assert r.data == {'message': 'Event received and queued for processing.'}
    assert no_dispatch.call_count == 2


def test_long_guids_are_deduplicated_too(organization, no_dispatch):
    rule = _rule(organization)
    _signed(rule, {}, HTTP_X_REQUEST_ID='g' * 400)
    assert _signed(rule, {}, HTTP_X_REQUEST_ID='g' * 400).data == {'message': 'Event previously received.'}
    assert no_dispatch.call_count == 1
