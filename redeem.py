import os
import json
import time
from dataclasses import dataclass
from typing import Any, List

import requests
from dotenv import load_dotenv
from eth_abi import encode
from eth_utils import keccak, to_checksum_address
from py_builder_relayer_client.client import RelayClient
from py_builder_relayer_client.models import OperationType, SafeTransaction
from py_builder_signing_sdk.config import BuilderConfig
from py_builder_signing_sdk.sdk_types import BuilderApiKeyCreds


@dataclass
class RedeemConfig:
    private_key: str
    builder_key: str
    builder_secret: str
    builder_passphrase: str
    relayer_url: str
    chain_id: int
    ctf_address: str
    collateral_token_address: str | None
    ctf_exchange_address: str | None
    rpc_url: str | None
    data_api_url: str
    positions_user_address: str | None
    only_redeemable_positions: bool
    condition_ids: List[str]
    metadata: str | None
    wait_for_mined: bool
    auto_deploy_safe: bool
    redeem_batch_size: int
    execute_retries: int
    execute_retry_backoff_sec: float


@dataclass
class RedeemTarget:
    condition_id: str
    parent_collection_id: str
    index_sets: List[int]
    total_size: float
    slugs: List[str]


def parse_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def parse_float(name: str, default: float) -> float:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    return float(value.strip())


def format_exception_chain(err: BaseException) -> str:
    parts = [f"{type(err).__name__}: {err}"]
    current = err.__cause__ or err.__context__
    while current is not None:
        parts.append(f"{type(current).__name__}: {current}")
        current = current.__cause__ or current.__context__
    return " <- ".join(parts)


def chunk_list(items: List[Any], batch_size: int) -> List[List[Any]]:
    if batch_size <= 0:
        raise ValueError("batch_size must be > 0")
    return [items[i : i + batch_size] for i in range(0, len(items), batch_size)]


def parse_condition_ids(raw: str) -> List[str]:
    if not raw:
        return []

    condition_ids = [item.strip() for item in raw.split(",") if item.strip()]
    if not condition_ids:
        return []

    normalized = []
    for cid in condition_ids:
        if not cid.startswith("0x") or len(cid) != 66:
            raise ValueError(f"Invalid conditionId: {cid}")
        int(cid[2:], 16)
        normalized.append(cid.lower())
    return normalized


def encode_redeem_positions_calldata(
    collateral_token_address: str,
    condition_id: str,
    parent_collection_id: str = "0x" + "00" * 32,
    index_sets: List[int] | None = None,
) -> str:
    function_selector = keccak(
        text="redeemPositions(address,bytes32,bytes32,uint256[])"
    )[:4]
    sets = index_sets if index_sets is not None else [1, 2]
    encoded_args = encode(
        ["address", "bytes32", "bytes32", "uint256[]"],
        [
            to_checksum_address(collateral_token_address),
            bytes.fromhex(parent_collection_id[2:]),
            bytes.fromhex(condition_id[2:]),
            sets,
        ],
    )
    return "0x" + (function_selector + encoded_args).hex()


def fetch_positions(data_api_url: str, user_address: str) -> List[dict[str, Any]]:
    url = data_api_url.rstrip("/") + "/positions"
    response = requests.get(url, params={"user": user_address, "size": 500}, timeout=20)
    response.raise_for_status()
    body = response.json()
    if isinstance(body, list):
        return body
    if isinstance(body, dict) and isinstance(body.get("positions"), list):
        return body["positions"]
    raise ValueError(f"Unexpected positions response: {type(body).__name__}")


def extract_condition_ids_from_positions(
    positions: List[dict[str, Any]], only_redeemable: bool = True
) -> List[str]:
    # Aggregate by conditionId and only keep positions with positive size.
    # Data API often returns size as string, e.g. "0", "12.5".
    size_by_condition: dict[str, float] = {}
    order: List[str] = []
    for p in positions:
        if only_redeemable:
            redeemable = p.get("redeemable")
            redeemable_yes = redeemable in (True, 1, "1", "true", "TRUE", "True")
            if not redeemable_yes:
                continue

        cid = p.get("conditionId") or p.get("condition_id") or p.get("conditionID")
        if cid is None and isinstance(p.get("market"), dict):
            market = p["market"]
            cid = (
                market.get("conditionId")
                or market.get("condition_id")
                or market.get("conditionID")
            )
        if not isinstance(cid, str):
            continue

        cid = cid.strip().lower()
        if not cid.startswith("0x") or len(cid) != 66:
            continue
        try:
            int(cid[2:], 16)
        except ValueError:
            continue

        raw_size = p.get("size", 0)
        try:
            size = float(raw_size)
        except (TypeError, ValueError):
            size = 0.0
        if size <= 0:
            continue

        if cid not in size_by_condition:
            order.append(cid)
            size_by_condition[cid] = 0.0
        size_by_condition[cid] += size

    return [cid for cid in order if size_by_condition.get(cid, 0.0) > 0]


