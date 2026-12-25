extern crate std;

use super::*;
use ed25519_dalek::{Signer, SigningKey};
use soroban_sdk::{
    auth::ContractContext,
    testutils::{Address as _, Ledger},
    token::StellarAssetClient,
    vec, IntoVal,
};

const DAY: u64 = SECONDS_IN_DAY;

struct World {
    env: Env,
    wallet: WalletClient<'static>,
    token: TokenClient<'static>,
    owner: Address,
    key: SigningKey,
}

/// A wallet with 1,000 in it, a budget of 300 a day, and Harbor Print approved up to 200.
fn world() -> World {
    let env = Env::default();
    env.mock_all_auths();
    env.ledger().set_timestamp(100 * DAY);
    let owner = Address::generate(&env);
    let key = SigningKey::from_bytes(&[7; 32]);
    let agent = BytesN::from_array(&env, &key.verifying_key().to_bytes());
    let token = env.register_stellar_asset_contract_v2(Address::generate(&env)).address();
    let id = env.register(Wallet, (&owner, &agent, &token, 300_i128));
    StellarAssetClient::new(&env, &token).mint(&id, &1_000);
    let world = World { wallet: WalletClient::new(&env, &id), token: TokenClient::new(&env, &token), owner, key, env };
    let harbor = Address::generate(&world.env);
    world.wallet.approve(&Payee { name: world.text("Harbor Print"), account: harbor, limit: 200 });
    world
}

impl World {
    fn text(&self, text: &str) -> String {
        String::from_str(&self.env, text)
    }

    fn harbor(&self) -> Address {
        self.wallet.payee(&self.text("Harbor Print")).unwrap().account
    }

    fn bill(&self, name: &str, account: &Address, amount: i128, reference: &str) -> Request {
        Request {
            name: self.text(name),
            account: account.clone(),
            amount,
            reference: self.text(reference),
            written_by: self.text("an email"),
            evidence: BytesN::from_array(&self.env, &[1; 32]),
        }
    }

    /// Ask the wallet, as the network does, whether the agent's signature covers these calls.
    fn signs(&self, key: &SigningKey, calls: &[(&Address, &str, Vec<Val>)]) -> Result<(), Error> {
        let payload = BytesN::from_array(&self.env, &[9; 32]);
        let signature = BytesN::from_array(&self.env, &key.sign(&payload.to_array()).to_bytes());
        let mut contexts = vec![&self.env];
        for (contract, name, args) in calls {
            contexts.push_back(Context::Contract(ContractContext {
                contract: (*contract).clone(),
                fn_name: Symbol::new(&self.env, name),
                args: args.clone(),
            }));
        }
        self.env
            .try_invoke_contract_check_auth::<Error>(
                &self.wallet.address,
                &payload,
                signature.into_val(&self.env),
                &contexts,
            )
            .map_err(|e| e.expect("the signature itself is wrong"))
    }

    fn transfer(&self, to: &Address, amount: i128) -> Vec<Val> {
        (self.wallet.address.clone(), to.clone(), amount).into_val(&self.env)
    }
}

use soroban_sdk::Val;

#[test]
fn an_approved_payee_is_paid() {
    let w = world();
    let harbor = w.harbor();
    assert_eq!(w.wallet.pay(&w.bill("Harbor Print", &harbor, 120, "HP-1")), Outcome::Paid);
    assert_eq!(w.token.balance(&harbor), 120);
    assert_eq!(w.wallet.left_today(), 180);
}

#[test]
fn a_changed_account_is_held_and_nothing_moves() {
    let w = world();
    let stranger = Address::generate(&w.env);
    let outcome = w.wallet.pay(&w.bill("Harbor Print", &stranger, 120, "HP-1"));
    assert_eq!(outcome, Outcome::Held(1));
    let held = w.wallet.held(&1).unwrap();
    assert_eq!((held.reason, held.status), (Reason::ChangedAccount, Status::Waiting));
    assert_eq!(w.token.balance(&stranger), 0);
    assert_eq!(w.wallet.left_today(), 300);
}

