// Deploy UptimeProof to GenLayer studionet (chain 61999) and register the
// endpoints listed in data/endpoints.json.
// Usage:
//   PRIVATE_KEY=0x<testnet key> node deploy/deploy.mjs
// The key is read from the environment only. This script never prints it
// and never writes it anywhere. Use a testnet-only key.
// Optional:
//   EXPECT_DEPLOYER=0x...  abort before sending anything unless the key
//                          derives this address
//   SKIP_SEEDS=1           deploy without registering any endpoint
//   CONTRACT=0x...         skip the deploy and only register the
//                          endpoints that are still missing on that
//                          contract (resume)
// Needs genlayer-js 2.x: studionet charges protocol fees, so every deploy
// and write carries a fee estimate (unused budget is refunded at
// finalization).
// Output: deployment.json in the repo root and docs/deployment.json (the
// page reads the docs copy), addresses and tx hashes only, rewritten
// after every transaction so an interrupted run can be resumed.
import { readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(__dirname, "..");
const RPC_URL = process.env.RPC_URL || "https://studio.genlayer.com/api";
const PRIVATE_KEY = (process.env.PRIVATE_KEY || "").trim();
const EXPECT = (process.env.EXPECT_DEPLOYER || "").trim();
const RESUME = (process.env.CONTRACT || "").trim();
if (!/^0x[0-9a-fA-F]{64}$/.test(PRIVATE_KEY)) {
  console.error("PRIVATE_KEY env must be 0x + 64 hex (a testnet-only key).");
  process.exit(2);
}
if (RESUME && !/^0x[0-9a-fA-F]{40}$/.test(RESUME)) { console.error("CONTRACT must be a 0x address"); process.exit(2); }

const { createAccount, createClient } = await import("genlayer-js");
const { studionet } = await import("genlayer-js/chains");
const { TransactionStatus } = await import("genlayer-js/types");

const account = createAccount(PRIVATE_KEY);
console.log("Deployer:", account.address);
if (EXPECT && account.address.toLowerCase() !== EXPECT.toLowerCase()) {
  console.error("Deployer does not match EXPECT_DEPLOYER. Nothing was sent.");
  process.exit(3);
}
const client = createClient({ chain: studionet, endpoint: RPC_URL, account });
let previous = {};
try { previous = JSON.parse(await readFile(path.join(ROOT, "deployment.json"), "utf-8")); } catch { /* first run */ }
if (RESUME && String(previous.contractAddress || "").toLowerCase() !== RESUME.toLowerCase()) previous = {};
const out = { ...previous, network: "studionet", chainId: 61999, rpc: RPC_URL, deployer: account.address, endpoints: [] };
const save = async () => {
  const text = JSON.stringify(out, null, 2) + "\n";
  await writeFile(path.join(ROOT, "deployment.json"), text);
  await writeFile(path.join(ROOT, "docs", "deployment.json"), text);
};

async function wait(hash, label) {
  console.log(`  waiting for ${label}: ${hash}`);
  await client.waitForTransactionReceipt({
    hash, status: TransactionStatus.FINALIZED, retries: 120, interval: 5000,
  });
  const t = await client.getTransaction({ hash });
  const status = `${t.statusName} / ${t.result_name} / ${t.txExecutionResultName}`;
  console.log(`  ${label}: ${status}`);
  if (t.txExecutionResultName !== "FINISHED_WITH_RETURN") throw new Error(`${label} did not finish with a return`);
  return { t, status };
}

let contract = RESUME;
if (!contract) {
  const code = await readFile(path.join(ROOT, "contracts", "uptimeproof.py"), "utf-8");
  console.log("Deploying uptimeproof.py …");
  const est = await client.estimateTransactionFees();
  const fees = { distribution: est.distribution, feeValue: est.feeValue };
  const deployTx = await client.deployContract({ code, args: [], fees });
  console.log("deploy tx:", deployTx);
  out.deployTx = deployTx;
  await save();
  const { t, status } = await wait(deployTx, "deploy");
  // On fee-charging studionet the raw receipt's `to` is the consensus
  // contract. The deployed contract is the transaction's to_address.
  contract = t?.to_address || t?.recipient;
  if (!/^0x[0-9a-fA-F]{40}$/.test(contract || "")) {
    throw new Error("could not resolve the contract address from the deploy transaction");
  }
  out.deployStatus = status;
}
out.contractAddress = contract;
out.explorer = `https://explorer-studio.genlayer.com/address/${contract}`;
await save();
console.log("Contract:", contract, out.explorer);

const read = (functionName, args = []) => client.readContract({ address: contract, functionName, args });
const owner = await read("get_owner");
console.log("owner read back:", owner);
if (String(owner).toLowerCase() !== account.address.toLowerCase()) throw new Error("owner read-back does not match the deployer");

if (process.env.SKIP_SEEDS !== "1") {
  const seeds = JSON.parse(await readFile(path.join(ROOT, "data", "endpoints.json"), "utf-8"));
  for (const seed of seeds) {
    const existing = Number(await read("endpoint_id_of", [seed.url, seed.marker]));
    if (existing > 0) { console.log(`  ${seed.url} already registered as #${existing}, not re-sent`); out.endpoints.push({ ...seed, id: existing, tx: null }); continue; }
    const args = [seed.url, seed.label, seed.marker];
    let est;
    try { est = await client.estimateTransactionFeesForWrite({ address: contract, functionName: "register_endpoint", args, value: 0n }); }
    catch { est = await client.estimateTransactionFees(); }
    const fees = { distribution: est.distribution, feeValue: est.feeValue };
    if (est.messageAllocations) fees.messageAllocations = est.messageAllocations;
    const hash = await client.writeContract({ address: contract, functionName: "register_endpoint", args, value: 0n, fees });
    out.endpoints.push({ ...seed, tx: hash });
    await save();
    const { status } = await wait(hash, `register_endpoint ${seed.url}`);
    const entry = out.endpoints[out.endpoints.length - 1];
    entry.status = status;
    entry.id = Number(await read("endpoint_id_of", [seed.url, seed.marker]));
    await save();
  }
}
console.log(JSON.stringify(out, null, 2));
