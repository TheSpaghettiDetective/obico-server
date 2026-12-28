"""Whether a host name points only at the public internet.

The server sends notifications to addresses that users type in. Those must never
reach the server's own machine or network, such as the cloud metadata address,
Redis, or a private, shared (100.64.0.0/10) or link-local range.
"""
import contextlib
import contextvars
import ipaddress
import socket
import sys
from typing import Iterator, List, Optional


def _is_public_address(addr) -> bool:
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return addr.is_global and not addr.is_multicast


def is_public_host(host: str) -> Optional[bool]:
    """True when every address `host` stands for is a public internet address,
    False when any is not, and None when `host` is not an address and does not
    resolve."""
    host = (host or '').strip('[]')
    try:
        addrs = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, None)
        except (socket.gaierror, UnicodeError):
            return None
        addrs = [ipaddress.ip_address(info[4][0].split('%')[0]) for info in infos]
    return bool(addrs) and all(_is_public_address(addr) for addr in addrs)


# The private addresses refused so far inside only_public_connections(), or None outside it.
_refused: contextvars.ContextVar[Optional[List[str]]] = contextvars.ContextVar('refused_addresses', default=None)
_hook_installed = False


def _check_connection(event: str, args: tuple) -> None:
    if event not in ('socket.connect', 'socket.sendto'):
        return
    refused = _refused.get()
    if refused is None:
        return
    # An internet address is a tuple that starts with the IP address. Anything
    # else, such as the path of a Unix socket or a name still to be looked up,
    # cannot be told to be public.
    address = args[1]
    try:
        public = isinstance(address, tuple) and _is_public_address(ipaddress.ip_address(address[0].split('%')[0]))
    except (ValueError, AttributeError):
        public = False
    if not public:
        refused.append(str(address))
        raise ConnectionRefusedError(f'Refused to connect to a private or reserved address: {address}')


@contextlib.contextmanager
def only_public_connections() -> Iterator[List[str]]:
    """Refuse every connection to an address that is not on the public internet,
    and yield the list of the addresses refused.

    Checking a host name before a library uses it is not enough: the library may
    follow a redirect, look the name up again and get another address, or load
    something from a second address in its settings. This checks the address each
    connection is really made to. It applies to the code inside the block only,
    including threads that run in a copy of its context.
    """
    global _hook_installed
    if not _hook_installed:
        sys.addaudithook(_check_connection)  # cannot be removed, so it is added once
        _hook_installed = True
    refused: List[str] = []
    token = _refused.set(refused)
    try:
        yield refused
    finally:
        _refused.reset(token)
