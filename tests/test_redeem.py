from eth_utils import keccak
import io
from contextlib import redirect_stdout

from redeem import (
    chunk_list,
    encode_redeem_positions_calldata,
    extract_redeem_targets_from_positions,
    extract_condition_ids_from_positions,
    parse_condition_ids,
    run_redeem,
    RedeemConfig,
)


def test_parse_condition_ids_from_csv():
    raw = "0x" + "11" * 32 + ", " + "0x" + "22" * 32
    parsed = parse_condition_ids(raw)
    assert parsed == ["0x" + "11" * 32, "0x" + "22" * 32]


def test_encode_redeem_positions_calldata_selector():
    collateral = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
    condition_id = "0x" + "ab" * 32
    calldata = encode_redeem_positions_calldata(collateral, condition_id)

    selector = (
        "0x"
        + keccak(text="redeemPositions(address,bytes32,bytes32,uint256[])")[:4].hex()
    )
    assert calldata.startswith(selector)


def test_extract_condition_ids_from_positions_filters_and_dedupes():
    positions = [
        {"conditionId": "0x" + "11" * 32, "redeemable": True, "size": "10"},
        {"conditionId": "0x" + "11" * 32, "redeemable": True, "size": "5"},
        {"conditionId": "0x" + "22" * 32, "redeemable": False, "size": "9"},
        {"conditionId": "0x" + "33" * 32, "redeemable": True, "size": "1"},
    ]

    got = extract_condition_ids_from_positions(positions, only_redeemable=True)
    assert got == ["0x" + "11" * 32, "0x" + "33" * 32]


def test_extract_condition_ids_from_positions_redeemable_string_false_is_filtered():
    positions = [
        {"conditionId": "0x" + "11" * 32, "redeemable": "false", "size": "100"},
        {"conditionId": "0x" + "22" * 32, "redeemable": "true", "size": "1"},
    ]
    got = extract_condition_ids_from_positions(positions, only_redeemable=True)
    assert got == ["0x" + "22" * 32]


def test_extract_condition_ids_filters_zero_size_positions():
    positions = [
        {"conditionId": "0x" + "11" * 32, "redeemable": True, "size": "0"},
        {"conditionId": "0x" + "22" * 32, "redeemable": True, "size": 0},
        {"conditionId": "0x" + "33" * 32, "redeemable": True, "size": "1.25"},
    ]
    got = extract_condition_ids_from_positions(positions, only_redeemable=True)
    assert got == ["0x" + "33" * 32]


def test_extract_redeem_targets_uses_real_index_sets():
    positions = [
        {
            "conditionId": "0x" + "11" * 32,
            "parentCollectionId": "0x" + "00" * 32,
            "redeemable": True,
            "size": "2",
            "outcomeIndex": 2,  # -> indexSet 4
            "slug": "market-a",
        },
        {
            "conditionId": "0x" + "11" * 32,
            "parentCollectionId": "0x" + "00" * 32,
            "redeemable": True,
            "size": "3",
            "indexSet": 1,
            "slug": "market-a",
        },
    ]
    targets = extract_redeem_targets_from_positions(positions, only_redeemable=True)
    assert len(targets) == 1
    assert targets[0].index_sets == [1, 4]


def test_chunk_list_splits_by_batch_size():
    assert chunk_list([1, 2, 3, 4, 5], 2) == [[1, 2], [3, 4], [5]]


def test_run_redeem_graceful_when_no_redeemable_positions(monkeypatch):
    cfg = RedeemConfig(
        private_key="0x" + "11" * 32,
        builder_key="k",
        builder_secret="s",
        builder_passphrase="p",
        relayer_url="https://relayer-v2.polymarket.com",
        chain_id=137,
        ctf_address="0x4D97DCd97eC945f40cF65F87097ACe5EA0476045",
        collateral_token_address="0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174",
        ctf_exchange_address=None,
        rpc_url=None,
        data_api_url="https://data-api.polymarket.com",
        positions_user_address="0xe132B71Fa8a8f783F0F6D645Ff8944E836bEaF82",
        only_redeemable_positions=True,
        condition_ids=[],
        metadata=None,
        wait_for_mined=False,
        auto_deploy_safe=False,
        redeem_batch_size=25,
        execute_retries=1,
        execute_retry_backoff_sec=0.1,
    )

    monkeypatch.setattr("redeem.fetch_positions", lambda *_args, **_kwargs: [])
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        run_redeem(cfg)
    out = buffer.getvalue()
    assert "Nothing to redeem." in out
