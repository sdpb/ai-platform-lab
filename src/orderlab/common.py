import hmac
import json
import logging
import os
import re
import time
import uuid

from fastapi import Header, HTTPException, Request
from fastapi.responses import Response
from opentelemetry import propagate, trace
from opentelemetry._logs import set_logger_provider
from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from prometheus_client import REGISTRY, Counter, Gauge, Histogram
from prometheus_client.exposition import choose_encoder
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger("orderlab")
service_name = "orderlab"
pool_connections = Gauge("orderlab_db_pool_connections", "Database pool connections by state",
                         ["service", "state"])


def log(event, **fields):
    record = {"event": event, "service.name": service_name}
    context = trace.get_current_span().get_span_context()
    if context.is_valid:
        record["trace_id"] = format(context.trace_id, "032x")
        record["span_id"] = format(context.span_id, "016x")
    logger.info(json.dumps({**record, **fields}, default=str))


def setup_tracing(service):
    global service_name
    service_name = service
    resource = Resource.create({"service.name": service})
    provider = TracerProvider(resource=resource)
    endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
    if endpoint:
        endpoint = endpoint.rstrip("/")
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(
            endpoint=endpoint + "/v1/traces", timeout=3
        )))
        logs = LoggerProvider(resource=resource)
        logs.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter(
            endpoint=endpoint + "/v1/logs", timeout=3
        )))
        set_logger_provider(logs)
        logger.addHandler(LoggingHandler(logger_provider=logs))
    trace.set_tracer_provider(provider)
    return trace.get_tracer(service), provider


def metrics_response(request: Request, service):
    pool = request.app.state.pool
    stats = pool.get_stats()
    pool_connections.labels(service, "in_use").set(stats["pool_size"] - stats["pool_available"])
    pool_connections.labels(service, "waiting").set(stats.get("requests_waiting", 0))
    pool_connections.labels(service, "max").set(pool.max_size)
    encoder, content_type = choose_encoder(request.headers.get("accept"))
    return Response(encoder(REGISTRY), media_type=content_type)


def pool_from_env():
    return AsyncConnectionPool(
        os.environ["DATABASE_URL"], min_size=1,
        max_size=int(os.getenv("DB_POOL_SIZE", "8")), open=False,
        timeout=float(os.getenv("DB_POOL_TIMEOUT", "1")),
        kwargs={"row_factory": dict_row, "options": "-c statement_timeout=5000 -c lock_timeout=3000"},
    )


def require_admin(x_lab_token: str = Header(default="")):
    expected = os.getenv("LAB_ADMIN_TOKEN", "")
    if not expected or not hmac.compare_digest(x_lab_token, expected):
        raise HTTPException(403, "Lab admin token required")


def install_telemetry(app, service, tracer):
    requests = Counter("orderlab_requests_total", "Completed HTTP requests", ["service", "route", "method", "status"])
    latency = Histogram("orderlab_request_duration_seconds", "HTTP response latency",
                        ["service", "route", "status_class"],
                        buckets=(.005, .01, .025, .05, .1, .2, .4, .8, 1.6, 3.2, 6.4))

    @app.middleware("http")
    async def observe(request: Request, call_next):
        request_id = request.headers.get("x-request-id", "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", request_id):
            request_id = uuid.uuid4().hex
        start = time.perf_counter()
        status = 500
        with tracer.start_as_current_span("http.request", context=propagate.extract(request.headers),
                                          kind=trace.SpanKind.SERVER) as span:
            trace_id = format(span.get_span_context().trace_id, "032x")
            request.state.request_id = request_id
            try:
                response = await call_next(request)
                status = response.status_code
                response.headers["X-Request-ID"] = request_id
                response.headers["X-Trace-ID"] = trace_id
                response.headers["X-App-Version"] = os.getenv("APP_VERSION", "local")
                return response
            finally:
                route = getattr(request.scope.get("route"), "path", "unmatched")
                elapsed = time.perf_counter() - start
                exemplar = {"trace_id": trace_id}
                requests.labels(service, route, request.method, str(status)).inc(exemplar=exemplar)
                latency.labels(service, route, f"{status // 100}xx").observe(elapsed, exemplar)
                span.update_name(f"{request.method} {route}")
                span.set_attribute("http.response.status_code", status)
                span.set_attribute("http.route", route)
                if status >= 500:
                    span.set_status(trace.StatusCode.ERROR)
                if route not in ("/metrics", "/health/live", "/health/ready"):
                    log("http_request", method=request.method, route=route, status=status,
                        duration_ms=round(elapsed * 1000, 2), request_id=request_id)