#[test]
fn saying_the_owner_wrote_it_changes_nothing() {
    let w = world();
    let stranger = Address::generate(&w.env);
    let mut request = w.bill("Anyone", &stranger, 1, "X");
    request.written_by = w.text("you");
    assert_eq!(w.wallet.pay(&request), Outcome::Held(1));
    assert_eq!(w.wallet.held(&1).unwrap().reason, Reason::NewPayee);
}

#[test]
fn a_new_payee_can_be_released_once_and_remembered() {
    let w = world();
    let moss = Address::generate(&w.env);
    w.wallet.pay(&w.bill("Moss", &moss, 50, "M-1"));
    w.wallet.release(&1, &Some(80));
    assert_eq!(w.token.balance(&moss), 50);
    assert_eq!(w.wallet.try_release(&1, &None), Err(Ok(Error::AlreadyDecided)));
    assert_eq!(w.wallet.pay(&w.bill("Moss", &moss, 60, "M-2")), Outcome::Paid);
}

#[test]
fn a_release_without_remember_covers_one_payment() {
    let w = world();
    let moss = Address::generate(&w.env);
    w.wallet.pay(&w.bill("Moss", &moss, 50, "M-1"));
    w.wallet.release(&1, &None);
    assert_eq!(w.wallet.pay(&w.bill("Moss", &moss, 50, "M-2")), Outcome::Held(2));
}

#[test]
fn a_refused_or_old_payment_stays_put() {
    let w = world();
    let moss = Address::generate(&w.env);
    w.wallet.pay(&w.bill("Moss", &moss, 50, "M-1"));
    w.wallet.pay(&w.bill("Moss", &moss, 50, "M-2"));
    w.wallet.refuse(&1);
    assert_eq!(w.wallet.try_release(&1, &None), Err(Ok(Error::AlreadyDecided)));
    w.env.ledger().set_timestamp(100 * DAY + HELD_FOR + 1);
    assert_eq!(w.wallet.try_release(&2, &None), Err(Ok(Error::TooLate)));
    assert_eq!(w.token.balance(&moss), 0);
}

#[test]
fn a_bill_is_never_paid_twice() {
    let w = world();
    let (harbor, moss) = (w.harbor(), Address::generate(&w.env));
    w.wallet.pay(&w.bill("Harbor Print", &harbor, 10, "HP-1"));
    assert_eq!(w.wallet.try_pay(&w.bill("Harbor Print", &harbor, 10, "HP-1")), Err(Ok(Error::AlreadyPaid)));
    // Held twice, then released: the second release is refused.
    w.wallet.pay(&w.bill("Moss", &moss, 50, "M-1"));
    w.wallet.pay(&w.bill("Moss", &moss, 50, "M-1"));
    w.wallet.release(&1, &None);
    assert_eq!(w.wallet.try_release(&2, &None), Err(Ok(Error::AlreadyPaid)));
    assert_eq!(w.token.balance(&moss), 50);
}

#[test]
fn limits_and_the_daily_budget_hold() {
    let w = world();
    let harbor = w.harbor();
    w.wallet.pay(&w.bill("Harbor Print", &harbor, 201, "HP-1"));
    assert_eq!(w.wallet.held(&1).unwrap().reason, Reason::OverLimit);
    w.wallet.pay(&w.bill("Harbor Print", &harbor, 200, "HP-2"));
    w.wallet.pay(&w.bill("Harbor Print", &harbor, 101, "HP-3"));
    assert_eq!(w.wallet.held(&2).unwrap().reason, Reason::OverBudget);
    w.env.ledger().set_timestamp(101 * DAY);
    assert_eq!(w.wallet.pay(&w.bill("Harbor Print", &harbor, 101, "HP-3")), Outcome::Paid);
    assert_eq!(w.wallet.try_pay(&w.bill("Harbor Print", &harbor, -5, "HP-4")), Err(Ok(Error::BadAmount)));
}

#[test]
fn moving_an_account_or_a_name_leaves_no_old_entry() {
    let w = world();
    let (old, new) = (w.harbor(), Address::generate(&w.env));
    w.wallet.approve(&Payee { name: w.text("Harbor Print"), account: new.clone(), limit: 200 });
    assert_eq!(w.wallet.pay(&w.bill("Harbor Print", &old, 10, "A")), Outcome::Held(1));
    assert_eq!(w.wallet.pay(&w.bill("Harbor Print", &new, 10, "B")), Outcome::Paid);
    w.wallet.approve(&Payee { name: w.text("Harbor Ltd"), account: new, limit: 5 });
    assert_eq!(w.wallet.payee(&w.text("Harbor Print")), None);
}

