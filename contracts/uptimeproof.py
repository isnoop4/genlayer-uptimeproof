# { "Depends": "py-genlayer:1jb45aa8ynh2a9c9xn3b7qqh8sm5q93hwfp7jqmwsfhh8jpz09h6" }
"""UptimeProof — consensus over whether a real public endpoint is alive.

Anyone registers a real https endpoint URL plus a short marker substring
the response body is expected to contain (for example "listings" for a
paid-API gateway's catalogue, or "IDR" for a currency-rate API). Anyone
may call probe(endpoint_id); validators fetch the URL themselves and
reach consensus on what they observed.

No LLM is involved anywhere. What GenLayer contributes is the consensus,
and the hard facts validators agree on are the HTTP STATUS and whether
the MARKER was present — never a judgement about the service:

  leader     fetches the URL and proposes {ok, status, marker}, all
             integers: ok is 1 when an HTTP response arrived and 0 when
             the fetch itself failed; status is the HTTP status code
             (0 on fetch failure); marker is 1 when the marker substring
             is in the response body, else 0.
  validator  fetches the same URL itself and accepts only if the
             proposal is well-formed AND exactly equals its own
             observation, field for field.
  contract   after consensus, deterministic code derives the verdict
             from the agreed observation with verdict_for() and stores
             the probe. The same observation always gives the same
             stored verdict; the leader never chooses the verdict.

The verdict rule (verdict_for), from the agreed {ok, status, marker}:

  status 200-299 and marker 1   -> UP
  status 200-299 and marker 0   -> DEGRADED   (answering, wrong content)
  anything else                 -> DOWN       (error status, a redirect
                                               that was not followed to
                                               2xx, or ok 0 / status 0,
                                               an agreed fetch failure)

A failed fetch is itself agreed on AND STORED, unlike a change-watcher:
uptime history needs the failures recorded, so probe() stores a DOWN
record with status 0 instead of reverting. A probe reverts only for a
caller error (unknown endpoint id) or a malformed proposal that somehow
passed consensus.

What this proves, and what it does not: it proves that at probe time the
validators could fetch the URL, got that status, and did or did not see
the marker. It does not prove the endpoint is correct, fast, honest, or
up between probes, and a marker is only as meaningful as the substring
chosen at registration. Register the final URL: a 3xx answer is DOWN
here even if a browser would follow the redirect.

State (all storage is TreeMap + JSON strings / u256):
  owner                  Address   may transfer ownership
  endpoint_count         u256      endpoint ids are 1..endpoint_count
  endpoints[id]          str       JSON endpoint (url, label, marker,
                                   created_by, created_at, latest_verdict,
                                   latest_status, latest_marker,
                                   latest_probe_at, probe_count, up_count,
                                   degraded_count, down_count, uptime_bps)
  endpoint_index[key]    u256      url + marker -> endpoint id (one
                                   endpoint per URL/marker pair)
  probe_counts[id]       u256      latest probe number (0 = none)
  history[id*32 + slot]  str       JSON probe record; slot =
                                   (probe_no-1) % 32, a ring that keeps
                                   the last 32 probes per endpoint. A
                                   record holds ok, status, marker,
                                   verdict and probed_at.

uptime_bps is up_count * 10000 // probe_count (integer basis points),
recomputed on every probe, so an uptime percentage is derivable from
stored state alone. DEGRADED probes do not count as up.
"""
import datetime
import json

from genlayer import *


HISTORY_SIZE = 32          # probes kept per endpoint (ring buffer)
MAX_URL_LEN = 300
MAX_LABEL_LEN = 80
MAX_MARKER_LEN = 80

VERDICT_UP = "UP"
VERDICT_DEGRADED = "DEGRADED"
VERDICT_DOWN = "DOWN"
VERDICTS = (VERDICT_UP, VERDICT_DEGRADED, VERDICT_DOWN)


# ----------------------------------------------------------------------
# Pure helpers. No storage, no network: each is unit-tested on its own.
# ----------------------------------------------------------------------
def validate_url(url: str) -> str:
    """An https URL of at most 300 chars with no whitespace. Returns it
    stripped. Anything else is a caller error, not a fetch failure."""
    text = str(url).strip()
    if len(text) < 9 or len(text) > MAX_URL_LEN:
        raise ValueError("url must be an https URL of at most 300 chars")
    if not text.startswith("https://"):
        raise ValueError("url must start with https://")
    if any(ch.isspace() for ch in text):
        raise ValueError("url must not contain whitespace")
    return text


