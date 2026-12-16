"""The request-span middleware must not export query strings (OAuth codes live there)."""
from fastapi import FastAPI
from fastapi.testclient import TestClient

import otel_client


class _RecordingTracer:
    """Stands in for the OTel tracer: keeps the attributes each span was opened with."""

    def __init__(self) -> None:
        self.attributes: list[dict] = []

    def start_as_current_span(self, name, attributes):
        self.attributes.append(attributes)
        tracer = self

        class _Span:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def set_attribute(self, key, value):
                tracer.attributes[-1][key] = value

        return _Span()


def test_span_url_drops_query_string(monkeypatch):
    tracer = _RecordingTracer()
    monkeypatch.setattr(otel_client, "get_tracer", lambda name=None: tracer)
    app = FastAPI()
    otel_client.otel_middleware(app)

    @app.get("/api/spotify/callback")
    def callback():
        return {}

    TestClient(app).get("/api/spotify/callback?code=SECRET&state=XYZ")

    attrs = tracer.attributes[0]
    assert attrs["http.url"] == "http://testserver/api/spotify/callback"
    assert "SECRET" not in str(attrs)
    assert attrs["http.status_code"] == 200
