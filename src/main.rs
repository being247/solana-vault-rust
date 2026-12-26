use anyhow::{bail, Context, Result};
use solana_account_decoder::UiAccountEncoding;
use solana_client::{
    rpc_client::RpcClient,
    rpc_config::{RpcSimulateTransactionAccountsConfig, RpcSimulateTransactionConfig},
};
use solana_sdk::{
    commitment_config::CommitmentConfig,
    compute_budget::ComputeBudgetInstruction,
    instruction::{AccountMeta, Instruction},
    message::Message,
    pubkey::Pubkey,
    signature::{read_keypair_file, Keypair, Signer},
    transaction::Transaction,
};
use std::{env, path::PathBuf, str::FromStr};

// --- Values decoded from the Solscan transaction -----------------------------
// Tx: 2MWo9Gwj686X9Pc5q84kLPSfyEZSXkFL1KpMiw5GfpD2cc8wHHrSzM3bXpYYgarNU1WxAswtdZ2fgDDSvB3yiXMd
//
// IMPORTANT: the programme instruction data is a single byte, 0x01. The
// 0.0015 SOL amount is NOT encoded in the transaction, so the programme /
// account state decides how much moves. This script replicates the exact
// instruction and checks the source balance first, but it cannot guarantee
// the programme will move exactly EXPECTED_LAMPORTS again.
const PROGRAM_ID: &str = "VAULTkV5rgY9WqZtvaMHvctrKMwQw8bCfSJF4nga2D4";
const AUTHORITY: &str = "F6hryaUENxTidBb35KtqBpRRK8EUj4AhmZx6j1pe2pnz"; // signer passed to programme
const RECIPIENT: &str = "7BF6xCbLUtdBtYsf8jrrwm9BjLNjnWRnEeeZ54ryG8TB"; // configured receiver (changed from the original DABpor3GapYfX3cpxU9HtPrFirFGUjrxFFVCqp2bZram)
const SOURCE: &str = "2iPrATJ5PoWnMacppzuwnGKsYxhrnEJJhHfyDEctpWDV"; //    -0.0015 SOL
const GAS_WALLET: &str = "H5d7PL6quDfgq9dcfmtkpGu1XMwTo9izTbESv6B93chG"; // configured gas / fee-payer wallet (original sponsored payer was 4k8VC8WvXzhguPt7r18xnKJGh9trJTRYHL7W4Y2pf6ZM)

const EXPECTED_LAMPORTS: u64 = 1_500_000; // 0.0015 SOL, observed effect only
const COMPUTE_UNIT_LIMIT: u32 = 2_176;
// Priority fee sized to a 40,000-lamport total fee budget: base fee is
// 10,000 lamports (2 signatures), leaving ~30,000 for priority.
// 2,176 CU * 13,700,000 micro-lamports/CU = 29,812 lamports priority,
// for an estimated total of 39,812 lamports.
const COMPUTE_UNIT_PRICE_MICRO_LAMPORTS: u64 = 13_700_000;
const INSTRUCTION_DATA: [u8; 1] = [0x01];

fn keypair_from_env(var: &str) -> Result<Option<Keypair>> {
    match env::var(var) {
        Ok(path) if !path.trim().is_empty() => {
            let path = PathBuf::from(path);
            let kp = read_keypair_file(&path)
                .map_err(|e| anyhow::anyhow!("could not read keypair file {}: {e}", path.display()))?;
            Ok(Some(kp))
        }
        _ => Ok(None),
    }
}

