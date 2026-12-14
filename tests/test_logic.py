"""Logic tests for UptimeProof. Standard library only.

Run either way:
    python3 tests/test_logic.py
    python -m pytest tests/test_logic.py -v

These run the real contract source against tests/_stub_sdk.py, a small
stand-in for the GenLayer SDK. They check the contract's own logic. They
prove nothing about GenVM behaviour or about a live fetch.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _stub_sdk  # noqa: E402

URL = "https://gen402-gateway.example.dev/listings"
URL2 = "https://api.example.dev/v1/latest?from=USD&to=IDR"
OWNER = _stub_sdk.Address(b"\x01" * 20)
STRANGER = _stub_sdk.Address(b"\x02" * 20)


def fresh():
    world = _stub_sdk.World()
    mod = _stub_sdk.load(world)
    world.sender = OWNER
    return world, mod, mod.UptimeProof()


def raises(fn, fragment=""):
    try:
        fn()
    except Exception as err:
        assert fragment in str(err), "expected %r in %r" % (fragment, str(err))
        return True
    raise AssertionError("expected an error containing %r" % fragment)


# ---------------------------------------------------------------- pure helpers
def test_validate_url_label_marker():
    _, mod, _ = fresh()
    assert mod.validate_url("  https://example.com/health  ") == "https://example.com/health"
    raises(lambda: mod.validate_url("http://example.com/health"), "https://")
    raises(lambda: mod.validate_url("https://example.com/a b"), "whitespace")
    raises(lambda: mod.validate_url("https://example.com/" + "a" * 281), "300 chars")
    assert mod.validate_label(" Gateway ") == "Gateway"
    raises(lambda: mod.validate_label(""), "1-80")
    raises(lambda: mod.validate_label("x" * 81), "1-80")
    assert mod.validate_marker(" listings ") == "listings"
    assert mod.validate_marker("All Systems") == "All Systems"   # inner space is fine
    assert mod.validate_marker("x" * 80) == "x" * 80
    raises(lambda: mod.validate_marker(""), "1-80")
    raises(lambda: mod.validate_marker("x" * 81), "1-80")
    raises(lambda: mod.validate_marker("a\nb"), "control")


def test_verdict_rule():
    _, mod, _ = fresh()
    v = mod.verdict_for
    assert v(200, 1) == "UP"
    assert v(204, 1) == "UP"
    assert v(299, 1) == "UP"
    assert v(200, 0) == "DEGRADED"
    assert v(299, 0) == "DEGRADED"
    assert v(301, 1) == "DOWN"      # a redirect answer is not up
    assert v(404, 1) == "DOWN"
    assert v(500, 0) == "DOWN"
    assert v(0, 0) == "DOWN"        # agreed fetch failure
    assert v(199, 1) == "DOWN"


def test_clean_proposal():
    _, mod, _ = fresh()
    c = mod.clean_proposal
    assert c({"ok": 1, "status": 200, "marker": 1}) == {"ok": 1, "status": 200, "marker": 1}
    assert c({"ok": 0, "status": 0, "marker": 0}) == {"ok": 0, "status": 0, "marker": 0}
    assert c({"ok": 1, "status": 404, "marker": 0}) == {"ok": 1, "status": 404, "marker": 0}
    for bad in (
        None, "junk", [],
        {"ok": True, "status": 200, "marker": 1},       # True is not 1
        {"ok": 1, "status": 200, "marker": True},
        {"ok": 1, "status": "200", "marker": 1},
        {"ok": 1, "status": 200.0, "marker": 1},        # no floats
        {"ok": 2, "status": 200, "marker": 1},
        {"ok": 1, "status": 99, "marker": 1},
        {"ok": 1, "status": 600, "marker": 1},
        {"ok": 1, "status": 0, "marker": 0},            # ok needs a real status
        {"ok": 0, "status": 200, "marker": 0},          # failure has no status
        {"ok": 0, "status": 0, "marker": 1},            # failure saw no marker
        {"ok": 1, "status": 200, "marker": 1, "extra": 0},
        {"ok": 1, "status": 200},
    ):
        assert c(bad) is None, bad
    assert mod.same_proposal({"ok": 1}, {"ok": 1}) is True
    assert mod.same_proposal({"ok": 1}, {"ok": True}) is False


def test_judge_requires_exact_observation():
    _, mod, _ = fresh()
    up = {"ok": 1, "status": 200, "marker": 1}
    degraded = {"ok": 1, "status": 200, "marker": 0}
    down = {"ok": 0, "status": 0, "marker": 0}
    j = mod.judge
    assert j(up, up) is True
    assert j(degraded, degraded) is True
    assert j(down, down) is True
    # any field differing from the validator's own fetch is rejected
    assert j(up, degraded) is False
    assert j(degraded, up) is False
    assert j(up, down) is False
    assert j(down, up) is False
    assert j({"ok": 1, "status": 201, "marker": 1}, up) is False
    assert j("junk", up) is False
    assert j(up, None) is False


# ---------------------------------------------------------------- contract flow
def test_register_and_views():
    world, mod, proof = fresh()
    assert proof.register_endpoint(URL, "Gen402 gateway listings", "listings") == 1
    assert proof.get_endpoint_count() == 1
    assert proof.endpoint_id_of(URL, "listings") == 1
    assert proof.endpoint_id_of(URL, "other") == 0
    got = json.loads(proof.get_endpoint(1))
    assert got["url"] == URL and got["marker"] == "listings"
    assert got["latest_verdict"] == "" and got["probe_count"] == 0 and got["uptime_bps"] == 0
    assert got["created_by"] == "0x" + "01" * 20
    assert len(json.loads(proof.list_endpoints())) == 1
    assert json.loads(proof.get_history(1, 10)) == []
    raises(lambda: proof.get_endpoint(9), "Endpoint not found")
    raises(lambda: proof.probe(9), "Endpoint not found")
    # one endpoint per URL/marker pair; same URL, other marker is a new endpoint
    raises(lambda: proof.register_endpoint(URL, "Again", "listings"), "already registered")
    assert proof.register_endpoint(URL, "Gateway contract field", "contract") == 2
    raises(lambda: proof.register_endpoint("http://example.com/x", "x", "y"), "https://")
    raises(lambda: proof.register_endpoint(URL2, "", "IDR"), "1-80")
    raises(lambda: proof.register_endpoint(URL2, "Rates", ""), "1-80")
    assert proof.get_owner() == "0x" + "01" * 20


def test_probe_up_degraded_down_and_uptime():
    world, mod, proof = fresh()
    proof.register_endpoint(URL, "Gateway", "listings")
    mod.now_ts = lambda: 1000
    world.mock(URL, 200, '{"listings": []}')
    assert proof.probe(1) == "UP"
    assert world.run_validator() is True
    got = json.loads(proof.get_endpoint(1))
    assert got["latest_verdict"] == "UP" and got["latest_status"] == 200
    assert got["probe_count"] == 1 and got["up_count"] == 1 and got["uptime_bps"] == 10000

    # answering 200 but the marker is gone: DEGRADED, not up
    mod.now_ts = lambda: 2000
    world.mock(URL, 200, '{"error": "maintenance"}')
    assert proof.probe(1) == "DEGRADED"
    assert world.run_validator() is True
    got = json.loads(proof.get_endpoint(1))
    assert got["degraded_count"] == 1 and got["uptime_bps"] == 5000

    # error status: DOWN even though the marker is in the body
    mod.now_ts = lambda: 3000
    world.mock(URL, 503, "listings unavailable")
    assert proof.probe(1) == "DOWN"
    assert world.run_validator() is True
    got = json.loads(proof.get_endpoint(1))
    assert got["latest_status"] == 503 and got["down_count"] == 1
    assert got["uptime_bps"] == 3333            # 1 of 3 probes up

    hist = json.loads(proof.get_history(1, 10))
    assert [p["probe_no"] for p in hist] == [3, 2, 1]     # newest first
    assert [p["verdict"] for p in hist] == ["DOWN", "DEGRADED", "UP"]
    assert json.loads(proof.get_probe(1, 1))["probed_at"] == 1000
    # every stored verdict re-derives from the stored observation alone
    for p in hist:
        assert mod.verdict_for(p["status"], p["marker"]) == p["verdict"]


def test_probe_fetch_failure_is_stored_not_reverted():
    world, mod, proof = fresh()
    proof.register_endpoint(URL, "Gateway", "listings")
    mod.now_ts = lambda: 1000
    world.mock(URL, 200, '{"listings": []}')
    assert proof.probe(1) == "UP"
    # the endpoint stops answering at all: a DOWN record, status 0
    mod.now_ts = lambda: 2000
    world.fail(URL)
    assert proof.probe(1) == "DOWN"
    assert world.run_validator() is True
    got = json.loads(proof.get_endpoint(1))
    assert got["probe_count"] == 2 and got["down_count"] == 1
    assert got["latest_status"] == 0 and got["latest_marker"] == 0
    assert got["uptime_bps"] == 5000
    record = json.loads(proof.get_probe(1, 2))
    assert record == {"endpoint_id": 1, "probe_no": 2, "ok": 0, "status": 0,
                      "marker": 0, "verdict": "DOWN", "probed_at": 2000}
    # and it recovers on the next probe
    world.mock(URL, 200, '{"listings": [1]}')
    assert proof.probe(1) == "UP"
    assert json.loads(proof.get_endpoint(1))["uptime_bps"] == 6666


def test_tampered_proposal_never_reaches_storage():
    world, mod, proof = fresh()
    proof.register_endpoint(URL, "Gateway", "listings")
    world.mock(URL, 503, "down")
    assert proof.probe(1) == "DOWN"
    record = proof.get_endpoint(1)
    for bad in (
        {"ok": 1, "status": 200, "marker": 1, "extra": 0},
        {"ok": True, "status": 200, "marker": 1},
        {"ok": 0, "status": 200, "marker": 1},
        "junk",
    ):
        world.forced = bad
        raises(lambda: proof.probe(1), "malformed proposal")
        assert world.run_validator() is False
        assert proof.get_endpoint(1) == record
    world.forced = None
    # a well-formed lie (UP while the endpoint is down) is caught by the
    # validator's own fetch, which is the whole point of the consensus
    world.forced = {"ok": 1, "status": 200, "marker": 1}
    proof.probe(1)
    assert world.run_validator() is False
    world.forced = None


def test_history_ring_keeps_last_32():
    world, mod, proof = fresh()
    proof.register_endpoint(URL, "Gateway", "listings")
    for i in range(1, 41):
        mod.now_ts = lambda i=i: 1000 + i
        world.mock(URL, 200, "listings")
        assert proof.probe(1) == "UP"
    got = json.loads(proof.get_endpoint(1))
    assert got["probe_count"] == 40 and got["up_count"] == 40 and got["uptime_bps"] == 10000
    hist = json.loads(proof.get_history(1, 100))
    assert len(hist) == 32
    assert [p["probe_no"] for p in hist] == list(range(40, 8, -1))
    assert json.loads(proof.get_probe(1, 9))["probed_at"] == 1009
    raises(lambda: proof.get_probe(1, 8), "no longer kept")
    raises(lambda: proof.get_probe(1, 41), "Probe not found")
    assert json.loads(proof.get_history(1, 0)) == []


def test_two_endpoints_do_not_share_history():
    world, mod, proof = fresh()
    proof.register_endpoint(URL, "Gateway", "listings")
    proof.register_endpoint(URL2, "USD/IDR rate", "IDR")
    world.mock(URL, 200, '{"listings": []}')
    world.mock(URL2, 200, '{"rates": {"IDR": 18391}}')
    assert proof.probe(1) == "UP"
    assert proof.probe(2) == "UP"
    world.mock(URL2, 500, "oops")
    assert proof.probe(2) == "DOWN"
    assert json.loads(proof.get_endpoint(1))["uptime_bps"] == 10000
    assert json.loads(proof.get_endpoint(2))["uptime_bps"] == 5000
    assert len(json.loads(proof.get_history(1, 10))) == 1
    assert len(json.loads(proof.get_history(2, 10))) == 2


def test_owner_controls():
    world, mod, proof = fresh()
    world.sender = STRANGER
    raises(lambda: proof.transfer_ownership(STRANGER), "Only owner")
    world.sender = OWNER
    proof.transfer_ownership(STRANGER)
    assert proof.get_owner() == "0x" + "02" * 20
    raises(lambda: proof.transfer_ownership(OWNER), "Only owner")


if __name__ == "__main__":
    tests = [(name, fn) for name, fn in sorted(globals().items()) if name.startswith("test_") and callable(fn)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print("PASS", name)
        except Exception as err:
            failed += 1
            print("FAIL", name, "-", type(err).__name__, err)
    print("%d passed, %d failed" % (len(tests) - failed, failed))
    sys.exit(1 if failed else 0)
