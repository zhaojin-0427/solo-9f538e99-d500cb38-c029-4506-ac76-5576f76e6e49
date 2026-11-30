"""Multi-process concurrency tests: several uvicorn processes share one
SQLite file (the same situation as multiple containers/workers mounting the
same volume). Results must still match some serial processing order.
"""
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time

import httpx
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

TWO_BORROW = {
    "protection_khz": 100,
    "mics": [
        {"mic": 1, "primary": 500, "backups": [640, 960, 1250]},
        {"mic": 2, "primary": 750, "backups": [960, 1250]},
        {"mic": 3, "primary": 1100, "backups": [520, 960, 1250]},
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


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class ServerFarm:
    """A set of uvicorn processes sharing one SQLite database file."""

    def __init__(self, db_path, count):
        self.db_path = db_path
        self.procs = []
        self.bases = []
        env = dict(
            os.environ,
            MIC_DB_PATH=db_path,
            MIC_DB_URL=f"sqlite:///{db_path}",
        )
        # create the schema up front so the processes don't race init_db
        subprocess.run(
            [sys.executable, "-c", "from app.db import init_db; init_db()"],
            env=env,
            cwd=ROOT,
            check=True,
        )
        for _ in range(count):
            port = _free_port()
            proc = subprocess.Popen(
                [
                    sys.executable, "-m", "uvicorn", "app.main:app",
                    "--host", "127.0.0.1", "--port", str(port),
                ],
                env=env,
                cwd=ROOT,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self.procs.append(proc)
            self.bases.append(f"http://127.0.0.1:{port}")
        for base in self.bases:
            self._wait_health(base)

    @staticmethod
    def _wait_health(base, timeout=30.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                r = httpx.get(f"{base}/health", timeout=1.0)
                if r.status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.2)
        raise RuntimeError(f"server at {base} did not become healthy")

    def stop(self):
        for proc in self.procs:
            proc.terminate()
        for proc in self.procs:
            proc.wait(timeout=10)
        self.procs.clear()
        self.bases.clear()


@pytest.fixture()
def farm(tmp_path):
    farms = []

    def make(count=2):
        f = ServerFarm(str(tmp_path / f"shared-{len(farms)}.db"), count)
        farms.append(f)
        return f

    yield make
    for f in farms:
        f.stop()


def _post_concurrently(jobs):
    """jobs: key -> (base, path, payload). Fires all requests at once."""
    results = {}
    barrier = threading.Barrier(len(jobs))

    def run(key, base, path, payload):
        barrier.wait()
        with httpx.Client(base_url=base, timeout=30.0) as cli:
            r = cli.post(path, json=payload)
        results[key] = (r.status_code, r.json())

    threads = [
        threading.Thread(target=run, args=(k, *spec)) for k, spec in jobs.items()
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def _create_show(base, body):
    with httpx.Client(base_url=base, timeout=30.0) as cli:
        r = cli.post("/shows", json=body)
        r.raise_for_status()
        return r.json()


def _claim(base, sid, mic):
    with httpx.Client(base_url=base, timeout=30.0) as cli:
        r = cli.post(f"/shows/{sid}/claims", json={"mic": mic})
        assert r.status_code == 200, r.text
        return r.json()


def _borrow(base, sid, freq=None):
    payload = {} if freq is None else {"frequency_khz": freq}
    with httpx.Client(base_url=base, timeout=30.0) as cli:
        r = cli.post(f"/shows/{sid}/borrow", json=payload)
        assert r.status_code == 200, r.text
        return r.json()


def test_cross_process_same_mic_claims_share_one_receipt(farm):
    f = farm(2)
    a, b = f.bases
    sid = _create_show(a, SLACK)["show_id"]

    jobs = {}
    for i in range(3):
        jobs[f"a{i}"] = (a, f"/shows/{sid}/claims", {"mic": 1})
        jobs[f"b{i}"] = (b, f"/shows/{sid}/claims", {"mic": 1})
    results = _post_concurrently(jobs)

    assert all(code == 200 for code, _ in results.values())
    receipts = {body["receipt_id"] for _, body in results.values()}
    assert len(receipts) == 1, f"one receipt expected across processes: {results}"
    fresh = [body for _, body in results.values() if body["reused"] is False]
    assert len(fresh) == 1

    # both processes see the same single claim
    for base in f.bases:
        with httpx.Client(base_url=base, timeout=30.0) as cli:
            state = cli.get(f"/shows/{sid}").json()
        assert [c["receipt_id"] for c in state["claims"]] == list(receipts)


def test_cross_process_claim_and_borrow_never_share_a_frequency(farm):
    f = farm(2)
    a, b = f.bases
    sid = _create_show(a, TWO_BORROW)["show_id"]
    first = _claim(a, sid, 1)
    assert first["remaining_reserve"] == [960, 1250]

    results = _post_concurrently(
        {
            "claim": (a, f"/shows/{sid}/claims", {"mic": 2}),
            "borrow": (b, f"/shows/{sid}/borrow", {"frequency_khz": 960}),
        }
    )
    assert all(code == 200 for code, _ in results.values())
    claim = results["claim"][1]
    borrow = results["borrow"][1]

    # exactly the two serial orders are possible:
    #   claim first -> 960 issued, borrow window closed -> denied
    #   borrow first -> 960 lent, claim picks 1250 from the rest
    outcome = (
        claim["frequency_khz"],
        borrow["approved"],
        borrow["borrowed_khz"],
    )
    assert outcome in ((960, False, None), (1250, True, 960)), results
    if borrow["approved"]:
        assert claim["frequency_khz"] != borrow["borrowed_khz"]


def test_cross_process_two_borrows_do_not_drain_the_pool(farm):
    f = farm(2)
    a, b = f.bases
    sid = _create_show(a, TWO_BORROW)["show_id"]
    _claim(a, sid, 1)

    results = _post_concurrently(
        {
            "b960": (a, f"/shows/{sid}/borrow", {"frequency_khz": 960}),
            "b1250": (b, f"/shows/{sid}/borrow", {"frequency_khz": 1250}),
        }
    )
    assert all(code == 200 for code, _ in results.values())
    bodies = [body for _, body in results.values()]
    approved = [x for x in bodies if x["approved"]]
    denied = [x for x in bodies if not x["approved"]]
    assert len(approved) == 1, results
    assert len(denied) == 1, results
    assert denied[0]["shortfall_mics"] == [2, 3]
    assert denied[0]["reason"]

    # the surviving reserve point still serves the second failing mic
    second = _claim(b, sid, 2)
    assert second["frequency_khz"] != approved[0]["borrowed_khz"]


def test_restart_returns_same_receipt(farm, tmp_path):
    f = farm(1)
    base = f.bases[0]
    sid = _create_show(base, SLACK)["show_id"]
    first = _claim(base, sid, 1)
    assert first["reused"] is False
    f.stop()

    # start a fresh process on the same SQLite file: the receipt must come back
    g = ServerFarm(f.db_path, 1)
    try:
        again = _claim(g.bases[0], sid, 1)
        assert again["reused"] is True
        assert again["receipt_id"] == first["receipt_id"]
        assert again["frequency_khz"] == first["frequency_khz"]
    finally:
        g.stop()
