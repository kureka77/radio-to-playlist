"""Dedicated OpenTelemetry log export for PostHog."""

import logging

from posthog_client import get_posthog_settings

POSTHOG_LOGGER_NAME = "afterhours.posthog_logs"
posthog_log_logger = logging.getLogger(POSTHOG_LOGGER_NAME)
posthog_log_logger.propagate = False

_logger_provider = None


def initialize_posthog_logs() -> bool:
    """Configure an isolated OTLP handler for logs introduced by this module."""
    global _logger_provider

    if _logger_provider is not None:
        return True

    settings = get_posthog_settings()
    if not settings.project_token or not settings.host:
        return False

    from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
    from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
    from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
    from opentelemetry.sdk.resources import Resource

    logger_provider = LoggerProvider(
        resource=Resource.create({"service.name": "afterhours-fm"})
    )
    exporter = OTLPLogExporter(
        endpoint=f"{settings.host.rstrip('/')}/i/v1/logs",
        headers={"Authorization": f"Bearer {settings.project_token}"},
    )
    logger_provider.add_log_record_processor(BatchLogRecordProcessor(exporter))

    posthog_log_logger.setLevel(logging.INFO)
    posthog_log_logger.addHandler(LoggingHandler(logger_provider=logger_provider))
    _logger_provider = logger_provider
    posthog_log_logger.info(
        "PostHog log exporter initialized",
        extra={"event": "posthog_log_exporter_initialized"},
    )
    return True


def shutdown_posthog_logs() -> None:
    """Flush and stop the isolated log exporter during application shutdown."""
    if _logger_provider is not None:
        _logger_provider.force_flush()
        _logger_provider.shutdown()
