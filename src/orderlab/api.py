import asyncio
import os
import random
import re
import uuid
from contextlib import asynccontextmanager

import httpx
import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from opentelemetry import propagate, trace
from prometheus_client import Counter, Gauge
from psycopg_pool import PoolTimeout

from orderlab.circuit_breaker import CircuitBreaker
from orderlab.common import (
    install_telemetry,
    log,
    metrics_response,
    pool_from_env,
    require_admin,
    setup_tracing,
)
from orderlab.models import APIFaults, OrderRequest

tracer, trace_provider = setup_tracing("orders-api")
dependency_calls = Counter("orderlab_dependency_attempts_total", "Payment HTTP attempts", ["outcome"])
breaker_state = Gauge("orderlab_breaker_state", "Payment breaker state", ["state"])
breaker_transitions = Counter("orderlab_breaker_transitions_total", "Payment breaker state transitions",
                              ["from_state", "to_state"])
breaker_rejections = Counter("orderlab_breaker_rejections_total", "Payment requests shed while breaker is open")
BREAKER_STATES = ("closed", "open", "half_open")
BASE_ORDER_COLUMNS = "id, customer_id, sku, quantity, unit_price_cents, total_cents, status, payment_id, created_at, updated_at"


def schema_contract():
    return os.getenv("SCHEMA_CONTRACT", "v2")


def order_columns():
    return BASE_ORDER_COLUMNS + (", currency" if schema_contract() == "v2" else "")


def internal_columns():
    return order_columns() + ", request_hash"


@asynccontextmanager
async def lifespan(app):
    await asyncio.sleep(float(os.getenv("STARTUP_DELAY_SECONDS", "0")))
    app.state.pool = pool_from_env()
    await app.state.pool.open(wait=True)
    app.state.client = httpx.AsyncClient(
        base_url=os.getenv("PAYMENTS_URL", "http://payments:8000"),
        timeout=float(os.getenv("DEPENDENCY_TIMEOUT", ".4")),
    )
    app.state.breaker = CircuitBreaker()
    for state in BREAKER_STATES:
        breaker_state.labels(state).set(float(state == "closed"))
    app.state.faults = APIFaults(
        fail_every=int(os.getenv("INITIAL_FAIL_EVERY", "0")),
        latency_ms=int(os.getenv("INITIAL_LATENCY_MS", "0")),
    )
    app.state.order_calls = 0
    log("started", service="orders-api", version=os.getenv("APP_VERSION", "local"))
    yield
    await app.state.client.aclose()
    await app.state.pool.close()
    trace_provider.shutdown()
    log("stopped", service="orders-api")


app = FastAPI(title="OrderLab — Orders API", version="1.0.0", lifespan=lifespan)
install_telemetry(app, "orders-api", tracer)


@app.exception_handler(PoolTimeout)
@app.exception_handler(psycopg.OperationalError)
async def database_unavailable(request, exc):
    log("database_unavailable", error_type=type(exc).__name__)
    return JSONResponse({"detail": "Database unavailable or pool exhausted; retry later"}, status_code=503)


@app.get("/health/live")
async def live():
    return {"status": "alive"}


@app.get("/health/ready")
async def ready(request: Request):
    if request.app.state.faults.not_ready:
        raise HTTPException(503, "Readiness fault enabled")
    async with request.app.state.pool.connection() as conn:
        await conn.execute("SELECT 1")
    return {"status": "ready"}


@app.get("/version")
async def version():
    return {"version": os.getenv("APP_VERSION", "local"), "schema_contract": schema_contract()}


@app.get("/metrics", include_in_schema=False)
async def metrics(request: Request):
    return metrics_response(request, "orders-api")


@app.get("/admin/faults", dependencies=[Depends(require_admin)])
async def get_faults(request: Request):
    return request.app.state.faults


@app.put("/admin/faults", dependencies=[Depends(require_admin)])
async def set_faults(faults: APIFaults, request: Request):
    request.app.state.faults = faults
    request.app.state.order_calls = 0
    log("faults_changed", service="orders-api", faults=faults.model_dump())
    return faults


@app.get("/admin/pool", dependencies=[Depends(require_admin)])
async def pool_stats(request: Request):
    return request.app.state.pool.get_stats()


