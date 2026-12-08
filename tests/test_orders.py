import asyncio
import os
import uuid
from pathlib import Path

import httpx
import psycopg
import pytest

API = os.getenv("API_URL", "http://localhost:8000")
STUB = os.getenv("STUB_URL", "http://localhost:8001")
TOKEN = os.environ["LAB_ADMIN_TOKEN"]
BODY = {"customer_id": "test-customer", "sku": "widget", "quantity": 2, "unit_price_cents": 1250}


@pytest.fixture(autouse=True)
async def client():
    async with httpx.AsyncClient(timeout=8) as client:
        for base in (API, STUB):
            (await client.put(base + "/admin/faults", json={}, headers={"X-Lab-Token": TOKEN})).raise_for_status()
        yield client
        for base in (API, STUB):
            (await client.put(base + "/admin/faults", json={}, headers={"X-Lab-Token": TOKEN})).raise_for_status()


async def submit(client, key=None, body=None):
    return await client.post(API + "/orders", json=body or BODY,
                             headers={"Idempotency-Key": key or uuid.uuid4().hex})


async def faults(client, base, **kwargs):
    response = await client.put(base + "/admin/faults", json=kwargs, headers={"X-Lab-Token": TOKEN})
    response.raise_for_status()


def counts(order_id):
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        return conn.execute("SELECT count(*) FROM payments WHERE order_id=%s", (order_id,)).fetchone()[0]


def metric_value(metrics, prefix):
    return sum(float(line.split()[-1]) for line in metrics.splitlines()
               if line.startswith(prefix) and not line.startswith("#"))


def breaker_state(metrics, state):
    return metric_value(metrics, f'orderlab_breaker_state{{state="{state}"}}')


async def test_order_persists_and_has_correlated_trace(client):
    result = await submit(client)
    assert result.status_code == 201, result.text
    order = result.json()
    assert order["total_cents"] == 2500
    assert order["status"] == "confirmed"
    assert int(result.headers["x-trace-id"], 16) != 0
    fetched = await client.get(API + "/orders/" + order["id"])
    assert fetched.json() == order
    assert counts(order["id"]) == 1


async def test_concurrent_duplicate_requests_are_one_business_effect(client):
    key = uuid.uuid4().hex
    responses = await asyncio.gather(*(submit(client, key) for _ in range(12)))
    assert all(r.status_code in (200, 201) for r in responses), [r.text for r in responses]
    assert len({r.json()["id"] for r in responses}) == 1
    assert sum(r.status_code == 201 for r in responses) == 1
    assert counts(responses[0].json()["id"]) == 1


async def test_same_key_different_payload_is_conflict(client):
    key = uuid.uuid4().hex
    first = await submit(client, key)
    conflict = await submit(client, key, {**BODY, "quantity": 3})
    assert first.status_code == 201
    assert conflict.status_code == 409
    assert counts(first.json()["id"]) == 1


async def test_timeout_after_payment_commit_is_retried_without_duplicate_charge(client):
    await faults(client, STUB, timeout_after_commit_ms=900)
    response = await submit(client)
    assert response.status_code == 201, response.text
    assert response.json()["status"] == "confirmed"
    assert counts(response.json()["id"]) == 1


async def test_client_loses_response_after_order_commit(client):
    key = uuid.uuid4().hex
    await faults(client, API, response_delay_after_commit_ms=600)
    with pytest.raises(httpx.ReadTimeout):
        await client.post(API + "/orders", json=BODY, headers={"Idempotency-Key": key}, timeout=.2)
    await faults(client, API)
    replay = await submit(client, key)
    assert replay.status_code == 200
    assert replay.headers["idempotent-replayed"] == "true"
    assert counts(replay.json()["id"]) == 1


async def test_exhausted_dependency_recovers_same_pending_order(client):
    key = uuid.uuid4().hex
    await faults(client, STUB, fail_next=100)
    failed = await submit(client, key)
    assert failed.status_code == 503
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        row = conn.execute("SELECT id,status FROM orders WHERE idempotency_key=%s", (key,)).fetchone()
    assert row[1] == "pending"
    assert counts(row[0]) == 0
    state = (await client.get(STUB + "/admin/faults", headers={"X-Lab-Token": TOKEN})).json()
    assert state["fail_next"] == 97
    await faults(client, STUB)
    await asyncio.sleep(1.05)
    recovered = await submit(client, key)
    assert recovered.status_code == 201
    assert recovered.json()["id"] == str(row[0])
    assert counts(row[0]) == 1


