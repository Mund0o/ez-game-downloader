// Offline integration test. Node's built-in SQLite supplies the D1 subset used by this Worker.
import assert from "node:assert/strict";
import { DatabaseSync } from "node:sqlite";
import test from "node:test";
import worker from "./src/worker.js";

const sql = new DatabaseSync(":memory:");
const DB = {
  prepare(query) {
    const statement = sql.prepare(query);
    let args = [];
    return {
      bind(...a) { args = a; return this; },
      run: () => statement.run(...args),
      all: () => ({ results: statement.all(...args) }),
      first: field => field ? statement.get(...args)?.[field] : statement.get(...args),
    };
  },
  batch: statements => statements.map(s => s.run()),
};

const c = crypto.subtle;
const encode = text => new TextEncoder().encode(text);
const b64 = value => Buffer.from(value).toString("base64");
const key = await c.generateKey("X25519", true, ["deriveBits"]);
const signer = await c.generateKey("Ed25519", true, ["sign", "verify"]);
const env = {
  DB, SALT: "local-test",
  KEY_X25519: JSON.stringify(await c.exportKey("jwk", key.privateKey)),
  KEY_ED25519: JSON.stringify(await c.exportKey("jwk", signer.privateKey)),
};

async function report(network, records) {
  const eph = await c.generateKey("X25519", true, ["deriveBits"]);
  const shared = await c.deriveBits({ name: "X25519", public: key.publicKey }, eph.privateKey, 256);
  const epk = await c.exportKey("raw", eph.publicKey);
  const salt = Buffer.concat([Buffer.from(epk), Buffer.from(await c.exportKey("raw", key.publicKey))]);
  const base = await c.importKey("raw", shared, "HKDF", false, ["deriveKey"]);
  const secret = await c.deriveKey({ name: "HKDF", hash: "SHA-256", salt, info: encode("ezgd crowd v1") },
    base, { name: "AES-GCM", length: 256 }, false, ["encrypt"]);
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const ct = await c.encrypt({ name: "AES-GCM", iv, additionalData: encode("ezgd-crowd-v1") },
    secret, encode(JSON.stringify({ v: 1, records })));
  const resp = await worker.fetch(new Request("https://test.invalid/v1/report", {
    method: "POST", headers: { "cf-connecting-ip": "192.0." + network + ".1" },
    body: JSON.stringify({ v: 1, epk: b64(epk), nonce: b64(iv), ct: b64(ct) }),
  }), env);
  assert.equal(resp.status, 200);
  return (await resp.json()).kept;
}

async function rates() {
  const res = await worker.fetch(new Request("https://test.invalid/v1/knowledge"), env);
  const { doc, sig } = await res.json();
  assert.ok(await c.verify("Ed25519", signer.publicKey, Buffer.from(sig, "base64"), encode(doc)));
  return JSON.parse(doc).rates;
}

test("signed rates require five networks and replace earlier votes", async () => {
  const scope = "1".repeat(64);
  for (let i = 1; i <= 4; i++) assert.equal(await report(i, [{ scope, passed: true }]), 1);
  assert.equal(await report(4, [{ scope, passed: false }]), 1);
  assert.equal(await report(5, [{ scope, passed: 1 }, { scope, passed: true, title: "bad" }]), 0);
  assert.deepEqual(await rates(), []);
  assert.equal(await report(5, [{ scope, passed: false }]), 1);
  sql.exec("DELETE FROM published");
  assert.deepEqual(await rates(), [{ scope, passed: 3, total: 5 }]);
});
