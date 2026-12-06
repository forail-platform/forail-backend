"""Where the platform may send an outbound webhook.

An org admin chooses the URL and the platform makes the request, from
inside the deployment: without a check the target can be the cloud
metadata service, the platform's own loopback services, or anything else
the backend can reach and the admin cannot. Link-local (cloud metadata),
loopback, unspecified and multicast destinations are always refused.
Private networks are allowed by default -- an on-premises receiver is the
common case -- and refused when OUTBOUND_WEBHOOK_BLOCK_PRIVATE_NETWORKS is
set.

The hostname is checked when the webhook is saved and resolved again
just before each send.
"""

import ipaddress
import socket
from urllib.parse import urlsplit

from django.conf import settings

# Headers a webhook's custom_headers may not set: they belong to the
# request the platform builds, or would redirect it.
RESERVED_HEADERS = {'host', 'content-length', 'content-type', 'transfer-encoding', 'connection', 'x-forail-signature'}


_SHARED_ADDRESS_SPACE = ipaddress.ip_network('100.64.0.0/10')


class DestinationRefused(ValueError):
    pass


def _check_address(addr):
    ip = ipaddress.ip_address(addr)
    if getattr(ip, 'ipv4_mapped', None):
        ip = ip.ipv4_mapped
    if ip.is_link_local or ip.is_loopback or ip.is_unspecified or ip.is_multicast or ip.is_reserved:
        raise DestinationRefused(f'{addr} is not an allowed webhook destination')
    # 100.64.0.0/10 (carrier-grade NAT) is neither public nor is_private.
    internal = ip.is_private or (ip.version == 4 and ip in _SHARED_ADDRESS_SPACE)
    if internal and getattr(settings, 'OUTBOUND_WEBHOOK_BLOCK_PRIVATE_NETWORKS', False):
        raise DestinationRefused(f'{addr} is on a private network, which this platform does not send webhooks to')


def check_url(url, resolve=True):
    """Raise DestinationRefused unless ``url`` is an allowed destination.

    Returns the address to connect to -- the one that was checked -- or
    None when ``resolve`` is False and the host is a name.
    """
    parts = urlsplit(url)
    if parts.scheme not in ('http', 'https') or not parts.hostname:
        raise DestinationRefused('webhook URL must be http:// or https:// with a host')
    host = parts.hostname
    if host == 'localhost' or host.endswith('.localhost'):
        raise DestinationRefused(f'{host} is not an allowed webhook destination')
    try:
        _check_address(host)
        return host
    except ValueError as e:
        if isinstance(e, DestinationRefused):
            raise
    if not resolve:
        return None
    try:
        infos = socket.getaddrinfo(host, parts.port or (443 if parts.scheme == 'https' else 80), proto=socket.IPPROTO_TCP)
    except socket.gaierror as e:
        raise DestinationRefused(f'cannot resolve {host}: {e}')
    for info in infos:
        _check_address(info[4][0])
    return infos[0][4][0]


def post_pinned(url, body, headers, verify=True, timeout=30):
    """POST ``body`` to ``url``, connecting to the address check_url approved.

    Checking a name and then letting the HTTP client resolve it again is
    a DNS-rebinding hole: a name with a zero TTL can answer a public
    address to the check and 169.254.169.254 to the request. So the
    connection goes to the checked IP, with the original name kept for
    the Host header, TLS SNI and certificate verification. Environment
    proxies are not used (they would bypass the check), redirects are not
    followed, and the body of the answer is not read. Returns the status.
    """
    import certifi
    import urllib3

    parts = urlsplit(url)
    address = check_url(url)
    port = parts.port or (443 if parts.scheme == 'https' else 80)
    target = parts.path or '/'
    if parts.query:
        target += '?' + parts.query
    host_header = parts.hostname if parts.port is None else f'{parts.hostname}:{parts.port}'
    if parts.scheme == 'https':
        pool = urllib3.HTTPSConnectionPool(
            address, port=port, server_hostname=parts.hostname, assert_hostname=parts.hostname if verify else False,
            cert_reqs='CERT_REQUIRED' if verify else 'CERT_NONE', ca_certs=certifi.where() if verify else None,
            timeout=timeout, retries=False,
        )
    else:
        pool = urllib3.HTTPConnectionPool(address, port=port, timeout=timeout, retries=False)
    try:
        response = pool.urlopen('POST', target, body=body, headers=dict(headers, Host=host_header), redirect=False, preload_content=False)
        try:
            return response.status
        finally:
            response.release_conn()
    finally:
        pool.close()


def check_headers(headers):
    """Raise DestinationRefused if custom headers try to set a reserved one."""
    if not isinstance(headers, dict):
        raise DestinationRefused('custom_headers must be an object')
    for name, value in headers.items():
        if not isinstance(name, str) or name.strip().lower() in RESERVED_HEADERS or any(c in name for c in '\r\n:'):
            raise DestinationRefused(f'custom header {name!r} is not allowed')
        if not isinstance(value, str) or '\r' in value or '\n' in value:
            raise DestinationRefused(f'custom header {name!r} must be a single-line string')
