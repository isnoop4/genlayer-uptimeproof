# UptimeProof

Consensus over whether a real public endpoint is alive and serving its
expected content — on GenLayer studionet.

Anyone registers a real https endpoint URL plus a short marker substring
the response body is expected to contain. Anyone may ask for a probe.
Validators fetch the endpoint themselves and agree on its HTTP status and
on whether the marker was present, so “up” is a fact on-chain — and the
failures are recorded too, which is what makes an uptime percentage mean
anything. The first users in mind are paid-API sellers and buyers, who
want a shared, checkable answer to “is this endpoint actually serving?”
before money moves, instead of the seller's own status page.

- Contract: [0x96b9833701Ee4711BafeB98B666b031C4de36824](https://explorer-studio.genlayer.com/address/0x96b9833701Ee4711BafeB98B666b031C4de36824) on studionet. `deploy/deploy.mjs` writes the
  address to `deployment.json` and `docs/deployment.json` (the page reads
  the docs copy); replace this line with the deployed address and explorer
  link after deploy.
- Network: GenLayer studionet, chain 61999
- App: `docs/index.html` (reads the contract address from
  `docs/deployment.json`)
- Deployer: `0xfD7d408f5Cc0A4d507bDc41c48B4A00A8C9Fc399`

## How it works

One contract holds many endpoints. Each endpoint is a real public URL, a
label and a marker, with a probe history (the last 32 probes) and uptime
counters.

```
register_endpoint(url, label, marker)   anyone; one endpoint per URL/marker pair
probe(endpoint_id)                      anyone; fetches the URL, reaches
                                        consensus, stores the probe,
                                        returns the verdict
```

No LLM is involved. What GenLayer contributes is the consensus, and the
hard facts validators agree on are the **HTTP status** and **marker
presence**, as integers:

- **Leader** fetches the URL and proposes `{ok, status, marker}`: `ok` is
  1 when an HTTP response arrived and 0 when the fetch itself failed,
  `status` is the HTTP status code (0 on fetch failure), `marker` is 1
  when the marker substring is in the body.
- **Validator** fetches the same URL itself and accepts only if the
  proposal is well-formed and exactly equals its own observation.
- **Contract** derives the verdict deterministically from the agreed
  observation and stores the probe. The same observation always gives
  the same stored verdict; the leader never chooses it.

### The verdict rule

| Agreed observation | Verdict |
| --- | --- |
| status 200–299, marker found | `UP` |
| status 200–299, marker missing | `DEGRADED` |
| anything else (error status, redirect, agreed fetch failure) | `DOWN` |

A failed fetch is agreed on **and stored** as a `DOWN` probe with status
0 — unlike a change-watcher, uptime history needs the failures recorded,
so `probe()` does not revert when the endpoint is unreachable.

Uptime is stored as counters (`probe_count`, `up_count`,
`degraded_count`, `down_count`) plus `uptime_bps`
(`up_count * 10000 // probe_count`), recomputed on every probe.
`DEGRADED` does not count as up.

### Views

- `get_endpoint(id)` — one endpoint as JSON
- `list_endpoints()` — all endpoints as a JSON array
- `get_history(id, limit)` — up to `limit` most recent probes (max 32), newest first
- `get_probe(id, probe_no)` — one probe as JSON
- `get_endpoint_count()`, `endpoint_id_of(url, marker)`, `get_owner()`

## Seed endpoints

Three real public endpoints (`data/endpoints.json`), each verified with a
plain `curl` on 2026-12-14:

| Label | URL | Marker | curl |
| --- | --- | --- | --- |
| Gen402 gateway listings | https://gen402-gateway.gen402-irfan.workers.dev/listings | `listings` | 200, body contains `"listings"` |
| Frankfurter USD/IDR rate | https://api.frankfurter.dev/v1/latest?from=USD&to=IDR | `IDR` | 200, `{"rates":{"IDR":18391}}` |
| GitHub status API | https://www.githubstatus.com/api/v2/status.json | `status` | 200, body contains `"status"` |

Note on the Frankfurter URL: the older `api.frankfurter.app/latest`
address now answers `301` to `api.frankfurter.dev/v1/latest`. The seed
registers the final URL directly, because a redirect answer is `DOWN`
under the verdict rule. Expected verdict for all three seeds: `UP`.

## Deploy

```sh
PRIVATE_KEY=0x<testnet key> EXPECT_DEPLOYER=0x<fD7d408f5Cc0A4d507bDc41c48B4A00A8C9Fc399> node deploy/deploy.mjs
```

The key is read from the environment only and never printed or written.
`CONTRACT=0x... node deploy/deploy.mjs` resumes a deploy and only
registers the endpoints still missing; `SKIP_SEEDS=1` deploys without
seeding. Writes `deployment.json` and `docs/deployment.json` (addresses
and tx hashes only). Uses genlayer-js 2.2.0 with fee estimation on every
write. Run one chain job at a time.

## Live check

```sh
CONTRACT=0x<deployed instance> node deploy/live-check.mjs
```

Uses a throwaway account funded by the Studio faucet — no key needed.
Registers any missing seed endpoints, probes each seed (expecting `UP`
for all three, with the history record and uptime counters read back and
checked), and checks that an `http` URL and a nonexistent endpoint id
are refused on-chain. Every transaction must finalize with
`MAJORITY_AGREE`. Writes `live-check-results.json` with a per-check
pass/fail. Resumable via `live-check.state.local.json` (git-ignored;
holds a throwaway key while a run is open). Live data can move — if a
seed endpoint is genuinely down when the check runs, the check records
the actual verdict as a failure rather than re-expecting it.

## Tests and lint

```sh
npm run test:logic   # plain python3: validation, verdict rule, validator rule, ring history, uptime counters
npm test             # the same suite under pytest
npm run lint         # genvm-lint on contracts/uptimeproof.py
```

## What is NOT proven

- **A probe is a moment, not a guarantee.** It proves the validators
  could fetch the URL at probe time, got that status, and did or did not
  see the marker. It says nothing about correctness, speed, honesty, or
  the minutes between probes. Uptime here is “share of probes that were
  UP”, and whoever probes controls the sampling.
- **The marker is only as meaningful as the substring chosen.** An
  endpoint that returns the marker in an error page, or a marker so
  generic it appears anywhere, proves little. Choosing a marker a broken
  response would not contain is the registrant's job.
- **Redirects read as DOWN.** Register the final URL. An endpoint that
  starts redirecting will drop to `DOWN` even if a browser follows it
  fine.
- **An endpoint that blocks automated fetches** will read `DOWN` even if
  it works for human visitors. Validators fetch like machines, because
  they are.
- **No live proof yet.** The contract has not been deployed and no probe
  has run on studionet; the seed URLs were verified fetchable by plain
  `curl`, and whether GenVM validators fetch them the same way is
  unproven until the live check runs.
