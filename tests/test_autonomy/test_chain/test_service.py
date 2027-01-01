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

"""Test service helpers."""

from unittest import mock

import pytest
from aea_test_autonomy.fixture_helpers import registries_scope_class  # noqa: F401

from autonomy.chain.config import ChainType
from autonomy.chain.constants import SERVICE_MANAGER_CONTRACT
from autonomy.chain.exceptions import (
    ChainInteractionError,
    ChainTimeoutError,
    ServiceRegistrationFailed,
    TxNotConfirmedError,
    TxVerifyError,
)
from autonomy.chain.service import ServiceManager, get_reuse_multisig_payload

from tests.test_autonomy.test_chain.base import (
    AGENT_ID,
    BaseChainInteractionTest,
    COST_OF_BOND_FOR_AGENT,
    DUMMY_SERVICE,
    NUMBER_OF_SLOTS_PER_AGENT,
    THRESHOLD,
)


@pytest.mark.parametrize(
    "error, raised",
    [
        (TxNotConfirmedError("not confirmed", tx_hash="0x123"), TxNotConfirmedError),
        (ChainTimeoutError("not synced"), ChainTimeoutError),
        (TxVerifyError("no event"), ServiceRegistrationFailed),
    ],
)
def test_unconfirmed_activation_is_told_apart(
    error: ChainInteractionError, raised: type
) -> None:
    """A transaction that may still land, or is mined, is not reported as a failed activation."""
    manager = ServiceManager(mock.Mock(), mock.Mock(), ChainType.LOCAL)

    with mock.patch("autonomy.chain.service.ContractConfigs"), mock.patch(
        "autonomy.chain.service.TxSettler"
    ) as settler:
        settler.return_value.transact.return_value.settle.side_effect = error
        with pytest.raises(raised) as exc_info:
            manager._transact(
                method=mock.Mock(),
                kwargs={},
                build_tx_ctr_public_id=SERVICE_MANAGER_CONTRACT,
                event="ActivateRegistration",
                service_id=1,
                exception=ServiceRegistrationFailed("Could not verify activation"),
            )

    assert error in (exc_info.value, exc_info.value.__cause__)


class TestReuseMultisigPayload(BaseChainInteractionTest):
    """Test get_reuse_multisig_payload method."""

    def test_inproper_termination(self) -> None:
        """Test inproper termination failure"""

        _, error = get_reuse_multisig_payload(
            ledger_api=self.ledger_api,
            crypto=self.crypto,
            chain_type=self.chain_type,
            service_id=1,
        )

        assert (
            error
            == "Service was not terminated properly, the service owner should be the only owner of the safe"
        )

    def test_no_previous_deployment(self) -> None:
        """Test inproper termination failure"""
        service_id = self.mint_component(
            package_id=DUMMY_SERVICE,
            service_mint_parameters=dict(
                agent_ids=[AGENT_ID],
                number_of_slots_per_agent=[NUMBER_OF_SLOTS_PER_AGENT],
                cost_of_bond_per_agent=[COST_OF_BOND_FOR_AGENT],
                threshold=THRESHOLD,
            ),
        )
        _, error = get_reuse_multisig_payload(
            ledger_api=self.ledger_api,
            crypto=self.crypto,
            chain_type=self.chain_type,
            service_id=service_id,
        )

        assert error == "Cannot reuse multisig, No previous deployment exist!"
