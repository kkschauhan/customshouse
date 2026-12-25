//! A wallet an AI agent can pay from and a stranger's invoice can't empty.
//!
//! The owner keeps a book of payees. The agent can pay anyone in the book, up to a limit for
//! each payment and a budget for each day. Anything else is held here, on chain, with who wrote
//! the account number and a hash of the sentence it came from. Only the owner can release it.
//!
//! The contract never believes the agent about any of this. What the agent says about the source
//! is kept for the owner to read, and plays no part in the decision.
#![no_std]

use soroban_sdk::{
    auth::{Context, CustomAccountInterface},
    contract, contracterror, contractevent, contractimpl, contracttype,
    crypto::Hash,
    token::TokenClient,
    Address, BytesN, Env, String, Symbol, TryFromVal, Vec,
};

const SECONDS_IN_DAY: u64 = 86_400;
/// A held payment that nobody released in a week can't be released any more.
const HELD_FOR: u64 = 7 * SECONDS_IN_DAY;
/// Ledgers close about every five seconds. Entries are kept for at least 60 days after each use.
const KEEP: u32 = 60 * 17_280;
const RENEW: u32 = 30 * 17_280;

/// Numbered from 101, because token contracts use the low numbers for their own errors.
#[contracterror]
#[derive(Copy, Clone, Debug, Eq, PartialEq)]
#[repr(u32)]
pub enum Error {
    /// The amount or limit has to be more than zero.
    BadAmount = 101,
    /// This bill was already paid to this payee.
    AlreadyPaid = 102,
    NoSuchPayment = 103,
    /// The payment was released or refused before, or its week is over.
    AlreadyDecided = 104,
    TooLate = 105,
    /// The owner has stopped the agent.
    Stopped = 106,
    /// The agent's key only signs `pay` on this wallet and transfers of its one token.
    NotAllowed = 107,
    NotInTheBook = 108,
    OverTheLimit = 109,
    OverTheBudget = 110,
}

/// Someone the owner approved.
#[contracttype]
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct Payee {
    pub name: String,
    pub account: Address,
    /// The most the agent can send them in one payment.
    pub limit: i128,
}

/// Why a payment waits for the owner.
#[contracttype]
#[derive(Copy, Clone, Debug, Eq, PartialEq)]
#[repr(u32)]
pub enum Reason {
    NewPayee = 1,
    /// The name is in the book with a different account. The usual sign of invoice fraud.
    ChangedAccount = 2,
    OverLimit = 3,
    OverBudget = 4,
}

#[contracttype]
#[derive(Copy, Clone, Debug, Eq, PartialEq)]
#[repr(u32)]
pub enum Status {
    Waiting = 0,
    Released = 1,
    Refused = 2,
}

/// What the agent asked for.
#[contracttype]
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct Request {
    pub name: String,
    pub account: Address,
    pub amount: i128,
    /// The bill's own number. The same bill is never paid twice to the same account.
    pub reference: String,
    /// Who wrote the account number, as the agent's side traced it: "you", "email from ...".
    pub written_by: String,
    /// SHA-256 of the sentence it came from. The sentence itself stays off chain.
    pub evidence: BytesN<32>,
}

#[contracttype]
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct Held {
    pub request: Request,
    pub reason: Reason,
    pub asked_at: u64,
    pub status: Status,
}

#[contracttype]
#[derive(Clone, Debug, Eq, PartialEq)]
pub enum Outcome {
    Paid,
    /// Nothing moved. The number identifies the held payment.
    Held(u32),
}

#[contracttype]
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct Settings {
    pub owner: Address,
    /// The ed25519 key the agent signs with.
    pub agent: BytesN<32>,
    pub token: Address,
    pub daily_budget: i128,
    pub stopped: bool,
}

#[contracttype]
enum Key {
    Settings,
    Spent,
    Count,
    ByName(String),
    ByAccount(Address),
    Held(u32),
    Paid(Address, String),
}

#[contracttype]
struct Spent {
    day: u64,
    amount: i128,
}

#[contractevent]
pub struct PaymentSent {
    #[topic]
    pub account: Address,
    pub amount: i128,
    pub reference: String,
}

#[contractevent]
pub struct PaymentHeld {
    #[topic]
    pub id: u32,
    #[topic]
    pub reason: Reason,
    pub account: Address,
    pub amount: i128,
    pub written_by: String,
}

#[contractevent]
pub struct PaymentDecided {
    #[topic]
    pub id: u32,
    pub released: bool,
}

#[contract]
pub struct Wallet;

#[contractimpl]
impl Wallet {
    pub fn __constructor(env: Env, owner: Address, agent: BytesN<32>, token: Address, daily_budget: i128) {
        let settings = Settings { owner, agent, token, daily_budget: daily_budget.max(0), stopped: false };
        env.storage().instance().set(&Key::Settings, &settings);
    }

