from fastapi.testclient import TestClient

from main import app

client = TestClient(app)


def test_root_serves_html_status_page() -> None:
    response = client.get("/")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "VisualLens API" in response.text
    assert 'href="/docs"' in response.text
    assert "Welcome to VisualLens API" not in response.text


def test_root_is_excluded_from_openapi_schema() -> None:
    assert "/" not in app.openapi()["paths"]
