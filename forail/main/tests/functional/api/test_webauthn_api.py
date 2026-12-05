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


# ------------------------------------------------------- organization MFA


@pytest.fixture
def strict_org(alice):
    org = Organization.objects.create(name='strict', webauthn_required='all')
    org.member_role.members.add(alice)
    return org


def test_required_key_actually_blocks_the_api(strict_org, alice):
    # The middleware used to flag the session and let every request
    # through, leaving enforcement to a frontend page nothing navigated to.
    c = _client(alice)
    r = c.get('/api/v2/organizations/')
    assert r.status_code == 403
    assert r.json()['mfa_required'] is True
    # What the sign-in flow itself needs stays reachable.
    assert c.get('/api/v2/me/').status_code == 200
    assert c.post('/api/v2/webauthn/authenticate/begin/', {}, format='json').status_code == 200


def test_mfa_begin_offers_the_pending_users_keys(strict_org, key):
    c = _client(key.user)
    c.get('/api/v2/organizations/')  # flags the session
    opts = c.post('/api/v2/webauthn/authenticate/begin/', {}, format='json').json()
    assert [cr['id'] for cr in opts['allowCredentials']] == [CRED_B64]


def test_satisfying_mfa_sticks(strict_org, key, assertion_ok):
    # Completing the assertion cleared the flag, and the very next request
    # set it again: the user could never get past the challenge.
    c = _client(key.user)
    assert c.get('/api/v2/organizations/').status_code == 403
    c.post('/api/v2/webauthn/authenticate/begin/', {}, format='json')
    assert c.post('/api/v2/webauthn/authenticate/complete/', _assertion(), format='json').json()['mfa_satisfied'] is True
    assert c.get('/api/v2/organizations/').status_code == 200
    assert c.get('/api/v2/organizations/').status_code == 200


def test_admins_only_requirement_covers_implicit_admins(user, key):
    # Org admins hold admin_role, which implies member_role without a row
    # in member_role.members. The middleware only looked at that row.
    org = Organization.objects.create(name='admins-only', webauthn_required='admins')
    org.admin_role.members.add(key.user)
    assert _client(key.user).get('/api/v2/organizations/').status_code == 403


def test_no_requirement_no_challenge(alice):
    assert _client(alice).get('/api/v2/organizations/').status_code == 200


def test_basic_auth_is_no_way_around_a_required_key(strict_org, alice):
    # The middleware only sees session logins; Basic auth is resolved later,
    # inside DRF, and used to go straight through.
    alice.set_password('alice-pw-1')
    alice.save()
    c = _client()
    c.credentials(HTTP_AUTHORIZATION='Basic ' + __import__('base64').b64encode(b'alice:alice-pw-1').decode())
    # A 401, as for a wrong password. (The API's request setup swallows
    # the authentication error's own message; the refusal is logged.)
    assert c.get('/api/v2/organizations/').status_code == 401


def test_basic_auth_still_works_without_a_requirement(bob):
    bob.set_password('bob-pw-1')
    bob.save()
    c = _client()
    c.credentials(HTTP_AUTHORIZATION='Basic ' + __import__('base64').b64encode(b'bob:bob-pw-1').decode())
    assert c.get('/api/v2/organizations/').status_code == 200


def test_turning_the_requirement_on_reaches_existing_sessions(alice, mocker):
    org = Organization.objects.create(name='later', webauthn_required='none')
    org.member_role.members.add(alice)
    c = _client(alice)
    assert c.get('/api/v2/organizations/').status_code == 200
    org.webauthn_required = 'all'
    org.save()
    # "Not required" is trusted for a minute, not for the life of the session.
    clock = mocker.patch('forail.main.middleware.time.time', return_value=__import__('time').time() + 120)
    assert c.get('/api/v2/organizations/').status_code == 403
    assert clock.called


def test_challenge_reachable_under_the_optional_url_prefix(strict_org, alice, settings):
    settings.OPTIONAL_API_URLPATTERN_PREFIX = 'forail'
    from forail.main.middleware import WebAuthnMfaEnforcementMiddleware

    assert '/api/forail/v2/webauthn/' in WebAuthnMfaEnforcementMiddleware(lambda r: None)._safe_paths()


def test_passwordless_requires_user_verification(key, assertion_ok):
    # Before passwordless sign-in worked at all this did not matter; now a
    # key alone would be both factors.
    c = _client()
    opts = c.post('/api/v2/webauthn/authenticate/begin/', {}, format='json').json()
    assert opts['userVerification'] == 'required'
    c.post('/api/v2/webauthn/authenticate/complete/', _assertion(), format='json')
    assert assertion_ok.call_args.kwargs['require_user_verification'] is True


def test_second_factor_only_needs_presence(strict_org, key, assertion_ok):
    c = _client(key.user)
    c.get('/api/v2/organizations/')
    opts = c.post('/api/v2/webauthn/authenticate/begin/', {}, format='json').json()
    assert opts['userVerification'] == 'preferred'
    c.post('/api/v2/webauthn/authenticate/complete/', _assertion(), format='json')
    assert assertion_ok.call_args.kwargs['require_user_verification'] is False
