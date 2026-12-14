// UptimeProof live check for GenLayer studionet: fee-aware, one transaction
// at a time, resumable, and every step verified by reading the contract
// state back after finalization.
//
//   CONTRACT=0x<deployed instance> node deploy/live-check.mjs
//
// Environment (no key is needed: every account here is a throwaway account
// created by this script and funded by the Studio faucet, sim_fundAccount):
//   CONTRACT            deployed instance (required)
//   STATE_FILE          default live-check.state.local.json (git-ignored, mode 600)
//   RESULTS_FILE        default live-check-results.json
//   RPC_MIN_INTERVAL_MS / RPC_MAX_PER_MINUTE   pacing, default 2500 ms / 24 (Studio allows about 30 a minute)
//   POLL_MS / WAIT_MINUTES                     finalization polling, default 10000 ms / 20 min per transaction
//
// What it checks, on the deployed instance only:
//   1. the seed endpoints from data/endpoints.json are registered
//      (registering any that are missing, e.g. after a SKIP_SEEDS deploy)
//   2. probe on each seed, expecting the verdict recorded in the
//      seed file (UP for all three seeds), with the new history record and the
//      counters read back and checked against the rule
//   3. negative cases, refused on-chain: registering an http URL, probing a nonexistent endpoint id
// Expected verdicts are the ones verified when the seeds were chosen;
// live data can move (a new release, an endpoint going down), so a
// mismatch is recorded as a failed check with the actual verdict in
// live-check-results.json, never silently re-expected.
//
// Resuming: each transaction's hash is written to STATE_FILE as soon as it
// is sent. Running the same command again confirms a transaction that was
// sent earlier instead of sending it again, and continues with the next
// step. The state file also holds the throwaway account's key; it is
// removed from it when the run finishes.
//
// Exit codes: 0 all checks pass · 1 a check failed · 2 bad configuration ·
// 3 the RPC answered with a rate limit (stopped, nothing retried) ·
// 4 a transaction is still pending (run again later) · 5 a send has an
// unknown outcome (read the message; nothing was re-sent).
import { readFileSync, writeFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import {
  ConfigError, fileStore, isAddress, openJournal,
  refusedOnChain, sendOnce, succeeded,
} from "./v2-helpers.mjs";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const STOP_ERRORS = new Set(["RateLimitError", "PendingError", "UnknownOutcomeError", "ConfigError"]);
export const FUNDING_GEN = 3;
export const SEEDS = JSON.parse(readFileSync(path.join(ROOT, "data", "endpoints.json"), "utf8"));

export async function runLiveCheck({ chain, journal, log = console.log, onProgress = () => {} }) {
  const results = {
    network: "studionet", chainId: 61999, version: "uptimeproof-1",
    contract: chain.contract, explorer: chain.explorer || null,
    startedAt: journal.data.startedAt, resumed: journal.resumed,
    accounts: {}, transactions: {}, checks: [],
  };
  const account = await journal.memo("account", async () => chain.newAccount());
  results.accounts.checker = account.address;
  await journal.memo("funded", async () => {
    await chain.fund(account.address, FUNDING_GEN);
    log(`funded checker ${account.address} with ${FUNDING_GEN} GEN`);
    return FUNDING_GEN;
  });

  async function tx(label, fn, args, value = 0n, expectRefusal = false) {
    const info = await sendOnce(journal, chain, label,
      { key: account.key, from: account.address, fn, args, value, expectRefusal }, log);
    const record = { ...info, contract: chain.contract };
    if (expectRefusal) record.refused = refusedOnChain(info);
    results.transactions[label] = record;
    onProgress(results);
    if (!expectRefusal && !succeeded(info)) throw new Error(`${fn} ${info.tx} ended ${info.status} / ${info.execution} / ${info.consensus}`);
    if (!expectRefusal && info.consensus !== "MAJORITY_AGREE") throw new Error(`${fn} ${info.tx} finalized without majority agreement: ${info.consensus}`);
    return record;
  }
  async function check(name, expect, fn) {
    const entry = { name, expect, contract: chain.contract };
    try {
      const out = await fn(entry);
      Object.assign(entry, out || {});
      entry.pass = Boolean(entry.pass);
    } catch (e) {
      if (e && STOP_ERRORS.has(e.name)) throw e;
      entry.pass = false;
      entry.error = String(e && e.message ? e.message : e).replace(/\s+/g, " ").slice(0, 400);
    }
    results.checks.push(entry);
    log(`${entry.pass ? "PASS" : "FAIL"}  ${entry.name}${entry.error ? " — " + entry.error : ""}`);
    onProgress(results);
    return entry;
  }
  const seen = (key, fn) => journal.memo(key, fn);
  const getOne = (id) => chain.readJson("get_endpoint", [id]);
  const getHistory = (id, limit) => chain.readJson("get_history", [id, limit]);
  const seedId = async (seed) => Number(await chain.read("endpoint_id_of", [seed.url, seed.marker]));

  const ids = [];
  await check("seed endpoints are registered",
    "every seed from data/endpoints.json has an id on-chain", async () => {
      for (let i = 0; i < SEEDS.length; i++) {
        const seed = SEEDS[i];
        let id = await seen(`seed-id-${i}`, async () => seedId(seed));
        if (!id) {
          await tx(`register_endpoint seed ${i + 1}`, "register_endpoint", [seed.url, seed.label, seed.marker]);
          id = await seen(`seed-id-${i}-after`, async () => seedId(seed));
        }
        ids.push(id);
      }
      const all = await seen("list-after-seeds", () => chain.readJson("list_endpoints", []));
      return { seedIds: ids, listed: all.length,
        pass: ids.every((id) => id > 0) && new Set(ids).size === ids.length && all.length >= ids.length };
    });
  if (ids.length !== SEEDS.length || ids.some((id) => !id)) {
    throw new Error("live check: seed endpoints are not all registered, the remaining checks cannot run");
  }

  for (let i = 0; i < SEEDS.length; i++) {
    const seed = SEEDS[i];
    const id = ids[i];
    await check(`probe seed ${i + 1}: ${seed.label} (${seed.url}, marker ${JSON.stringify(seed.marker)})`,
      `verdict ${seed.expected}, stored in history with the counters moved by one`, async () => {
        const before = await seen(`before-${i}`, () => getOne(id));
        await tx(`probe seed ${i + 1}`, "probe", [id]);
        const after = await seen(`after-${i}`, () => getOne(id));
        const hist = await seen(`history-${i}`, () => getHistory(id, 10));
        const newest = hist[0] || {};
        const pass = after.latest_verdict === seed.expected
          && Number(after.probe_count) === Number(before.probe_count) + 1
          && newest.verdict === seed.expected
          && Number(newest.probe_no) === Number(after.probe_count)
          && Number(after.uptime_bps) === Math.floor(Number(after.up_count) * 10000 / Number(after.probe_count))
          && (seed.expected !== "UP" || (Number(newest.status) >= 200 && Number(newest.status) <= 299 && Number(newest.marker) === 1));
        return { id, seed, before, after, history: hist, pass };
      });
  }

  await check("registering an http URL is refused on-chain",
    "register_endpoint is refused; no new endpoint appears", async () => {
      const before = Number(await chain.read("get_endpoint_count"));
      const info = await tx("register_endpoint invalid — must be refused", "register_endpoint",
        ["http://example.com/health", "Insecure", "ok"], 0n, true);
      const after = Number(await chain.read("get_endpoint_count"));
      return { refusal: info, count: { before, after },
        pass: info.refused === true && after === before };
    });

  await check("probe on an unregistered endpoint id is refused on-chain",
    "probe on an unregistered id is refused", async () => {
      const info = await tx("probe #999999 — must be refused", "probe", [999999], 0n, true);
      return { refusal: info, pass: info.refused === true };
    });

  results.passed = results.checks.filter((c) => c.pass).length;
  results.failed = results.checks.length - results.passed;
  results.finishedAt = new Date().toISOString();
  return results;
}

export function scrubJournal(journal) {
  const memo = journal.data.memo;
  if (memo.account) delete memo.account.key;
  journal.data.finishedAt = new Date().toISOString();
  journal.save();
}

async function main() {
  const env = process.env;
  const contract = (env.CONTRACT || "").trim();
  if (!isAddress(contract)) throw new ConfigError("CONTRACT env must be the 0x address of the deployed UptimeProof instance");
  const stateFile = path.resolve(ROOT, env.STATE_FILE || "live-check.state.local.json");
  if (!/\.local\.json$/.test(stateFile)) throw new ConfigError("STATE_FILE must end in .local.json (git-ignored): it holds a throwaway key while a run is open");
  const resultsFile = path.resolve(ROOT, env.RESULTS_FILE || "live-check-results.json");

  const journal = openJournal(fileStore(stateFile), { contract: contract.toLowerCase() });
  if (journal.data.finishedAt) {
    console.log(`This run already finished at ${journal.data.finishedAt} (${path.basename(stateFile)}). Move that file away to start a new run.`);
    return 0;
  }
  const { createStudioChain } = await import("./studio-chain.mjs");
  const chain = createStudioChain({ contract });
  const guard = chain.guard;
  const writeResults = (r) => writeFileSync(resultsFile, JSON.stringify(r, (_k, v) => (typeof v === "bigint" ? v.toString() : v), 2) + "\n");
  let latest = null;
  console.log(`UptimeProof live check · ${contract}${journal.resumed ? " · RESUMING from " + path.basename(stateFile) : ""}`);
  try {
    const results = await runLiveCheck({ chain, journal, onProgress: (r) => { latest = r; } });
    results.rpcRequests = guard.total;
    writeResults(results);
    if (results.failed === 0) scrubJournal(journal);
    else console.log(`State kept in ${path.basename(stateFile)} (mode 600, git-ignored; holds a throwaway key only).`);
    console.log(`\n${results.passed} of ${results.checks.length} checks pass · ${Object.keys(results.transactions).length} transactions · ${guard.total} RPC requests in this process`);
    console.log(`Wrote ${path.basename(resultsFile)}`);
    return results.failed === 0 ? 0 : 1;
  } catch (e) {
    if (latest) writeResults({ ...latest, finishedAt: null, stopped: { reason: e.name, message: e.message, at: new Date().toISOString() }, rpcRequests: guard.total });
    throw e;
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main().then((code) => process.exit(code), (e) => {
    const stop = e && STOP_ERRORS.has(e.name);
    console.error(`\n${stop ? "STOPPED" : "ERROR"}: ${e && e.message ? e.message : e}`);
    if (stop && e.name !== "ConfigError") console.error("The run state is saved. Nothing is retried automatically.");
    process.exit(stop ? e.exitCode : 1);
  });
}