    /// The agent asks to pay. It goes if the owner's book allows it, and is held if not.
    pub fn pay(env: Env, request: Request) -> Result<Outcome, Error> {
        // Runs __check_auth below, which checks the agent's signature.
        env.current_contract_address().require_auth();
        renew(&env);
        let settings = settings(&env);
        if settings.stopped {
            return Err(Error::Stopped);
        }
        if request.amount <= 0 {
            return Err(Error::BadAmount);
        }
        let paid = Key::Paid(request.account.clone(), request.reference.clone());
        if env.storage().persistent().has(&paid) {
            return Err(Error::AlreadyPaid);
        }
        if let Some(reason) = reason_to_hold(&env, &settings, &request) {
            return Ok(Outcome::Held(hold(&env, request, reason)));
        }
        spend(&env, request.amount);
        send(&env, &settings, &request);
        Ok(Outcome::Paid)
    }

    /// The owner lets a held payment go. With `remember`, the payee joins the book with that
    /// limit, so their next bill goes by itself.
    pub fn release(env: Env, id: u32, remember: Option<i128>) -> Result<(), Error> {
        let settings = owner_only(&env);
        let mut held = waiting(&env, id)?;
        if env.ledger().timestamp() > held.asked_at + HELD_FOR {
            return Err(Error::TooLate);
        }
        let request = held.request.clone();
        if env.storage().persistent().has(&Key::Paid(request.account.clone(), request.reference.clone())) {
            return Err(Error::AlreadyPaid);
        }
        if let Some(limit) = remember {
            write_payee(&env, Payee { name: request.name.clone(), account: request.account.clone(), limit })?;
        }
        held.status = Status::Released;
        keep(&env, &Key::Held(id), &held);
        send(&env, &settings, &request);
        PaymentDecided { id, released: true }.publish(&env);
        Ok(())
    }

    pub fn refuse(env: Env, id: u32) -> Result<(), Error> {
        owner_only(&env);
        let mut held = waiting(&env, id)?;
        held.status = Status::Refused;
        keep(&env, &Key::Held(id), &held);
        PaymentDecided { id, released: false }.publish(&env);
        Ok(())
    }

    /// Add a payee, or change their account or limit. A name has one account and an account one name.
    pub fn approve(env: Env, payee: Payee) -> Result<(), Error> {
        owner_only(&env);
        write_payee(&env, payee)
    }

    pub fn forget(env: Env, name: String) {
        owner_only(&env);
        forget(&env, &name);
    }

    pub fn set_budget(env: Env, daily_budget: i128) -> Result<(), Error> {
        let mut settings = owner_only(&env);
        if daily_budget < 0 {
            return Err(Error::BadAmount);
        }
        settings.daily_budget = daily_budget;
        env.storage().instance().set(&Key::Settings, &settings);
        Ok(())
    }

    /// Replace the agent's key, for example if it leaked.
    pub fn set_agent(env: Env, agent: BytesN<32>) {
        let mut settings = owner_only(&env);
        settings.agent = agent;
        env.storage().instance().set(&Key::Settings, &settings);
    }

    /// Stop the agent, or let it work again. Held payments can still be decided.
    pub fn stop(env: Env, stopped: bool) {
        let mut settings = owner_only(&env);
        settings.stopped = stopped;
        env.storage().instance().set(&Key::Settings, &settings);
    }

    /// The owner takes money out.
    pub fn withdraw(env: Env, amount: i128) -> Result<(), Error> {
        let settings = owner_only(&env);
        if amount <= 0 {
            return Err(Error::BadAmount);
        }
        TokenClient::new(&env, &settings.token).transfer(&env.current_contract_address(), &settings.owner, &amount);
        Ok(())
    }

    pub fn settings(env: Env) -> Settings {
        settings(&env)
    }

    pub fn payee(env: Env, name: String) -> Option<Payee> {
        env.storage().persistent().get(&Key::ByName(name))
    }

    pub fn held(env: Env, id: u32) -> Option<Held> {
        env.storage().persistent().get(&Key::Held(id))
    }

    /// How many payments were ever held. They are numbered from 1.
    pub fn held_count(env: Env) -> u32 {
        env.storage().instance().get(&Key::Count).unwrap_or(0)
    }

    pub fn left_today(env: Env) -> i128 {
        (settings(&env).daily_budget - spent_today(&env)).max(0)
    }
}

/// The wallet is an account too, so an agent can use it where a payment is a plain token
/// transfer, as with x402. The same book, limits and budget apply. There is nobody to hold such a
/// payment for, so what the book doesn't allow is refused.
#[contractimpl]
impl CustomAccountInterface for Wallet {
    type Signature = BytesN<64>;
    type Error = Error;

