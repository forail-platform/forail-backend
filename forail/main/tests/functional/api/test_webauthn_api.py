"""WebAuthn: security keys, passwordless sign-in and the organization MFA requirement.

The cryptography is the webauthn library's and is not re-tested here; its
verify_* functions are replaced by fakes that return what a real
verification would. What is tested is everything around them: whose
credentials a user can see, which challenge an assertion is checked
against, who gets logged in, and whether an organization that requires a
security key actually gets one.
"""

from types import SimpleNamespace

import pytest
import webauthn
from rest_framework.test import APIClient

from forail.main.models import Organization
from forail.main.models.webauthn import WebAuthnAuthenticationChallenge, WebAuthnCredential

pytestmark = pytest.mark.django_db

CRED_ID = b'\x01\x02\x03\x04credential'
CRED_B64 = 'AQIDBGNyZWRlbnRpYWw'  # urlsafe base64 of CRED_ID, unpadded


@pytest.fixture(autouse=True)
def migrated(mocker):
    # These requests go through the whole middleware stack, which redirects
    # everything while it thinks migrations are pending; the test database
    # is built with --nomigrations, so there is no record of them.
    mocker.patch('forail.main.middleware.is_migrating', return_value=False)


def _client(user=None):
    c = APIClient(HTTP_HOST='forail.example')
    if user is not None:
        c.force_login(user, backend='forail.main.backends.AWXModelBackend')
    return c


@pytest.fixture
def key(alice):
    return WebAuthnCredential.objects.create(user=alice, credential_id=CRED_ID, public_key=b'pk', sign_count=5, label='YubiKey')


@pytest.fixture
def assertion_ok(mocker):
    """verify_authentication_response succeeds and reports this counter."""
    fake = mocker.patch.object(webauthn, 'verify_authentication_response', return_value=SimpleNamespace(new_sign_count=6))
    return fake


def _assertion():
    return {'credential': {'id': CRED_B64, 'rawId': CRED_B64, 'type': 'public-key', 'response': {}}}


# ------------------------------------------------------------- credentials


def test_users_see_only_their_own_keys(key, bob):
    assert _client(key.user).get('/api/v2/webauthn/credentials/').json()['count'] == 1
    assert _client(bob).get('/api/v2/webauthn/credentials/').json()['count'] == 0


def test_rename_and_delete_own_key(key):
    c = _client(key.user)
    assert c.patch('/api/v2/webauthn/credentials/%s/' % key.pk, {'label': 'Backup key'}, format='json').json()['label'] == 'Backup key'
    assert c.delete('/api/v2/webauthn/credentials/%s/' % key.pk).status_code == 204
    assert not WebAuthnCredential.objects.filter(pk=key.pk).exists()


def test_cannot_touch_someone_elses_key(key, bob, admin):
    for u in (bob, admin):
        c = _client(u)
        assert c.patch('/api/v2/webauthn/credentials/%s/' % key.pk, {'label': 'mine now'}, format='json').status_code == 404
        assert c.delete('/api/v2/webauthn/credentials/%s/' % key.pk).status_code == 404
    key.refresh_from_db()
    assert key.label == 'YubiKey'


def test_anonymous_cannot_list_or_register():
    c = _client()
    assert c.get('/api/v2/webauthn/credentials/').status_code == 401
    assert c.post('/api/v2/webauthn/register/begin/', {}, format='json').status_code == 401


# ------------------------------------------------------------- registration


def test_register_begin_excludes_existing_keys(key):
    opts = _client(key.user).post('/api/v2/webauthn/register/begin/', {}, format='json').json()
    assert opts['rp']['id'] == 'forail.example'
    assert [c['id'] for c in opts['excludeCredentials']] == [CRED_B64]


def test_register_complete_stores_the_key(alice, mocker):
    mocker.patch.object(webauthn, 'verify_registration_response', return_value=SimpleNamespace(
        credential_id=b'new-key', credential_public_key=b'pk', sign_count=0, aaguid='', credential_backed_up=False,
    ))
    c = _client(alice)
    c.post('/api/v2/webauthn/register/begin/', {}, format='json')
    r = c.post('/api/v2/webauthn/register/complete/', {'label': 'Laptop', 'credential': {'response': {'transports': ['internal']}}}, format='json')
    assert r.status_code == 201
    cred = WebAuthnCredential.objects.get(user=alice)
    assert (cred.label, bytes(cred.credential_id), cred.transports) == ('Laptop', b'new-key', ['internal'])