def validate_label(label: str) -> str:
    """A human label of 1-80 chars. Returns it stripped."""
    text = str(label).strip()
    if len(text) < 1 or len(text) > MAX_LABEL_LEN:
        raise ValueError("label must be 1-80 chars")
    return text


def validate_marker(marker: str) -> str:
    """The expected body substring: 1-80 chars, no control characters.
    Returns it stripped. Inner spaces are allowed ("All Systems")."""
    text = str(marker).strip()
    if len(text) < 1 or len(text) > MAX_MARKER_LEN:
        raise ValueError("marker must be 1-80 chars")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise ValueError("marker must not contain control characters")
    return text


def _is_int01(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value in (0, 1)


def verdict_for(status: int, marker: int) -> str:
    """The verdict rule. Pure and total over the agreed observation:
    2xx with the marker is UP, 2xx without it is DEGRADED, everything
    else (including status 0, an agreed fetch failure) is DOWN."""
    if 200 <= int(status) <= 299:
        return VERDICT_UP if int(marker) == 1 else VERDICT_DEGRADED
    return VERDICT_DOWN


def clean_proposal(raw):
    """Check the shape of a leader proposal and return a plain copy, or
    None. A proposal is exactly {ok, status, marker}, all integers
    (True is not 1): ok and marker are 0/1, status is an HTTP status
    code 100-599 when ok is 1, and exactly 0 with marker 0 when ok is 0
    (a fetch that never got an answer saw no marker)."""
    if not isinstance(raw, dict):
        return None
    if set(raw.keys()) != {"ok", "status", "marker"}:
        return None
    ok, status, marker = raw["ok"], raw["status"], raw["marker"]
    if not _is_int01(ok) or not _is_int01(marker):
        return None
    if not isinstance(status, int) or isinstance(status, bool):
        return None
    if ok == 0:
        if status != 0 or marker != 0:
            return None
    elif status < 100 or status > 599:
        return None
    return {"ok": int(ok), "status": int(status), "marker": int(marker)}


def build_proposal(observation):
    """The one proposal that belongs to an observation: the observation
    itself, nothing chosen. `observation` is what observe() returned."""
    return {
        "ok": int(observation["ok"]),
        "status": int(observation["status"]),
        "marker": int(observation["marker"]),
    }


def same_proposal(left, right) -> bool:
    """Exact equality of two proposals, key for key and type for type
    (True is not 1). Anything that cannot be written as JSON is unequal."""
    try:
        return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)
    except (TypeError, ValueError):
        return False


def judge(leader, own_observation) -> bool:
    """The validator's decision. `leader` is the leader's proposal and
    `own_observation` is what this validator fetched itself. The proposal
    must be well-formed and exactly equal to the validator's own
    observation: the leader cannot report a status or a marker its own
    fetch and the validators' fetches do not produce."""
    proposal = clean_proposal(leader)
    if proposal is None:
        return False
    own = clean_proposal(own_observation)
    if own is None:
        return False
    return same_proposal(proposal, own)


def now_ts() -> int:
    """Transaction time as unix seconds (UTC). GenVM serves datetime.now()
    from the transaction's own datetime, so this is the same on every
    node; it is read only outside the non-deterministic block."""
    return int(datetime.datetime.now(datetime.timezone.utc).timestamp())


# ----------------------------------------------------------------------
# Non-deterministic part: runs inside the leader/validator sub-VM only.
# ----------------------------------------------------------------------
def observe(url: str, marker: str) -> dict:
    """Fetch one endpoint. Returns {ok, status, marker} as integers.
    Any failure to get an HTTP answer at all (network, DNS, timeout) is
    the agreed observation {ok: 0, status: 0, marker: 0}, never an
    exception: a failed fetch is a DOWN probe, not a crash."""
    try:
        response = gl.nondet.web.get(url)
        status = int(response.status)
        body = response.body
        if isinstance(body, bytes):
            text = body.decode("utf-8", "ignore")
        else:
            text = str(body)
        return {"ok": 1, "status": status, "marker": 1 if marker in text else 0}
    except Exception:
        return {"ok": 0, "status": 0, "marker": 0}


