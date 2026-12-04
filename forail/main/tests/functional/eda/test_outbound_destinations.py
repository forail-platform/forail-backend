"""Outbound webhooks: where an org admin can make the platform send a request.

The admin picks the URL; the platform's backend makes the request from
inside the deployment. Without a check that is a way to reach the cloud
metadata service or the platform's own loopback services, and to read the
answers back through last_status / last_error.
"""

import pytest
import requests
from django.test import override_settings

from forail.main.models.eda import OutboundWebhook
from forail.main.tasks import eda as eda_tasks
from forail.main.utils import outbound

pytestmark = pytest.mark.django_db


def _payload(org, url, **extra):
    p = {'name': 'hook', 'organization': org.pk, 'target_url': url, 'events': ['job.failed']}
    p.update(extra)
    return p


@pytest.mark.parametrize(
    'url',
    [
        'http://169.254.169.254/latest/meta-data/',
        'http://[fe80::1]/',
        'http://127.0.0.1:8013/',
        'http://localhost/api/v2/',
        'http://app.localhost/',
        'http://[::1]/',
        'http://0.0.0.0/',
        'ftp://files.example.com/',
    ],
)
def test_refused_destinations(post, organization, org_admin, url):
    post('/api/v2/outbound_webhooks/', _payload(organization, url), org_admin, expect=400)


def test_private_networks_are_allowed_unless_blocked(post, organization, org_admin):
    post('/api/v2/outbound_webhooks/', _payload(organization, 'https://10.20.30.40/hook'), org_admin, expect=201)
    with override_settings(OUTBOUND_WEBHOOK_BLOCK_PRIVATE_NETWORKS=True):
        post('/api/v2/outbound_webhooks/', _payload(organization, 'https://10.20.30.41/hook', name='other'), org_admin, expect=400)


@pytest.mark.parametrize('headers', [{'Host': 'internal'}, {'X-Forail-Signature': 'forged'}, {'X-Ok': 'a\r\nInjected: 1'}, {'Content-Length': '0'}, 'Authorization: x'])
def test_reserved_or_malformed_custom_headers(post, organization, org_admin, headers):
    post('/api/v2/outbound_webhooks/', _payload(organization, 'https://hooks.example.com/', custom_headers=headers), org_admin, expect=400)


def test_ordinary_custom_header_is_fine(post, organization, org_admin):
    post('/api/v2/outbound_webhooks/', _payload(organization, 'https://hooks.example.com/', custom_headers={'Authorization': 'Bearer t'}), org_admin, expect=201)


# ------------------------------------------------------------------ sending


class _Response:
    def __init__(self, status=200, redirect=False):
        self.status_code = status
        self.is_redirect = redirect

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))

    def close(self):
        pass


@pytest.fixture
def hook(organization):
    return OutboundWebhook.objects.create(name='h', organization=organization, url='https://hooks.example.com/x', events=['job.failed'])


def test_name_that_now_resolves_to_metadata_is_refused_at_send(hook, mocker):
    # Saved while hooks.example.com pointed somewhere public; resolved
    # again before every send.
    mocker.patch.object(outbound.socket, 'getaddrinfo', return_value=[(2, 1, 6, '', ('169.254.169.254', 443))])
    post = mocker.patch.object(requests, 'post')
    eda_tasks.send_outbound_webhook(hook.pk, {'event_type': 'test'})
    assert not post.called
    hook.refresh_from_db()
    assert hook.last_status == 'failed' and '169.254.169.254' in hook.last_error


def test_redirects_are_not_followed(hook, mocker):
    mocker.patch.object(outbound.socket, 'getaddrinfo', return_value=[(2, 1, 6, '', ('93.184.216.34', 443))])
    post = mocker.patch.object(requests, 'post', return_value=_Response(302, redirect=True))
    eda_tasks.send_outbound_webhook(hook.pk, {'event_type': 'test'})
    assert post.call_args.kwargs['allow_redirects'] is False
    hook.refresh_from_db()
    assert hook.last_status == 'failed' and 'redirect' in hook.last_error


def test_successful_send_is_signed(hook, mocker):
    mocker.patch.object(outbound.socket, 'getaddrinfo', return_value=[(2, 1, 6, '', ('93.184.216.34', 443))])
    post = mocker.patch.object(requests, 'post', return_value=_Response(204))
    eda_tasks.send_outbound_webhook(hook.pk, {'event_type': 'test'})
    assert post.call_args.kwargs['headers']['X-Forail-Signature'].startswith('sha256=')
    hook.refresh_from_db()
    assert hook.last_status == 'success'


