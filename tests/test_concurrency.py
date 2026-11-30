"""Correctness under concurrent requests (several serverless instances or threads at once): rate limits
stay exact, the connection pool stays bounded, duplicate sign-ups and simultaneous saves don't break."""
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from backend import db, security
from tests.conftest import PASSWORD, needs_db

pytestmark = needs_db


def _parallel(n, fn):
    barrier = threading.Barrier(n)

    def task(i):
        barrier.wait()  # all start at the same moment
        return fn(i)

    with ThreadPoolExecutor(max_workers=n) as pool:
        return list(pool.map(task, range(n)))


def test_rate_limit_is_exact_under_concurrency():
    ident = uuid.uuid4().hex

    def one(_):
        try:
            security.hit("concurrency-test", ident, 10, 60)
            return True
        except security.RateLimited:
            return False

    results = _parallel(30, one)
    assert results.count(True) == 10


def test_budget_is_never_overspent():
    ident = uuid.uuid4().hex
    results = _parallel(25, lambda _: security.consume("budget-test", ident, 40, 3600, amount=4))
    assert results.count(True) == 10  # 10 x 4 = 40, then refused, nothing taken


def test_pool_stays_bounded_with_many_parallel_queries():
    before = db.pool_stats()
    results = _parallel(40, lambda i: db.query_one("SELECT %s AS n", (i,))["n"])
    assert sorted(results) == list(range(40))
    after = db.pool_stats()
    assert after["size"] <= db.POOL_MAX
    assert after["opened"] - before["opened"] <= 40


def test_duplicate_sign_ups_create_one_account(client):
    email = f"race.{uuid.uuid4().hex[:10]}@example.com"
    from backend.main import app
    from fastapi.testclient import TestClient

    def register(i):
        with TestClient(app) as c:
            return c.post("/api/auth/register", json={"name": f"Race {i}", "email": email, "password": PASSWORD},
                          headers={"X-Forwarded-For": f"10.9.0.{i}"}).status_code

    codes = _parallel(8, register)
    assert codes.count(200) == 1 and all(c in (200, 400, 429) for c in codes), codes
    assert db.query_one("SELECT COUNT(*) AS n FROM users WHERE email=%s", (email,))["n"] == 1


def test_simultaneous_first_oauth_sign_ins_share_one_account():
    from backend.auth import oauth_upsert_user
    email = f"oauthrace.{uuid.uuid4().hex[:10]}@example.com"
    sessions = _parallel(6, lambda i: oauth_upsert_user(provider="google", email=email, name="Twin Tabs"))
    assert len({s["user"]["id"] for s in sessions}) == 1
    assert len({s["token"] for s in sessions}) == 6  # each tab still gets its own session


def test_simultaneous_saves_of_one_conversation(client, user):
    def save(i):
        return client.put("/api/conversations/conv_race", headers=user["headers"],
                          json={"title": f"v{i}", "messages": [{"role": "user", "content": f"version {i}"}]}).status_code

    assert set(_parallel(10, save)) == {200}
    convs = client.get("/api/conversations", headers=user["headers"]).json()["conversations"]
    assert len([c for c in convs if c["id"] == "conv_race"]) == 1


def test_many_users_reading_at_once_stay_fast(client, user):
    def read(_):
        t = time.perf_counter()
        r = client.get("/api/profile", headers=user["headers"])
        return r.status_code, time.perf_counter() - t

    out = _parallel(20, read)
    assert {code for code, _ in out} == {200}
    assert max(s for _, s in out) < 10
