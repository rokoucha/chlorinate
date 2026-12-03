#!/usr/bin/env python3
"""Generic Linux IPv4/IPv6 WAN probe.
Probes a JSON matrix of uplink paths (icmp/udp53/tcp53/tcp443), binding
source address + device per socket, publishing Prometheus textfile output
atomically. DNS uses dnspython over bound sockets (udp: unconnected,
tcp: connected nonblocking). ICMP datagram ID comes from the kernel via
getsockname() after bind, verified with type/code, seq and nonce.
Missing sources fail closed; every cell keeps a strict deadline under 5s.
"""
import argparse
import concurrent.futures
import functools
import ipaddress
import json
import os
import random
import socket
import struct
import subprocess
import sys
import tempfile
import time
import dns.message, dns.query, dns.rcode, dns.rdatatype
SCOPE = "wan"
QNAME = "example.com."
TIMEOUT = 3.0  # strict per-cell deadline, must stay < 5s
PROTOS = ("icmp", "udp53", "tcp53", "tcp443")
SO_BINDTODEVICE = getattr(socket, "SO_BINDTODEVICE", 25)
def load_config(path):
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict) or not isinstance(data.get("paths"), list):
        raise ValueError('config must be an object with a "paths" list')
    paths = []
    for i, raw in enumerate(data["paths"]):
        uplink, device = raw.get("uplink"), raw.get("device")
        family, source = str(raw.get("ip_family", "")).lower(), raw.get("source")
        targets, extras = raw.get("targets"), raw.get("icmp_targets") or []
        if not uplink or not device or not isinstance(uplink, str) or not isinstance(device, str):
            raise ValueError(f"paths[{i}] needs string 'uplink' and 'device'")
        if family not in ("ipv4", "ipv6"):
            raise ValueError(f"paths[{i}] 'ip_family' must be 'ipv4' or 'ipv6'")
        if not isinstance(targets, list) or not targets or not isinstance(extras, list):
            raise ValueError(f"paths[{i}] needs 'targets' and 'icmp_targets' lists")
        ver = 4 if family == "ipv4" else 6
        def norm(label, values):
            out = []
            for addr in values:
                parsed = ipaddress.ip_address(str(addr))
                if parsed.version != ver:
                    raise ValueError(f"paths[{i}] {label} {addr!r} mismatches {family}")
                out.append(str(parsed))
            return out
        source = norm("source", [source])[0] if source is not None else None
        paths.append({"uplink": uplink, "ip_family": family, "device": device, "source": source,
                      "targets": norm("targets", targets), "icmp_targets": norm("icmp_targets", extras)})
    return paths
def auto_source(device, family):
    """Lowest sorted stable global address on device; raises if none."""
    ver = 4 if family == "ipv4" else 6
    want = "inet" if ver == 4 else "inet6"
    try:
        done = subprocess.run(["ip", "-j", "address", "show", "dev", device], capture_output=True, text=True, timeout=4.0)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"ip failed: {exc}") from exc
    if done.returncode != 0:
        raise RuntimeError(f"ip failed for {device}: {(done.stderr or '').strip() or 'error'}")
    try:
        data = json.loads(done.stdout or "[]")
    except ValueError as exc:
        raise RuntimeError(f"bad ip output for {device}: {exc}") from exc
    found = set()
    infos = [info for link in (data if isinstance(data, list) else []) if isinstance(link, dict)
             for info in (link.get("addr_info") or []) if isinstance(info, dict)]
    for info in infos:
        if info.get("family") != want or info.get("scope") != "global":
            continue
        if info.get("deprecated") or info.get("temporary"):
            continue
        flags = [str(f).lower() for f in (info.get("flags") or [])]
        if any(b in flags for b in ("tentative", "dadfailed", "deprecated", "temporary")):
            continue
        try:
            addr = ipaddress.ip_address(str(info.get("local") or "").split("%")[0])
        except ValueError:
            continue
        if addr.version == ver and not (addr.is_link_local or addr.is_loopback or addr.is_multicast):
            found.add(addr)
    if not found:
        raise RuntimeError(f"no stable global {family} address on {device}")
    return str(sorted(found)[0])