def _parse_parent_collection_id(position: dict[str, Any]) -> str:
    parent = (
        position.get("parentCollectionId")
        or position.get("parent_collection_id")
        or "0x" + "00" * 32
    )
    if isinstance(parent, str):
        parent = parent.strip().lower()
    if (
        isinstance(parent, str)
        and parent.startswith("0x")
        and len(parent) == 66
    ):
        try:
            int(parent[2:], 16)
            return parent
        except ValueError:
            pass
    return "0x" + "00" * 32


def _parse_index_set(position: dict[str, Any]) -> int | None:
    direct = position.get("indexSet") or position.get("index_set")
    if direct is not None:
        try:
            if isinstance(direct, str) and direct.lower().startswith("0x"):
                value = int(direct, 16)
            else:
                value = int(direct)
            if value > 0:
                return value
        except (TypeError, ValueError):
            pass

    outcome_idx = position.get("outcomeIndex") or position.get("outcome_index")
    if outcome_idx is not None:
        try:
            idx = int(outcome_idx)
            if idx >= 0:
                return 1 << idx
        except (TypeError, ValueError):
            pass

    outcome = position.get("outcome")
    if isinstance(outcome, str):
        low = outcome.strip().lower()
        if low == "yes":
            return 1
        if low == "no":
            return 2
    return None


def extract_redeem_targets_from_positions(
    positions: List[dict[str, Any]], only_redeemable: bool = True
) -> List[RedeemTarget]:
    grouped: dict[tuple[str, str], RedeemTarget] = {}
    for p in positions:
        if only_redeemable:
            redeemable = p.get("redeemable")
            redeemable_yes = redeemable in (True, 1, "1", "true", "TRUE", "True")
            if not redeemable_yes:
                continue

        cid = p.get("conditionId") or p.get("condition_id") or p.get("conditionID")
        if not isinstance(cid, str):
            continue
        cid = cid.strip().lower()
        if not cid.startswith("0x") or len(cid) != 66:
            continue
        try:
            int(cid[2:], 16)
        except ValueError:
            continue

        raw_size = p.get("size", 0)
        try:
            size = float(raw_size)
        except (TypeError, ValueError):
            size = 0.0
        if size <= 0:
            continue

        index_set = _parse_index_set(p)
        if index_set is None:
            continue
        parent = _parse_parent_collection_id(p)
        key = (cid, parent)
        if key not in grouped:
            grouped[key] = RedeemTarget(
                condition_id=cid,
                parent_collection_id=parent,
                index_sets=[],
                total_size=0.0,
                slugs=[],
            )
        target = grouped[key]
        if index_set not in target.index_sets:
            target.index_sets.append(index_set)
        target.total_size += size
        slug = p.get("slug")
        if isinstance(slug, str) and slug and slug not in target.slugs:
            target.slugs.append(slug)

    for target in grouped.values():
        target.index_sets.sort()
    return list(grouped.values())


def fetch_collateral_token_from_exchange(rpc_url: str, exchange_address: str) -> str:
    selector = "0x" + keccak(text="getCollateralToken()")[:4].hex()
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "eth_call",
        "params": [{"to": to_checksum_address(exchange_address), "data": selector}, "latest"],
    }
    response = requests.post(rpc_url, json=payload, timeout=20)
    response.raise_for_status()
    body = response.json()
    if "error" in body:
        raise ValueError(f"RPC error: {body['error']}")
    raw = body.get("result")
    if not isinstance(raw, str) or not raw.startswith("0x") or len(raw) < 66:
        raise ValueError(f"Invalid eth_call response: {raw}")
    address = "0x" + raw[-40:]
    return to_checksum_address(address)


