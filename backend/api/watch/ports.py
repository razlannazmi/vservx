"""Whether the ports an instance will listen on are free on its server."""

import ipaddress
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass

from api.enums import PreflightKind, PreflightResult
from api.schemas.action import PreflightCheckRead

# Every user can read these, and they need no tool on the server.
LISTENERS_COMMAND = "cat /proc/net/tcp /proc/net/tcp6 2>/dev/null"
# The kernel's number for a listening socket.
_LISTENING = "0A"

# An IP address and port. "" is every address.
Address = tuple[str, int]
_EVERYWHERE = ("", "0.0.0.0", "::")


@dataclass(frozen=True)
class Neighbour:
    """Another running instance on the same server."""

    name: str
    ports: tuple[Address, ...]
    host_network: bool


def parse_listeners(stdout: str) -> set[Address]:
    found = set()
    for line in stdout.splitlines():
        fields = line.split()
        if len(fields) > 3 and fields[3] == _LISTENING:
            address, _, port = fields[1].partition(":")
            found.add((_ip(address), int(port, 16)))
    return found


def _ip(text: str) -> str:
    """The kernel prints an address in hexadecimal, with the bytes of each group of four reversed."""
    raw = bytes.fromhex(text)
    address = ipaddress.ip_address(b"".join(raw[i:i + 4][::-1] for i in range(0, len(raw), 4)))
    return str(getattr(address, "ipv4_mapped", None) or address)


def _overlap(one: Address, other: Address) -> bool:
    return one[1] == other[1] and (one[0] == other[0] or one[0] in _EVERYWHERE or other[0] in _EVERYWHERE)


def _in(address: Address, others: Iterable[Address]) -> bool:
    return any(_overlap(address, other) for other in others)


def check_ports(wanted: Sequence[Address], held: Collection[Address], listeners: Collection[Address],
                neighbours: Sequence[Neighbour], host_network: bool) -> PreflightCheckRead:
    """`held` is what the instance, and the containers replaced with it, hold now. Whether anything else listens there
    too can't be seen, so only a neighbour's settings can clash with those."""
    clashes: dict[str, None] = {}
    free: dict[int, None] = {}
    kept: dict[int, None] = {}
    for address in wanted:
        port = address[1]
        own = _in(address, held)
        neighbour = next((each for each in neighbours if _in(address, each.ports)), None)
        if neighbour and host_network and neighbour.host_network:
            clashes[f"Port {port} is also used by {neighbour.name}. Some vLLM versions share the port, and requests "
                    "then reach either model."] = None
        elif neighbour:
            clashes[f"Port {port} is already used by {neighbour.name}."] = None
        elif own:
            kept[port] = None
        elif _in(address, listeners):
            clashes[f"Port {port} is already used by another program."] = None
        else:
            free[port] = None
    if clashes:
        text, *details = clashes
        return PreflightCheckRead(kind=PreflightKind.PORT, result=PreflightResult.WARNING, text=text, details=details)
    sentences = [_sentence(kept, "stays with this instance.", "stay with this instance."),
                 _sentence(free, "is free.", "are free.")]
    return PreflightCheckRead(kind=PreflightKind.PORT, result=PreflightResult.PASSED,
                              text=" ".join(filter(None, sentences)))


def _sentence(ports: Collection[int], one: str, several: str) -> str:
    if not ports:
        return ""
    return f"Port {listed(ports)} {one}" if len(ports) == 1 else f"Ports {listed(ports)} {several}"


def listed(things: Iterable[object]) -> str:
    """1, 2 and 3"""
    *first, last = map(str, things)
    return f"{', '.join(first)} and {last}" if first else last