def open_sock(family, kind, proto, source, device):
    """Create a socket bound to source and pinned to device (fail closed)."""
    sock = socket.socket(socket.AF_INET if family == "ipv4" else socket.AF_INET6, kind, proto)
    sock.bind((source, 0) if family == "ipv4" else (source, 0, 0, 0))
    sock.setsockopt(socket.SOL_SOCKET, SO_BINDTODEVICE, device.encode() + b"\x00")
    return sock
def probe_icmp(dest, source, device, family, timeout=TIMEOUT):
    ver = 4 if family == "ipv4" else 6
    try:
        proto = socket.getprotobyname("icmp" if ver == 4 else "ipv6-icmp")
    except OSError:
        proto = socket.IPPROTO_ICMP if ver == 4 else socket.IPPROTO_ICMPV6
    sock = open_sock(family, socket.SOCK_DGRAM, proto, source, device)
    try:
        ident = sock.getsockname()[1] & 0xFFFF  # kernel-assigned ID = local port
        seq, nonce = random.randint(0, 0xFFFF), os.urandom(8)
        head = struct.pack("!BBHHH", 8 if ver == 4 else 128, 0, 0, ident, seq) + nonce
        pad = head + (b"\x00" if len(head) % 2 else b"")
        s = sum(struct.unpack(f"!{len(pad) // 2}H", pad)); s = (s >> 16) + (s & 0xFFFF)
        head = head[:2] + struct.pack("!H", (~(s + (s >> 16))) & 0xFFFF) + head[4:]
        sock.settimeout(timeout)
        sock.sendto(head, (dest, 0) if ver == 4 else (dest, 0, 0, 0))
        rep, _ = sock.recvfrom(65535)
    finally:
        sock.close()
    if len(rep) < 16:
        return False, "icmp_short_reply"
    rtype, rcode, _, rid, rseq = struct.unpack("!BBHHH", rep[:8])
    if rtype != (0 if ver == 4 else 129) or rcode != 0:
        return False, f"icmp_unexpected_type_{rtype}_code_{rcode}"
    if rid != ident or rseq != seq or rep[8:16] != nonce:
        return False, "icmp_id_mismatch"
    return True, None
def probe_dns(tcp, dest, source, device, family, timeout=TIMEOUT):
    deadline = time.monotonic() + timeout
    query = dns.message.make_query(QNAME, dns.rdatatype.A)
    sock = open_sock(family, socket.SOCK_STREAM if tcp else socket.SOCK_DGRAM, 0, source, device)
    try:
        if tcp:  # dns.query.tcp needs a connected nonblocking stream socket
            sock.settimeout(max(0.1, deadline - time.monotonic()))
            sock.connect((dest, 53) if sock.family == socket.AF_INET else (dest, 53, 0, 0))
        sock.setblocking(False)  # udp stays unconnected: dns.query.udp uses sendto
        send = dns.query.tcp if tcp else dns.query.udp
        resp = send(query, dest, timeout=max(0.1, deadline - time.monotonic()), sock=sock)
    finally:
        sock.close()
    if not query.is_response(resp):
        return False, "dns_not_response"
    if resp.rcode() != dns.rcode.NOERROR:
        return False, f"dns_rcode_{dns.rcode.to_text(resp.rcode()).lower()}"
    return (True, None) if resp.answer else (False, "dns_no_answer")
def probe_tcp443(dest, source, device, family, timeout=TIMEOUT):
    sock = open_sock(family, socket.SOCK_STREAM, 0, source, device)
    try:
        sock.settimeout(timeout)
        sock.connect((dest, 443) if sock.family == socket.AF_INET else (dest, 443, 0, 0))
        return True, None
    finally:
        sock.close()
FUNCS = {"icmp": probe_icmp, "udp53": functools.partial(probe_dns, False),
         "tcp53": functools.partial(probe_dns, True), "tcp443": probe_tcp443}