def load_config() -> RedeemConfig:
    load_dotenv()

    private_key = os.getenv("POLY_PRIVATE_KEY", "").strip()
    builder_key = os.getenv("POLY_BUILDER_KEY", "").strip()
    builder_secret = os.getenv("POLY_BUILDER_SECRET", "").strip()
    builder_passphrase = os.getenv("POLY_BUILDER_PASSPHRASE", "").strip()
    relayer_url = os.getenv("POLY_RELAYER_URL", "https://relayer-v2.polymarket.com").strip()
    chain_id = int(os.getenv("POLY_CHAIN_ID", "137").strip())
    ctf_address = os.getenv("POLY_CTF_ADDRESS", "").strip()
    collateral_token_address = os.getenv("POLY_COLLATERAL_TOKEN_ADDRESS")
    ctf_exchange_address = os.getenv("POLY_NEG_RISK_CTF_EXCHANGE")
    rpc_url = os.getenv("POLY_RPC_URL")
    data_api_url = os.getenv("POLY_DATA_API_URL", "https://data-api.polymarket.com").strip()
    positions_user_address = os.getenv("POLY_POSITIONS_USER_ADDRESS")
    only_redeemable_positions = parse_bool("POLY_ONLY_REDEEMABLE_POSITIONS", True)
    metadata = os.getenv("POLY_REDEEM_METADATA")
    condition_ids = parse_condition_ids(os.getenv("POLY_CONDITION_IDS", ""))
    wait_for_mined = parse_bool("POLY_WAIT_FOR_MINED", True)
    auto_deploy_safe = parse_bool("POLY_AUTO_DEPLOY_SAFE", False)
    redeem_batch_size = int(os.getenv("POLY_REDEEM_BATCH_SIZE", "25").strip())
    execute_retries = int(os.getenv("POLY_EXECUTE_RETRIES", "3").strip())
    execute_retry_backoff_sec = parse_float("POLY_EXECUTE_RETRY_BACKOFF_SEC", 1.5)
    if redeem_batch_size <= 0:
        raise ValueError("POLY_REDEEM_BATCH_SIZE must be > 0")

    required = {
        "POLY_PRIVATE_KEY": private_key,
        "POLY_BUILDER_KEY": builder_key,
        "POLY_BUILDER_SECRET": builder_secret,
        "POLY_BUILDER_PASSPHRASE": builder_passphrase,
        "POLY_CTF_ADDRESS": ctf_address,
    }
    missing = [k for k, v in required.items() if not v]
    if missing:
        raise ValueError(f"Missing required env vars: {', '.join(missing)}")

    collateral = collateral_token_address.strip() if collateral_token_address else None
    exchange = ctf_exchange_address.strip() if ctf_exchange_address else None
    rpc = rpc_url.strip() if rpc_url else None
    if not collateral and not (exchange and rpc):
        raise ValueError(
            "Set POLY_COLLATERAL_TOKEN_ADDRESS, or set both POLY_NEG_RISK_CTF_EXCHANGE and POLY_RPC_URL"
        )

    return RedeemConfig(
        private_key=private_key,
        builder_key=builder_key,
        builder_secret=builder_secret,
        builder_passphrase=builder_passphrase,
        relayer_url=relayer_url,
        chain_id=chain_id,
        ctf_address=to_checksum_address(ctf_address),
        collateral_token_address=to_checksum_address(collateral) if collateral else None,
        ctf_exchange_address=to_checksum_address(exchange) if exchange else None,
        rpc_url=rpc,
        data_api_url=data_api_url,
        positions_user_address=to_checksum_address(positions_user_address.strip())
        if positions_user_address and positions_user_address.strip()
        else None,
        only_redeemable_positions=only_redeemable_positions,
        condition_ids=condition_ids,
        metadata=metadata,
        wait_for_mined=wait_for_mined,
        auto_deploy_safe=auto_deploy_safe,
        redeem_batch_size=redeem_batch_size,
        execute_retries=execute_retries,
        execute_retry_backoff_sec=execute_retry_backoff_sec,
    )


def execute_with_retry(client: RelayClient, txs: List[SafeTransaction], cfg: RedeemConfig):
    attempts = max(1, cfg.execute_retries)
    last_err: Exception | None = None
    for i in range(attempts):
        try:
            return client.execute(txs, metadata=cfg.metadata)
        except Exception as err:  # SDK wraps requests exceptions, keep broad for resilience.
            last_err = err
            detail = format_exception_chain(err)
            print(f"Relayer submit failed (attempt {i + 1}/{attempts}): {detail}")
            if i < attempts - 1:
                sleep_sec = cfg.execute_retry_backoff_sec * (2**i)
                print(f"Retrying submit in {sleep_sec:.1f}s ...")
                time.sleep(sleep_sec)
    if last_err is not None:
        raise last_err
    raise RuntimeError("execute_with_retry failed unexpectedly")


