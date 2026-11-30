"""Concurrency tests: simultaneous claims/borrows on one show must produce
results that some serial, one-by-one processing order would also produce.
"""
import os
import tempfile
import threading

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(monkeypatch):
    tmp_dir = tempfile.mkdtemp(prefix="micdb-")
    db_path = os.path.join(tmp_dir, "test.db")
    monkeypatch.setenv("MIC_DB_PATH", db_path)
    monkeypatch.setenv("MIC_DB_URL", f"sqlite:///{db_path}")

    import importlib

    import app.db as db_mod
    import app.models as models_mod  # noqa: F401
    import app.main as main_mod

    importlib.reload(db_mod)
    importlib.reload(models_mod)
    importlib.reload(main_mod)
    db_mod.init_db()

    with TestClient(main_mod.app) as c:
        yield c


TIGHT = {
    "protection_khz": 100,
    "mics": [
        {"mic": 1, "primary": 500, "backups": [520, 820]},
        {"mic": 2, "primary": 800, "backups": [520, 820]},
    ],
}

SLACK = {
    "protection_khz": 100,
    "mics": [
        {"mic": 1, "primary": 500, "backups": [560, 640, 820, 900, 1250]},
        {"mic": 2, "primary": 750, "backups": [560, 640, 820, 900, 1250]},
        {"mic": 3, "primary": 1100, "backups": [560, 640, 820, 900, 1250]},
    ],
}

# Reserve is exactly [640, 960, 1250]; the first claim takes 640, leaving
# [960, 1250]. Lending either one alone is fine, lending both leaves mics 2
# and 3 without any compliant backup.
TWO_BORROW = {
    "protection_khz": 100,
    "mics": [
        {"mic": 1, "primary": 500, "backups": [640, 960, 1250]},
        {"mic": 2, "primary": 750, "backups": [960, 1250]},
        {"mic": 3, "primary": 1100, "backups": [520, 960, 1250]},
    ],
}


