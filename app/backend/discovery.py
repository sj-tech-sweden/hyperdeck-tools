import asyncio
import ipaddress
import socket
from typing import Any

import psutil

from app.backend.wp_control import WP_PORT, check_connectivity, get_identity


def get_active_interface() -> ipaddress.IPv4Interface:
    """
    Finds the primary active network interface that routes traffic out,
    and returns this machine's address and network on it.
    Defaults to 192.168.1.0/24 if it can't determine it reliably.
    """
    local_ip = "127.0.0.1"
    s = None
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        local_ip = s.getsockname()[0]
    except Exception:
        local_ip = "127.0.0.1"
    finally:
        if s:
            try:
                s.close()
            except Exception:
                pass

    interfaces = psutil.net_if_addrs()
    for interface_name, addrs in interfaces.items():
        for addr in addrs:
            if addr.family == socket.AF_INET and addr.address == local_ip:
                return ipaddress.IPv4Interface(f"{local_ip}/{addr.netmask}")

    return ipaddress.IPv4Interface("192.168.1.0/24")

# A larger network takes minutes to search, and thousands of connection attempts can look like an attack.
LARGEST_SCAN_PREFIX = 22  # 1022 addresses


def get_network_to_scan() -> tuple[ipaddress.IPv4Network, bool]:
    """Return the part of the network to search, and whether that is all of it."""
    interface = get_active_interface()
    if interface.network.prefixlen >= LARGEST_SCAN_PREFIX:
        return interface.network, True
    return ipaddress.IPv4Interface(f"{interface.ip}/{LARGEST_SCAN_PREFIX}").network, False


async def check_hyperdeck_port(ip, port=9993, timeout=0.5):
    """
    Attempts to open a quick TCP handshake on the HyperDeck control port.
    """
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(str(ip), port),
            timeout=timeout
        )
        writer.close()
        await writer.wait_closed()
        return str(ip)
    except (asyncio.TimeoutError, ConnectionRefusedError, OSError):
        return None

async def scan_network_worker(queue, results, semaphore):
    """
    Worker task that pulls IPs from the queue and checks them.
    """
    async with semaphore:
        while True:
            try:
                ip = queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            found_ip = await check_hyperdeck_port(ip)
            if found_ip:
                results.append(found_ip)
            queue.task_done()

async def discover_hyperdecks():
    network, complete = get_network_to_scan()

    queue = asyncio.Queue()
    for host in network.hosts():
        await queue.put(host)

    results = []

    max_concurrent_tasks = 150
    semaphore = asyncio.Semaphore(max_concurrent_tasks)

    num_workers = min(max_concurrent_tasks, network.num_addresses)
    workers = [
        asyncio.create_task(scan_network_worker(queue, results, semaphore))
        for _ in range(num_workers)
    ]

    await queue.join()

    for worker in workers:
        worker.cancel()

    return {
        "subnet_scanned": str(network),
        "complete": complete,
        "found": results
    }


async def discover_web_presenters() -> dict[str, Any]:
    """Scan the local subnet for Web Presenters on the control port.

    This is the shared implementation behind both the Web Presenter UI route
    and the Stagewire integration API, so there is only one subnet scanner per
    device type. Identity lookups are best-effort: a device that answers the
    port probe but not IDENTITY is still reported with a generic model.
    """
    network, complete = get_network_to_scan()
    found: list[dict[str, Any]] = []
    seen: set[str] = set()

    async def _check(ip_str: str) -> None:
        if ip_str in seen:
            return
        seen.add(ip_str)
        if await check_connectivity(ip_str, port=WP_PORT, timeout=0.5):
            try:
                identity = await get_identity(ip_str, port=WP_PORT)
                found.append({
                    "ip": ip_str,
                    "model": identity.get("Model", "Unknown"),
                    "label": identity.get("Label", ""),
                    "unique_id": identity.get("Unique ID", ""),
                })
            except Exception:
                found.append({"ip": ip_str, "model": "Unknown", "label": "", "unique_id": ""})

    hosts = [str(ip) for ip in network.hosts()]
    semaphore = asyncio.Semaphore(150)

    async def _bounded(ip_str: str) -> None:
        async with semaphore:
            await _check(ip_str)

    await asyncio.gather(*[_bounded(ip) for ip in hosts], return_exceptions=True)
    return {"found": found, "subnet": str(network), "complete": complete, "scanned": len(hosts)}
