#!/usr/bin/env python3
"""Exercise the router's actual rule for kalium's replies that bypassed conntrack."""
import os
from pathlib import Path
import subprocess
import time

firewall = (Path(__file__).resolve().parents[1] / "nixos/modules/router/firewall.nix").read_text()
rule = next(line.strip() for line in firewall.splitlines() if "ip6 daddr @pd_pods tcp sport 443 accept" in line)
rule = rule.replace("$SRV_LAN", '"srv"')
KALIUM = "fd42:2::6e1f:f7ff:fea5:f894"
POD = "fd42:5::2"


def run(*args, **kwargs):
    return subprocess.run(args, check=True, text=True, capture_output=True, **kwargs)


names = {name: f"replies-{os.getpid()}-{name}" for name in ("node", "router", "kalium")}
netns = {name: ["ip", "netns", "exec", ns] for name, ns in names.items()}
servers = []
try:
    for ns in names.values():
        run("ip", "netns", "add", ns)
        run("ip", "-n", ns, "link", "set", "lo", "up")
    run("ip", "-n", names["router"], "link", "add", "srv", "type", "bridge")
    for number, (name, address) in enumerate((("node", "fd42:2::2"), ("kalium", KALIUM))):
        port, peer = f"rp{os.getpid()}a{number}", f"rp{os.getpid()}b{number}"
        run("ip", "link", "add", port, "type", "veth", "peer", "name", peer)
        run("ip", "link", "set", port, "netns", names["router"])
        run("ip", "-n", names["router"], "link", "set", port, "master", "srv", "up")
        run("ip", "link", "set", peer, "netns", names[name])
        run("ip", "-n", names[name], "link", "set", peer, "name", "lan")
        run("ip", "-n", names[name], "-6", "addr", "add", address + "/64", "dev", "lan", "nodad")
        run("ip", "-n", names[name], "link", "set", "lan", "up")
    run("ip", "-n", names["router"], "-6", "addr", "add", "fd42:2::1/64", "dev", "srv", "nodad")
    run("ip", "-n", names["router"], "link", "set", "srv", "up")
    run(*netns["router"], "sysctl", "-qw", "net.ipv6.conf.all.forwarding=1")
    # Docker hosts load br_netfilter, which would filter the bridged direct path too.
    run(*netns["router"], "sh", "-c", "f=/proc/sys/net/bridge/bridge-nf-call-ip6tables; [ ! -e $f ] || echo 0 > $f")
    run(*netns["kalium"], "sysctl", "-qw", "net.ipv6.conf.all.accept_redirects=0", "net.ipv6.conf.lan.accept_redirects=0")
    run("ip", "-n", names["node"], "-6", "addr", "add", POD + "/128", "dev", "lo", "nodad")
    run("ip", "-n", names["router"], "-6", "route", "add", "fd42:5::/64", "via", "fd42:2::2")
    run("ip", "-n", names["kalium"], "-6", "route", "add", "fd42:5::/64", "via", "fd42:2::1")

    def load(extra):
        run(*netns["router"], "nft", "-f", "-", input=f'''flush ruleset
table inet filter {{
  set pd_pods {{ type ipv6_addr; flags interval; elements = {{ fd42:5::/64 }} }}
  chain forward {{ type filter hook forward priority filter; policy drop;
    ct state established,related accept
    {extra}
    tcp flags & (syn | ack) == syn | ack counter drop
  }}
}}''')

    for port in (443, 8080):
        code = f'''import http.server,socket
http.server.ThreadingHTTPServer.address_family=socket.AF_INET6
http.server.ThreadingHTTPServer(("::",{port}),http.server.BaseHTTPRequestHandler).serve_forever()
'''
        servers.append(subprocess.Popen([*netns["kalium"], "python3", "-c", code], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    # HTTPServer resolves its own name before listening, which is slow without DNS.
    for _ in range(300):
        if run(*netns["kalium"], "ss", "-Hltn").stdout.count("LISTEN") == 2:
            break
        time.sleep(0.1)
    else:
        raise AssertionError("test servers did not start")

    def curl(port, source=POD):
        return subprocess.run([*netns["node"], "curl", "--noproxy", "*", "-g", "-sS", "--interface", source, "--max-time", "2", "-o", "/dev/null",
                               "-w", "%{http_code}", f"http://[{KALIUM}]:{port}/"], text=True, capture_output=True)

    load("")
    # The direct path needs no forwarding; wait until the new bridge carries it.
    for _ in range(10):
        if curl(443, "fd42:2::2").stdout == "501":
            break
        time.sleep(0.5)
    else:
        raise AssertionError("the node cannot reach kalium directly")
    before = curl(443)
    assert before.returncode == 28, (before.returncode, before.stdout, before.stderr)
    # The timeout must come from the router, not from a broken test topology.
    dropped = run(*netns["router"], "nft", "list", "chain", "inet", "filter", "forward").stdout
    assert "counter packets" in dropped and "counter packets 0 " not in dropped, dropped
    load(rule)
    after = curl(443)
    assert after.stdout == "501", (after.returncode, after.stdout, after.stderr)
    other = curl(8080)
    assert other.returncode == 28, (other.returncode, other.stdout, other.stderr)
    print("Dropped asymmetric replies reproduced; the actual rule restores port 443 only.")
finally:
    for server in servers:
        server.terminate()
        server.wait(timeout=5)
    for ns in reversed(list(names.values())):
        subprocess.run(["ip", "netns", "del", ns], capture_output=True)
