from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol

from ...domain.settings import effective_download_limits


class NginxReloader(Protocol):
    async def apply(self, limits: Mapping[str, int]) -> None: ...


def _limit_rule(zone: str, value: int) -> str:
    # 与入口脚本 envsubst 保留的空白行一致，避免启动时多发一次 SIGHUP。
    return "    \n" if value == 0 else f"    limit_conn {zone} {value};\n"


def render_nginx_locations(config: Mapping[str, int]) -> str:
    limits = effective_download_limits(config)
    anonymous_total = limits["anonymous_total_connections"]
    anonymous_rule = (
        "    return 429;\n"
        if anonymous_total == 0
        else _limit_rule("anonymous_total", anonymous_total)
    )
    return (
        "location ^~ /api/v2/dl/ {\n"
        + _limit_rule("download_user", limits["per_link_connections"])
        + _limit_rule("download_ip", limits["per_ip_connections"])
        + _limit_rule("download_total", limits["total_connections"])
        + "    include /etc/nginx/conf.d/locations/proxy.conf;\n"
        + "}\n\n"
        + "location ~ ^/api/s/(?:[^/]+)/download$ {\n"
        + anonymous_rule
        + _limit_rule("anonymous_ip", limits["anonymous_per_ip_connections"])
        + _limit_rule("anonymous_file", limits["anonymous_per_file_connections"])
        + _limit_rule("download_total", limits["total_connections"])
        + "    include /etc/nginx/conf.d/locations/proxy.conf;\n"
        + "}\n"
    )