async def test_slow_dependency_opens_breaker_sheds_requests_and_recovers(client):
    key = uuid.uuid4().hex
    await faults(client, STUB, latency_ms=450)
    failed = await submit(client, key)
    assert failed.status_code == 503
    assert failed.json()["detail"] == "Payment dependency unavailable; retry with the same Idempotency-Key"
    metrics = (await client.get(API + "/metrics")).text
    assert breaker_state(metrics, "open") == 1
    assert breaker_state(metrics, "closed") == 0
    attempts = metric_value(metrics, "orderlab_dependency_attempts_total{")
    rejections = metric_value(metrics, "orderlab_breaker_rejections_total")

    rejected = await submit(client)
    assert rejected.status_code == 503
    assert rejected.json()["detail"] == "Payment dependency unavailable; retry with the same Idempotency-Key"
    metrics = (await client.get(API + "/metrics")).text
    assert metric_value(metrics, "orderlab_dependency_attempts_total{") == attempts
    assert metric_value(metrics, "orderlab_breaker_rejections_total") == rejections + 1

    await faults(client, STUB)
    await asyncio.sleep(1.05)
    recovered = await submit(client, key)
    assert recovered.status_code == 201, recovered.text
    metrics = (await client.get(API + "/metrics")).text
    assert breaker_state(metrics, "closed") == 1
    assert breaker_state(metrics, "open") == 0
    assert breaker_state(metrics, "half_open") == 0


@pytest.mark.parametrize("status_code", [400, 404, 409, 422])
async def test_payment_client_errors_do_not_trip_breaker_and_remain_visible(client, status_code):
    key = uuid.uuid4().hex
    await faults(client, STUB, response_status=status_code)
    rejected = await submit(client, key)
    assert rejected.status_code == status_code
    expected_detail = "Payment idempotency conflict" if status_code == 409 else \
        "Payment dependency returned a client error"
    assert rejected.json()["detail"] == expected_detail
    metrics = (await client.get(API + "/metrics")).text
    assert breaker_state(metrics, "closed") == 1
    assert breaker_state(metrics, "open") == 0
    rejections = metric_value(metrics, "orderlab_breaker_rejections_total")

    await faults(client, STUB)
    recovered = await submit(client, key)
    assert recovered.status_code == 201, recovered.text
    metrics = (await client.get(API + "/metrics")).text
    assert metric_value(metrics, "orderlab_breaker_rejections_total") == rejections


async def test_payment_rate_limit_trips_breaker_and_recovers_after_probe(client):
    key = uuid.uuid4().hex
    await faults(client, STUB, response_status=429)
    exhausted = await submit(client, key)
    assert exhausted.status_code == 503
    metrics = (await client.get(API + "/metrics")).text
    assert breaker_state(metrics, "open") == 1

    await faults(client, STUB)
    await asyncio.sleep(1.05)
    recovered = await submit(client, key)
    assert recovered.status_code == 201, recovered.text
    metrics = (await client.get(API + "/metrics")).text
    assert breaker_state(metrics, "closed") == 1
    assert breaker_state(metrics, "open") == 0


async def test_decline_is_terminal_and_not_retried(client):
    await faults(client, STUB, decline=True)
    key = uuid.uuid4().hex
    declined = await submit(client, key)
    assert declined.status_code == 201
    assert declined.json()["status"] == "rejected"
    await faults(client, STUB)
    assert (await submit(client, key)).json()["status"] == "rejected"
    assert counts(declined.json()["id"]) == 0
    metrics = (await client.get(API + "/metrics")).text
    assert breaker_state(metrics, "closed") == 1
    assert breaker_state(metrics, "open") == 0


async def test_payment_decision_survives_fault_change(client):
    order_id = uuid.uuid4().hex
    body = {"order_id": order_id, "amount_cents": 100}
    original = await client.post(STUB + "/charges", json=body)
    assert original.status_code == 200
    await faults(client, STUB, decline=True)
    replay = await client.post(STUB + "/charges", json=body)
    assert replay.json()["id"] == original.json()["id"]
    rejected_body = {**body, "order_id": uuid.uuid4().hex}
    assert (await client.post(STUB + "/charges", json=rejected_body)).status_code == 402
    await faults(client, STUB)
    assert (await client.post(STUB + "/charges", json=rejected_body)).status_code == 402


async def test_late_inflight_charge_cannot_reverse_a_decline(client):
    body = {"order_id": uuid.uuid4().hex, "amount_cents": 100}
    await faults(client, STUB, latency_ms=500)
    late = asyncio.create_task(client.post(STUB + "/charges", json=body))
    await asyncio.sleep(.1)
    await faults(client, STUB, decline=True)
    assert (await client.post(STUB + "/charges", json=body)).status_code == 402
    assert (await late).status_code == 402
    assert counts(body["order_id"]) == 0