def run_redeem(cfg: RedeemConfig) -> None:
    collateral = cfg.collateral_token_address
    if collateral is None:
        if not cfg.rpc_url or not cfg.ctf_exchange_address:
            raise ValueError("RPC and CTF exchange are required to discover collateral token")
        collateral = fetch_collateral_token_from_exchange(cfg.rpc_url, cfg.ctf_exchange_address)

    builder_cfg = BuilderConfig(
        local_builder_creds=BuilderApiKeyCreds(
            key=cfg.builder_key,
            secret=cfg.builder_secret,
            passphrase=cfg.builder_passphrase,
        )
    )
    client = RelayClient(
        relayer_url=cfg.relayer_url,
        chain_id=cfg.chain_id,
        private_key=cfg.private_key,
        builder_config=builder_cfg,
    )

    targets: List[RedeemTarget] = []
    condition_ids = cfg.condition_ids
    if not condition_ids:
        user_address = cfg.positions_user_address or client.get_expected_safe()
        print(f"Fetching positions for user={user_address}")
        positions = fetch_positions(cfg.data_api_url, user_address)
        targets = extract_redeem_targets_from_positions(
            positions, only_redeemable=cfg.only_redeemable_positions
        )
        if not targets:
            print(
                f"No redeemable positions (size>0 with valid indexSet) for user={user_address}. "
                "Nothing to redeem."
            )
            return
        print(
            f"Fetched {len(positions)} positions for {user_address}, derived {len(targets)} redeem targets"
        )
        for t in targets:
            slug_text = ",".join(t.slugs) if t.slugs else "-"
            print(
                f"Target conditionId={t.condition_id} parent={t.parent_collection_id} "
                f"indexSets={t.index_sets} totalSize={t.total_size:.6f} slug={slug_text}"
            )
    else:
        targets = [
            RedeemTarget(
                condition_id=cid,
                parent_collection_id="0x" + "00" * 32,
                index_sets=[1, 2],
                total_size=0.0,
                slugs=[],
            )
            for cid in condition_ids
        ]

    if cfg.auto_deploy_safe:
        safe_address = client.get_expected_safe()
        if not client.get_deployed(safe_address):
            print(f"Safe {safe_address} not deployed, deploying...")
            deploy_resp = client.deploy()
            print(f"Deploy tx id: {deploy_resp.transaction_id}, hash: {deploy_resp.transaction_hash}")
            if cfg.wait_for_mined:
                deploy_state = deploy_resp.wait()
                print(f"Deploy final state: {deploy_state.get('state') if deploy_state else 'UNKNOWN'}")

    txs = []
    for t in targets:
        calldata = encode_redeem_positions_calldata(
            collateral,
            t.condition_id,
            parent_collection_id=t.parent_collection_id,
            index_sets=t.index_sets,
        )
        txs.append(
            SafeTransaction(
                to=cfg.ctf_address,
                operation=OperationType.Call,
                data=calldata,
                value="0",
            )
        )
    tx_batches = chunk_list(txs, cfg.redeem_batch_size)
    print(
        f"Prepared {len(txs)} redeem calls, submitting in {len(tx_batches)} batch(es), "
        f"batch_size={cfg.redeem_batch_size}"
    )
    for i, batch in enumerate(tx_batches, start=1):
        response = execute_with_retry(client, batch, cfg)
        print(
            f"Batch {i}/{len(tx_batches)} submitted: transaction_id={response.transaction_id}"
        )
        print(f"Batch {i}/{len(tx_batches)} transaction_hash={response.transaction_hash}")
        if cfg.wait_for_mined:
            final = response.wait()
            final_state = final.get("state") if final else "UNKNOWN"
            print(f"Batch {i}/{len(tx_batches)} final state={final_state}")
            if final and final.get("transactionHash"):
                print(f"Batch {i}/{len(tx_batches)} onchain hash={final.get('transactionHash')}")
            if final is None:
                details = client.get_transaction(response.transaction_id)
                if details:
                    print(f"Batch {i}/{len(tx_batches)} relayer failure details:")
                    print(json.dumps(details[0], indent=2, ensure_ascii=False))


def main() -> None:
    cfg = load_config()
    try:
        run_redeem(cfg)
    except Exception as err:
        print(f"Redeem failed: {err}")
        raise SystemExit(1) from err


if __name__ == "__main__":
    main()
