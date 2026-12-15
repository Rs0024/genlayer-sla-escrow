/**
 * Deploy SLAEscrow to GenLayer Studio (chain 61999) and verify consensus + escrow lifecycle.
 *
 * Usage:
 *   GENLAYER_KEY_FILE=/path/to/key.hex node scripts/deploy_and_verify.mjs
 */

import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, '..');

async function loadGenLayer() {
  const candidates = [
    process.env.GENLAYER_JS_PATH,
    path.join(repoRoot, 'node_modules/genlayer-js/dist/index.js'),
    path.resolve(repoRoot, '../ethpq-agent/pq-ratchets-pnp-tools/node_modules/genlayer-js/dist/index.js'),
  ].filter(Boolean);

  for (const modPath of candidates) {
    if (fs.existsSync(modPath)) {
      const chainsPath = path.join(path.dirname(modPath), 'chains/index.js');
      const gl = await import(pathToFileURL(modPath).href);
      const chains = await import(pathToFileURL(chainsPath).href);
      return { ...gl, ...chains };
    }
  }
  const gl = await import('genlayer-js');
  const chains = await import('genlayer-js/chains');
  return { ...gl, ...chains };
}

const sleep = ms => new Promise(r => setTimeout(r, ms));

async function waitFinalized(client, label, hash) {
  console.log(`[${label}] tx=${hash}`);
  for (let i = 0; i < 180; i++) {
    let receipt;
    try {
      receipt = await client.getTransaction({ hash });
    } catch (err) {
      if (i > 10) console.warn(`[${label}] getTransaction retry: ${err.message}`);
      await sleep(3000);
      continue;
    }
    const status = receipt?.status_name || receipt?.statusName || receipt?.status;
    if (status === 'FINALIZED' || status === 'ACCEPTED') {
      if (status === 'FINALIZED') {
        const resultName = receipt?.consensus_data?.leader_receipt?.[0]?.execution_result;
        console.log(`[${label}] FINALIZED (execution_result=${resultName ?? 'unknown'})`);
        return receipt;
      }
    }
    if (['UNDETERMINED', 'CANCELED', 'LEADER_TIMEOUT', 'VALIDATORS_TIMEOUT'].includes(status)) {
      throw new Error(`[${label}] failed with terminal status ${status}`);
    }
    await sleep(3000);
  }
  throw new Error(`[${label}] timed out waiting for FINALIZED`);
}

function serialize(obj) {
  return JSON.stringify(
    obj,
    (_, v) => (v instanceof Map ? Object.fromEntries(v) : typeof v === 'bigint' ? v.toString() : v),
    2
  );
}

async function main() {
  const keyFile = process.env.GENLAYER_KEY_FILE;
  if (!keyFile || !fs.existsSync(keyFile)) {
    throw new Error('Set GENLAYER_KEY_FILE to your private key file path');
  }

  const { createAccount, createClient, studionet } = await loadGenLayer();
  const privKey = fs.readFileSync(keyFile, 'utf8').trim();
  const account = createAccount(privKey);
  const client = createClient({ chain: studionet, account });

  const chainId = await client.getChainId();
  if (chainId !== studionet.id) {
    throw new Error(`Unexpected chainId=${chainId}, expected ${studionet.id}`);
  }
  const balance = await client.getBalance({ address: account.address });
  console.log(`Deployer: ${account.address} | Studio balance: ${balance} wei`);

  const contractPath = path.join(repoRoot, 'contracts', 'sla_escrow.py');
  const code = fs.readFileSync(contractPath, 'utf8');

  const deployHash = await client.deployContract({
    code,
    args: [],
    leaderOnly: false,
  });
  const deployReceipt = await waitFinalized(client, 'deploy', deployHash);
  const contractAddress =
    deployReceipt?.data?.contract_address || deployReceipt?.to_address;
  if (!/^0x[0-9a-fA-F]{40}$/.test(contractAddress || '')) {
    throw new Error(`Missing contract_address in deploy receipt: ${serialize(deployReceipt)}`);
  }
  console.log(`Deployed SLAEscrow at: ${contractAddress}`);

  const agreementId = `studio-smoke-${Math.floor(Date.now() / 1000)}`;
  const provider = '0x000000000000000000000000000000000000dEaD';
  const endpointUrl = 'https://raw.githubusercontent.com/MuncleUscles/pq-ratchets/main/.open-math/open.json';
  const depositWei = 1_000_000_000_000_000n; // 0.001 GEN

  const createHash = await client.writeContract({
    address: contractAddress,
    functionName: 'create_agreement',
    args: [
      agreementId,
      provider,
      endpointUrl,
      'Must return HTTP 200 JSON containing schemaVersion and repository MuncleUscles/pq-ratchets.',
      'MuncleUscles/pq-ratchets',
      2500,
      2,
      3600,
      60,
    ],
    value: depositWei,
    leaderOnly: false,
  });
  await waitFinalized(client, 'create_agreement', createHash);

  const strictHash = await client.writeContract({
    address: contractAddress,
    functionName: 'check_endpoint_strict',
    args: [agreementId],
    leaderOnly: false,
  });
  await waitFinalized(client, 'check_endpoint_strict', strictHash);

  const compHash = await client.writeContract({
    address: contractAddress,
    functionName: 'check_sla_comparative',
    args: [agreementId],
    leaderOnly: false,
  });
  await waitFinalized(client, 'check_sla_comparative', compHash);

  const agreementState = await client.readContract({
    address: contractAddress,
    functionName: 'get_agreement',
    args: [agreementId],
    transactionHashVariant: 'latest-final',
  });
  const stats = await client.readContract({
    address: contractAddress,
    functionName: 'get_stats',
    args: [],
    transactionHashVariant: 'latest-final',
  });

  const summary = {
    network: 'genlayer-studio',
    chainId: studionet.id,
    deployer: account.address,
    contractAddress,
    explorerContractUrl: `https://explorer-studio.genlayer.com/address/${contractAddress}`,
    transactions: {
      deploy: {
        hash: deployHash,
        url: `https://explorer-studio.genlayer.com/tx/${deployHash}`,
      },
      create_agreement: {
        hash: createHash,
        url: `https://explorer-studio.genlayer.com/tx/${createHash}`,
      },
      check_endpoint_strict: {
        hash: strictHash,
        url: `https://explorer-studio.genlayer.com/tx/${strictHash}`,
      },
      check_sla_comparative: {
        hash: compHash,
        url: `https://explorer-studio.genlayer.com/tx/${compHash}`,
      },
    },
    agreementState: JSON.parse(serialize(agreementState)),
    stats: JSON.parse(serialize(stats)),
  };

  console.log('\n=== VERIFICATION SUMMARY ===');
  console.log(serialize(summary));
  fs.writeFileSync(
    path.join(repoRoot, 'deployment.json'),
    serialize(summary) + '\n'
  );
}

main().catch(err => {
  console.error('Verification failed:', err);
  process.exitCode = 1;
});