def mkres(path, proto, target, source, ok=False, fail="not_attempted", dur=0.0):
    return {"uplink": path["uplink"], "ip_family": path["ip_family"], "device": path["device"],
            "protocol": proto, "instance": target, "target": target, "route": path["device"],
            "source": source, "success": ok, "failure": fail, "duration_seconds": dur, "observed_timestamp": time.time()}
def _esc(value):
    return str(value).replace("\\", r"\\").replace("\n", r"\n").replace('"', r"\"")
def render(results):
    def lab(r):
        return ",".join(f'{k}="{_esc(r.get(k, SCOPE))}"' for k in ("uplink", "ip_family", "protocol", "instance", "scope"))
    specs = (("probe_success", "Whether the probe succeeded (1) or failed (0)", lambda r: 1 if r["success"] else 0),
             ("probe_duration_seconds", "Probe duration in seconds", lambda r: f'{r["duration_seconds"]:.6f}'),
             ("probe_observed_timestamp_seconds", "Unix time the probe completed", lambda r: f'{r["observed_timestamp"]:.3f}'))
    out = []
    for name, help, fmt in specs:
        out += [f"# HELP {name} {help}.", f"# TYPE {name} gauge"]
        out += [f"{name}{{{lab(r)}}} {fmt(r)}" for r in results]
    return "".join(line + "\n" for line in out) + "# EOF\n"
def atomic_write(path, content):
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix="." + os.path.basename(path) + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content); fh.flush(); os.fsync(fh.fileno())
        os.chmod(tmp, 0o644); os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
def run_job(job):
    start = time.monotonic()
    try:
        ok, fail = FUNCS[job["protocol"]](job["target"], job["source"], job["device"], job["ip_family"])
    except (socket.timeout, TimeoutError):
        ok, fail = False, "timeout"
    except OSError as exc:
        ok, fail = False, ("connection_refused" if isinstance(exc, ConnectionRefusedError) else f"os_error: {exc}")
    except Exception as exc:
        ok, fail = False, f"internal_error: {exc}"
    job.update(success=bool(ok), failure=fail, duration_seconds=max(0.0, time.monotonic() - start), observed_timestamp=time.time())
    return job
def build_jobs(paths, cache):
    live, dead = [], []
    for p in paths:
        try:
            src = p["source"] if p["source"] is not None else cache.setdefault((p["device"], p["ip_family"]), auto_source(p["device"], p["ip_family"]))
        except RuntimeError as exc:
            err = f"source_unavailable: {exc}"
            wanted = {(t, pr) for t in p["targets"] for pr in PROTOS} | {(t, "icmp") for t in p["icmp_targets"]}
            for t, pr in sorted(wanted):
                dead.append(mkres(p, pr, t, "", fail=err))
            continue
        for t in p["targets"]:
            for pr in PROTOS:
                live.append(mkres(p, pr, t, src))
        seen = set(p["targets"])
        for t in p["icmp_targets"]:
            if t not in seen:
                seen.add(t)
                live.append(mkres(p, "icmp", t, src))
    return live, dead
def main(argv=None):
    ap = argparse.ArgumentParser(description="Generic Linux WAN probe.")
    ap.add_argument("config"); ap.add_argument("output")
    args = ap.parse_args(argv)
    try:
        paths = load_config(args.config)
    except (OSError, ValueError) as exc:
        print(f"error: invalid config: {exc}", file=sys.stderr)
        return 2
    live, dead = build_jobs(paths, {})
    results = list(dead)
    if live:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(32, len(live)))) as pool:
            results.extend(pool.map(run_job, live))
    for res in results:
        print(json.dumps(res), flush=True)
    results.sort(key=lambda r: (r["uplink"], r["ip_family"], r["protocol"], r["instance"]))
    try:
        atomic_write(args.output, render(results))
    except OSError as exc:
        print(f"error: cannot write output: {exc}", file=sys.stderr)
        return 1
    return 0
if __name__ == "__main__":
    sys.exit(main())
