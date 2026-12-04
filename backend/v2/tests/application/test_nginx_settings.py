from aria2deck.application.settings.nginx import render_nginx_locations


def test_nginx_locations_render_all_six_connection_limits() -> None:
    rendered = render_nginx_locations(
        {
            "total_connections": 101,
            "per_link_connections": 7,
            "per_ip_connections": 15,
            "anonymous_total_connections": 39,
            "anonymous_per_ip_connections": 3,
            "anonymous_per_file_connections": 1,
        }
    )

    assert "location ^~ /api/v2/dl/" in rendered
    assert "location ~ ^/api/s/(?:[^/]+)/download$" in rendered
    for rule in (
        "limit_conn download_user 7;",
        "limit_conn download_ip 15;",
        "limit_conn anonymous_total 39;",
        "limit_conn anonymous_ip 3;",
        "limit_conn anonymous_file 1;",
    ):
        assert rule in rendered
    assert rendered.count("limit_conn download_total 101;") == 2
    assert "return 429;" not in rendered


def test_nginx_locations_zero_values_are_unlimited_except_anonymous_pool() -> None:
    rendered = render_nginx_locations(
        {
            "total_connections": 0,
            "per_link_connections": 0,
            "per_ip_connections": 0,
            "anonymous_total_connections": 0,
            "anonymous_per_ip_connections": 0,
            "anonymous_per_file_connections": 0,
        }
    )

    assert "limit_conn" not in rendered
    assert rendered.count("return 429;") == 1
    assert rendered.splitlines().count("    ") == 6
    assert rendered.count("include /etc/nginx/conf.d/locations/proxy.conf;") == 2


def test_nginx_locations_use_documented_defaults() -> None:
    rendered = render_nginx_locations({})

    assert "limit_conn download_user 8;" in rendered
    assert "limit_conn download_ip 16;" in rendered
    assert "limit_conn anonymous_total 40;" in rendered
    assert "limit_conn anonymous_ip 4;" in rendered
    assert "limit_conn anonymous_file 2;" in rendered
    assert rendered.count("limit_conn download_total 100;") == 2
    assert "error_page" not in rendered
