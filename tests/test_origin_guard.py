"""A loopback server must not be drivable by a web page the user happens to open."""

import pytest
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

import macos_mcp.__main__ as server


def _client(host: str = "127.0.0.1", **kwargs) -> TestClient:
    async def handler(request):
        return PlainTextResponse("ran")

    app = Starlette(
        routes=[Route("/mcp", handler, methods=["GET", "POST", "OPTIONS"])],
        middleware=server._http_middleware(host, **kwargs),
    )
    return TestClient(app, base_url=f"http://{host}:8000")


@pytest.mark.unit
class TestLoopbackOriginGuard:
    def test_client_without_origin_is_served(self):
        """MCP clients are not browsers and send no Origin."""
        assert _client().post("/mcp").status_code == 200

    @pytest.mark.parametrize(
        "origin", ["https://evil.example", "http://127.0.0.1.evil.example", "null"]
    )
    def test_foreign_origin_is_refused_and_does_not_run(self, origin):
        response = _client().post("/mcp", headers={"Origin": origin})
        assert response.status_code == 403
        assert "ran" not in response.text
        assert "access-control-allow-origin" not in response.headers

    def test_foreign_origin_preflight_is_refused(self):
        response = _client().options(
            "/mcp",
            headers={
                "Origin": "https://evil.example",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )
        assert response.status_code == 403
        assert "access-control-allow-origin" not in response.headers

    @pytest.mark.parametrize(
        "origin", ["http://localhost:6274", "http://127.0.0.1:3000", "http://[::1]:8080"]
    )
    def test_page_served_from_this_machine_is_allowed(self, origin):
        response = _client().post("/mcp", headers={"Origin": origin})
        assert response.status_code == 200
        assert response.headers["access-control-allow-origin"] == origin

    def test_no_wildcard_cors_for_anyone(self):
        response = _client().options(
            "/mcp",
            headers={"Origin": "http://localhost:6274", "Access-Control-Request-Method": "POST"},
        )
        assert response.headers.get("access-control-allow-origin") != "*"

    @pytest.mark.parametrize("host", ["rebind.example", "rebind.example:8000", "127.0.0.1.evil.example"])
    def test_forged_host_is_refused_on_loopback(self, host):
        """DNS rebinding: the page's own domain resolves to 127.0.0.1."""
        response = _client().post("/mcp", headers={"Host": host})
        assert response.status_code == 403

    @pytest.mark.parametrize("host", ["localhost:8000", "127.0.0.1", "[::1]:8000"])
    def test_loopback_host_names_are_served(self, host):
        assert _client().post("/mcp", headers={"Host": host}).status_code == 200


@pytest.mark.unit
class TestRemoteBindOriginGuard:
    def test_host_header_is_not_restricted_on_a_remote_bind(self):
        """Remote clients reach the server by whatever name or address it has."""
        client = _client("0.0.0.0")
        assert client.post("/mcp", headers={"Host": "mac-mini.local:8000"}).status_code == 200

    def test_foreign_origin_is_still_refused(self):
        response = _client("0.0.0.0").post("/mcp", headers={"Origin": "https://evil.example"})
        assert response.status_code == 403

    def test_origin_naming_the_bound_interface_is_allowed(self):
        client = _client("192.168.1.5", auth_key=None)
        assert client.post("/mcp", headers={"Origin": "http://192.168.1.5:3000"}).status_code == 200