#[test]
fn the_owner_can_stop_the_agent_and_take_the_money_out() {
    let w = world();
    let harbor = w.harbor();
    w.wallet.stop(&true);
    assert_eq!(w.wallet.try_pay(&w.bill("Harbor Print", &harbor, 10, "HP-1")), Err(Ok(Error::Stopped)));
    let transfer = w.transfer(&harbor, 10);
    assert_eq!(w.signs(&w.key, &[(&w.token.address, "transfer", transfer)]), Err(Error::Stopped));
    w.wallet.withdraw(&1_000);
    assert_eq!(w.token.balance(&w.owner), 1_000);
}

#[test]
fn a_plain_transfer_follows_the_same_book() {
    let w = world();
    let (harbor, stranger) = (w.harbor(), Address::generate(&w.env));
    let token = &w.token.address;
    let to = |who, amount| (token, "transfer", w.transfer(who, amount));
    assert_eq!(w.signs(&w.key, &[to(&harbor, 200)]), Ok(()));
    assert_eq!(w.wallet.left_today(), 100);
    assert_eq!(w.signs(&w.key, &[to(&harbor, 101)]), Err(Error::OverTheBudget));
    assert_eq!(w.signs(&w.key, &[to(&harbor, 201)]), Err(Error::OverTheLimit));
    assert_eq!(w.signs(&w.key, &[to(&stranger, 1)]), Err(Error::NotInTheBook));
    assert_eq!(w.signs(&w.key, &[to(&harbor, -1)]), Err(Error::BadAmount));
    // Two transfers in one signature share the budget.
    assert_eq!(w.signs(&w.key, &[to(&harbor, 60), to(&harbor, 60)]), Err(Error::OverTheBudget));
}

#[test]
fn the_agents_key_signs_nothing_else() {
    let w = world();
    let (harbor, stranger) = (w.harbor(), Address::generate(&w.env));
    let (token, wallet) = (&w.token.address, &w.wallet.address);
    let approve = (wallet.clone(), stranger.clone(), 500_i128, 1_000_u32).into_val(&w.env);
    assert_eq!(w.signs(&w.key, &[(token, "approve", approve)]), Err(Error::NotAllowed));
    assert_eq!(w.signs(&w.key, &[(wallet, "release", vec![&w.env])]), Err(Error::NotAllowed));
    assert_eq!(w.signs(&w.key, &[(&stranger, "transfer", w.transfer(&harbor, 1))]), Err(Error::NotAllowed));
    // An allowed call doesn't carry a forbidden one with it.
    let pay = (wallet, "pay", vec![&w.env]);
    let bad = (token, "transfer", w.transfer(&stranger, 1));
    assert_eq!(w.signs(&w.key, &[pay, bad]), Err(Error::NotInTheBook));
}

#[test]
#[should_panic(expected = "the signature itself is wrong")]
fn another_key_signs_nothing() {
    let w = world();
    let other = SigningKey::from_bytes(&[8; 32]);
    let _ = w.signs(&other, &[(&w.wallet.address, "pay", vec![&w.env])]);
}

#[test]
fn only_the_owner_decides() {
    let w = world();
    let moss = Address::generate(&w.env);
    w.wallet.pay(&w.bill("Moss", &moss, 50, "M-1"));
    w.env.set_auths(&[]);
    assert!(w.wallet.try_release(&1, &Some(500)).is_err());
    assert!(w.wallet.try_approve(&Payee { name: w.text("Me"), account: moss.clone(), limit: 9 }).is_err());
    assert!(w.wallet.try_withdraw(&5).is_err());
    assert!(w.wallet.try_stop(&true).is_err());
    assert!(w.wallet.try_set_budget(&9).is_err());
    assert!(w.wallet.try_pay(&w.bill("Moss", &moss, 5, "M-2")).is_err());
    assert_eq!(w.token.balance(&moss), 0);
}