async def test_liveness_independent_of_readiness_and_dependency(client):
    await faults(client, API, not_ready=True)
    await faults(client, STUB, fail_next=100)
    assert (await client.get(API + "/health/live")).status_code == 200
    assert (await client.get(STUB + "/health/live")).status_code == 200
    assert (await client.get(API + "/health/ready")).status_code == 503
    await faults(client, API)
    assert (await client.get(API + "/health/ready")).status_code == 200


async def test_fault_controls_require_token_and_validate_bounds(client):
    assert (await client.put(API + "/admin/faults", json={"fail_every": 1})).status_code == 403
    assert (await client.put(STUB + "/admin/faults", json={"latency_ms": -1},
                             headers={"X-Lab-Token": TOKEN})).status_code == 422
    assert (await client.post(API + "/orders", json=BODY)).status_code == 422
    assert (await submit(client, body={**BODY, "quantity": -1})).status_code == 422


async def test_expanded_schema_backfill_keeps_v1_compatible(client):
    response = await submit(client)
    order_id = response.json()["id"]
    for _ in range(50):
        assert (await client.get(API + "/orders/" + order_id)).status_code == 200
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        conn.execute(Path("db/migrations/002_expand.sql").read_text())
        conn.execute(Path("db/migrations/003_backfill.sql").read_text())
        conn.execute(Path("db/migrations/003_backfill.sql").read_text())
        conn.execute("UPDATE orders SET currency='EUR' WHERE id=%s", (order_id,))
    assert (await client.get(API + "/orders/" + order_id)).status_code == 200
    assert (await submit(client)).status_code == 201
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        assert conn.execute("SELECT currency FROM orders WHERE id=%s", (order_id,)).fetchone()[0] == "EUR"


async def test_v2_currency_persists_and_validates(client):
    assert (await client.get(API + "/version")).json()["schema_contract"] == "v2"
    default_order = (await submit(client)).json()
    assert default_order["currency"] == "USD"
    eur_order = await submit(client, body={**BODY, "currency": "EUR"})
    assert eur_order.status_code == 201, eur_order.text
    assert eur_order.json()["currency"] == "EUR"
    assert (await client.get(API + "/orders/" + eur_order.json()["id"])).json()["currency"] == "EUR"
    assert (await submit(client, body={**BODY, "currency": "euro"})).status_code == 422


async def test_v1_and_v2_coexist_on_expanded_schema(client, monkeypatch):
    from orderlab.api import app as order_app

    v2_order = (await submit(client, body={**BODY, "currency": "EUR"})).json()
    monkeypatch.setenv("SCHEMA_CONTRACT", "v1")
    async with order_app.router.lifespan_context(order_app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=order_app), base_url="http://v1-test"
        ) as v1:
            assert (await v1.get("/version")).json()["schema_contract"] == "v1"
            read_eur = await v1.get("/orders/" + v2_order["id"])
            assert read_eur.status_code == 200
            assert "currency" not in read_eur.json()
            v1_created = await v1.post("/orders", json=BODY, headers={"Idempotency-Key": uuid.uuid4().hex})
            assert v1_created.status_code == 201
            v1_id = v1_created.json()["id"]
    monkeypatch.delenv("SCHEMA_CONTRACT", raising=False)
    v2_read = await client.get(API + "/orders/" + v1_id)
    assert v2_read.status_code == 200
    assert v2_read.json()["currency"] == "USD"
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        conn.execute(Path("db/migrations/003_backfill.sql").read_text())
        assert conn.execute("SELECT currency FROM orders WHERE id=%s", (v1_id,)).fetchone()[0] == "USD"


async def test_metrics_use_route_templates_not_order_ids(client):
    order = (await submit(client)).json()
    await client.get(API + "/orders/" + order["id"])
    metrics = (await client.get(API + "/metrics")).text
    assert 'route="/orders/{order_id}"' in metrics
    assert order["id"] not in metrics


async def test_openmetrics_links_latency_to_the_request_trace(client):
    trace_id = (await submit(client)).headers["x-trace-id"]
    metrics = (await client.get(API + "/metrics", headers={
        "Accept": "application/openmetrics-text; version=1.0.0",
    })).text
    assert f'trace_id="{trace_id}"' in metrics
    assert 'route="/orders",service="orders-api",status_class="2xx"' in metrics
    assert 'orderlab_db_pool_connections{service="orders-api",state="max"} 8.0' in metrics
