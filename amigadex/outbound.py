"""Requests to addresses the site did not choose.

Anyone can submit an address on /submit, and the crawler follows the links it finds: none of them may lead inside the
network Amigadex runs in (the machine itself, its neighbours, a cloud host's metadata service). The check is made on the
address the connection really reached, before anything is sent: a redirect or a DNS name that points inside is caught too.
"""

import ipaddress

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool


class PrivateAddress(OSError):
    """The address is not on the public internet."""


def is_public(address):
    ip = ipaddress.ip_address(address.partition("%")[0])
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return ip.is_global and not ip.is_multicast


def public_host(host):
    """False for what is plainly not a public site by its name alone: localhost, a bare machine name, a private address."""
    host = (host or "").rstrip(".").lower()
    try:
        return is_public(host.strip("[]"))
    except ValueError:
        return "." in host and not host.endswith((".localhost", ".local", ".internal"))


class _Checked:
    def _new_conn(self):
        sock = super()._new_conn()
        address = sock.getpeername()[0]
        if not is_public(address):
            sock.close()
            raise PrivateAddress(f"{self.host} is not on the public internet")
        return sock


class _HTTP(_Checked, HTTPConnection):
    pass


class _HTTPS(_Checked, HTTPSConnection):
    pass


class _HTTPPool(HTTPConnectionPool):
    ConnectionCls = _HTTP


class _HTTPSPool(HTTPSConnectionPool):
    ConnectionCls = _HTTPS


class PublicOnly(HTTPAdapter):
    """Connections of its own go to public addresses only. Through a proxy (HTTPS_PROXY), the proxy decides."""

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {"http": _HTTPPool, "https": _HTTPSPool}


def session():
    s = requests.Session()
    s.mount("http://", PublicOnly())
    s.mount("https://", PublicOnly())
    return s
