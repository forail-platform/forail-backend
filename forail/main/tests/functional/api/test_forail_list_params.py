"""Query parameters that Forail's list views read themselves.

Every list view also runs the generic field-lookup filter from
django-ansible-base, which rejects a parameter that is not a field of the
model with a 400 ("ServiceRequest has no field named 'mine'"). So a view
that reads its own ``?mine=`` or ``?since=`` never got to: the request was
refused first. The UI sends both -- the "My requests" page, and the date
pickers on scan results, policy decisions and the tenant audit logs -- and
all of them were broken.
"""

import pytest

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize(
    'url',
    [
        '/api/v2/service_requests/?mine=1',
        '/api/v2/scan_results/?since=2026-01-01',
        '/api/v2/policy_decisions/?since=2026-01-01T00:00:00Z',
    ],
)
def test_view_specific_parameters_are_accepted(get, admin, url):
    get(url, user=admin, expect=200)


@pytest.mark.parametrize(
    'url',
    [
        '/api/v2/scan_results/?since=yesterday',
        '/api/v2/policy_decisions/?since=yesterday',
    ],
)
def test_a_bad_since_is_a_400_not_a_500(get, admin, url):
    r = get(url, user=admin, expect=400)
    assert 'since' in r.data


def test_applies_to_is_left_to_the_view():
    # The view filters the JSON list with a contains lookup. The generic
    # filter turned ?applies_to=job_template into an exact match against the
    # whole list, which never matches, so the filter always came back
    # empty. SQLite cannot run the contains lookup, so this checks the
    # wiring rather than the query.
    from forail.api.views.policy import PolicyList
    from forail.api.views.scanner import ScannerList

    assert 'applies_to' in ScannerList.rest_filters_reserved_names
    assert 'applies_to' in PolicyList.rest_filters_reserved_names
