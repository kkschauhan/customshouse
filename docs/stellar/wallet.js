// wallet.js: talk to the Customs wallet contract, from a page or from Node.
//
//   import { Wallets } from "./wallet.js";
//   const wallets = new Wallets(sdk);                       // @stellar/stellar-sdk
//   const wallet = await wallets.create({ owner, agent, code, budget: 500 });
//   await wallet.approve("Harbor Print", account, 200);      // the owner's key signs
//   await wallet.pay({ name, account, amount, reference });  // the agent's key signs
//
// Amounts are in whole tokens here and in stroops (1/10,000,000) on chain.

const STROOPS = 10_000_000n;
export const TESTNET = { rpc: "https://soroban-testnet.stellar.org", passphrase: "Test SDF Network ; September 2015" };
export const REASONS = { 1: "new payee", 2: "changed account", 3: "over the limit", 4: "over today's budget" };
const ERRORS = {
  101: "The amount has to be more than zero.", 102: "This bill was already paid.", 103: "There is no such payment.",
  104: "This payment was already decided.", 105: "This payment waited more than a week.", 106: "The owner has stopped the agent.",
  107: "The agent’s key can’t sign that.", 108: "This account isn’t in the owner’s book.", 109: "The amount is over the payee’s limit.",
  110: "The amount is over what’s left of today’s budget.",
};

export class WalletError extends Error {
  constructor(code, message) { super(ERRORS[code] || message); this.code = code; }
}

const toStroops = (amount) => {
  const [whole, part = ""] = String(amount).split(".");
  return BigInt(whole) * STROOPS + BigInt(part.padEnd(7, "0").slice(0, 7));
};
const fromStroops = (units) => Number(units) / Number(STROOPS);
const failure = ({ error, events = [] }) => {
  // A refusal inside the wallet's signature check reaches us only through the events.
  const code = Number(/Contract, #(10\d|110)\)/.exec(error)?.[1] ?? /"contract":(10\d|110)\b/.exec(JSON.stringify(events))?.[1] ?? 0);
  return new WalletError(code, String(error).split("\n")[0].slice(0, 300));
};
export const sha256 = async (text) => new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text)));

export class Wallets {
  constructor(sdk, network = TESTNET) {
    this.sdk = sdk;
    this.network = network;
    this.server = new sdk.rpc.Server(network.rpc);
    /** The native token, XLM, as a contract. */
    this.xlm = sdk.Asset.native().contractId(network.passphrase);
  }

  /** Give a test account 10,000 test XLM. Fine if it already has some. */
  async fund(address) {
    const answer = await fetch(`https://friendbot.stellar.org?addr=${address}`);
    if (!answer.ok && answer.status !== 400) throw new Error("Stellar’s test faucet isn’t answering. Try again in a minute.");
  }

  /** Put the contract's code on the network, once. Returns its hash. */
  async upload(code, payer) {
    const hash = await crypto.subtle.digest("SHA-256", code).then((b) => new Uint8Array(b));
    try { await this.server.getContractWasmByHash(hash); return hash; } catch { /* Not there yet, or the test network was reset. */ }
    await this.send(this.sdk.Operation.uploadContractWasm({ wasm: code }), payer);
    return hash;
  }

  async create({ owner, agent, code, budget, token = this.xlm }) {
    const { Address, Operation, nativeToScVal, scValToNative } = this.sdk;
    const wasmHash = await this.upload(code, owner);
    const args = [
      new Address(owner.publicKey()).toScVal(),
      nativeToScVal(agent.rawPublicKey(), { type: "bytes" }),
      new Address(token).toScVal(),
      nativeToScVal(toStroops(budget), { type: "i128" }),
    ];
    const salt = crypto.getRandomValues(new Uint8Array(32));
    const done = await this.send(Operation.createCustomContract({ address: new Address(owner.publicKey()), wasmHash, constructorArgs: args, salt }), owner);
    const wallet = new Wallet(this, scValToNative(done.returnValue), { owner, agent, token });
    wallet.created = done.txHash;
    return wallet;
  }

  open(id, { owner, agent, token = this.xlm }) { return new Wallet(this, id, { owner, agent, token }); }

  async build(operation, payer) {
    const { TransactionBuilder } = this.sdk;
    const account = await this.server.getAccount(payer.publicKey());
    return new TransactionBuilder(account, { fee: "1000000", networkPassphrase: this.network.passphrase }).addOperation(operation).setTimeout(60).build();
  }

  async simulate(operation, payer) {
    const transaction = await this.build(operation, payer);
    const simulation = await this.server.simulateTransaction(transaction);
    if (!this.sdk.rpc.Api.isSimulationSuccess(simulation)) throw failure(simulation);
    return { transaction, simulation };
  }

  /** Simulate, sign, send, and wait until the ledger has it. */
  async send(operation, payer) {
    const { transaction, simulation } = await this.simulate(operation, payer);
    const ready = this.sdk.rpc.assembleTransaction(transaction, simulation).build();
    ready.sign(payer);
    const sent = await this.server.sendTransaction(ready);
    if (sent.status !== "PENDING") throw new Error(`Stellar didn’t take the transaction: ${sent.status}`);
    const done = await this.server.pollTransaction(sent.hash, { attempts: 30, sleepStrategy: () => 1000 });
    if (done.status !== "SUCCESS") throw new Error(`The transaction failed on the ledger: ${sent.hash}`);
    return done;
  }

  async balance(address, token = this.xlm) {
    return fromStroops(await this.read(token, "balance", new this.sdk.Address(address).toScVal()));
  }

