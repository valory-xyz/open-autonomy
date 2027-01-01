# -*- coding: utf-8 -*-
# ------------------------------------------------------------------------------
#
#   Copyright 2023-2027 Valory AG
#
#   Licensed under the Apache License, Version 2.0 (the "License");
#   you may not use this file except in compliance with the License.
#   You may obtain a copy of the License at
#
#       http://www.apache.org/licenses/LICENSE-2.0
#
#   Unless required by applicable law or agreed to in writing, software
#   distributed under the License is distributed on an "AS IS" BASIS,
#   WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#   See the License for the specific language governing permissions and
#   limitations under the License.
#
# ------------------------------------------------------------------------------

"""Test tx settlement tool."""

import json
from hashlib import sha256
from logging import Logger
from typing import Any, Callable, Dict, List, Optional
from unittest import mock

import pytest
from aea_ledger_ethereum import GAS_STATION
from aea_test_autonomy.fixture_helpers import registries_scope_class  # noqa: F401
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import HTTPError, ReadTimeout
from web3.exceptions import TransactionNotFound, Web3RPCError

from autonomy.chain.config import ChainType
from autonomy.chain.exceptions import (
    ChainInteractionError,
    ChainTimeoutError,
    RPCError,
    TxNotConfirmedError,
    TxSettleError,
    TxVerifyError,
)
from autonomy.chain.tx import (
    ERRORS_TO_RETRY,
    TxSettler,
    already_known,
    is_refusal,
)

from tests.test_autonomy.test_chain.base import BaseChainInteractionTest


def _raise_connection_error(*args: Any, **kwargs: Any) -> Any:
    raise RequestsConnectionError("Cannot connect to the given RPC")


def _raise_value_error(*args: Any, **kwargs: Any) -> Any:
    raise ValueError("Some value error")


def _sign(transaction: Dict) -> Dict:
    """Sign like the crypto does: the same transaction always has the same hash."""
    digest = sha256(json.dumps(transaction, sort_keys=True).encode()).hexdigest()
    return {**transaction, "hash": f"0x{digest}"}


def _unknown_transaction(tx_hash: str) -> None:
    raise TransactionNotFound(f"Transaction with hash: '{tx_hash}' not found.")


def _eth(**kwargs: Any) -> mock.Mock:
    """A node that knows no transaction."""
    return mock.Mock(
        eth=mock.Mock(**{"get_transaction": _unknown_transaction, **kwargs})
    )


def test_errors_are_lower_case() -> None:
    """Test errors are lower case."""
    for error in ERRORS_TO_RETRY:
        assert error == error.lower()


@pytest.mark.parametrize(
    "tx_builder, expected_exception, match",
    [
        (_raise_connection_error, RPCError, "Cannot connect to the given RPC"),
        (_raise_value_error, ChainInteractionError, "Some value error"),
    ],
)
def test_rpc_and_chain_error(
    tx_builder: Callable[[], Any], expected_exception: type, match: str
) -> None:
    """Test RPC error."""

    settler = TxSettler(
        ledger_api=mock.Mock(),
        crypto=mock.Mock(),
        chain_type=ChainType.LOCAL,
        tx_builder=tx_builder,
    )

    with pytest.raises(expected_exception, match=match):
        settler.transact()


@mock.patch("autonomy.chain.tx.logger")
def test_retriable_exception(logger: Logger) -> None:
    """Test retriable exception."""

    class _retriable_method:
        should_raise = True

        def __call__(self, *args: Any, **kwargs: Any) -> Any:
            if self.should_raise:
                self.should_raise = False
                raise Exception("wrong transaction nonce")
            return {}

    settler = TxSettler(
        ledger_api=mock.Mock(
            send_signed_transaction=mock.Mock(return_value="0x123"),
            try_get_gas_pricing=lambda **kwargs: {
                "maxFeePerGas": 100,
                "maxPriorityFeePerGas": 100,
            },
            update_with_gas_estimate=lambda tx: tx,
        ),
        crypto=mock.Mock(sign_transaction=_sign),
        chain_type=ChainType.LOCAL,
        tx_builder=_retriable_method(),
    )
    settler.transact()
    logger.error.assert_called_with(  # type: ignore[attr-defined]
        "Unexpected error occured when interacting with chain: wrong transaction nonce; will retry in 3.0..."
    )


class _same_repricing_method:
    tx_dict = {
        "maxFeePerGas": 100,
        "maxPriorityFeePerGas": 100,
    }

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self.tx_dict


class _increasing_repricing_method:
    retries = 0

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        if self.retries == 0:
            self.retries += 1
            return {
                "maxFeePerGas": 100,
            }
        return {
            "maxFeePerGas": 100,
            "maxPriorityFeePerGas": 100,
        }


@mock.patch("autonomy.chain.tx.logger")
@pytest.mark.parametrize(
    "method", [(_same_repricing_method()), (_increasing_repricing_method())]
)
def test_repricing(
    logger: Logger, method: _same_repricing_method | _increasing_repricing_method
) -> None:
    """Test retriable exception."""

    def _raise_fee_too_low(tx_signed: Any, **kwargs: Any) -> None:
        if tx_signed["maxFeePerGas"] == 110:
            return
        raise ValueError("gas too low: gas 1, minimum needed 21644")

    state = {"first_reprice_call": True}

    def _reprice(**kwargs: Any) -> Any:
        if state["first_reprice_call"]:
            state["first_reprice_call"] = False
            return {"maxFeePerGas": 1, "maxPriorityFeePerGas": 1}
        return {"maxFeePerGas": 110, "maxPriorityFeePerGas": 110}

    settler = TxSettler(
        ledger_api=mock.Mock(
            api=_eth(),
            send_signed_transaction=_raise_fee_too_low,
            try_get_gas_pricing=_reprice,
            update_with_gas_estimate=lambda tx: tx,
        ),
        crypto=mock.Mock(
            sign_transaction=_sign,
        ),
        chain_type=ChainType.LOCAL,
        tx_builder=method,
    )
    settler.transact()
    logger.warning.assert_called_with(  # type: ignore[attr-defined]
        "Low gas error: gas too low: gas 1, minimum needed 21644; Repricing the transaction..."
    )


@pytest.mark.parametrize(
    "error", ("wrong transaction nonce", "OldNonce", "nonce too low")
)
def test_should_rebuild_with_oldnonce(capsys: Any, error: str) -> None:
    """Test OldNonce exception."""

    class _method:
        call_count = 0

        def __call__(self, *args: Any, **kwargs: Any) -> Any:
            self.call_count += 1
            return {}

    class _raise:
        _should_raise = True

        def __call__(self, *args: Any, **kwargs: Any) -> Any:
            if self._should_raise:
                self._should_raise = False
                raise Exception(error)
            return {}

    builder = _method()
    settler = TxSettler(
        ledger_api=mock.Mock(
            api=_eth(),
            send_signed_transaction=_raise(),
            try_get_gas_pricing=lambda **kwargs: {
                "maxFeePerGas": 100,
                "maxPriorityFeePerGas": 100,
            },
            update_with_gas_estimate=lambda tx: tx,
        ),
        crypto=mock.Mock(
            sign_transaction=_sign,
        ),
        chain_type=ChainType.LOCAL,
        tx_builder=builder,
    )
    settler.transact()
    assert (
        builder.call_count == 2
    )  # should be 2 since the build method will be called twice


