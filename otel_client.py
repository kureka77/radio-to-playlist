"""OpenTelemetry client for FastAPI / observability."""

import os
from functools import lru_cache

import config  # noqa: F401 — load .env before reading OTel settings
from opentelemetry import trace as trace_api
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource

_OTLP_ENDPOINT = os.getenv("OTLP_ENDPOINT")

_OTLP_HEADERS = {}
if api_key := os.getenv("OTLP_API_KEY"):
    _OTLP_HEADERS["Authorization"] = f"Bearer {api_key}"
if xkey := os.getenv("OTLP_X_API_KEY"):  # alternative header name used by some servers
    _OTLP_HEADERS["X-API-Key"] = xkey

_otlp_tracer_provider = None

def _get_resource() -> Resource:
    return Resource.create({"service.name": "afterhours-fm"})

def initialize_otel() -> None:
    global _otlp_tracer_provider
    if _otlp_tracer_provider is not None:
        return
    if not _OTLP_ENDPOINT:
        return  # No exporter — default SDK no-op provider
    exporter = OTLPSpanExporter(
        endpoint=_OTLP_ENDPOINT.rstrip("/"),
        headers=_OTLP_HEADERS,
    )
    provider = TracerProvider(resource=_get_resource())
    provider.add_span_processor(BatchSpanProcessor(exporter))
    trace_api.set_tracer_provider(provider)
    _otlp_tracer_provider = provider

_tracer_cache = {}

def get_tracer(name: str = __name__):
    if name not in _tracer_cache:
        from opentelemetry import trace
        _tracer_cache[name] = trace.get_tracer(name)
    return _tracer_cache[name]

from fastapi import Request, Response

def otel_middleware(app):
    @app.middleware("http")
    async def _otel_request_span(request: Request, call_next):
        tracer = get_tracer()
        with tracer.start_as_current_span(
            f"http_{request.method}_{request.url.path}",
            attributes={
                "http.method": request.method,
                # Query string dropped: /api/spotify/callback carries the OAuth code and state there, and spans leave the box
                "http.url": str(request.url.replace(query="")),
                "http.target": request.url.path,
                "http.scheme": request.url.scheme,
                "http.host": request.url.hostname or "",
                "http.user_agent": request.headers.get("user-agent", ""),
            },
        ) as span:
            response: Response = await call_next(request)
            span.set_attribute("http.status_code", response.status_code)
            return response
    return _otel_request_span