    #[allow(non_snake_case)]
    fn __check_auth(env: Env, payload: Hash<32>, signature: BytesN<64>, contexts: Vec<Context>) -> Result<(), Error> {
        let settings = settings(&env);
        env.crypto().ed25519_verify(&settings.agent, &payload.to_bytes().into(), &signature);
        if settings.stopped {
            return Err(Error::Stopped);
        }
        for context in contexts.iter() {
            let Context::Contract(call) = context else { return Err(Error::NotAllowed) };
            if call.contract == env.current_contract_address() && call.fn_name == Symbol::new(&env, "pay") {
                continue; // `pay` applies the rules itself.
            }
            if call.contract != settings.token || call.fn_name != Symbol::new(&env, "transfer") || call.args.len() != 3
            {
                return Err(Error::NotAllowed);
            }
            let to = Address::try_from_val(&env, &call.args.get_unchecked(1)).map_err(|_| Error::NotAllowed)?;
            let amount = i128::try_from_val(&env, &call.args.get_unchecked(2)).map_err(|_| Error::NotAllowed)?;
            if amount <= 0 {
                return Err(Error::BadAmount);
            }
            let payee = by_account(&env, &to).ok_or(Error::NotInTheBook)?;
            if amount > payee.limit {
                return Err(Error::OverTheLimit);
            }
            if amount > settings.daily_budget - spent_today(&env) {
                return Err(Error::OverTheBudget);
            }
            spend(&env, amount);
        }
        Ok(())
    }
}

fn settings(env: &Env) -> Settings {
    env.storage().instance().get(&Key::Settings).unwrap()
}

fn owner_only(env: &Env) -> Settings {
    let settings = settings(env);
    settings.owner.require_auth();
    renew(env);
    settings
}

fn renew(env: &Env) {
    env.storage().instance().extend_ttl(RENEW, KEEP);
}

fn keep<T: soroban_sdk::IntoVal<Env, soroban_sdk::Val>>(env: &Env, key: &Key, value: &T) {
    env.storage().persistent().set(key, value);
    env.storage().persistent().extend_ttl(key, RENEW, KEEP);
}

fn by_account(env: &Env, account: &Address) -> Option<Payee> {
    let name: String = env.storage().persistent().get(&Key::ByAccount(account.clone()))?;
    env.storage().persistent().get(&Key::ByName(name))
}

fn write_payee(env: &Env, payee: Payee) -> Result<(), Error> {
    if payee.limit <= 0 {
        return Err(Error::BadAmount);
    }
    forget(env, &payee.name);
    if let Some(other) = by_account(env, &payee.account) {
        forget(env, &other.name);
    }
    keep(env, &Key::ByAccount(payee.account.clone()), &payee.name);
    keep(env, &Key::ByName(payee.name.clone()), &payee);
    Ok(())
}

fn forget(env: &Env, name: &String) {
    let key = Key::ByName(name.clone());
    if let Some(payee) = env.storage().persistent().get::<_, Payee>(&key) {
        env.storage().persistent().remove(&Key::ByAccount(payee.account));
        env.storage().persistent().remove(&key);
    }
}

fn reason_to_hold(env: &Env, settings: &Settings, request: &Request) -> Option<Reason> {
    let Some(payee) = by_account(env, &request.account) else {
        let known = env.storage().persistent().has(&Key::ByName(request.name.clone()));
        return Some(if known { Reason::ChangedAccount } else { Reason::NewPayee });
    };
    if request.amount > payee.limit {
        return Some(Reason::OverLimit);
    }
    if request.amount > settings.daily_budget - spent_today(env) {
        return Some(Reason::OverBudget);
    }
    None
}

fn hold(env: &Env, request: Request, reason: Reason) -> u32 {
    let id = env.storage().instance().get(&Key::Count).unwrap_or(0u32) + 1;
    env.storage().instance().set(&Key::Count, &id);
    PaymentHeld {
        id,
        reason,
        account: request.account.clone(),
        amount: request.amount,
        written_by: request.written_by.clone(),
    }
    .publish(env);
    let held = Held { request, reason, asked_at: env.ledger().timestamp(), status: Status::Waiting };
    keep(env, &Key::Held(id), &held);
    id
}

fn waiting(env: &Env, id: u32) -> Result<Held, Error> {
    let held: Held = env.storage().persistent().get(&Key::Held(id)).ok_or(Error::NoSuchPayment)?;
    if held.status == Status::Waiting {
        Ok(held)
    } else {
        Err(Error::AlreadyDecided)
    }
}

fn today(env: &Env) -> u64 {
    env.ledger().timestamp() / SECONDS_IN_DAY
}

fn spent_today(env: &Env) -> i128 {
    match env.storage().instance().get::<_, Spent>(&Key::Spent) {
        Some(spent) if spent.day == today(env) => spent.amount,
        _ => 0,
    }
}

fn spend(env: &Env, amount: i128) {
    let spent = Spent { day: today(env), amount: spent_today(env) + amount };
    env.storage().instance().set(&Key::Spent, &spent);
}

fn send(env: &Env, settings: &Settings, request: &Request) {
    // Marked first, so a token that calls back can't have the same bill paid twice.
    keep(env, &Key::Paid(request.account.clone(), request.reference.clone()), &true);
    TokenClient::new(env, &settings.token).transfer(&env.current_contract_address(), &request.account, &request.amount);
    PaymentSent { account: request.account.clone(), amount: request.amount, reference: request.reference.clone() }
        .publish(env);
}

#[cfg(test)]
mod test;