def test_timeout() -> None:
    """Test transact."""

    settler = TxSettler(
        ledger_api=mock.Mock(),
        crypto=mock.Mock(),
        chain_type=ChainType.LOCAL,
        tx_builder=lambda: None,  # type: ignore[arg-type, return-value]
        sleep=0.1,
        retries=1,
    )

    with pytest.raises(ChainTimeoutError):
        settler.transact()


def test_timeout_preserves_last_error() -> None:
    """Timeout should carry the last underlying error so callers can classify it."""

    underlying = (
        "{'code': -32000, 'message': "
        "'intrinsic gas too low: gas 0, minimum needed 24796'}"
    )

    def _raise(*args: Any, **kwargs: Any) -> None:
        raise Exception(underlying)

    settler = TxSettler(
        ledger_api=mock.Mock(
            api=_eth(),
            send_signed_transaction=_raise,
            try_get_gas_pricing=lambda **kwargs: {
                "maxFeePerGas": 100,
                "maxPriorityFeePerGas": 100,
            },
            update_with_gas_estimate=lambda tx: tx,
        ),
        crypto=mock.Mock(
            sign_transaction=_sign,
        ),
        chain_type=ChainType.LOCAL,
        tx_builder=lambda: {},
        retries=2,
        sleep=0.01,
    )

    with mock.patch("autonomy.chain.tx.time.sleep"):
        with pytest.raises(ChainTimeoutError) as exc_info:
            settler.transact()

    raised = exc_info.value
    assert "Failed to send transaction after 2 retries" in str(raised)
    # The retryable -32000 rejection that drove every retry must survive in the
    # message and as the exception cause, instead of being dropped.
    assert underlying in str(raised)
    assert raised.__cause__ is not None
    assert str(raised.__cause__) == underlying


@mock.patch("autonomy.chain.tx.logger")
def test_settle_waits_until_rpc_syncs(logger: mock.Mock) -> None:
    """Test settler loops until RPC catches up with receipt block."""

    class _LaggingEth:
        def __init__(self, block_sequence: list[int], receipt_block: int) -> None:
            self._blocks = block_sequence
            self.get_transaction_receipt = mock.Mock(
                return_value=mock.Mock(blockNumber=receipt_block)
            )

        @property
        def block_number(self) -> int:
            if len(self._blocks) > 1:
                return self._blocks.pop(0)
            return self._blocks[0]

    receipt_block = 10
    lagging_eth = _LaggingEth(
        block_sequence=[receipt_block - 1, receipt_block], receipt_block=receipt_block
    )
    ledger_api = mock.Mock(api=mock.Mock(eth=lagging_eth))
    settler = TxSettler(
        ledger_api=ledger_api,
        crypto=mock.Mock(),
        chain_type=ChainType.LOCAL,
        tx_builder=lambda: {},
    )
    settler.tx_hash = "0x123"

    with mock.patch("autonomy.chain.tx.time.sleep") as mocked_sleep:
        settler.settle()

    lagging_eth.get_transaction_receipt.assert_called_once_with("0x123")
    logger.warning.assert_called_once_with(
        f"RPC state not synced with block {receipt_block}. Retrying in {settler.sleep} seconds..."
    )
    mocked_sleep.assert_called_once_with(settler.sleep)


@mock.patch("autonomy.chain.tx.logger")
def test_settle_raises_when_rpc_never_syncs(logger: mock.Mock) -> None:
    """Test settler raises when RPC node never reaches receipt block."""

    class _StuckEth:
        def __init__(self, block_number: int, receipt_block: int) -> None:
            self._block_number = block_number
            self.get_transaction_receipt = mock.Mock(
                return_value=mock.Mock(blockNumber=receipt_block)
            )

        @property
        def block_number(self) -> int:
            return self._block_number

    receipt_block = 10
    stuck_eth = _StuckEth(block_number=receipt_block - 2, receipt_block=receipt_block)
    ledger_api = mock.Mock(api=mock.Mock(eth=stuck_eth))
    settler = TxSettler(
        ledger_api=ledger_api,
        crypto=mock.Mock(),
        chain_type=ChainType.LOCAL,
        tx_builder=lambda: {},
        retries=2,
        sleep=0.01,
    )
    settler.tx_hash = "0x123"

    with mock.patch("autonomy.chain.tx.time.sleep") as mocked_sleep:
        with pytest.raises(ChainTimeoutError, match="RPC node not synced"):
            settler.settle()

    assert settler.tx_receipt is stuck_eth.get_transaction_receipt.return_value
    stuck_eth.get_transaction_receipt.assert_called_once()
    assert logger.warning.call_count == settler.retries + 1
    assert mocked_sleep.call_count == settler.retries + 1


class _Node:
    """A node that mines what it takes, and answers each send as told."""

    def __init__(
        self,
        answers: List[Optional[Exception]],
        takes: bool = True,
        lookup_error: Optional[Exception] = None,
    ) -> None:
        self.answers = answers
        self.takes = takes
        self.lookup_error = lookup_error
        self.nonce = 7
        self.sends: List[Dict] = []
        self.receipts: Dict[str, mock.Mock] = {}
        self.read_errors: List[Exception] = []
        self.block_number = 1
        self.api = mock.Mock(eth=self)

    def try_get_gas_pricing(self, **_: Any) -> Dict[str, int]:
        """Get a fee that rises with every attempt."""
        fee = 100 + len(self.sends)
        return {"maxFeePerGas": fee, "maxPriorityFeePerGas": fee}

    def update_with_gas_estimate(self, tx: Dict) -> Dict:
        """Keep the transaction as it is."""
        return tx

    def send_signed_transaction(self, tx_signed: Dict, **_: Any) -> None:
        """Take a transaction, and give the next answer."""
        self.sends.append(tx_signed)
        answer = self.answers.pop(0) if self.answers else None
        if answer is None or self.takes:
            self.receipts[tx_signed["hash"]] = mock.Mock(blockNumber=1)
            self.nonce += 1
        if answer is not None:
            raise answer

    def get_transaction(self, tx_hash: str) -> Dict:
        """Look a transaction up."""
        if self.lookup_error is not None:
            raise self.lookup_error
        if tx_hash not in self.receipts:
            _unknown_transaction(tx_hash)
        return {"hash": tx_hash}

    def get_transaction_receipt(self, tx_hash: str) -> mock.Mock:
        """Get a receipt."""
        if self.read_errors:
            raise self.read_errors.pop(0)
        if tx_hash not in self.receipts:
            _unknown_transaction(tx_hash)
        return self.receipts[tx_hash]


@pytest.fixture(name="clock")
def _clock() -> Any:
    """A clock that only moves while the settler sleeps."""
    now = [0.0]

    def _sleep(seconds: float) -> None:
        now[0] += seconds

    with mock.patch("autonomy.chain.tx.time.sleep", _sleep), mock.patch(
        "autonomy.chain.tx.datetime"
    ) as _datetime:
        _datetime.now.return_value.timestamp.side_effect = lambda: now[0]
        yield now