async def charge(request, order):
    attempts = max(1, min(int(os.getenv("DEPENDENCY_ATTEMPTS", "3")), 8))
    for attempt in range(attempts):
        token, transition = await request.app.state.breaker.before_call()
        publish_breaker_transition(transition)
        if token is None:
            breaker_rejections.inc()
            raise HTTPException(503, "Payment dependency unavailable; retry with the same Idempotency-Key")
        with tracer.start_as_current_span("payments.charge", kind=trace.SpanKind.CLIENT) as span:
            span.set_attribute("retry.attempt", attempt + 1)
            headers = {}
            propagate.inject(headers)
            try:
                response = await request.app.state.client.post("/charges", headers=headers, json={
                    "order_id": str(order["id"]), "amount_cents": order["total_cents"],
                })
                dependency_calls.labels(str(response.status_code)).inc()
                if response.status_code == 402:
                    publish_breaker_transition(await request.app.state.breaker.record_success(token))
                    return None
                if response.status_code == 409:
                    publish_breaker_transition(await request.app.state.breaker.record_success(token))
                    raise HTTPException(409, "Payment idempotency conflict")
                if response.status_code == 429 or response.status_code >= 500:
                    publish_breaker_transition(await request.app.state.breaker.record_failure(token))
                    span.set_status(trace.StatusCode.ERROR)
                elif 400 <= response.status_code < 500:
                    publish_breaker_transition(await request.app.state.breaker.record_success(token))
                    raise HTTPException(response.status_code, "Payment dependency returned a client error")
                else:
                    publish_breaker_transition(await request.app.state.breaker.record_success(token))
                    response.raise_for_status()
                    return response.json()["id"]
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                dependency_calls.labels(type(exc).__name__).inc()
                span.set_status(trace.StatusCode.ERROR)
                publish_breaker_transition(await request.app.state.breaker.record_failure(token))
            if attempt + 1 < attempts:
                await asyncio.sleep(random.uniform(0, min(.05 * 2**attempt, .4)))
    raise HTTPException(503, "Payment dependency unavailable; retry with the same Idempotency-Key")


def publish_breaker_transition(transition):
    if transition:
        previous, current = transition
        breaker_state.labels(previous).set(0)
        breaker_state.labels(current).set(1)
        breaker_transitions.labels(previous, current).inc()


@app.post("/orders", status_code=201)
async def create_order(payload: OrderRequest, request: Request,
                       idempotency_key: str = Header(alias="Idempotency-Key")):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", idempotency_key):
        raise HTTPException(422, "Idempotency-Key must be 1–100 letters, digits, underscores or hyphens")
    faults = request.app.state.faults.model_copy()
    request.app.state.order_calls += 1
    if faults.latency_ms:
        await asyncio.sleep(faults.latency_ms / 1000)
    if faults.fail_every and request.app.state.order_calls % faults.fail_every == 0:
        raise HTTPException(503, "Injected release regression")
    pool = request.app.state.pool
    cols = internal_columns()
    async with pool.connection() as conn:
        if schema_contract() == "v2":
            await conn.execute(
                """INSERT INTO orders(id, idempotency_key, request_hash, customer_id, sku,
                    quantity, unit_price_cents, total_cents, status, currency)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'pending',%s)
                   ON CONFLICT (idempotency_key) DO NOTHING""",
                (uuid.uuid4(), idempotency_key, payload.fingerprint(), payload.customer_id,
                 payload.sku, payload.quantity, payload.unit_price_cents,
                 payload.quantity * payload.unit_price_cents, payload.currency),
            )
        else:
            await conn.execute(
                """INSERT INTO orders(id, idempotency_key, request_hash, customer_id, sku,
                    quantity, unit_price_cents, total_cents, status)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'pending')
                   ON CONFLICT (idempotency_key) DO NOTHING""",
                (uuid.uuid4(), idempotency_key, payload.fingerprint(), payload.customer_id,
                 payload.sku, payload.quantity, payload.unit_price_cents,
                 payload.quantity * payload.unit_price_cents),
            )
    replayed = False
    with tracer.start_as_current_span("orders.confirm"):
        async with pool.connection() as conn:
            row = await (await conn.execute(
                f"SELECT {cols} FROM orders WHERE idempotency_key=%s FOR UPDATE", (idempotency_key,)
            )).fetchone()
            if row["request_hash"] != payload.fingerprint():
                raise HTTPException(409, "Idempotency-Key already used with a different payload")
            if faults.db_hold_ms:
                await asyncio.sleep(faults.db_hold_ms / 1000)
            if row["status"] == "pending":
                payment_id = await charge(request, row)
                row = await (await conn.execute(
                    f"""UPDATE orders SET status=%s, payment_id=%s, updated_at=clock_timestamp()
                       WHERE id=%s RETURNING {cols}""",
                    ("confirmed" if payment_id else "rejected", payment_id, row["id"]),
                )).fetchone()
            else:
                replayed = True
    if faults.response_delay_after_commit_ms:
        await asyncio.sleep(faults.response_delay_after_commit_ms / 1000)
    return JSONResponse(jsonable_encoder(public_order(row)), status_code=200 if replayed else 201,
                        headers={"Idempotent-Replayed": str(replayed).lower()})


def public_order(row):
    out = {k: v for k, v in row.items() if k not in ("request_hash", "idempotency_key", "currency")}
    if schema_contract() == "v2":
        out["currency"] = row.get("currency") or "USD"
    return out


@app.get("/orders")
async def list_orders(request: Request, limit: int = 20):
    if not 1 <= limit <= 100:
        raise HTTPException(422, "limit must be between 1 and 100")
    async with request.app.state.pool.connection() as conn:
        rows = await (await conn.execute(
            f"SELECT {order_columns()} FROM orders ORDER BY created_at DESC, id DESC LIMIT %s", (limit,)
        )).fetchall()
    return {"orders": [public_order(row) for row in rows]}


@app.get("/orders/{order_id}")
async def get_order(order_id: uuid.UUID, request: Request):
    async with request.app.state.pool.connection() as conn:
        row = await (await conn.execute(f"SELECT {order_columns()} FROM orders WHERE id=%s", (order_id,))).fetchone()
    if not row:
        raise HTTPException(404, "Order not found")
    return public_order(row)
