#!/usr/bin/env python3
"""Publish source- and device-bound WAN observations to journal and node_exporter."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import ipaddress
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import tempfile
import time

import dns.exception
import dns.flags
import dns.rdataclass
import dns.message
import dns.query
import dns.rcode
import dns.rdatatype

TIMEOUT = 3
FAMILIES = {"ipv4": socket.AF_INET, "ipv6": socket.AF_INET6}
PROTOCOLS = ("icmp", "udp53", "tcp53", "tcp443")


def source_address(path):
    interfaces = json.loads(subprocess.check_output(
        ["ip", "-j", "-4" if path["ip_family"] == "ipv4" else "-6",
         "address", "show", "dev", path["device"], "scope", "global"],
        text=True, timeout=3,
    ))
    candidates = [
        address for interface in interfaces for address in interface["addr_info"]
        if "local" in address and address.get("preferred_life_time") != 0
        and not any(address.get(flag) for flag in ("temporary", "deprecated", "tentative", "dadfailed"))
    ]
    if "source" in path:
        configured = ipaddress.ip_address(path["source"])
        if any(ipaddress.ip_address(address["local"]) == configured for address in candidates):
            return str(configured)
    elif candidates:
        # Prefer the WAN SLAAC address over the additional MAP-E CE address.
        return min(candidates, key=lambda addr: (
            not addr.get("mngtmpaddr", False), ipaddress.ip_address(addr["local"])
        ))["local"]
    raise ValueError("no usable source address on device")


def remaining(deadline):
    timeout = deadline - time.monotonic()
    if timeout <= 0:
        raise TimeoutError("probe deadline expired")
    return timeout


def icmp(sock, target, family):
    # Linux datagram ping sockets assign the Echo ID and compute the checksum.
    identifier = sock.getsockname()[1]
    request_type, reply_type = (8, 0) if family == socket.AF_INET else (128, 129)
    payload = os.urandom(16)
    sock.connect((target, 0))
    sock.send(struct.pack("!BBHHH", request_type, 0, 0, identifier, 1) + payload)
    reply = sock.recv(1024)
    expected = struct.pack("!BB", reply_type, 0), struct.pack("!HH", identifier, 1) + payload
    if (reply[:2], reply[4:]) != expected:
        raise ValueError("unexpected ICMP echo reply")


def probe(path, source, target, protocol):
    family = FAMILIES[path["ip_family"]]
    kind = socket.SOCK_STREAM if protocol.startswith("tcp") else socket.SOCK_DGRAM
    number = 0
    if protocol == "icmp":
        number = socket.IPPROTO_ICMP if family == socket.AF_INET else socket.IPPROTO_ICMPV6

    deadline = time.monotonic() + TIMEOUT
    with socket.socket(family, kind, number) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, path["device"].encode() + b"\0")
        sock.bind((source, 0))
        sock.settimeout(remaining(deadline))
        if protocol == "icmp":
            icmp(sock, target, family)
        elif protocol == "tcp443":
            sock.connect((target, 443))
        else:
            query = dns.message.make_query("example.com.", dns.rdatatype.A)
            if protocol == "tcp53":
                sock.connect((target, 53))
            sock.setblocking(False)
            exchange = dns.query.tcp if protocol == "tcp53" else dns.query.udp
            response = exchange(query, target, sock=sock, timeout=remaining(deadline))
            if response.rcode() != dns.rcode.NOERROR or response.flags & dns.flags.TC:
                raise ValueError(f"DNS response incomplete: {dns.rcode.to_text(response.rcode())}")
            answer = response.resolve_chaining().answer
            if not answer or answer.rdclass != dns.rdataclass.IN:
                raise ValueError("DNS A answer missing")


def observe(path, source, source_failure, target, protocol):
    started = time.monotonic()
    failure = source_failure
    if failure is None:
        try:
            probe(path, source, target, protocol)
        except (OSError, ValueError, dns.exception.DNSException) as error:
            failure = f"{type(error).__name__}: {error}"
    return {
        "uplink": path["uplink"], "ip_family": path["ip_family"], "protocol": protocol,
        "probe_target": target, "device": path["device"], "source": source,
        "success": failure is None, "failure": failure,
        "duration_seconds": time.monotonic() - started,
        "observed_timestamp_seconds": time.time(),
    }


def escape_label(value):
    return value.replace("\\", r"\\").replace('"', r'\"').replace("\n", r"\n")


def publish(output, results):
    gauges = {
        "probe_success": "Whether the connectivity probe succeeded.",
        "probe_duration_seconds": "Time spent probing, including unsuccessful attempts.",
        "probe_observed_timestamp_seconds": "Unix time when the probe completed.",
    }
    with tempfile.NamedTemporaryFile(mode="w", dir=output.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            for metric, help_text in gauges.items():
                handle.write(f"# HELP {metric} {help_text}\n# TYPE {metric} gauge\n")
                for result in results:
                    labels = ",".join(f'{name}="{escape_label(result[name])}"' for name in
                                      ("uplink", "ip_family", "protocol", "probe_target"))
                    value = float(result[metric.removeprefix("probe_")])
                    handle.write(f'{metric}{{scope="wan",{labels}}} {value}\n')
            handle.flush()
            temporary.chmod(0o644)
            temporary.replace(output)
        finally:
            temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    jobs = []
    paths = json.loads(args.config.read_text())["paths"]
    route_labels = {(path["uplink"], path["ip_family"]) for path in paths}
    if len(route_labels) != len(paths):
        parser.error("uplink and ip_family must uniquely identify a path")
    for path in paths:
        source, failure = None, None
        try:
            source = source_address(path)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            failure = f"source unavailable: {error}"
        matrix = {(target, protocol) for target in path["targets"] for protocol in PROTOCOLS}
        matrix.update((target, "icmp") for target in path.get("icmp_targets", []))
        jobs.extend((path, source, failure, target, protocol) for target, protocol in sorted(matrix))

    with ThreadPoolExecutor(max_workers=16) as pool:
        requests = [pool.submit(observe, *job) for job in jobs]
        results = []
        for request in as_completed(requests):
            result = request.result()
            print(json.dumps(result), flush=True)
            results.append(result)
    results.sort(key=lambda row: (row["uplink"], row["ip_family"], row["protocol"], row["probe_target"]))
    publish(args.output, results)


if __name__ == "__main__":
    main()
