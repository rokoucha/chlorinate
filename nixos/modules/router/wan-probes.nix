{ pkgs, routerConst, ... }:
let
  inherit (routerConst) itscomIf itscomV4 mapeIf wanIf;
  python = pkgs.python3.withPackages (ps: [ ps.dnspython ]);
  ipv4Targets = [ "1.1.1.1" "8.8.8.8" ];
  probeConfig = pkgs.writeText "wan-probes.json" (builtins.toJSON {
    paths = [
      {
        uplink = "mape";
        ip_family = "ipv4";
        device = mapeIf;
        targets = ipv4Targets;
      }
      {
        uplink = "itscom";
        ip_family = "ipv4";
        device = itscomIf;
        source = itscomV4;
        targets = ipv4Targets;
      }
      {
        uplink = "flets";
        ip_family = "ipv6";
        device = wanIf;
        targets = [ "2606:4700:4700::1111" "2001:4860:4860::8888" ];
        icmp_targets = [ "2404:9200:225:100::64" ];
      }
    ];
  });
  textfileDir = "/var/lib/node-exporter/textfile";
in
{
  systemd.services.wan-probes = {
    description = "Measure WAN connectivity by uplink and protocol";
    after = [ "systemd-tmpfiles-setup.service" ];
    path = [ pkgs.iproute2 ];
    serviceConfig = {
      Type = "oneshot";
      ExecStart = "${python}/bin/python3 ${./wan-probe.py} ${probeConfig} ${textfileDir}/wan-probes.prom";
      TimeoutStartSec = "25s";
      CapabilityBoundingSet = [ "CAP_NET_RAW" ];
      NoNewPrivileges = true;
      ProtectSystem = "strict";
      ProtectHome = true;
      PrivateTmp = true;
      ReadWritePaths = [ textfileDir ];
      RestrictAddressFamilies = [ "AF_UNIX" "AF_INET" "AF_INET6" "AF_NETLINK" ];
    };
  };

  systemd.timers.wan-probes = {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnBootSec = "10s";
      OnUnitActiveSec = "30s";
      AccuracySec = "1s";
    };
  };
}
