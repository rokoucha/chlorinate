{ pkgs, ... }:
{
  services.prometheus.exporters.blackbox = {
    enable = true;
    listenAddress = "127.0.0.1";
    port = 9115;
    configFile = pkgs.writeText "blackbox.yml" (builtins.toJSON {
      modules.http_v6 = {
        prober = "http";
        timeout = "10s";
        http = {
          method = "GET";
          preferred_ip_protocol = "ip6";
          ip_protocol_fallback = false;
        };
      };
    });
  };
}