def _settler(node: _Node, **kwargs: Any) -> TxSettler:
    return TxSettler(
        ledger_api=node,  # type: ignore[arg-type]
        crypto=mock.Mock(sign_transaction=_sign),
        chain_type=ChainType.LOCAL,
        tx_builder=lambda: {"nonce": node.nonce, "value": 100},
        **{"timeout": 20.0, "sleep": 1.0, **kwargs},
    )


ALREADY_KNOWN = [
    "already known",
    "AlreadyKnown",
    "already_exists",
    "ALREADY_EXISTS: already known",
    "Transaction with the same hash was already imported.",
    "Known transaction",
    "known transaction: 0xabc",
]
NO_CLEAR_ANSWER = [
    RequestsConnectionError("Connection aborted."),
    ReadTimeout("Read timed out. (read timeout=10)"),
    HTTPError("Server Error", response=mock.Mock(status_code=500)),
    HTTPError("Server Error", response=mock.Mock(status_code=502)),
    HTTPError("Request Timeout", response=mock.Mock(status_code=408)),
    json.JSONDecodeError("Expecting value", "<html>", 0),
    UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
] + [
    Web3RPCError(message)
    for message in (
        "gateway timeout",
        "request timed out",
        "context deadline exceeded",
        "Internal JSON-RPC error.",
        "upstream request failed",
        "Bad Gateway",
        "service unavailable",
        "no response",
        "read tcp 1.2.3.4: connection reset by peer",
        'Post "http://node:8545": EOF',
        "socket hang up",
        "server error",
    )
]


@pytest.mark.parametrize(
    "answer",
    [ValueError({"code": -32000, "message": known}) for known in ALREADY_KNOWN]
    + NO_CLEAR_ANSWER,
)
@pytest.mark.usefixtures("clock")
def test_possibly_sent_transaction_is_settled_and_not_sent_again(
    answer: Exception,
) -> None:
    """One transaction goes out, and its receipt is found by the kept hash."""
    node = _Node([answer])

    settler = _settler(node).transact().settle()

    assert len(node.sends) == 1
    assert settler.tx_signed == node.sends[0]
    assert settler.tx_hash == node.sends[0]["hash"]
    assert settler.tx_receipt is node.receipts[node.sends[0]["hash"]]


@pytest.mark.parametrize(
    "answer, explanation",
    [(Web3RPCError(known), "already has it") for known in ALREADY_KNOWN]
    + [(Web3RPCError("invalid transaction: already known"), "already has it")]
    + [(answer, "no clear answer") for answer in NO_CLEAR_ANSWER],
)
def test_transaction_that_never_arrived_is_not_confirmed(
    answer: Exception, explanation: str, clock: List[float]
) -> None:
    """The error carries the hash and the send error, after the full timeout."""
    node = _Node([answer], takes=False)
    settler = _settler(node).transact()

    with pytest.raises(TxNotConfirmedError, match=explanation) as exc_info:
        settler.settle()

    assert exc_info.value.tx_hash == settler.tx_hash == node.sends[0]["hash"]
    assert exc_info.value.__cause__ is answer
    assert len(node.sends) == 1
    assert clock[0] == settler.timeout


@pytest.mark.parametrize("status", [400, 401, 403, 413, 429])
@pytest.mark.usefixtures("clock")
def test_http_refusal_is_raised(status: int) -> None:
    """A gateway that turns the request away has not passed it on."""
    node = _Node(
        [HTTPError("Client Error", response=mock.Mock(status_code=status))],
        takes=False,
    )

    with pytest.raises(ChainInteractionError, match="Client Error"):
        _settler(node).transact()

    assert len(node.sends) == 1


@pytest.mark.parametrize(
    "answer",
    [
        "insufficient funds for gas * price + value",
        "InsufficientFunds, Balance is zero",
        "insufficient MaxFeePerGas for sender balance",
        "Upfront cost exceeds account balance",
        "insufficient balance for transfer",
        "Sender doesn't have enough funds to send tx.",
        "intrinsic gas too low",
        "exceeds block gas limit",
        "GasLimitExceeded",
        "tx fee (1.20 ether) exceeds the configured cap (1.00 ether)",
        "transaction underpriced",
        "max fee per gas less than block base fee",
        "max priority fee per gas higher than max fee per gas",
        "Gas price below configured minimum gas price",
        "nonce too high",
        "NonceGap, Future nonce",
        "invalid sender",
        "sender not an eoa",
        "SenderIsContract",
        "invalid signature",
        "invalid chain id for signer",
        "Invalid transaction",
        "rejected by chain policy",
        "transaction type not supported",
        "NotSupportedTxType",
        "only replay-protected (EIP-155) transactions allowed over RPC",
        "oversized data",
        "MaxTxSizeExceeded",
        "Int256Overflow",
        "max initcode size exceeded",
        "execution reverted",
        "txpool is full",
        "rate limit exceeded",
        "Too Many Requests",
    ],
)
def test_node_rejections_are_refusals(answer: str) -> None:
    """Node rejections count as a clear no, in each node's spelling."""
    assert is_refusal(Web3RPCError(answer))


def test_unknown_transaction_is_not_already_known() -> None:
    """The opposite answer contains the text of the other."""
    assert not already_known("Unknown transaction")


@pytest.mark.usefixtures("clock")
def test_receipt_appears_later() -> None:
    """A pending transaction is waited for."""
    node = _Node([])
    settler = _settler(node).transact()
    receipt = node.receipts[node.sends[0]["hash"]]
    missing = TransactionNotFound("not found")
    node.get_transaction_receipt = mock.Mock(  # type: ignore[method-assign]
        side_effect=[missing, None, missing, receipt]
    )

    assert settler.settle().tx_receipt is receipt


@pytest.mark.usefixtures("clock")
def test_last_failed_read_is_the_cause() -> None:
    """An unreadable receipt is told apart from a missing one."""
    node = _Node([])
    settler = _settler(node).transact()
    error = ReadTimeout("Read timed out.")
    node.get_transaction_receipt = mock.Mock(side_effect=error)  # type: ignore[method-assign]

    with pytest.raises(
        TxNotConfirmedError, match="Could not read the receipt .* Read timed out"
    ) as exc_info:
        settler.settle()

    assert exc_info.value.__cause__ is error
    assert exc_info.value.tx_hash == node.sends[0]["hash"]


@pytest.mark.usefixtures("clock")
def test_connection_error_before_the_send() -> None:
    """Nothing is signed or sent when the connection fails first."""
    node = _Node([])
    settler = _settler(node)
    settler.tx_builder = _raise_connection_error

    with pytest.raises(RPCError):
        settler.transact()

    assert node.sends == []
    assert settler.tx_hash is None


@pytest.mark.parametrize(
    "refusal", ["nonce too low", "insufficient funds for gas * price + value"]
)
@pytest.mark.usefixtures("clock")
def test_refusal_of_a_transaction_that_arrived(refusal: str) -> None:
    """A node refuses what another one took: the own hash is known, so it is sent."""
    node = _Node([Web3RPCError(refusal)])

    settler = _settler(node).transact().settle()

    assert len(node.sends) == 1
    assert settler.tx_hash == node.sends[0]["hash"]