class UptimeProof(gl.Contract):
    owner: Address
    endpoint_count: u256
    endpoints: TreeMap[u256, str]
    endpoint_index: TreeMap[str, u256]
    probe_counts: TreeMap[u256, u256]
    history: TreeMap[u256, str]

    def __init__(self):
        self.owner = gl.message.sender_address
        self.endpoint_count = u256(0)

    # ------------------------------------------------------------------
    # Internal helpers (deterministic)
    # ------------------------------------------------------------------
    def _addr_key(self, addr) -> str:
        # The same address can arrive as an SDK Address, raw bytes or a
        # "0x..." string; compare on the lowercase hex of the 20 raw bytes.
        if isinstance(addr, str):
            return Address(addr).as_bytes.hex()
        raw = addr.as_bytes if hasattr(addr, "as_bytes") else bytes(addr)
        return raw.hex()

    def _only_owner(self) -> None:
        if self._addr_key(gl.message.sender_address) != self._addr_key(self.owner):
            raise gl.vm.UserError("Only owner")

    def _endpoint(self, endpoint_id: u256) -> dict:
        raw = self.endpoints.get(endpoint_id, "")
        if raw == "":
            raise gl.vm.UserError("Endpoint not found")
        return json.loads(raw)

    def _index_key(self, url: str, marker: str) -> str:
        return url + "\n" + marker

    def _history_key(self, endpoint_id: u256, probe_no: int) -> u256:
        return u256(int(endpoint_id) * HISTORY_SIZE + (probe_no - 1) % HISTORY_SIZE)

    def _stored_probe(self, endpoint_id: u256, probe_no: u256) -> str:
        self._endpoint(endpoint_id)
        count = int(self.probe_counts.get(endpoint_id, u256(0)))
        wanted = int(probe_no)
        if wanted < 1 or wanted > count:
            raise gl.vm.UserError("Probe not found")
        if wanted <= count - HISTORY_SIZE:
            raise gl.vm.UserError("Probe no longer kept (history holds the last 32)")
        return self.history[self._history_key(endpoint_id, wanted)]

    # ------------------------------------------------------------------
    # Anyone: register an endpoint
    # ------------------------------------------------------------------
    @gl.public.write
    def register_endpoint(self, url: str, label: str, marker: str) -> u256:
        """Register a real public https endpoint plus the marker substring
        its body is expected to contain. Anyone may register; one endpoint
        per URL/marker pair. Returns the new endpoint id."""
        try:
            url = validate_url(url)
            label = validate_label(label)
            marker = validate_marker(marker)
        except ValueError as err:
            raise gl.vm.UserError(str(err))
        key = self._index_key(url, marker)
        if int(self.endpoint_index.get(key, u256(0))) != 0:
            raise gl.vm.UserError("Endpoint already registered for this URL and marker")
        endpoint_id = self.endpoint_count + u256(1)
        self.endpoint_count = endpoint_id
        endpoint = {
            "id": int(endpoint_id),
            "url": url,
            "label": label,
            "marker": marker,
            "created_by": "0x" + self._addr_key(gl.message.sender_address),
            "created_at": now_ts(),
            "latest_verdict": "",
            "latest_status": 0,
            "latest_marker": 0,
            "latest_probe_at": 0,
            "probe_count": 0,
            "up_count": 0,
            "degraded_count": 0,
            "down_count": 0,
            "uptime_bps": 0,
        }
        self.endpoints[endpoint_id] = json.dumps(endpoint)
        self.endpoint_index[key] = endpoint_id
        self.probe_counts[endpoint_id] = u256(0)
        return endpoint_id

    # ------------------------------------------------------------------
    # Anyone: probe an endpoint
    # ------------------------------------------------------------------
    @gl.public.write
    def probe(self, endpoint_id: u256) -> str:
        """Fetch the endpoint, reach consensus on {ok, status, marker},
        derive the verdict deterministically, store the probe and return
        the verdict (UP, DEGRADED or DOWN). An agreed fetch failure is
        stored as DOWN with status 0; it does not revert."""
        endpoint = self._endpoint(endpoint_id)
        url = endpoint["url"]
        marker = endpoint["marker"]
        count = int(self.probe_counts.get(endpoint_id, u256(0)))

        def leader() -> dict:
            return build_proposal(observe(url, marker))

        def validator(leader_result) -> bool:
            if not isinstance(leader_result, gl.vm.Return):
                return False
            try:
                own_observation = observe(url, marker)
            except Exception:
                return False
            return judge(leader_result.calldata, own_observation)

        proposal = gl.vm.run_nondet_unsafe(leader, validator)

        # From here on everything is deterministic and identical on all
        # nodes. The verdict is NOT taken from the proposal: it is derived
        # here from the agreed observation by verdict_for().
        cleaned = clean_proposal(proposal)
        if cleaned is None:
            raise gl.vm.UserError("Probe failed, malformed proposal")
        verdict = verdict_for(cleaned["status"], cleaned["marker"])

        probe_no = count + 1
        probed_at = now_ts()
        record = {
            "endpoint_id": int(endpoint_id),
            "probe_no": probe_no,
            "ok": cleaned["ok"],
            "status": cleaned["status"],
            "marker": cleaned["marker"],
            "verdict": verdict,
            "probed_at": probed_at,
        }
        self.history[self._history_key(endpoint_id, probe_no)] = json.dumps(record)
        self.probe_counts[endpoint_id] = u256(probe_no)
        endpoint["latest_verdict"] = verdict
        endpoint["latest_status"] = cleaned["status"]
        endpoint["latest_marker"] = cleaned["marker"]
        endpoint["latest_probe_at"] = probed_at
        endpoint["probe_count"] = probe_no
        if verdict == VERDICT_UP:
            endpoint["up_count"] = int(endpoint["up_count"]) + 1
        elif verdict == VERDICT_DEGRADED:
            endpoint["degraded_count"] = int(endpoint["degraded_count"]) + 1
        else:
            endpoint["down_count"] = int(endpoint["down_count"]) + 1
        endpoint["uptime_bps"] = int(endpoint["up_count"]) * 10000 // probe_no
        self.endpoints[endpoint_id] = json.dumps(endpoint)
        return verdict

    # ------------------------------------------------------------------
    # Owner
    # ------------------------------------------------------------------
    @gl.public.write
    def transfer_ownership(self, new_owner: Address) -> None:
        self._only_owner()
        self.owner = Address("0x" + self._addr_key(new_owner))

    # ------------------------------------------------------------------
    # Views
    # ------------------------------------------------------------------
    @gl.public.view
    def get_endpoint(self, endpoint_id: u256) -> str:
        """One endpoint as JSON: id, url, label, marker, created_by,
        created_at, latest_verdict, latest_status, latest_marker,
        latest_probe_at, probe_count, up_count, degraded_count,
        down_count, uptime_bps."""
        return json.dumps(self._endpoint(endpoint_id))

    @gl.public.view
    def list_endpoints(self) -> str:
        """All endpoints as a JSON array, in registration order."""
        out = []
        for endpoint_id in range(1, int(self.endpoint_count) + 1):
            out.append(json.loads(self.endpoints[u256(endpoint_id)]))
        return json.dumps(out)

    @gl.public.view
    def get_endpoint_count(self) -> u256:
        return self.endpoint_count

    @gl.public.view
    def endpoint_id_of(self, url: str, marker: str) -> u256:
        """Endpoint id for a URL/marker pair; 0 if it is not registered."""
        return self.endpoint_index.get(self._index_key(url.strip(), marker.strip()), u256(0))

    @gl.public.view
    def get_history(self, endpoint_id: u256, limit: u256) -> str:
        """Up to `limit` most recent probes (max 32), newest first, as
        JSON. Each probe holds ok, status, marker, verdict and probed_at,
        so anyone can redo the verdict rule from the history."""
        self._endpoint(endpoint_id)
        count = int(self.probe_counts.get(endpoint_id, u256(0)))
        wanted = min(int(limit), HISTORY_SIZE, count)
        out = []
        for probe_no in range(count, count - wanted, -1):
            out.append(json.loads(self.history[self._history_key(endpoint_id, probe_no)]))
        return json.dumps(out)

    @gl.public.view
    def get_probe(self, endpoint_id: u256, probe_no: u256) -> str:
        """One probe as JSON. Only the last 32 probes of an endpoint are kept."""
        return self._stored_probe(endpoint_id, probe_no)

    @gl.public.view
    def get_owner(self) -> str:
        return "0x" + self._addr_key(self.owner)
