#!/usr/bin/env node
/**
 * twak-export-mnemonic.js
 *
 * Decrypts the mnemonic from ~/.twak/wallet.json using the password stored in
 * the OS keychain (Secret Service / kwallet).  Run this in a PRIVATE terminal
 * — not over SSH, not in a tmux session you share, not where screen capture is
 * active.  Write the phrase down on paper; close the terminal immediately after.
 *
 * Usage:  node scripts/twak-export-mnemonic.js
 *   or:   node scripts/twak-export-mnemonic.js --raw      (machine-readable JSON)
 *
 * No private key or mnemonic is written to disk, to any log, or to this repo.
 * This script reads only from ~/.twak/wallet.json and the OS keychain.
 */

"use strict";

const crypto  = require("node:crypto");
const fs      = require("node:fs");
const path    = require("node:path");
const os      = require("node:os");
const { execSync } = require("node:child_process");

// ── Encryption parameters (from @trustwallet/storage internals) ───────────────
const ALGORITHM  = "aes-256-gcm";
const KEY_LENGTH = 32;          // bytes  (aes-256 → 32-byte key)
const ITERATIONS = 6e5;         // 600,000 PBKDF2-SHA256 rounds (twak stores as 6e5)

// ── Helpers ───────────────────────────────────────────────────────────────────

function fatal(msg) {
  process.stderr.write(`\n  ERROR: ${msg}\n\n`);
  process.exit(1);
}

function getKeychainPassword() {
  // rust-keyring (the library twak uses) stores entries in Secret Service with
  // these exact attributes: application=rust-keyring, service=twak,
  // target=default, username=wallet.
  try {
    const pw = execSync(
      "secret-tool lookup application rust-keyring service twak target default username wallet",
      { stdio: ["pipe", "pipe", "pipe"] }
    ).toString().trim();
    if (pw) return pw;
  } catch (_) {}

  // Fallback: older attribute layout (service + username only)
  try {
    const pw = execSync(
      "secret-tool lookup service twak username wallet",
      { stdio: ["pipe", "pipe", "pipe"] }
    ).toString().trim();
    if (pw) return pw;
  } catch (_) {}

  // Fallback: kwallet-query (KDE native)
  try {
    const pw = execSync(
      "kwallet-query -r wallet -f twak kdewallet",
      { stdio: ["pipe", "pipe", "pipe"] }
    ).toString().trim();
    if (pw) return pw;
  } catch (_) {}

  fatal(
    "Could not retrieve the wallet password from the OS keychain.\n" +
    "  Make sure KDE Wallet / Secret Service is unlocked, then retry.\n" +
    "  Alternatively, pass the password via the environment:\n" +
    "    TWAK_WALLET_PASSWORD='your-password' node scripts/twak-export-mnemonic.js"
  );
}

function deriveKey(password, saltHex) {
  const salt = Buffer.from(saltHex, "hex");
  return crypto.pbkdf2Sync(password, salt, ITERATIONS, KEY_LENGTH, "sha256");
}

function decryptMnemonic(walletJson, password) {
  const key     = deriveKey(password, walletJson.salt);
  const iv      = Buffer.from(walletJson.iv, "hex");
  const tag     = Buffer.from(walletJson.authTag, "hex");
  const cipher  = walletJson.encryptedMnemonic;

  const decipher = crypto.createDecipheriv(ALGORITHM, key, iv);
  decipher.setAuthTag(tag);

  let plain = decipher.update(cipher, "hex", "utf8");
  plain += decipher.final("utf8");
  return plain;
}

// ── Main ──────────────────────────────────────────────────────────────────────

const RAW = process.argv.includes("--raw");

const walletPath = path.join(os.homedir(), ".twak", "wallet.json");
if (!fs.existsSync(walletPath)) {
  fatal(`Wallet file not found: ${walletPath}\n  Run 'twak wallet create' first.`);
}

let walletJson;
try {
  walletJson = JSON.parse(fs.readFileSync(walletPath, "utf8"));
} catch (e) {
  fatal(`Could not parse ${walletPath}: ${e.message}`);
}

if (!walletJson.encryptedMnemonic || !walletJson.iv || !walletJson.salt || !walletJson.authTag) {
  fatal("wallet.json is missing required fields (encryptedMnemonic / iv / salt / authTag).");
}

const password = process.env.TWAK_WALLET_PASSWORD || getKeychainPassword();

let mnemonic;
try {
  mnemonic = decryptMnemonic(walletJson, password);
} catch (e) {
  fatal(
    `Decryption failed — wrong password or corrupted wallet file.\n  Detail: ${e.message}`
  );
}

const words = mnemonic.trim().split(/\s+/);
if (words.length !== 12 && words.length !== 24) {
  fatal(`Unexpected word count (${words.length}). Decryption may have failed.`);
}

if (RAW) {
  // Machine-readable: pipe straight to a QR generator or another tool
  process.stdout.write(JSON.stringify({ mnemonic, word_count: words.length }) + "\n");
  process.exit(0);
}

// ── Human-readable display ────────────────────────────────────────────────────

const line = "─".repeat(60);
process.stdout.write(`
${line}
  ⚠  RECOVERY PHRASE — KEEP PRIVATE
${line}

  Word count : ${words.length}
  Created    : ${walletJson.createdAt || "unknown"}
  Chains     : ${(walletJson.chains || []).length}

`);

// Number each word so it's easy to write down
words.forEach((w, i) => {
  const num  = String(i + 1).padStart(2, " ");
  const word = w.padEnd(12, " ");
  // Print in two columns
  if ((i % 2) === 0) {
    process.stdout.write(`  ${num}. ${word}`);
  } else {
    process.stdout.write(`  ${num}. ${word}\n`);
  }
});
if (words.length % 2 !== 0) process.stdout.write("\n");

process.stdout.write(`
${line}
  HOW TO IMPORT INTO TRUST WALLET (MOBILE)
${line}

  1. Install Trust Wallet on your phone (App Store / Google Play)
  2. Open Trust Wallet → Settings → Wallets → Add Wallet
  3. Tap "Import" → "Recovery Phrase"
  4. Select BNB Smart Chain (or "Multi-Coin" to import all chains)
  5. Enter the ${words.length} words above in order
  6. Verify the BSC address matches:
       ${walletJson.chains ? (walletJson.chains.find(c => c.name === "bsc" || c.name === "ethereum") || walletJson.chains[0] || {}).address || "(see twak wallet addresses)" : "(see twak wallet addresses)"}

  ⚠  Security reminders:
     • Write words on paper. Do NOT photograph, paste, or email them.
     • Anyone with these words controls ALL funds on ALL chains.
     • Close this terminal window when done.
     • This script never writes the phrase to disk or to any log.
${line}
`);

// Zero the in-memory string as best we can (JS doesn't guarantee this but it helps)
mnemonic = "x".repeat(mnemonic.length);
password.length; // reference so it's not optimised away before we're done