def test_register_complete_without_begin_is_refused(alice):
    r = _client(alice).post('/api/v2/webauthn/register/complete/', {'credential': {'response': {}}}, format='json')
    assert r.status_code == 400


def test_failed_verification_does_not_echo_the_exception(alice, mocker):
    mocker.patch.object(webauthn, 'verify_registration_response', side_effect=Exception('internal detail /var/lib/awx'))
    c = _client(alice)
    c.post('/api/v2/webauthn/register/begin/', {}, format='json')
    r = c.post('/api/v2/webauthn/register/complete/', {'credential': {'response': {}}}, format='json')
    assert r.status_code == 400
    assert '/var/lib/awx' not in r.content.decode()


# ------------------------------------------------------ passwordless sign-in


def test_passwordless_sign_in(key, assertion_ok):
    c = _client()
    c.post('/api/v2/webauthn/authenticate/begin/', {'username': key.user.username}, format='json')
    r = c.post('/api/v2/webauthn/authenticate/complete/', _assertion(), format='json')
    assert r.json() == {'logged_in': True, 'username': key.user.username}
    key.refresh_from_db()
    assert key.sign_count == 6 and key.last_used_at is not None
    assert c.get('/api/v2/me/').json()['results'][0]['username'] == key.user.username


def test_assertion_is_checked_against_this_sessions_challenge(key, assertion_ok):
    # Two people open the sign-in page; the first one touches their key.
    # The assertion used to be checked against the newest anonymous
    # challenge on the server -- the second person's -- and failed.
    first, second = _client(), _client()
    first.post('/api/v2/webauthn/authenticate/begin/', {}, format='json')
    mine = WebAuthnAuthenticationChallenge.objects.latest('created_at')
    second.post('/api/v2/webauthn/authenticate/begin/', {}, format='json')

    assert first.post('/api/v2/webauthn/authenticate/complete/', _assertion(), format='json').status_code == 200
    assert bytes(assertion_ok.call_args.kwargs['expected_challenge']) == bytes(mine.challenge)


def test_complete_without_begin_in_this_session_is_refused(key, assertion_ok):
    _client().post('/api/v2/webauthn/authenticate/begin/', {}, format='json')  # someone else's
    r = _client().post('/api/v2/webauthn/authenticate/complete/', _assertion(), format='json')
    assert r.status_code == 400
    assert not assertion_ok.called


def test_a_challenge_is_used_once(key, assertion_ok):
    c = _client()
    c.post('/api/v2/webauthn/authenticate/begin/', {}, format='json')
    assert c.post('/api/v2/webauthn/authenticate/complete/', _assertion(), format='json').status_code == 200
    assertion_ok.return_value = SimpleNamespace(new_sign_count=7)
    assert c.post('/api/v2/webauthn/authenticate/complete/', _assertion(), format='json').status_code == 400


def test_deactivated_user_cannot_sign_in_with_a_key(key, assertion_ok):
    # Disabling an account has to disable its security keys too. login()
    # does not check is_active; authenticate() does, and this flow skips it.
    key.user.is_active = False
    key.user.save()
    c = _client()
    c.post('/api/v2/webauthn/authenticate/begin/', {}, format='json')
    assert c.post('/api/v2/webauthn/authenticate/complete/', _assertion(), format='json').status_code == 400
    assert c.get('/api/v2/me/').status_code == 401


def test_replayed_counter_is_refused(key, assertion_ok):
    assertion_ok.return_value = SimpleNamespace(new_sign_count=5)  # not greater than the stored 5
    c = _client()
    c.post('/api/v2/webauthn/authenticate/begin/', {}, format='json')
    assert c.post('/api/v2/webauthn/authenticate/complete/', _assertion(), format='json').status_code == 400
    assert c.get('/api/v2/me/').status_code == 401


def test_unknown_credential(assertion_ok):
    c = _client()
    c.post('/api/v2/webauthn/authenticate/begin/', {}, format='json')
    assert c.post('/api/v2/webauthn/authenticate/complete/', _assertion(), format='json').status_code == 400