@pytest.mark.usefixtures("clock")
def test_nonce_used_by_another_transaction() -> None:
    """The own hash is unknown, so a second transaction with a new nonce is safe."""
    node = _Node([Web3RPCError("nonce too low")], takes=False)
    settler = _settler(node)
    node.get_transaction = mock.Mock(side_effect=node.get_transaction)  # type: ignore[method-assign]
    settler.on_signed = lambda _: setattr(node, "nonce", 8)

    settler.transact().settle()

    first, second = node.sends
    assert (first["nonce"], second["nonce"]) == (7, 8)
    node.get_transaction.assert_called_once_with(first["hash"])
    assert settler.tx_hash == second["hash"]


@pytest.mark.usefixtures("clock")
def test_nonce_error_without_a_lookup() -> None:
    """A failed lookup leaves it open, so nothing is sent again."""
    node = _Node(
        [Web3RPCError("nonce too low")],
        takes=False,
        lookup_error=ReadTimeout("Read timed out."),
    )

    settler = _settler(node).transact()

    assert len(node.sends) == 1
    with pytest.raises(TxNotConfirmedError, match="A node refused it, but"):
        settler.settle()


@pytest.mark.usefixtures("clock")
def test_known_attempt_wins_over_one_whose_lookup_fails() -> None:
    """The mined version is kept although the later one can't be looked up."""
    node = _Node([Web3RPCError("FeeTooLow"), Web3RPCError("nonce too low")], False)
    lookup = node.get_transaction

    def _lookup(tx_hash: str) -> Dict:
        if len(node.sends) == 2:
            if tx_hash == node.sends[1]["hash"]:
                raise ReadTimeout("Read timed out.")
            node.receipts[tx_hash] = mock.Mock(blockNumber=1)
        return lookup(tx_hash)

    node.get_transaction = _lookup  # type: ignore[method-assign]

    settler = _settler(node).transact().settle()

    assert len(node.sends) == 2
    assert settler.tx_signed == node.sends[0]
    assert settler.tx_hash == node.sends[0]["hash"]


@pytest.mark.usefixtures("clock")
def test_final_refusal_is_raised() -> None:
    """A clear refusal raises at once, and the hash stays on the settler."""
    node = _Node([Web3RPCError("insufficient funds")], takes=False)
    settler = _settler(node)

    with pytest.raises(ChainInteractionError, match="insufficient funds"):
        settler.transact()

    assert len(node.sends) == 1
    assert settler.tx_hash == node.sends[0]["hash"]
    with pytest.raises(TxSettleError, match="before it is sent"):
        settler.settle()


@pytest.mark.usefixtures("clock")
def test_repricing_keeps_the_nonce() -> None:
    """A refused fee is raised for the same nonce, and each version is reported."""
    node = _Node([Web3RPCError("FeeTooLow")], takes=False)
    signed: List[Dict] = []

    def _on_signed(tx_signed: Dict) -> None:
        signed.append(tx_signed)
        node.nonce = 8  # What a rebuilt transaction would get

    _settler(node, on_signed=_on_signed).transact()

    first, second = node.sends
    assert (first["nonce"], second["nonce"]) == (7, 7)
    assert first["maxFeePerGas"] < second["maxFeePerGas"]
    assert signed == [first, second]


@pytest.mark.usefixtures("clock")
def test_earlier_version_that_landed_is_kept() -> None:
    """A repriced transaction is refused because its first version was mined meanwhile."""
    node = _Node([Web3RPCError("FeeTooLow"), Web3RPCError("nonce too low")], False)

    def _mine_first(_: Dict) -> None:
        if len(node.sends) == 1:
            node.receipts[node.sends[0]["hash"]] = mock.Mock(blockNumber=1)
            node.nonce += 1

    settler = _settler(node, on_signed=_mine_first).transact().settle()

    assert [sent["nonce"] for sent in node.sends] == [7, 7]
    assert settler.tx_signed == node.sends[0]
    assert settler.tx_hash == node.sends[0]["hash"]


@pytest.mark.usefixtures("clock")
def test_repeated_call_after_a_refusal_finds_the_first() -> None:
    """A refused transaction that landed after all is not sent a second time."""
    node = _Node([Web3RPCError("insufficient funds")], takes=False)
    settler = _settler(node)
    with pytest.raises(ChainInteractionError):
        settler.transact()
    node.receipts[node.sends[0]["hash"]] = mock.Mock(blockNumber=1)

    settler.transact().settle()

    assert len(node.sends) == 1
    assert settler.tx_hash == node.sends[0]["hash"]


@pytest.mark.usefixtures("clock")
def test_dry_run_after_a_refusal_only_builds() -> None:
    """A dry run neither looks up nor sends, although an earlier send landed."""
    node = _Node([Web3RPCError("insufficient funds")], takes=False)
    settler = _settler(node)
    with pytest.raises(ChainInteractionError):
        settler.transact()
    node.receipts[node.sends[0]["hash"]] = mock.Mock(blockNumber=1)

    settler.transact(dry_run=True)

    assert settler.tx_dict == {"nonce": 7, "value": 100}
    assert len(node.sends) == 1


def _unconfirmed(node: _Node, **kwargs: Any) -> TxSettler:
    """A settler that gave up waiting for its first transaction."""
    settler = _settler(node, **kwargs).transact()
    with pytest.raises(TxNotConfirmedError):
        settler.settle()
    return settler


@pytest.mark.usefixtures("clock")
def test_repeated_call_finds_an_unconfirmed_transaction_that_landed() -> None:
    """Nothing more is sent once the first transaction is known."""
    node = _Node([RequestsConnectionError("Connection aborted.")], takes=False)
    settler = _unconfirmed(node)
    node.receipts[node.sends[0]["hash"]] = mock.Mock(blockNumber=1)
    node.nonce = 8

    with mock.patch("autonomy.chain.tx.logger") as logger:
        settler.transact().settle()

    assert len(node.sends) == 1
    assert node.sends[0]["hash"] in logger.warning.call_args.args[0]


@pytest.mark.parametrize("answer", [RequestsConnectionError("aborted"), None])
@pytest.mark.usefixtures("clock")
def test_repeated_call_sends_an_unconfirmed_transaction_again(
    answer: Optional[Exception],
) -> None:
    """The same transaction goes out again, as another one could pay twice."""
    node = _Node([answer], takes=False)
    signed: List[Dict] = []
    settler = _settler(node, on_signed=signed.append).transact()
    node.receipts.clear()
    with pytest.raises(TxNotConfirmedError):
        settler.settle()
    node.nonce = 8

    settler.transact().settle()

    first, second = node.sends
    assert first == second
    assert signed == [first, second]
    assert settler.tx_hash == first["hash"]


