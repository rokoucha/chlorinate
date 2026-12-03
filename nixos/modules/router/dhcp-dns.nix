{ pkgs, routerConst, ... }:
{
  services.dnsmasq.settings = {
    addn-hosts = [ "/run/networkd-dns/hosts" ];
    local = [
      "/home.arpa/"
      "/materia-cluster.ggrel.net/"
      "/argocd.materia.ggrel.net/"
      "/auth.ggrel.net/"
    ];
    host-record = [
      "materia-cluster.ggrel.net,172.16.2.20"
      "argocd.materia.ggrel.net,172.16.3.11"
      "auth.ggrel.net,172.16.3.11"
    ];
    local-ttl = 60;
  };
  systemd.tmpfiles.rules = [
    "d /run/networkd-dns 0755 root root -"
    "f /run/networkd-dns/hosts 0644 root root -"
  ];
  systemd.services.networkd-dns = {
    description = "Publish LAN DHCP hostnames in dnsmasq";
    after = [ "systemd-networkd.service" "dnsmasq.service" ];
    requires = [ "dnsmasq.service" ];
    path = [ pkgs.systemd ];
    serviceConfig = {
      Type = "oneshot";
      ExecStart = "${pkgs.python3}/bin/python3 ${./dhcp-dns.py} ${routerConst.mgmtLanIf} 172.16.0.0/24 ${routerConst.homeLanIf} 172.16.1.0/24 ${routerConst.serverLanIf} 172.16.2.0/24 ${routerConst.iotLanIf} 172.16.4.0/24";
      NoNewPrivileges = true;
      ProtectSystem = "strict";
      ProtectHome = true;
      ReadWritePaths = [ "/run/networkd-dns" ];
      PrivateTmp = true;
    };
  };
  systemd.timers.networkd-dns = {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnBootSec = "30s";
      OnUnitActiveSec = "30s";
    };
  };
}
