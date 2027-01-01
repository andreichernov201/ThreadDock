"""Public HTTPS egress outside the job namespace, never to the PC's own networks."""

import asyncio
import ipaddress
import json
import sys
from contextlib import AsyncExitStack
from pathlib import Path

from services.egress import Gateway, serve_unix
from services.network import SafeProxy, UnsafeAddressError


def local_networks(interfaces, routes):
    blocked = {ipaddress.ip_network(net) for net in ("64:ff9b::/96", "64:ff9b:1::/48")}
    for interface in interfaces:
        for entry in interface["addr_info"]:
            if entry["family"] in {"inet", "inet6"}:
                blocked.add(ipaddress.ip_network((entry["local"], entry["prefixlen"]), strict=False))
    for row in routes:
        destination = row.get("dst", "default")
        if destination != "default" and (
            row.get("type") in {"local", "broadcast", "multicast"}
            or row.get("scope") in {"host", "link"}
            or ("dev" in row and not any(k in row for k in ("gateway", "via", "nexthops", "nhid")))
        ):
            network = ipaddress.ip_network(destination, strict=False)
            if network.prefixlen:
                blocked.add(network)
    return blocked


async def ip_json(*args):
    process = await asyncio.create_subprocess_exec(
        "/usr/bin/ip", "-j", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
    )
    try:
        async with asyncio.timeout(1):
            raw, _ = await process.communicate()
        if process.returncode or len(raw) > 1024**2:
            raise OSError("Local route inventory unavailable")
        result = json.loads(raw)
        if not isinstance(result, list):
            raise OSError("Invalid route inventory")
        return result
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def exclude_local_routes(addresses):
    # Read current interfaces for each DNS result: a VPN, sleep or Wi-Fi change
    # must not leave the previous network view in a long-lived cache.
    interfaces, ipv4, ipv6 = await asyncio.gather(
        ip_json("address", "show"),
        ip_json("-4", "route", "show", "table", "all"),
        ip_json("-6", "route", "show", "table", "all"),
    )
    blocked = local_networks(interfaces, [*ipv4, *ipv6])
    if any(ipaddress.ip_address(ip) in subnet for _, ip in addresses for subnet in blocked):
        raise UnsafeAddressError("Local route")


async def connect(host, port):
    return await SafeProxy.connect_public(host, port, check_routes=exclude_local_routes)


async def serve(path: Path):
    async with AsyncExitStack() as stack:
        await serve_unix(stack, path, Gateway(restricted=True, connector=connect), 512)
        await asyncio.Future()


def main():
    asyncio.run(serve(Path(sys.argv[2])))