@pytest.mark.usefixtures("clock")
def test_repeated_call_right_after_an_unclear_send() -> None:
    """The open transaction is not forgotten when nobody waited for it."""
    node = _Node([RequestsConnectionError("aborted")], takes=False)
    settler = _settler(node).transact()
    node.nonce = 8

    settler.transact()

    first, second = node.sends
    assert first == second


@pytest.mark.usefixtures("clock")
def test_repeated_call_after_a_refusal_builds_a_new_transaction() -> None:
    """A refused transaction that no node knows is replaced."""
    node = _Node([Web3RPCError("insufficient funds")], takes=False)
    settler = _settler(node)
    with pytest.raises(ChainInteractionError):
        settler.transact()
    node.nonce = 8

    settler.transact()

    assert [sent["nonce"] for sent in node.sends] == [7, 8]


@pytest.mark.usefixtures("clock")
def test_call_after_a_settled_unclear_send_builds_a_new_transaction() -> None:
    """Once its receipt is found, the first transaction is done with."""
    node = _Node([RequestsConnectionError("aborted")])
    settler = _settler(node).transact().settle()

    settler.transact()

    assert [sent["nonce"] for sent in node.sends] == [7, 8]


@pytest.mark.usefixtures("clock")
def test_repeated_call_replaces_a_transaction_whose_nonce_was_used() -> None:
    """Another transaction took the nonce, so the first can't land any more."""
    node = _Node(
        [RequestsConnectionError("aborted"), Web3RPCError("nonce too low")], False
    )
    settler = _unconfirmed(node)
    node.nonce = 8
    node.get_transaction = mock.Mock(side_effect=node.get_transaction)  # type: ignore[method-assign]

    settler.transact().settle()

    assert [sent["nonce"] for sent in node.sends] == [7, 7, 8]
    assert node.get_transaction.call_count == 2  # Before and after it is sent again
    assert settler.tx_hash == node.sends[2]["hash"]


@pytest.mark.usefixtures("clock")
def test_repeated_call_reprices_with_the_same_nonce() -> None:
    """A fee that became too low is raised for the transaction that is still open."""
    node = _Node([RequestsConnectionError("aborted"), Web3RPCError("FeeTooLow")], False)
    settler = _unconfirmed(node)
    node.nonce = 8

    settler.transact().settle()

    assert [sent["nonce"] for sent in node.sends] == [7, 7, 7]


@pytest.mark.usefixtures("clock")
def test_repeated_call_after_a_dry_run_keeps_the_nonce() -> None:
    """A dry run in between doesn't replace the transaction that is still open."""
    node = _Node([RequestsConnectionError("aborted"), Web3RPCError("FeeTooLow")], False)
    settler = _unconfirmed(node)
    node.nonce = 8

    settler.transact(dry_run=True)
    settler.transact()

    assert [sent["nonce"] for sent in node.sends] == [7, 7, 7]


@pytest.mark.usefixtures("clock")
def test_dry_run_keeps_an_accepted_transaction_open() -> None:
    """A dry run before the wait doesn't make the settler forget what it sent."""
    node = _Node([])
    settler = _settler(node).transact()
    node.receipts.clear()
    settler.transact(dry_run=True)
    with pytest.raises(TxNotConfirmedError):
        settler.settle()

    settler.transact()

    first, second = node.sends
    assert first == second


@pytest.mark.usefixtures("clock")
def test_repeated_call_after_an_interrupted_wait() -> None:
    """An accepted transaction stays open until its receipt is found."""
    node = _Node([])
    settler = _settler(node).transact()
    with mock.patch.object(
        node, "get_transaction_receipt", side_effect=KeyboardInterrupt
    ), pytest.raises(KeyboardInterrupt):
        settler.settle()

    settler.transact().settle()

    assert len(node.sends) == 1


@pytest.mark.usefixtures("clock")
def test_repeated_call_after_a_sync_timeout() -> None:
    """A mined transaction is not sent again, although the lagging node doesn't know it."""
    node = _Node([])
    node.block_number = 0
    settler = _settler(node).transact()
    with pytest.raises(ChainTimeoutError, match="0x.* is mined"):
        settler.settle()
    node.block_number = 1

    with mock.patch.object(node, "get_transaction", _unknown_transaction):
        settler.transact().settle()

    assert len(node.sends) == 1


@pytest.mark.parametrize("answer", ["FeeTooLow", "nonce too low"])
@pytest.mark.usefixtures("clock")
def test_earlier_version_that_is_mined_is_settled(answer: str) -> None:
    """The wait watches every version, so it finds the one that was mined."""
    node = _Node([Web3RPCError(answer)], takes=False)
    settler = _settler(node).transact()
    first, second = node.sends
    node.receipts = {first["hash"]: mock.Mock(blockNumber=1)}

    settler.settle()

    assert settler.tx_hash == first["hash"] != second["hash"]
    assert settler.tx_signed == first
    assert settler.tx_receipt is node.receipts[first["hash"]]


@pytest.mark.usefixtures("clock")
def test_open_version_is_kept_when_the_lookup_of_a_refused_one_fails() -> None:
    """The error names the version that had no clear answer."""
    node = _Node([Web3RPCError("FeeTooLow"), RequestsConnectionError("aborted")], False)
    settler = _unconfirmed(node)
    lookup = node.get_transaction

    def _lookup(tx_hash: str) -> Dict:
        if tx_hash == node.sends[0]["hash"]:
            raise ReadTimeout("Read timed out.")
        return lookup(tx_hash)

    node.get_transaction = _lookup  # type: ignore[method-assign]
    settler.transact()

    assert len(node.sends) == 2
    assert settler.tx_hash == node.sends[1]["hash"]


@pytest.mark.usefixtures("clock")
def test_accepted_second_send_drops_the_first_answer() -> None:
    """The error doesn't explain the wait with an answer that is out of date."""
    node = _Node([RequestsConnectionError("aborted")], takes=False)
    settler = _unconfirmed(node).transact()
    node.receipts.clear()

    with pytest.raises(TxNotConfirmedError) as exc_info:
        settler.settle()

    assert "no clear answer" not in str(exc_info.value)
    assert exc_info.value.__cause__ is None


@pytest.mark.usefixtures("clock")
def test_new_transaction_drops_the_old_receipt() -> None:
    """Events are never read from the receipt of an earlier transaction."""
    node = _Node([None, RequestsConnectionError("aborted")], takes=False)
    settler = _settler(node).transact().settle()
    assert settler.tx_receipt is not None

    settler.transact()

    assert settler.tx_hash == node.sends[1]["hash"]
    with pytest.raises(TxVerifyError, match="before the transaction is settled"):
        settler.get_events(contract=mock.Mock(), event_name="SomeEvent")


@pytest.mark.usefixtures("clock")
def test_on_signed_error_prevents_the_send() -> None:
    """Nothing is sent when the signed transaction could not be handed over."""
    node = _Node([])
    settler = _settler(node, on_signed=mock.Mock(side_effect=OSError("disk full")))

    with pytest.raises(OSError, match="disk full"):
        settler.transact()

    assert node.sends == []
    assert settler.tx_hash is not None
    with pytest.raises(TxSettleError, match="before it is sent"):
        settler.settle()