  async read(contract, name, ...args) {
    const { Account, Contract, Keypair, TransactionBuilder, scValToNative } = this.sdk;
    // Reading needs no account and costs nothing.
    const nobody = new Account(Keypair.random().publicKey(), "0");
    const call = new TransactionBuilder(nobody, { fee: "100", networkPassphrase: this.network.passphrase }).addOperation(new Contract(contract).call(name, ...args)).setTimeout(30).build();
    const simulation = await this.server.simulateTransaction(call);
    if (!this.sdk.rpc.Api.isSimulationSuccess(simulation)) throw failure(simulation);
    return scValToNative(simulation.result.retval);
  }
}

export class Wallet {
  constructor(wallets, id, { owner, agent, token }) { Object.assign(this, { wallets, id, owner, agent, token, sdk: wallets.sdk }); }

  struct(fields) {
    // Contract structs travel as maps with sorted keys.
    const { nativeToScVal, scvSortedMap, xdr } = this.sdk;
    return scvSortedMap(Object.entries(fields).map(([key, val]) => new xdr.ScMapEntry({ key: nativeToScVal(key, { type: "symbol" }), val })));
  }
  text(value) { return this.sdk.nativeToScVal(String(value), { type: "string" }); }
  units(amount) { return this.sdk.nativeToScVal(toStroops(amount), { type: "i128" }); }
  address(value) { return new this.sdk.Address(value).toScVal(); }
  number(value) { return this.sdk.nativeToScVal(value, { type: "u32" }); }
  call(name, ...args) { return new this.sdk.Contract(this.id).call(name, ...args); }
  read(name, ...args) { return this.wallets.read(this.id, name, ...args); }
  async asOwner(name, ...args) { return (await this.wallets.send(this.call(name, ...args), this.owner)).txHash; }

  // What the owner does.
  approve(name, account, limit) { return this.asOwner("approve", this.struct({ name: this.text(name), account: this.address(account), limit: this.units(limit) })); }
  forget(name) { return this.asOwner("forget", this.text(name)); }
  /** With remember, the payee joins the book with that limit. */
  release(id, remember = null) { return this.asOwner("release", this.number(id), remember === null ? this.sdk.nativeToScVal(null) : this.units(remember)); }
  refuse(id) { return this.asOwner("refuse", this.number(id)); }
  stop(stopped = true) { return this.asOwner("stop", this.sdk.nativeToScVal(stopped)); }
  setBudget(amount) { return this.asOwner("set_budget", this.units(amount)); }
  withdraw(amount) { return this.asOwner("withdraw", this.units(amount)); }
  async deposit(amount) {
    const transfer = new this.sdk.Contract(this.token).call("transfer", this.address(this.owner.publicKey()), this.address(this.id), this.units(amount));
    return (await this.wallets.send(transfer, this.owner)).txHash;
  }

  // What the agent does.
  /**
   * Ask to pay. Says who wrote the account number and keeps a hash of the sentence.
   * The contract decides from the owner's book, whatever it's told here.
   *
   * :return: {paid: true, tx} or {held: id, tx}
   */
  async pay({ name, account, amount, reference, writtenBy = "", sentence = "" }) {
    const request = this.struct({
      name: this.text(name), account: this.address(account), amount: this.units(amount), reference: this.text(reference),
      written_by: this.text(writtenBy), evidence: this.sdk.nativeToScVal(await sha256(sentence), { type: "bytes" }),
    });
    const done = await this.asAgent(this.call("pay", request));
    const [kind, id] = this.sdk.scValToNative(done.returnValue);
    return kind === "Paid" ? { paid: true, tx: done.txHash } : { held: id, tx: done.txHash };
  }

  /** A plain token transfer out of the wallet, which is how x402 pays. The book still applies. */
  async transfer(to, amount) {
    const done = await this.asAgent(new this.sdk.Contract(this.token).call("transfer", this.address(this.id), this.address(to), this.units(amount)));
    return { paid: true, tx: done.txHash };
  }

  /** The agent signs for the wallet, not for itself: the network then runs the wallet's own check. */
  async asAgent(operation) {
    const { Operation, authorizeEntry, nativeToScVal } = this.sdk, { server, network } = this.wallets;
    const { simulation } = await this.wallets.simulate(operation, this.agent);
    const until = simulation.latestLedger + 60;
    const sign = async (_, payload) => ({ signatureScVal: nativeToScVal(this.agent.sign(payload), { type: "bytes" }) });
    const auth = await Promise.all(simulation.result.auth.map((entry) => authorizeEntry(entry, sign, until, network.passphrase)));
    // Simulated again by send, now with the signature, so the wallet's check really runs.
    return this.wallets.send(Operation.invokeHostFunction({ func: operation.body.invokeHostFunctionOp.hostFunction, auth }), this.agent);
  }

  // What anyone can read.
  async heldPayment(id) {
    const held = await this.read("held", this.number(id));
    if (!held) return null;
    return { id, ...held.request, amount: fromStroops(held.request.amount), reason: REASONS[held.reason], status: ["waiting", "released", "refused"][held.status], askedAt: Number(held.asked_at) };
  }
  heldCount() { return this.read("held_count"); }
  async payee(name) { const p = await this.read("payee", this.text(name)); return p && { ...p, limit: fromStroops(p.limit) }; }
  async leftToday() { return fromStroops(await this.read("left_today")); }
  balance() { return this.wallets.balance(this.id, this.token); }
}
