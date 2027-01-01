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

"""Tx settlement helper."""

import math
import re
import time
from datetime import datetime
from http import HTTPStatus
from typing import Any, Callable, Dict, Optional, TYPE_CHECKING, Tuple, cast

from aea.crypto.base import Crypto, LedgerApi
from aea.helpers.logging import setup_logger

from autonomy.chain.config import ChainType
from autonomy.chain.exceptions import (
    ChainInteractionError,
    ChainTimeoutError,
    RPCError,
    TxBuildError,
    TxNotConfirmedError,
    TxSettleError,
    TxVerifyError,
    get_requests_connection_error,
    get_transaction_not_found_error,
)

if TYPE_CHECKING:
    from web3.contract import Contract
    from web3.types import EventData, TxReceipt


logger = setup_logger(name="autonomy.tx")
DEFAULT_ON_CHAIN_INTERACT_TIMEOUT = 60.0
DEFAULT_ON_CHAIN_INTERACT_RETRIES = 5
DEFAULT_ON_CHAIN_INTERACT_SLEEP = 3.0
DEFAULT_GAS_PRICE_MULTIPLIER = 1.0
DEFAULT_GAS_ESTIMATE_MULTIPLIER = 1.0
DEFAULT_MISSING_EVENT_EXCEPTION = Exception(
    "Could not verify transaction. Event not found."
)

ERRORS_TO_REPRICE = {
    "feetoolow",
    "is too low for the next block",
    "replacementnotallowed",
    "gas too low",
}

ERRORS_TO_RETRY = ERRORS_TO_REPRICE | {
    "wrong transaction nonce",
    "nonce too low",
    "got empty transaction",
    "oldnonce",
    "replacement transaction underpriced",
    "is contract deployed correctly and chain synced?",
    "request beyond head block",
}

# Compared without case, spaces and punctuation, which differ per node
REFUSALS = ERRORS_TO_RETRY | {
    "insufficient funds",
    "insufficient balance",
    "insufficient maxfeepergas",
    "enough funds",
    "exceeds account balance",
    "intrinsic gas",
    "gas limit",
    "exceeds the configured cap",
    "underpriced",
    "less than block base fee",
    "higher than max fee per gas",
    "nonce too high",
    "nonce gap",
    "minimum gas price",
    "invalid sender",
    "not an eoa",
    "sender is contract",
    "invalid signature",
    "invalid chain id",
    "invalid transaction",
    "rejected by chain policy",
    "transaction type not supported",
    "not supported tx type",
    "only replay-protected",
    "oversized data",
    "max tx size exceeded",
    "int256 overflow",
    "initcode size exceeded",
    "execution reverted",
    "txpool is full",
    "rate limit",
    "too many requests",
}

ALREADY_KNOWN = re.compile(
    "alreadyknown|alreadyexists|alreadyimported|(?<!un)knowntransaction"
)


def should_retry(error: str) -> bool:
    """Check an error message to check if we should raise an error or retry the tx"""
    error = error.lower()
    for _error in ERRORS_TO_RETRY:
        if _error in error:
            return True
    return False


def should_reprice(error: str) -> bool:
    """Check an error message to check if we should reprice the transaction"""
    error = error.lower()
    for _error in ERRORS_TO_REPRICE:
        if _error in error:
            return True
    return False


def _normalize(error: str) -> str:
    """Keep only the letters and digits of an error message, in lower case"""
    return "".join(char for char in error.lower() if char.isalnum())


def already_known(error: str) -> bool:
    """Check if the transaction is already sent"""
    return ALREADY_KNOWN.search(_normalize(error)) is not None


def is_refusal(error: Exception) -> bool:
    """Check if the node answered a send with a clear no; any other error leaves it open"""
    if should_retry(str(error)):
        return True
    status = getattr(getattr(error, "response", None), "status_code", None)
    if isinstance(status, int):
        return 400 <= status < 500 and status != HTTPStatus.REQUEST_TIMEOUT
    message = _normalize(str(error))
    return any(_normalize(_refusal) in message for _refusal in REFUSALS)