@pytest.mark.usefixtures("clock")
def test_failed_reads_do_not_end_the_wait() -> None:
    """The receipt is returned although reads failed before."""
    node = _Node([])
    settler = _settler(node).transact()
    node.read_errors = [ReadTimeout("Read timed out."), Web3RPCError("internal error")]

    settler.settle()

    assert settler.tx_receipt is node.receipts[node.sends[0]["hash"]]


def _settler_with_block_number_reads(reads: Any, **kwargs: Any) -> TxSettler:
    """A settler of a mined transaction, whose block number reads go as told."""
    eth = mock.Mock(get_transaction_receipt=lambda _: mock.Mock(blockNumber=1))
    type(eth).block_number = mock.PropertyMock(side_effect=reads)
    settler = _settler(_Node([]), **kwargs)
    settler.ledger_api = mock.Mock(api=mock.Mock(eth=eth))
    settler.tx_hash = "0x123"
    return settler


@pytest.mark.usefixtures("clock")
def test_failed_block_number_read_does_not_end_the_wait() -> None:
    """The sync check goes on after a failed read."""
    settler = _settler_with_block_number_reads([ReadTimeout(), 1])

    assert settler.settle().tx_receipt is not None


@pytest.mark.usefixtures("clock")
def test_sync_wait_ends_at_the_timeout() -> None:
    """A node that stays behind is given up on before the retries run out."""
    settler = _settler_with_block_number_reads(lambda: 0, timeout=2.0, retries=5)

    with pytest.raises(ChainTimeoutError, match="not synced .* after 2.0 seconds"):
        settler.settle()

    assert settler.tx_receipt is not None


@pytest.mark.usefixtures("clock")
def test_unreadable_block_number_is_the_cause() -> None:
    """A node that can't be read is not reported as lagging."""
    error = ReadTimeout("Read timed out.")
    settler = _settler_with_block_number_reads(error)

    with pytest.raises(ChainTimeoutError, match="Could not read") as exc_info:
        settler.settle()

    assert exc_info.value.__cause__ is error
    assert settler.tx_receipt is not None


@pytest.mark.usefixtures("clock")
def test_second_transact_builds_a_new_transaction() -> None:
    """A settler that is used twice sends two different transactions."""
    node = _Node([])
    settler = _settler(node)

    settler.transact()
    settler.transact()

    assert [sent["nonce"] for sent in node.sends] == [7, 8]


def test_programming_errors() -> None:
    """Test programming errors."""

    settler = TxSettler(
        ledger_api=mock.Mock(
            try_get_gas_pricing=lambda **kwargs: {
                "maxFeePerGas": 100,
                "maxPriorityFeePerGas": 100,
            },
            update_with_gas_estimate=lambda tx: tx,
            api=mock.Mock(
                eth=mock.Mock(
                    block_number=1,
                    get_transaction_receipt=mock.Mock(
                        return_value=mock.Mock(blockNumber=1)
                    ),
                ),
            ),
        ),
        crypto=mock.Mock(sign_transaction=_sign),
        chain_type=ChainType.LOCAL,
        tx_builder=lambda: {"from": "0x123", "to": "0x456", "value": 100},
    )

    settler.transact(dry_run=True)
    with pytest.raises(
        TxSettleError, match="Cannot settle the transaction before it is sent."
    ):
        settler.settle()

    settler.transact()
    with pytest.raises(
        TxVerifyError, match="Cannot get events before the transaction is settled."
    ):
        settler.verify_events(
            contract=mock.Mock(),
            event_name="SomeEvent",
            expected_event_arg_name="someName",
            expected_event_arg_value="someValue",
        )

    with pytest.raises(
        TxVerifyError, match="Cannot get events before the transaction is settled."
    ):
        settler.get_events(
            contract=mock.Mock(),
            event_name="SomeEvent",
        )

    settler.settle()
    mock_contract = mock.Mock(
        events=mock.Mock(
            SomeEvent=mock.Mock(
                return_value=mock.Mock(process_receipt=mock.Mock(return_value=()))
            ),
            SomeOtherEvent=None,
        )
    )
    with pytest.raises(
        TxVerifyError, match="Contract has no event with name 'SomeOtherEvent'"
    ):
        settler.get_events(
            contract=mock_contract,
            event_name="SomeOtherEvent",
        )

    settler.get_events(
        contract=mock_contract,
        event_name="SomeEvent",
    )

    with pytest.raises(TxVerifyError, match="Could not find event"):
        settler.verify_events(
            contract=mock_contract,
            event_name="SomeEvent",
            expected_event_arg_name="someName",
            expected_event_arg_value="someValue",
        )

    mock_contract.events.SomeEvent.return_value.process_receipt.return_value = (
        {"args": {"someName": "someValue"}},
    )
    settler.verify_events(
        contract=mock_contract,
        event_name="SomeEvent",
        expected_event_arg_name="someName",
        expected_event_arg_value="someValue",
    )


