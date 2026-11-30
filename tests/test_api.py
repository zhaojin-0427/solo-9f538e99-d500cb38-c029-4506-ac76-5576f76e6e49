import os
import tempfile

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(monkeypatch):
    tmp_dir = tempfile.mkdtemp(prefix="micdb-")
    db_path = os.path.join(tmp_dir, "test.db")
    monkeypatch.setenv("MIC_DB_PATH", db_path)
    monkeypatch.setenv("MIC_DB_URL", f"sqlite:///{db_path}")

    # Import lazily so the env vars are picked up by app.db at import time.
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
    # 2 mics, protection 100 kHz; the minimum reserve is exactly 2 points and
    # every point is needed -> any borrow must be refused.
    "protection_khz": 100,
    "mics": [
        {"mic": 1, "primary": 500, "backups": [520, 820]},
        {"mic": 2, "primary": 800, "backups": [520, 820]},
    ],
}

SLACK = {
    # 3 mics, primaries 500/750/1100 (non-arithmetic spacing so the IMD3
    # products 2f1-f2 never land on the third frequency). The minimum reserve
    # is 3 points; a wider 5-point pool is offered so a borrow can be approved.
    "protection_khz": 100,
    "mics": [
        {"mic": 1, "primary": 500, "backups": [560, 640, 820, 900, 1250]},
        {"mic": 2, "primary": 750, "backups": [560, 640, 820, 900, 1250]},
        {"mic": 3, "primary": 1100, "backups": [560, 640, 820, 900, 1250]},
    ],
}