class TxSettler:  # pylint: disable=too-many-instance-attributes
    """Tx settlement helper"""

    tx_dict: Optional[Dict] = None
    tx_hash: Optional[str] = None
    tx_signed: Optional[Dict] = None
    tx_receipt: Optional["TxReceipt"] = None

    def __init__(
        self,
        ledger_api: LedgerApi,
        crypto: Crypto,
        chain_type: ChainType,
        tx_builder: Callable[[], Dict],
        timeout: Optional[float] = None,
        retries: Optional[int] = None,
        sleep: Optional[float] = None,
        gas_price_multiplier: Optional[float] = None,
        gas_estimate_multiplier: Optional[float] = None,
        on_signed: Optional[Callable[[Dict], None]] = None,
    ) -> None:
        """Initialize object."""
        self.chain_type = chain_type
        self.ledger_api = ledger_api
        self.crypto = crypto
        self.tx_builder = tx_builder
        self.on_signed = on_signed
        self.timeout = timeout or DEFAULT_ON_CHAIN_INTERACT_TIMEOUT
        self.retries = retries or DEFAULT_ON_CHAIN_INTERACT_RETRIES
        self.sleep = sleep or DEFAULT_ON_CHAIN_INTERACT_SLEEP
        # Every version sent since the last settled one: hash to (tx_dict, tx_signed)
        self._sent: Dict[str, Tuple[Dict, Dict]] = {}
        # The node took the last one, and nobody has waited for it yet
        self._accepted = False
        # Hash of the last signed transaction while it is not sent, or refused
        self._unsent_hash: Optional[str] = None
        self._send_error: Optional[Exception] = None

        if gas_price_multiplier is not None:
            if gas_price_multiplier > 1.5:
                logger.warning(f"{gas_price_multiplier=} is unusually high.")
            if gas_price_multiplier <= 0:
                raise ValueError(f"{gas_price_multiplier=} must be positive.")

        if gas_estimate_multiplier is not None:
            if gas_estimate_multiplier > 1.5:
                logger.warning(f"{gas_estimate_multiplier=} is unusually high.")
            if gas_estimate_multiplier <= 0:
                raise ValueError(f"{gas_estimate_multiplier=} must be positive.")

        self.gas_price_multiplier = gas_price_multiplier or DEFAULT_GAS_PRICE_MULTIPLIER
        self.gas_estimate_multiplier = (
            gas_estimate_multiplier or DEFAULT_GAS_ESTIMATE_MULTIPLIER
        )

    def _get_preferred_gas_price_strategy(self, tx_dict: dict) -> str | None:
        """Get the preferred gas price strategy based on tx_dict fields."""
        if "maxFeePerGas" in tx_dict and "maxPriorityFeePerGas" in tx_dict:
            return "eip1559"

        if "gasPrice" in tx_dict:
            return "gas_station"

        return None

    def _apply_gas_multipliers(self, tx_dict: Dict) -> Dict:
        """Apply gas price and estimate multipliers separately."""
        # Apply gas price multiplier to EIP-1559 prices
        if "maxFeePerGas" in tx_dict:
            tx_dict["maxFeePerGas"] = int(
                tx_dict["maxFeePerGas"] * self.gas_price_multiplier
            )
        if "maxPriorityFeePerGas" in tx_dict:
            tx_dict["maxPriorityFeePerGas"] = int(
                tx_dict["maxPriorityFeePerGas"] * self.gas_price_multiplier
            )
        # Apply gas price multiplier to legacy gas price
        if "gasPrice" in tx_dict:
            tx_dict["gasPrice"] = int(tx_dict["gasPrice"] * self.gas_price_multiplier)

        # Apply gas estimate multiplier
        gas_estimated = int(tx_dict.get("gas", 0))
        tx_dict["gas"] = math.ceil(gas_estimated * self.gas_estimate_multiplier)

        return tx_dict

    def _update_gas_and_price(self, tx_dict: Dict) -> Dict:
        """Update gas price and estimate, then apply multipliers."""
        # Get gas price
        gas_price = self.ledger_api.try_get_gas_pricing(
            gas_price_strategy=self._get_preferred_gas_price_strategy(tx_dict),
        )
        if gas_price is not None:
            tx_dict.update(gas_price)

        # Get gas estimate
        tx_dict = self.ledger_api.update_with_gas_estimate(
            {**tx_dict, "gas": tx_dict.get("gas", 0)}
        )

        # Apply both gas price and estimate multipliers
        return self._apply_gas_multipliers(tx_dict)

    def _sign(self) -> None:
        """Price and sign the transaction, and keep it with its hash."""
        self.tx_dict = self._update_gas_and_price(cast(Dict, self.tx_dict))
        self.tx_signed = cast(
            Dict, self.crypto.sign_transaction(transaction=self.tx_dict)
        )
        self.tx_hash = self._unsent_hash = cast(str, self.tx_signed["hash"])
        self.tx_receipt = None

    def _switch_to(self, tx_hash: str) -> None:
        """Make a sent version the current transaction."""
        if tx_hash in self._sent:
            self.tx_dict, self.tx_signed = self._sent[tx_hash]
        self.tx_hash = tx_hash
        self._unsent_hash = None

    def _keep_known_version(self) -> bool:
        """Go back to a sent version that the node knows, or whose lookup fails."""
        if self.tx_receipt is not None:  # Mined, which a node that lags may not know
            return True
        unread: Optional[str] = None
        for tx_hash in reversed(self._sent):
            try:
                if self.ledger_api.api.eth.get_transaction(tx_hash) is not None:
                    self._switch_to(tx_hash)
                    return True
            except get_transaction_not_found_error():
                continue
            except Exception as e:  # pylint: disable=broad-except
                logger.warning(f"Could not look up transaction {tx_hash}: {e}")
                unread = unread or tx_hash

        if unread is None:
            return False
        if self.tx_hash == self._unsent_hash:  # Otherwise the current one is still open
            self._switch_to(unread)
        return True

    def _prepare_retry(self, error: Exception) -> None:
        """Get ready for another attempt, or raise if the error is final."""
        message = str(error)
        if not should_retry(message):
            raise ChainInteractionError(message) from error

        if self.tx_hash in self._sent:
            logger.warning(f"Transaction {self.tx_hash} was not accepted.")
        if should_reprice(message):
            logger.warning(f"Low gas error: {error}; Repricing the transaction...")
        else:
            self.tx_dict = None
            logger.error(
                f"Unexpected error occured when interacting with chain: {error}; "
                f"will retry in {self.sleep}..."
            )
        time.sleep(self.sleep)

    def transact(self, dry_run: bool = False) -> "TxSettler":
        """Send the transaction; after an error, call again on this settler, which looks up the earlier attempts first."""
        send_again = False
        if not dry_run and self._accepted:
            self._sent = {}
            self._accepted = False
        if not dry_run and self._sent:
            if self._keep_known_version():
                logger.warning(
                    f"Transaction {self.tx_hash} may be sent already; not sending again."
                )
                return self
            # It may still land unless it was refused, and the same one can't land twice
            send_again = self.tx_hash != self._unsent_hash
        if send_again:
            self._switch_to(cast(str, self.tx_hash))  # A dry run replaces tx_dict
        elif self.tx_hash is not None:  # Left over from an earlier call
            self.tx_dict = None

        retries = 0
        deadline = datetime.now().timestamp() + self.timeout
        last_error: Optional[Exception] = None
        while retries < self.retries and deadline >= datetime.now().timestamp():
            retries += 1
            if not send_again:
                try:
                    self.tx_dict = self.tx_dict or self.tx_builder()
                    if self.tx_dict is None:
                        raise TxBuildError("Got empty transaction")

                    if dry_run:  # Return with only the transaction dict on dry-run
                        return self

                    self._sign()
                except get_requests_connection_error() as e:
                    raise RPCError("Cannot connect to the given RPC") from e
                except Exception as e:  # pylint: disable=broad-except
                    last_error = e
                    self._prepare_retry(e)
                    continue
            send_again = False

            tx_signed = cast(Dict, self.tx_signed)
            if self.on_signed is not None:
                self.on_signed(tx_signed)

            self._sent[tx_signed["hash"]] = (cast(Dict, self.tx_dict), tx_signed)
            self._unsent_hash = None
            self._send_error = None
            try:
                self.ledger_api.send_signed_transaction(
                    tx_signed=tx_signed,
                    raise_on_try=True,
                )
                self._accepted = True
                return self
            except Exception as e:  # pylint: disable=broad-except
                self._send_error = last_error = e
                may_be_sent = already_known(str(e)) or not is_refusal(e)
                if not may_be_sent:
                    self._unsent_hash = self.tx_hash
                    # An earlier endpoint or version may still have got through
                    may_be_sent = self._keep_known_version()
                if may_be_sent:
                    logger.warning(
                        f"Transaction {self.tx_hash} may be sent already: {e}"
                    )
                    return self
                self._prepare_retry(e)

        message = f"Failed to send transaction after {self.retries} retries"
        if last_error is not None:
            message = f"{message}: {last_error}"
        raise ChainTimeoutError(message) from last_error

    def _describe_wait(self, read_error: Optional[Exception]) -> str:
        """Say why the transaction isn't confirmed, and what its send was answered."""
        message = (
            f"Transaction {self.tx_hash} is not confirmed after {self.timeout} seconds."
        )
        if read_error is not None:
            message = (
                f"Could not read the receipt of transaction {self.tx_hash} "
                f"after {self.timeout} seconds: {read_error}."
            )
        if self._send_error is None:
            return message

        answer = "Its send had no clear answer"
        if already_known(str(self._send_error)):
            answer = "The node answered that it already has it"
        elif is_refusal(self._send_error):
            answer = "A node refused it, but it may have been sent before"
        return f"{message} {answer}: {self._send_error}"

    def _wait_for_receipt(self) -> "TxReceipt":
        """Poll until the timeout for the receipt of any version that was sent."""
        current = cast(str, self.tx_hash)
        versions = [current]
        if current in self._sent:
            versions += [tx_hash for tx_hash in self._sent if tx_hash != current]
        deadline = datetime.now().timestamp() + self.timeout
        while True:
            last_error: Optional[Exception] = None
            for tx_hash in versions:
                try:
                    receipt = self.ledger_api.api.eth.get_transaction_receipt(tx_hash)
                    if receipt is not None:
                        self._switch_to(tx_hash)
                        return receipt
                except get_transaction_not_found_error():
                    pass
                except Exception as e:  # pylint: disable=broad-except
                    last_error = e
                    logger.warning(f"Could not read the receipt of {tx_hash}: {e}")

            if datetime.now().timestamp() >= deadline:
                raise TxNotConfirmedError(
                    self._describe_wait(last_error), tx_hash=current
                ) from (last_error or self._send_error)
            time.sleep(self.sleep)

    def _wait_for_sync(self, block_number: int) -> None:
        """Wait until the node has reached a block."""
        deadline = datetime.now().timestamp() + self.timeout
        retries = 0
        while True:
            last_error: Optional[Exception] = None
            problem = f"RPC node not synced with block {block_number}"
            try:
                if self.ledger_api.api.eth.block_number >= block_number:
                    return
            except Exception as e:  # pylint: disable=broad-except
                last_error = e
                logger.warning(f"Could not read the block number: {e}")
                problem = f"Could not read the block number to sync with {block_number}"

            logger.warning(
                f"RPC state not synced with block {block_number}. "
                f"Retrying in {self.sleep} seconds..."
            )
            time.sleep(self.sleep)
            retries += 1
            if retries > self.retries:
                raise ChainTimeoutError(
                    f"{problem} after {self.retries} retries. "
                    f"Transaction {self.tx_hash} is mined."
                ) from last_error
            if datetime.now().timestamp() >= deadline:
                raise ChainTimeoutError(
                    f"{problem} after {self.timeout} seconds. "
                    f"Transaction {self.tx_hash} is mined."
                ) from last_error

    def settle(self) -> "TxSettler":
        """Wait for the tx to be mined."""
        if self.tx_hash is None or self.tx_hash == self._unsent_hash:
            raise TxSettleError("Cannot settle the transaction before it is sent.")

        self._accepted = False
        self.tx_receipt = self._wait_for_receipt()
        self._wait_for_sync(self.tx_receipt.blockNumber)
        self._sent = {}
        return self

    def get_events(
        self,
        contract: "Contract",
        event_name: str,
    ) -> tuple["EventData", ...]:
        """Get events from the tx receipt."""
        if self.tx_receipt is None:
            raise TxVerifyError("Cannot get events before the transaction is settled.")

        Event = getattr(contract.events, event_name, None)
        if Event is None:
            raise TxVerifyError(f"Contract has no event with name '{event_name}'")

        return cast(tuple["EventData", ...], Event().process_receipt(self.tx_receipt))

    def verify_events(
        self,
        contract: "Contract",
        event_name: str,
        expected_event_arg_name: str,
        expected_event_arg_value: Any,
    ) -> "TxSettler":
        """Verify that an event is in the tx receipt."""
        events = self.get_events(contract, event_name)

        for event in events:
            if (
                event.get("args", {}).get(expected_event_arg_name, None)
                == expected_event_arg_value
            ):
                return self

        raise TxVerifyError(
            f"Could not find event '{event_name}' with argument '{expected_event_arg_name}: "
            f"{expected_event_arg_value}' in the tx with hash {self.tx_hash}"
        )