class TestTxSetterOnChain(BaseChainInteractionTest):
    """Test TxSettler on chain."""

    def test_bad_tx(self) -> None:
        """Test bad tx."""
        settler = TxSettler(
            ledger_api=self.ledger_api,
            crypto=self.crypto,
            chain_type=self.chain_type,
            tx_builder=lambda: {
                "nonce": self.ledger_api.api.eth.get_transaction_count(
                    self.crypto.address
                ),
                "from": self.crypto.address,
                "to": self.crypto.address,
                "value": 10000 * 10**18 + 1,  # more than balance
                "gas": 21000,
                "gasPrice": self.ledger_api.api.eth.gas_price,
            },
        )

        with pytest.raises(
            ChainInteractionError, match="Sender doesn't have enough funds to send tx."
        ):
            settler.transact()

    def test_same_tx_sent_twice(self) -> None:
        """Test a second tx should raise error when a programmer forgets to bump the nonce."""
        values = iter((10**18, 10**18 + 1))
        constant_nonce = self.ledger_api.api.eth.get_transaction_count(
            self.crypto.address
        )
        settler = TxSettler(
            ledger_api=self.ledger_api,
            crypto=self.crypto,
            chain_type=self.chain_type,
            tx_builder=lambda: {
                "nonce": constant_nonce,
                "from": self.crypto.address,
                "to": self.crypto.address,
                "value": next(values),
                "gas": 21000,
                "gasPrice": self.ledger_api.api.eth.gas_price,
            },
            retries=1,
            sleep=0.1,
        )

        settler.transact()

        # try settling twice
        settler.settle()
        settler.settle()

        with pytest.raises(
            ChainTimeoutError,
            match=f"Failed to send transaction after {settler.retries} retries",
        ):
            settler.transact()

    @mock.patch("autonomy.chain.tx.logger")
    def test_different_tx_sent_twice(self, mock_logger: mock.Mock) -> None:
        """Test different tx sent twice."""

        state = {"first_nonce": None, "second_nonce": None}

        def _build_tx() -> dict:
            if state["first_nonce"] is None:
                state["first_nonce"] = self.ledger_api.api.eth.get_transaction_count(
                    self.crypto.address
                )
            else:
                state["second_nonce"] = self.ledger_api.api.eth.get_transaction_count(
                    self.crypto.address
                )
            return {
                "nonce": state["second_nonce"] or state["first_nonce"],
                "from": self.crypto.address,
                "to": self.crypto.address,
                "value": 10**18,
                "chainId": self.ledger_api._chain_id,
            }

        settler = TxSettler(
            ledger_api=self.ledger_api,
            crypto=self.crypto,
            chain_type=self.chain_type,
            tx_builder=_build_tx,
        )

        settler.transact()
        settler.transact()  # should not raise
        mock_logger.warning.assert_not_called()
        assert state["second_nonce"] == state["first_nonce"] + 1  # type: ignore[operator]

    @mock.patch("autonomy.chain.tx.logger")
    def test_underpriced_tx_to_get_repriced(self, mock_logger: mock.Mock) -> None:
        """Test underpriced tx to get repriced."""
        original_try_get_gas_pricing = self.ledger_api.try_get_gas_pricing
        original_update_with_gas_estimate = self.ledger_api.update_with_gas_estimate
        state = {
            "try_get_gas_pricing_call_count": 0,
            "try_update_with_gas_estimate_call_count": 0,
            "first_call": True,
        }

        def _get_try_get_gas_pricing_mock() -> Callable:
            def _mock_try_get_gas_pricing(**kwargs: Any) -> dict:
                state["try_get_gas_pricing_call_count"] += 1
                kwargs["gas_price_strategy"] = GAS_STATION
                gas_pricing = original_try_get_gas_pricing(**kwargs)
                if state["first_call"]:
                    gas_pricing["gasPrice"] = (
                        1  # very low gas price to trigger repricing
                    )
                    state["first_call"] = False

                return gas_pricing

            return _mock_try_get_gas_pricing

        def _update_with_gas_estimate_mock(tx: dict) -> dict:
            state["try_update_with_gas_estimate_call_count"] += 1
            return original_update_with_gas_estimate(tx)

        settler = TxSettler(
            ledger_api=self.ledger_api,
            crypto=self.crypto,
            chain_type=self.chain_type,
            tx_builder=lambda: {
                "nonce": self.ledger_api.api.eth.get_transaction_count(
                    self.crypto.address
                ),
                "from": self.crypto.address,
                "to": self.crypto.address,
                "value": 10**18,
            },
        )
        settler.ledger_api.try_get_gas_pricing = _get_try_get_gas_pricing_mock()
        settler.ledger_api.update_with_gas_estimate = _update_with_gas_estimate_mock

        settler.transact()

        # Verify the method was called once with expected arguments
        assert (
            "Transaction gasPrice (1) is too low for the next block"
            in mock_logger.warning.call_args[0][0]
        )
        assert state["try_update_with_gas_estimate_call_count"] == 2
        assert state["try_get_gas_pricing_call_count"] == 2
        assert settler.tx_hash is not None

        settler.settle()
        assert settler.tx_receipt is not None