def _create(client, body):
    r = client.post("/shows", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def test_health(client):
    assert client.get("/health").json() == {"status": "ok"}


def test_create_solvable_show_and_minimum_reserve(client):
    data = _create(client, TIGHT)
    assert data["solvable"] is True
    assert len(data["reserve"]) == 2
    assert data["reason"] is None
    # every reserve point is one of the supplied backups
    pool = {520, 820}
    assert set(data["reserve"]).issubset(pool)


def test_no_solution_when_primaries_violating(client):
    body = {
        "protection_khz": 100,
        "mics": [
            {"mic": 1, "primary": 500, "backups": [700]},
            {"mic": 2, "primary": 550, "backups": [800]},
        ],
    }
    r = client.post("/shows", json=body)
    assert r.status_code == 422 or r.status_code in (201,)
    if r.status_code == 201:
        assert r.json()["solvable"] is False


def test_no_solution_empty_backups(client):
    body = {
        "protection_khz": 100,
        "mics": [
            {"mic": 1, "primary": 500, "backups": []},
            {"mic": 2, "primary": 800, "backups": [900]},
        ],
    }
    data = _create(client, body)
    assert data["solvable"] is False
    assert data["reserve"] == []
    assert data["reason"]


def test_more_than_twelve_distinct_backups_rejected(client):
    body = {
        "protection_khz": 10,
        "mics": [
            {"mic": 1, "primary": 100, "backups": list(range(200, 207))},
            {"mic": 2, "primary": 300, "backups": list(range(400, 407))},
        ],
    }
    r = client.post("/shows", json=body)
    assert r.status_code == 422


def test_mic_count_bounds(client):
    body = {"protection_khz": 10, "mics": [
        {"mic": 1, "primary": 100, "backups": [200]},
    ]}
    assert client.post("/shows", json=body).status_code == 422

    body = {"protection_khz": 10, "mics": [
        {"mic": i, "primary": 100 * i, "backups": [1000 + 100 * i]}
        for i in range(1, 8)
    ]}
    assert client.post("/shows", json=body).status_code == 422


def test_claim_idempotent_and_max_two(client):
    show = _create(client, TIGHT)
    sid = show["show_id"]

    r1 = client.post(f"/shows/{sid}/claims", json={"mic": 1})
    assert r1.status_code == 200, r1.text
    first = r1.json()
    assert first["order"] == 1 and first["reused"] is False

    # repeated claim for the same mic returns the original receipt
    r1b = client.post(f"/shows/{sid}/claims", json={"mic": 1})
    assert r1b.status_code == 200
    again = r1b.json()
    assert again["reused"] is True
    assert again["receipt_id"] == first["receipt_id"]
    assert again["frequency_khz"] == first["frequency_khz"]

    # second mic can still be served
    r2 = client.post(f"/shows/{sid}/claims", json={"mic": 2})
    assert r2.status_code == 200, r2.text
    assert r2.json()["order"] == 2

    # a third distinct mic is refused (only 2 mics here -> same mic repeats;
    # use slack show for the strict limit test below)


def test_third_distinct_claim_refused(client):
    show = _create(client, SLACK)
    sid = show["show_id"]
    for mic in (1, 2):
        r = client.post(f"/shows/{sid}/claims", json={"mic": mic})
        assert r.status_code == 200, r.text
    r = client.post(f"/shows/{sid}/claims", json={"mic": 3})
    assert r.status_code == 409


def test_claim_on_unsolvable_show_refused(client):
    body = {
        "protection_khz": 100,
        "mics": [
            {"mic": 1, "primary": 500, "backups": []},
            {"mic": 2, "primary": 800, "backups": [900]},
        ],
    }
    show = _create(client, body)
    r = client.post(f"/shows/{show['show_id']}/claims", json={"mic": 1})
    assert r.status_code == 409


def test_borrow_denied_then_second_claim_still_works(client):
    show = _create(client, TIGHT)
    sid = show["show_id"]
    claimed = client.post(f"/shows/{sid}/claims", json={"mic": 1}).json()
    # an actually-remaining, not-yet-issued reserve point
    lend_target = next(f for f in show["reserve"] if f != claimed["frequency_khz"])

    r = client.post(f"/shows/{sid}/borrow", json={"frequency_khz": lend_target})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["approved"] is False
    assert out["shortfall_mics"] == [2], "denial must name the mics going short"
    assert set(out["remaining_reserve"]) == set(show["reserve"]) - {claimed["frequency_khz"]}

    # denial changes nothing: the second mic still gets a compliant frequency
    r2 = client.post(f"/shows/{sid}/claims", json={"mic": 2})
    assert r2.status_code == 200, r2.text


def test_borrow_approved_then_second_claim(client):
    show = _create(client, SLACK)
    sid = show["show_id"]
    client.post(f"/shows/{sid}/claims", json={"mic": 1})

    # ask the API to pick any lendable point
    r = client.post(f"/shows/{sid}/borrow", json={})
    assert r.status_code == 200, r.text
    out = r.json()
    if out["approved"]:
        lent = out["borrowed_khz"]
        assert lent in show["reserve"]
        assert lent not in out["remaining_reserve"]

        # every remaining possible second mic must still be serviceable
        for mic in (2, 3):
            r2 = client.post(f"/shows/{sid}/claims", json={"mic": mic})
            assert r2.status_code == 200, (mic, r2.text)
            # reset: build a fresh show for the next mic
            if mic == 2:
                show = _create(client, SLACK)
                sid = show["show_id"]
                client.post(f"/shows/{sid}/claims", json={"mic": 1})
                client.post(f"/shows/{sid}/borrow", json={"frequency_khz": lent})
    else:
        # if the minimum reserve is tight, a specific non-lendable point must
        # at least be reported with the shortfall mics
        assert out["shortfall_mics"]


def test_borrow_window_rules(client):
    show = _create(client, TIGHT)
    sid = show["show_id"]

    # before first issue: window closed
    r = client.post(f"/shows/{sid}/borrow", json={})
    assert r.status_code == 200
    assert r.json()["approved"] is False

    client.post(f"/shows/{sid}/claims", json={"mic": 1})
    client.post(f"/shows/{sid}/claims", json={"mic": 2})

    # after second issue: window closed
    r = client.post(f"/shows/{sid}/borrow", json={})
    assert r.status_code == 200
    assert r.json()["approved"] is False


def test_borrow_unknown_frequency_denied(client):
    show = _create(client, TIGHT)
    sid = show["show_id"]
    client.post(f"/shows/{sid}/claims", json={"mic": 1})
    r = client.post(f"/shows/{sid}/borrow", json={"frequency_khz": 999999})
    assert r.status_code == 200
    assert r.json()["approved"] is False


def test_show_not_found(client):
    assert client.get("/shows/9999").status_code == 404
    assert client.post("/shows/9999/claims", json={"mic": 1}).status_code == 404
    assert client.post("/shows/9999/borrow", json={}).status_code == 404


def test_full_state_and_active_frequencies(client):
    show = _create(client, TIGHT)
    sid = show["show_id"]
    client.post(f"/shows/{sid}/claims", json={"mic": 1})
    state = client.get(f"/shows/{sid}").json()
    assert len(state["claims"]) == 1
    # mic 1 moved off its primary; mic 2 still on primary
    assert state["active"]["1"] != 500
    assert state["active"]["2"] == 800