# ------------------------------------------------------------------ headers


def test_header_values_are_never_shown(post, get, organization, org_admin, org_member):
    pk = post('/api/v2/outbound_webhooks/', _payload(organization, 'https://hooks.example.com/', custom_headers={'Authorization': 'Bearer s3cret'}),
              org_admin, expect=201).data['id']
    for u in (org_admin, org_member):
        data = get('/api/v2/outbound_webhooks/%s/' % pk, user=u, expect=200).data
        assert data['custom_headers'] == {'Authorization': '$encrypted$'}
        assert 's3cret' not in str(get('/api/v2/outbound_webhooks/', user=u, expect=200).data)
    assert OutboundWebhook.objects.get(pk=pk).custom_headers == {'Authorization': 'Bearer s3cret'}


def test_sending_the_mask_back_keeps_the_value(post, patch, organization, org_admin):
    pk = post('/api/v2/outbound_webhooks/', _payload(organization, 'https://hooks.example.com/', custom_headers={'Authorization': 'Bearer s3cret'}),
              org_admin, expect=201).data['id']
    patch('/api/v2/outbound_webhooks/%s/' % pk, {'custom_headers': {'Authorization': '$encrypted$', 'X-Team': 'ops'}}, org_admin, expect=200)
    assert OutboundWebhook.objects.get(pk=pk).custom_headers == {'Authorization': 'Bearer s3cret', 'X-Team': 'ops'}
    patch('/api/v2/outbound_webhooks/%s/' % pk, {'custom_headers': {'Authorization': 'Bearer new'}}, org_admin, expect=200)
    assert OutboundWebhook.objects.get(pk=pk).custom_headers == {'Authorization': 'Bearer new'}


# -------------------------------------------------------------- signing key


def test_signing_key_is_retrievable_by_admins_only(get, post, organization, org_admin, org_member, org_auditor, system_auditor, hook):
    url = '/api/v2/outbound_webhooks/%s/webhook_key/' % hook.pk
    key = get(url, user=org_admin, expect=200).data['webhook_key']
    assert key == OutboundWebhook.objects.get(pk=hook.pk).webhook_key
    for u in (org_member, org_auditor, system_auditor):
        get(url, user=u, expect=403)
        post(url, {}, u, expect=403)


def test_rotating_the_signing_key(post, org_admin, hook):
    old = hook.webhook_key
    new = post('/api/v2/outbound_webhooks/%s/webhook_key/' % hook.pk, {}, org_admin, expect=201).data['webhook_key']
    assert new != old and OutboundWebhook.objects.get(pk=hook.pk).webhook_key == new


def test_related_points_at_the_key(get, org_admin, hook):
    assert get('/api/v2/outbound_webhooks/%s/' % hook.pk, user=org_admin, expect=200).data['related']['webhook_key'].endswith('/webhook_key/')


def test_the_mask_is_not_a_value(post, patch, organization, org_admin):
    # A new header, or one renamed, has nothing stored to keep.
    post('/api/v2/outbound_webhooks/', _payload(organization, 'https://hooks.example.com/', custom_headers={'Authorization': '$encrypted$'}),
         org_admin, expect=400)
    pk = post('/api/v2/outbound_webhooks/', _payload(organization, 'https://hooks.example.com/', custom_headers={'Authorization': 'Bearer t'}),
              org_admin, expect=201).data['id']
    patch('/api/v2/outbound_webhooks/%s/' % pk, {'custom_headers': {'X-Renamed': '$encrypted$'}}, org_admin, expect=400)
    assert OutboundWebhook.objects.get(pk=pk).custom_headers == {'Authorization': 'Bearer t'}


def test_masked_headers_do_not_follow_a_new_destination(post, patch, organization, org_admin):
    pk = post('/api/v2/outbound_webhooks/', _payload(organization, 'https://hooks.example.com/a', custom_headers={'Authorization': 'Bearer s3cret'}),
              org_admin, expect=201).data['id']
    # Same host, new path: the mask still keeps the value.
    patch('/api/v2/outbound_webhooks/%s/' % pk, {'target_url': 'https://hooks.example.com/b', 'custom_headers': {'Authorization': '$encrypted$'}}, org_admin, expect=200)
    # Another host: the secret has to be typed again.
    patch('/api/v2/outbound_webhooks/%s/' % pk, {'target_url': 'https://collector.example.net/', 'custom_headers': {'Authorization': '$encrypted$'}}, org_admin, expect=400)
    assert OutboundWebhook.objects.get(pk=pk).url == 'https://hooks.example.com/b'
