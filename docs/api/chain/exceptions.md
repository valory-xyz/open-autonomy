<a id="autonomy.chain.exceptions"></a>

# autonomy.chain.exceptions

Custom exceptions for chain module.

<a id="autonomy.chain.exceptions.get_requests_connection_error"></a>

#### get`_`requests`_`connection`_`error

```python
@lru_cache(maxsize=1)
def get_requests_connection_error() -> Type[BaseException]
```

Return `requests.exceptions.ConnectionError`.

web3's HTTPProvider uses `requests` internally, and `requests` is
installed transitively with `open-aea-ledger-ethereum`. Resolved
lazily and cached so repeated ``except`` clause evaluations avoid
re-importing. Unrelated importers of this module work without the
plugin; any call that actually reaches a chain-side `except` without
the plugin raises here with a clear install hint, matching the
`load_hwi_plugin` pattern in `autonomy.chain.config`.

**Raises**:

- `ImportError`: if the Ethereum ledger plugin is not installed.

**Returns**:

the ``requests.exceptions.ConnectionError`` class.

<a id="autonomy.chain.exceptions.get_transaction_not_found_error"></a>

#### get`_`transaction`_`not`_`found`_`error

```python
@lru_cache(maxsize=1)
def get_transaction_not_found_error() -> Type[BaseException]
```

Return `web3.exceptions.TransactionNotFound`, lazily like `get_requests_connection_error`.

**Raises**:

- `ImportError`: if the Ethereum ledger plugin is not installed.

**Returns**:

the ``web3.exceptions.TransactionNotFound`` class.

<a id="autonomy.chain.exceptions.ChainInteractionError"></a>

## ChainInteractionError Objects

```python
class ChainInteractionError(Exception)
```

Base chain interaction failure.

<a id="autonomy.chain.exceptions.RPCError"></a>

## RPCError Objects

```python
class RPCError(ChainInteractionError)
```

RPC error.

<a id="autonomy.chain.exceptions.TxBuildError"></a>

## TxBuildError Objects

```python
class TxBuildError(ChainInteractionError)
```

Tx build error.

<a id="autonomy.chain.exceptions.TxSettleError"></a>

## TxSettleError Objects

```python
class TxSettleError(ChainInteractionError)
```

Tx settle error.

<a id="autonomy.chain.exceptions.TxVerifyError"></a>

## TxVerifyError Objects

```python
class TxVerifyError(ChainInteractionError)
```

Tx settle error.

<a id="autonomy.chain.exceptions.ChainTimeoutError"></a>

## ChainTimeoutError Objects

```python
class ChainTimeoutError(ChainInteractionError)
```

Timeout error for interecting with chain.

<a id="autonomy.chain.exceptions.TxNotConfirmedError"></a>

## TxNotConfirmedError Objects

```python
class TxNotConfirmedError(ChainTimeoutError)
```

The transaction may have been sent, but no receipt was found in time.

<a id="autonomy.chain.exceptions.TxNotConfirmedError.__init__"></a>

#### `__`init`__`

```python
def __init__(message: str, tx_hash: str) -> None
```

Initialize object.

<a id="autonomy.chain.exceptions.ComponentMintFailed"></a>

## ComponentMintFailed Objects

```python
class ComponentMintFailed(ChainInteractionError)
```

Raise when component minting fails.

<a id="autonomy.chain.exceptions.FailedToRetrieveComponentMetadata"></a>

## FailedToRetrieveComponentMetadata Objects

```python
class FailedToRetrieveComponentMetadata(ChainInteractionError)
```

Raise when component metadata retrieving fails.

<a id="autonomy.chain.exceptions.DependencyError"></a>

## DependencyError Objects

```python
class DependencyError(ChainInteractionError)
```

Raise when component dependency check fails.

<a id="autonomy.chain.exceptions.InvalidMintParameter"></a>

## InvalidMintParameter Objects

```python
class InvalidMintParameter(ChainInteractionError)
```

Raise when the parameter provided for minting a component is invalid

<a id="autonomy.chain.exceptions.ServiceRegistrationFailed"></a>

## ServiceRegistrationFailed Objects

```python
class ServiceRegistrationFailed(ChainInteractionError)
```

Raise when service activation fails.

<a id="autonomy.chain.exceptions.InstanceRegistrationFailed"></a>

## InstanceRegistrationFailed Objects

```python
class InstanceRegistrationFailed(ChainInteractionError)
```

Raise when instance registration fails.

<a id="autonomy.chain.exceptions.ServiceDeployFailed"></a>

## ServiceDeployFailed Objects

```python
class ServiceDeployFailed(ChainInteractionError)
```

Raise when service activation fails.

<a id="autonomy.chain.exceptions.TerminateServiceFailed"></a>

## TerminateServiceFailed Objects

```python
class TerminateServiceFailed(ChainInteractionError)
```

Raise when service termination fails.

<a id="autonomy.chain.exceptions.RecoverServiceMultisigFailed"></a>

## RecoverServiceMultisigFailed Objects

```python
class RecoverServiceMultisigFailed(ChainInteractionError)
```

Raise when service multisig recovery fails.

<a id="autonomy.chain.exceptions.UnbondServiceFailed"></a>

## UnbondServiceFailed Objects

```python
class UnbondServiceFailed(ChainInteractionError)
```

Raise when service unbond call fails.