def _create(client, body):
    r = client.post("/shows", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def _concurrent(client, jobs):
    """Run POST jobs simultaneously; jobs: key -> (path, payload)."""
    results = {}
    barrier = threading.Barrier(len(jobs))

    def run(key, path, payload):
        barrier.wait()
        r = client.post(path, json=payload)
        results[key] = (r.status_code, r.json())

    threads = [
        threading.Thread(target=run, args=(key, path, payload))
        for key, (path, payload) in jobs.items()
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def _claim(client, sid, mic):
    r = client.post(f"/shows/{sid}/claims", json={"mic": mic})
    assert r.status_code == 200, r.text
    return r.json()


def _borrow(client, sid, freq=None):
    payload = {} if freq is None else {"frequency_khz": freq}
    r = client.post(f"/shows/{sid}/borrow", json=payload)
    assert r.status_code == 200, r.text
    return r.json()


def _outcome(claim_json, borrow_json):
    """Order-independent fingerprint of a claim+borrow pair of responses."""
    return (
        claim_json["frequency_khz"],
        borrow_json["approved"],
        borrow_json["borrowed_khz"],
        borrow_json["reason"],
    )


# --------------------------------------------------------------------------- #
# same mic, concurrent duplicate claims -> one shared receipt
# --------------------------------------------------------------------------- #
def test_concurrent_same_mic_claims_get_same_receipt(client):
    sid = _create(client, SLACK)["show_id"]

    results = _concurrent(
        client, {f"c{i}": (f"/shows/{sid}/claims", {"mic": 1}) for i in range(6)}
    )

    receipts = {body["receipt_id"] for _, body in results.values()}
    assert all(code == 200 for code, _ in results.values())
    assert len(receipts) == 1, f"concurrent duplicate claims must share one receipt: {results}"
    fresh = [body for _, body in results.values() if body["reused"] is False]
    assert len(fresh) == 1, "exactly one request may create the receipt"
    freqs = {body["frequency_khz"] for _, body in results.values()}
    assert len(freqs) == 1

    state = client.get(f"/shows/{sid}").json()
    assert len(state["claims"]) == 1


# --------------------------------------------------------------------------- #
# two first claims racing on one fresh show
# --------------------------------------------------------------------------- #
def test_concurrent_first_claims_serialize(client):
    sid = _create(client, TIGHT)["show_id"]
    results = _concurrent(
        client,
        {
            "mic1": (f"/shows/{sid}/claims", {"mic": 1}),
            "mic2": (f"/shows/{sid}/claims", {"mic": 2}),
        },
    )
    assert all(code == 200 for code, _ in results.values())
    by_mic = {body["mic"]: body for _, body in results.values()}
    # one of them was handled first, the other second
    assert sorted(body["order"] for body in by_mic.values()) == [1, 2]
    # TIGHT reserve is [520, 820]: first claim takes 520, second takes 820
    assert sorted(body["frequency_khz"] for body in by_mic.values()) == [520, 820]
    assert len(client.get(f"/shows/{sid}").json()["claims"]) == 2


# --------------------------------------------------------------------------- #
# claim vs borrow racing for the same point
# --------------------------------------------------------------------------- #
def test_concurrent_claim_and_borrow_never_share_a_frequency(client):
    def fresh_show():
        sid = _create(client, TWO_BORROW)["show_id"]
        first = _claim(client, sid, 1)
        assert first["frequency_khz"] == 640
        assert first["remaining_reserve"] == [960, 1250]
        return sid

    # serial replay A: claim first, then borrow -> second receipt signed, the
    # borrow window is already closed
    sid = fresh_show()
    c = _claim(client, sid, 2)
    b = _borrow(client, sid, 960)
    replay_claim_first = _outcome(c, b)
    assert replay_claim_first == (960, False, None, "second issue already made; reserve is closed to lending")

    # serial replay B: borrow first, then claim -> claim picks from the rest
    sid = fresh_show()
    b = _borrow(client, sid, 960)
    c = _claim(client, sid, 2)
    replay_borrow_first = _outcome(c, b)
    assert replay_borrow_first == (1250, True, 960, None)

    # concurrent execution must match one of the two serial orders
    sid = fresh_show()
    results = _concurrent(
        client,
        {
            "claim": (f"/shows/{sid}/claims", {"mic": 2}),
            "borrow": (f"/shows/{sid}/borrow", {"frequency_khz": 960}),
        },
    )
    assert all(code == 200 for code, _ in results.values())
    outcome = _outcome(results["claim"][1], results["borrow"][1])
    assert outcome in (replay_claim_first, replay_borrow_first), outcome

    state = client.get(f"/shows/{sid}").json()
    issued = {c["frequency_khz"] for c in state["claims"]}
    lent = {b["borrowed_khz"] for b in state["borrows"] if b["approved"]}
    assert not (issued & lent), "a frequency was both issued and lent out"


# --------------------------------------------------------------------------- #
# two concurrent borrows must be checked against already-lent records
# --------------------------------------------------------------------------- #
def test_concurrent_borrows_checked_against_lent_records(client):
    sid = _create(client, TWO_BORROW)["show_id"]
    first = _claim(client, sid, 1)
    assert first["remaining_reserve"] == [960, 1250]

    results = _concurrent(
        client,
        {
            "b960": (f"/shows/{sid}/borrow", {"frequency_khz": 960}),
            "b1250": (f"/shows/{sid}/borrow", {"frequency_khz": 1250}),
        },
    )
    assert all(code == 200 for code, _ in results.values())
    bodies = {k: v[1] for k, v in results.items()}
    approved = [b for b in bodies.values() if b["approved"]]
    denied = [b for b in bodies.values() if not b["approved"]]

    # each alone is lendable, both together would drain the pool: exactly one
    # may win, and the loser must be told which mics would go short
    assert len(approved) == 1, bodies
    assert len(denied) == 1, bodies
    assert approved[0]["borrowed_khz"] in (960, 1250)
    assert denied[0]["shortfall_mics"] == [2, 3]
    assert denied[0]["reason"]

    state = client.get(f"/shows/{sid}").json()
    lent = [b["borrowed_khz"] for b in state["borrows"] if b["approved"]]
    assert len(lent) == 1
    assert sorted(state["remaining_reserve"]) == [f for f in (960, 1250) if f not in lent]

    # the surviving point still serves the second failing mic
    second = _claim(client, sid, 2)
    assert second["frequency_khz"] in (960, 1250)
    assert second["frequency_khz"] not in lent


# --------------------------------------------------------------------------- #
# borrow window vs the second claim
# --------------------------------------------------------------------------- #
def test_borrow_after_second_claim_is_denied(client):
    sid = _create(client, SLACK)["show_id"]
    _claim(client, sid, 1)
    _claim(client, sid, 2)
    out = _borrow(client, sid)
    assert out["approved"] is False
    assert out["reason"] == "second issue already made; reserve is closed to lending"


def test_concurrent_second_claim_and_borrow_window(client):
    def fresh_show():
        sid = _create(client, SLACK)["show_id"]
        _claim(client, sid, 1)
        return sid

    # serial replay A: second claim first -> borrow window closed
    sid = fresh_show()
    c = _claim(client, sid, 2)
    b = _borrow(client, sid)
    replay_claim_first = _outcome(c, b)
    assert replay_claim_first[1:] == (False, None, "second issue already made; reserve is closed to lending")

    # serial replay B: borrow first -> approved, claim picks from the rest
    sid = fresh_show()
    b = _borrow(client, sid)
    c = _claim(client, sid, 2)
    replay_borrow_first = _outcome(c, b)
    assert replay_borrow_first[1] is True
    assert replay_borrow_first[0] != replay_borrow_first[2]

    sid = fresh_show()
    results = _concurrent(
        client,
        {
            "claim": (f"/shows/{sid}/claims", {"mic": 2}),
            "borrow": (f"/shows/{sid}/borrow", {}),
        },
    )
    assert all(code == 200 for code, _ in results.values())
    outcome = _outcome(results["claim"][1], results["borrow"][1])
    assert outcome in (replay_claim_first, replay_borrow_first), outcome


# --------------------------------------------------------------------------- #
# restart: receipts survive and stay re-fetchable
# --------------------------------------------------------------------------- #
def test_restart_returns_same_receipt(monkeypatch):
    tmp_dir = tempfile.mkdtemp(prefix="micdb-")
    db_path = os.path.join(tmp_dir, "restart.db")
    monkeypatch.setenv("MIC_DB_PATH", db_path)
    monkeypatch.setenv("MIC_DB_URL", f"sqlite:///{db_path}")

    import importlib

    def build_client():
        import app.db as db_mod
        import app.models as models_mod  # noqa: F401
        import app.main as main_mod

        importlib.reload(db_mod)
        importlib.reload(models_mod)
        importlib.reload(main_mod)
        db_mod.init_db()
        return db_mod, TestClient(main_mod.app)

    db_mod, client1 = build_client()
    sid = _create(client1, SLACK)["show_id"]
    first = _claim(client1, sid, 1)
    assert first["reused"] is False
    client1.close()
    db_mod.engine.dispose()

    # simulate a service restart: fresh engine/app on the same SQLite file
    _, client2 = build_client()
    again = _claim(client2, sid, 1)
    assert again["reused"] is True
    assert again["receipt_id"] == first["receipt_id"]
    assert again["frequency_khz"] == first["frequency_khz"]

    state = client2.get(f"/shows/{sid}").json()
    assert [c["receipt_id"] for c in state["claims"]] == [first["receipt_id"]]

    # the show still works after the restart
    second = _claim(client2, sid, 2)
    assert second["order"] == 2
    client2.close()