fn main() -> Result<()> {
    let args: Vec<String> = env::args().skip(1).collect();
    if args.iter().any(|a| a == "--help" || a == "-h") {
        println!(
            "Usage:\n  cargo run -- --simulate-unsigned                                  # no keys needed, simulation only\n  AUTHORITY_KEYPAIR=/path/to/authority.json cargo run --          # signed simulation only\n  AUTHORITY_KEYPAIR=/path/to/authority.json cargo run -- --send   # simulate, then send\n\nOptional env:\n  GAS_WALLET_ADDRESS=<public address>         # overrides the configured gas wallet
  RECIPIENT_ADDRESS=<public address>          # overrides the configured receiver\n  FEE_PAYER_KEYPAIR=/path/to/fee-payer.json   # defaults to the authority\n  SOLANA_RPC_URL=https://api.mainnet-beta.solana.com\n\nFlags:\n  --simulate-unsigned   simulate with signature verification off; sends nothing\n  --send                actually submit after a successful signed simulation\n  --force               accepted for compatibility; low source balance only warns"
        );
        return Ok(());
    }
    let send = args.iter().any(|a| a == "--send");
    let force = args.iter().any(|a| a == "--force");
    let simulate_unsigned = args.iter().any(|a| a == "--simulate-unsigned");
    if send && simulate_unsigned {
        bail!("--send cannot be combined with --simulate-unsigned");
    }

    let authority_pubkey = Pubkey::from_str(AUTHORITY)?;
    let program_id = Pubkey::from_str(PROGRAM_ID)?;
    let recipient = match env::var("RECIPIENT_ADDRESS") {
        Ok(value) if !value.trim().is_empty() => Pubkey::from_str(value.trim())?,
        _ => Pubkey::from_str(RECIPIENT)?,
    };
    let source = Pubkey::from_str(SOURCE)?;
    let gas_wallet = match env::var("GAS_WALLET_ADDRESS") {
        Ok(value) if !value.trim().is_empty() => Pubkey::from_str(value.trim())?,
        _ => Pubkey::from_str(GAS_WALLET)?,
    };

    let expected_lamports: u64 = env::var("EXPECTED_LAMPORTS")
        .ok()
        .and_then(|v| v.trim().parse().ok())
        .unwrap_or(EXPECTED_LAMPORTS);
    let compute_unit_limit: u32 = env::var("COMPUTE_UNIT_LIMIT")
        .ok()
        .and_then(|v| v.trim().parse().ok())
        .unwrap_or(COMPUTE_UNIT_LIMIT);
    let compute_unit_price: u64 = env::var("COMPUTE_UNIT_PRICE_MICRO_LAMPORTS")
        .ok()
        .and_then(|v| v.trim().parse().ok())
        .unwrap_or(COMPUTE_UNIT_PRICE_MICRO_LAMPORTS);

    // Keypairs are only loaded for the signed paths. The unsigned simulation
    // uses the configured public keys and sends nothing.
    let authority = if simulate_unsigned {
        None
    } else {
        let kp = keypair_from_env("AUTHORITY_KEYPAIR")?
            .context("set AUTHORITY_KEYPAIR to the keypair file for F6hryaUENxTidBb35KtqBpRRK8EUj4AhmZx6j1pe2pnz, or use --simulate-unsigned")?;
        if kp.pubkey() != authority_pubkey {
            bail!(
                "AUTHORITY_KEYPAIR is for {}, but this action requires signer {}",
                kp.pubkey(),
                authority_pubkey
            );
        }
        Some(kp)
    };
    let fee_payer = if simulate_unsigned {
        None
    } else {
        keypair_from_env("FEE_PAYER_KEYPAIR")?
    };
    let payer_pubkey = if simulate_unsigned {
        gas_wallet
    } else if let Some(payer) = &fee_payer {
        payer.pubkey()
    } else {
        authority_pubkey
    };
    if !simulate_unsigned && payer_pubkey != gas_wallet {
        eprintln!(
            "Note: fee payer {payer_pubkey} differs from the configured gas wallet \
             {gas_wallet}. That is fine functionally, as long as it holds enough SOL for the fee."
        );
    }

    let rpc_url = env::var("SOLANA_RPC_URL")
        .unwrap_or_else(|_| "https://api.mainnet-beta.solana.com".to_string());
    let client = RpcClient::new_with_commitment(rpc_url, CommitmentConfig::confirmed());

    let source_balance = client.get_balance(&source)?;
    let recipient_balance = client.get_balance(&recipient)?;
    let payer_balance = client.get_balance(&payer_pubkey)?;
    println!("Source    {source}: {source_balance} lamports");
    println!("Recipient {recipient}: {recipient_balance} lamports");
    println!("Fee payer {payer_pubkey}: {payer_balance} lamports");
    println!("Expected observed movement: {expected_lamports} lamports");
    let num_signers: u64 = if payer_pubkey == authority_pubkey { 1 } else { 2 };
    let priority_fee = (compute_unit_limit as u128 * compute_unit_price as u128)
        .div_ceil(1_000_000) as u64;
    let estimated_fee = 5_000 * num_signers + priority_fee;
    println!(
        "Estimated fee: {estimated_fee} lamports ({num_signers} signature(s),          priority fee {priority_fee})"
    );
    if payer_balance < estimated_fee {
        eprintln!(
            "Warning: fee payer holds {payer_balance} lamports, less than the              estimated fee of {estimated_fee} lamports."
        );
    }

    let _ = force; // low balances only warn now; simulation decides
    if source_balance < expected_lamports {
        eprintln!(
            "Warning: source balance ({source_balance} lamports) is below the \
             {expected_lamports} lamports that moved last time. Continuing anyway: \
             the programme decides how much moves, and the simulation below will \
             show the actual amount before anything is sent."
        );
    }

    let mut instructions = vec![ComputeBudgetInstruction::set_compute_unit_limit(
        compute_unit_limit,
    )];
    if compute_unit_price > 0 {
        instructions.push(ComputeBudgetInstruction::set_compute_unit_price(
            compute_unit_price,
        ));
    }
    instructions.push(Instruction {
            program_id,
            accounts: vec![
                AccountMeta::new(authority_pubkey, true), // signer, writable
                AccountMeta::new(recipient, false),       // writable
                AccountMeta::new(source, false),          // writable
            ],
        data: INSTRUCTION_DATA.to_vec(),
    });

    let recent_blockhash = client.get_latest_blockhash()?;
    let tx = if simulate_unsigned {
        Transaction::new_unsigned(Message::new_with_blockhash(
            &instructions,
            Some(&payer_pubkey),
            &recent_blockhash,
        ))
    } else {
        let authority = authority.as_ref().expect("authority loaded for signed path");
        let payer: &Keypair = fee_payer.as_ref().unwrap_or(authority);
        let signers: Vec<&Keypair> = if payer.pubkey() == authority.pubkey() {
            vec![authority]
        } else {
            vec![payer, authority]
        };
        Transaction::new_signed_with_payer(
            &instructions,
            Some(&payer_pubkey),
            &signers,
            recent_blockhash,
        )
    };

    // Always simulate first. Ask RPC for the post-simulation source and
    // recipient accounts so we can see exactly how much would move.
    let simulation = client.simulate_transaction_with_config(
        &tx,
        RpcSimulateTransactionConfig {
            sig_verify: !simulate_unsigned,
            replace_recent_blockhash: simulate_unsigned,
            commitment: Some(CommitmentConfig::confirmed()),
            accounts: Some(RpcSimulateTransactionAccountsConfig {
                encoding: Some(UiAccountEncoding::Base64),
                addresses: vec![source.to_string(), recipient.to_string()],
            }),
            ..RpcSimulateTransactionConfig::default()
        },
    )?;
    println!("\nSimulation units consumed: {:?}", simulation.value.units_consumed);
    if let Some(logs) = &simulation.value.logs {
        println!("Simulation logs:");
        for log in logs {
            println!("  {log}");
        }
    }
    if let Some(accounts) = &simulation.value.accounts {
        let labels = ["Source after simulation", "Recipient after simulation"];
        for (label, account) in labels.iter().zip(accounts.iter()) {
            match account {
                Some(account) => println!("{label}: {} lamports", account.lamports),
                None => println!("{label}: account not found"),
            }
        }
    }
    if let Some(err) = simulation.value.err {
        bail!("simulation failed: {err:?}. Nothing was sent.");
    }
    println!("Simulation succeeded.");
    // Never pay a fee for a no-op: if this is a real send, the simulation
    // must show the receiver actually gaining lamports.
    if send {
        let receiver_after = simulation
            .value
            .accounts
            .as_ref()
            .and_then(|a| a.get(1))
            .and_then(|a| a.as_ref())
            .map(|a| a.lamports)
            .unwrap_or(0);
        if receiver_after <= recipient_balance {
            bail!(
                "simulation shows receiver gaining 0 lamports; not sending, no fee paid."
            );
        }
        println!(
            "Receiver would gain {} lamports.",
            receiver_after - recipient_balance
        );
    }

    if simulate_unsigned {
        println!("Unsigned simulation only. Nothing was signed or sent.");
        return Ok(());
    }
    if !send {
        println!("Dry run only. Re-run with --send to submit this transaction.");
        return Ok(());
    }

    let signature = client.send_and_confirm_transaction(&tx)?;
    println!("Confirmed: https://solscan.io/tx/{signature}");
    println!("Source after:    {} lamports", client.get_balance(&source)?);
    println!(
        "Recipient after: {} lamports",
        client.get_balance(&recipient)?
    );
    Ok(())
}
