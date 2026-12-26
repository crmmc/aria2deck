from __future__ import annotations

import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from aria2deck.bootstrap import create_app
from aria2deck.main import app


def test_application_entrypoint_is_independent() -> None:
    assert app.title == "Aria2Deck V2"


@pytest.mark.parametrize("path", ["/", "/tasks", "/s/example"])
def test_spa_routes_serve_the_built_index(tmp_path: Path, path: str) -> None:
    (tmp_path / "index.html").write_text("<main>V2 home</main>", encoding="utf-8")
    client = TestClient(create_app(static_dir=tmp_path))

    response = client.get(path)

    assert response.status_code == 200
    assert response.text == "<main>V2 home</main>"


def test_s2_index_page_is_revalidated_on_every_load(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<main>V2 home</main>", encoding="utf-8")
    client = TestClient(create_app(static_dir=tmp_path))

    response = client.get("/")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache"
    etag = response.headers["etag"]
    assert client.get("/", headers={"If-None-Match": etag}).status_code == 304


@pytest.mark.parametrize(
    "header, value",
    [
        pytest.param("If-Modified-Since", "{last_modified}", id="if-modified-since"),
        pytest.param("If-None-Match", "W/{etag}", id="weak-etag"),
        pytest.param("If-None-Match", "*", id="wildcard"),
    ],
)
def test_s2_index_page_negotiates_standard_conditionals(
    tmp_path: Path, header: str, value: str
) -> None:
    (tmp_path / "index.html").write_text("<main>V2 home</main>", encoding="utf-8")
    client = TestClient(create_app(static_dir=tmp_path))
    response = client.get("/")
    conditional = value.format(etag=response.headers["etag"], last_modified=response.headers["last-modified"])

    assert client.get("/", headers={header: conditional}).status_code == 304


def test_vite_assets_are_served_from_the_v2_build(tmp_path: Path) -> None:
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "app.js").write_text("export {};", encoding="utf-8")
    client = TestClient(create_app(static_dir=tmp_path))

    response = client.get("/assets/app.js")

    assert response.status_code == 200
    assert response.text == "export {};"
    assert "cache-control" not in response.headers


def test_missing_frontend_build_is_explicit(tmp_path: Path) -> None:
    client = TestClient(create_app(static_dir=tmp_path))

    response = client.get("/")

    assert response.status_code == 503
    assert response.json() == {"error": {"code": "http_error", "message": "前端页面尚未构建"}}


@pytest.mark.parametrize("path", ["/%00", "/assets/%00"])
def test_null_byte_path_is_an_explicit_404(
    tmp_path: Path, path: str, caplog: pytest.LogCaptureFixture
) -> None:
    """含 NUL 的路径在静态文件查找处抛 ValueError：转成 404 JSON，不回退 SPA，不进未处理异常日志。"""
    (tmp_path / "index.html").write_text("<main>V2 home</main>", encoding="utf-8")
    (tmp_path / "assets").mkdir()
    client = TestClient(create_app(static_dir=tmp_path))

    with caplog.at_level(logging.ERROR, logger="aria2deck.api.errors"):
        response = client.get(path)

    assert response.status_code == 404
    assert response.json() == {"error": {"code": "not_found", "message": "接口不存在"}}
    assert "未处理请求异常" not in caplog.text