class TestGasMultipliers:
    """Test TxSettler gas multipliers functionality."""

    def test_default_gas_multipliers(self) -> None:
        """Test default gas multipliers are set correctly."""
        settler = TxSettler(
            ledger_api=mock.Mock(),
            crypto=mock.Mock(),
            chain_type=ChainType.LOCAL,
            tx_builder=lambda: {},
        )
        assert settler.gas_price_multiplier == 1.0
        assert settler.gas_estimate_multiplier == 1.0

    def test_custom_gas_price_multiplier(self) -> None:
        """Test custom gas price multiplier initialization."""
        settler = TxSettler(
            ledger_api=mock.Mock(),
            crypto=mock.Mock(),
            chain_type=ChainType.LOCAL,
            tx_builder=lambda: {},
            gas_price_multiplier=1.5,
        )
        assert settler.gas_price_multiplier == 1.5
        assert settler.gas_estimate_multiplier == 1.0

    def test_custom_gas_estimate_multiplier(self) -> None:
        """Test custom gas estimate multiplier initialization."""
        settler = TxSettler(
            ledger_api=mock.Mock(),
            crypto=mock.Mock(),
            chain_type=ChainType.LOCAL,
            tx_builder=lambda: {},
            gas_estimate_multiplier=1.5,
        )
        assert settler.gas_price_multiplier == 1.0
        assert settler.gas_estimate_multiplier == 1.5

    def test_custom_both_multipliers(self) -> None:
        """Test custom both gas multipliers initialization."""
        settler = TxSettler(
            ledger_api=mock.Mock(),
            crypto=mock.Mock(),
            chain_type=ChainType.LOCAL,
            tx_builder=lambda: {},
            gas_price_multiplier=1.2,
            gas_estimate_multiplier=1.3,
        )
        assert settler.gas_price_multiplier == 1.2
        assert settler.gas_estimate_multiplier == 1.3

    def test_gas_price_multiplier_validation_negative(self) -> None:
        """Test gas price multiplier must be positive (negative value)."""
        with pytest.raises(
            ValueError, match="gas_price_multiplier=.* must be positive"
        ):
            TxSettler(
                ledger_api=mock.Mock(),
                crypto=mock.Mock(),
                chain_type=ChainType.LOCAL,
                tx_builder=lambda: {},
                gas_price_multiplier=-0.5,
            )

    def test_gas_estimate_multiplier_validation_negative(self) -> None:
        """Test gas estimate multiplier must be positive (negative value)."""
        with pytest.raises(
            ValueError, match="gas_estimate_multiplier=.* must be positive"
        ):
            TxSettler(
                ledger_api=mock.Mock(),
                crypto=mock.Mock(),
                chain_type=ChainType.LOCAL,
                tx_builder=lambda: {},
                gas_estimate_multiplier=-0.5,
            )

    @mock.patch("autonomy.chain.tx.logger")
    def test_gas_price_multiplier_warning_unusually_high(
        self, mock_logger: mock.Mock
    ) -> None:
        """Test warning when gas price multiplier is unusually high."""
        TxSettler(
            ledger_api=mock.Mock(),
            crypto=mock.Mock(),
            chain_type=ChainType.LOCAL,
            tx_builder=lambda: {},
            gas_price_multiplier=1.6,
        )
        mock_logger.warning.assert_called_once()
        assert "gas_price_multiplier=" in mock_logger.warning.call_args[0][0]
        assert "unusually high" in mock_logger.warning.call_args[0][0]

    @mock.patch("autonomy.chain.tx.logger")
    def test_gas_estimate_multiplier_warning_unusually_high(
        self, mock_logger: mock.Mock
    ) -> None:
        """Test warning when gas estimate multiplier is unusually high."""
        TxSettler(
            ledger_api=mock.Mock(),
            crypto=mock.Mock(),
            chain_type=ChainType.LOCAL,
            tx_builder=lambda: {},
            gas_estimate_multiplier=1.6,
        )
        mock_logger.warning.assert_called_once()
        assert "gas_estimate_multiplier=" in mock_logger.warning.call_args[0][0]
        assert "unusually high" in mock_logger.warning.call_args[0][0]

    def test_gas_multipliers_applied_eip1559_on_initial_transact(self) -> None:
        """Test gas multipliers are applied to EIP-1559 prices on initial transact."""
        settler = TxSettler(
            ledger_api=mock.Mock(
                try_get_gas_pricing=lambda **kwargs: {
                    "maxFeePerGas": 100,
                    "maxPriorityFeePerGas": 50,
                },
                update_with_gas_estimate=lambda tx: {**tx, "gas": 21000},
                send_signed_transaction=mock.Mock(return_value="0x123"),
                api=mock.Mock(
                    eth=mock.Mock(
                        block_number=1,
                        get_transaction_receipt=mock.Mock(
                            return_value=mock.Mock(blockNumber=1)
                        ),
                    )
                ),
            ),
            crypto=mock.Mock(sign_transaction=_sign),
            chain_type=ChainType.LOCAL,
            tx_builder=lambda: {"from": "0x123"},
            gas_price_multiplier=1.5,
            gas_estimate_multiplier=1.2,
        )
        settler.transact()

        # Verify multipliers were applied
        assert settler.tx_dict is not None
        assert settler.tx_dict["maxFeePerGas"] == 150  # 100 * 1.5
        assert settler.tx_dict["maxPriorityFeePerGas"] == 75  # 50 * 1.5
        assert settler.tx_dict["gas"] == 25200  # ceil(21000 * 1.2)

    def test_gas_multipliers_applied_legacy_on_initial_transact(self) -> None:
        """Test gas multipliers are applied to legacy gasPrice on initial transact."""
        settler = TxSettler(
            ledger_api=mock.Mock(
                try_get_gas_pricing=lambda **kwargs: {"gasPrice": 100},
                update_with_gas_estimate=lambda tx: {**tx, "gas": 21000},
                send_signed_transaction=mock.Mock(return_value="0x123"),
                api=mock.Mock(
                    eth=mock.Mock(
                        block_number=1,
                        get_transaction_receipt=mock.Mock(
                            return_value=mock.Mock(blockNumber=1)
                        ),
                    )
                ),
            ),
            crypto=mock.Mock(sign_transaction=_sign),
            chain_type=ChainType.LOCAL,
            tx_builder=lambda: {"from": "0x123"},
            gas_price_multiplier=2.0,
            gas_estimate_multiplier=1.5,
        )
        settler.transact()

        assert settler.tx_dict is not None
        assert settler.tx_dict["gasPrice"] == 200  # 100 * 2.0
        assert settler.tx_dict["gas"] == 31500  # ceil(21000 * 1.5)

    def test_gas_multipliers_applied_on_reprice(self) -> None:
        """Test gas price multiplier is applied when repricing transaction."""
        call_count = {"reprice": 0, "estimate": 0}

        def mock_try_get_gas_pricing(**kwargs: Any) -> Dict[str, int]:
            call_count["reprice"] += 1
            if call_count["reprice"] == 1:
                # Initial pricing
                return {"maxFeePerGas": 100, "maxPriorityFeePerGas": 50}
            else:
                # Repricing with bump
                return {"maxFeePerGas": 150, "maxPriorityFeePerGas": 75}

        def mock_update_with_gas_estimate(tx: Dict[str, Any]) -> Dict[str, Any]:
            call_count["estimate"] += 1
            return {**tx, "gas": 21000}

        def mock_send_signed_transaction(**kwargs: Any) -> str:
            if call_count["estimate"] == 1:
                raise ValueError("gas too low")
            return "0x123"

        settler = TxSettler(
            ledger_api=mock.Mock(
                try_get_gas_pricing=mock_try_get_gas_pricing,
                update_with_gas_estimate=mock_update_with_gas_estimate,
                send_signed_transaction=mock_send_signed_transaction,
                api=_eth(),
            ),
            crypto=mock.Mock(sign_transaction=_sign),
            chain_type=ChainType.LOCAL,
            tx_builder=lambda: {"from": "0x123"},
            gas_price_multiplier=1.5,
            gas_estimate_multiplier=1.2,
        )
        settler.transact()

        # After reprice with multiplier, prices should be bumped and multiplied
        # Initial reprice: 150 * 1.5 = 225, 75 * 1.5 = 112.5
        # Then _update_gas_and_price is called again: same calculation since mock returns same bump
        assert settler.tx_dict is not None
        assert settler.tx_dict["maxFeePerGas"] == 225  # 150 * 1.5
        assert (
            settler.tx_dict["maxPriorityFeePerGas"] == 112
        )  # 75 * 1.5 (int truncates)
        assert settler.tx_dict["gas"] == 25200  # ceil(21000 * 1.2)

    def test_gas_estimate_alone_multiplier(self) -> None:
        """Test only gas estimate multiplier is applied without price multiplier."""
        settler = TxSettler(
            ledger_api=mock.Mock(
                try_get_gas_pricing=lambda **kwargs: {
                    "maxFeePerGas": 100,
                    "maxPriorityFeePerGas": 50,
                },
                update_with_gas_estimate=lambda tx: {**tx, "gas": 21000},
                send_signed_transaction=mock.Mock(return_value="0x123"),
                api=mock.Mock(
                    eth=mock.Mock(
                        block_number=1,
                        get_transaction_receipt=mock.Mock(
                            return_value=mock.Mock(blockNumber=1)
                        ),
                    )
                ),
            ),
            crypto=mock.Mock(sign_transaction=_sign),
            chain_type=ChainType.LOCAL,
            tx_builder=lambda: {"from": "0x123"},
            gas_estimate_multiplier=2.0,
        )
        settler.transact()

        # Price should not be multiplied (using default 1.0)
        assert settler.tx_dict is not None
        assert settler.tx_dict["maxFeePerGas"] == 100
        assert settler.tx_dict["maxPriorityFeePerGas"] == 50
        # Gas estimate should be multiplied
        assert settler.tx_dict["gas"] == 42000  # ceil(21000 * 2.0)

    def test_gas_price_alone_multiplier(self) -> None:
        """Test only gas price multiplier is applied without estimate multiplier."""
        settler = TxSettler(
            ledger_api=mock.Mock(
                try_get_gas_pricing=lambda **kwargs: {
                    "maxFeePerGas": 100,
                    "maxPriorityFeePerGas": 50,
                },
                update_with_gas_estimate=lambda tx: {**tx, "gas": 21000},
                send_signed_transaction=mock.Mock(return_value="0x123"),
                api=mock.Mock(
                    eth=mock.Mock(
                        block_number=1,
                        get_transaction_receipt=mock.Mock(
                            return_value=mock.Mock(blockNumber=1)
                        ),
                    )
                ),
            ),
            crypto=mock.Mock(sign_transaction=_sign),
            chain_type=ChainType.LOCAL,
            tx_builder=lambda: {"from": "0x123"},
            gas_price_multiplier=2.0,
        )
        settler.transact()

        # Price should be multiplied
        assert settler.tx_dict is not None
        assert settler.tx_dict["maxFeePerGas"] == 200  # 100 * 2.0
        assert settler.tx_dict["maxPriorityFeePerGas"] == 100  # 50 * 2.0
        # Gas estimate should not be multiplied (using default 1.0)
        assert settler.tx_dict["gas"] == 21000
