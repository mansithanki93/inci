"""Small deterministic Decimal logistic-model utilities."""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_EVEN, localcontext
from collections.abc import Sequence


class ModelError(ValueError):
    """Raised when model inputs are ambiguous or invalid."""


_ZERO = Decimal("0")
_ONE = Decimal("1")
_HALF = Decimal("0.5")
_BOUND = Decimal("60")
_EPSILON = Decimal("1e-24")


def _decimal(value: object, name: str) -> Decimal:
    if type(value) is not Decimal or not value.is_finite():
        raise ModelError(f"{name}_invalid")
    return value


def _positive_decimal(value: object, name: str, *, allow_zero: bool = False) -> Decimal:
    number = _decimal(value, name)
    if number < 0 or (not allow_zero and number == 0):
        raise ModelError(f"{name}_invalid")
    return number


def _iterations(value: object) -> int:
    if type(value) is not int or value < 1:
        raise ModelError("iterations_invalid")
    return value


def sigmoid(logit: Decimal) -> Decimal:
    """Return a strictly bounded sigmoid with exact sign symmetry."""
    value = _decimal(logit, "logit")
    with localcontext() as context:
        context.prec = 50
        context.rounding = ROUND_HALF_EVEN
        if value == 0:
            return _HALF
        if value < 0:
            return +(_ONE - sigmoid(-value))
        if value >= _BOUND:
            return +(_ONE - _EPSILON)
        result = _ONE / (_ONE + (-value).exp())
        return +result


def linear_score(coefficients: Sequence[Decimal], features: Sequence[Decimal]) -> Decimal:
    """Compute a fixed-order dot product without ambient Decimal context leakage."""
    if len(coefficients) != len(features):
        raise ModelError("feature_dimension_mismatch")
    with localcontext() as context:
        context.prec = 50
        context.rounding = ROUND_HALF_EVEN
        total = _ZERO
        for index, (coefficient, feature) in enumerate(zip(coefficients, features, strict=True)):
            total += _decimal(coefficient, f"coefficient_{index}") * _decimal(feature, f"feature_{index}")
        return +total


def logistic_loss(logits: Sequence[Decimal], labels: Sequence[int]) -> Decimal:
    """Return deterministic mean binary cross-entropy."""
    if not logits or len(logits) != len(labels):
        raise ModelError("samples_invalid")
    with localcontext() as context:
        context.prec = 50
        context.rounding = ROUND_HALF_EVEN
        total = _ZERO
        for index, (logit_value, label) in enumerate(zip(logits, labels, strict=True)):
            if type(label) is not int or label not in (0, 1):
                raise ModelError(f"label_{index}_invalid")
            probability = sigmoid(_decimal(logit_value, f"logit_{index}"))
            total -= probability.ln() if label == 1 else (_ONE - probability).ln()
        return +(total / Decimal(len(logits)))


def fit_logistic(
    features: Sequence[Sequence[Decimal]],
    labels: Sequence[int],
    *,
    l2: Decimal = Decimal("0.02"),
    learning_rate: Decimal = Decimal("0.05"),
    iterations: int = 200,
) -> tuple[Decimal, ...]:
    """Fit a no-intercept L2 logistic model by deterministic batch descent.

    Callers add mirrored samples when exact A/B probability symmetry is required.
    """
    if not features or len(features) != len(labels):
        raise ModelError("samples_invalid")
    width = len(features[0])
    if width < 1 or any(len(row) != width for row in features):
        raise ModelError("feature_dimension_mismatch")
    regularization = _positive_decimal(l2, "l2", allow_zero=True)
    rate = _positive_decimal(learning_rate, "learning_rate")
    count = _iterations(iterations)
    rows: tuple[tuple[Decimal, ...], ...] = tuple(
        tuple(_decimal(value, f"feature_{row_index}_{column_index}") for column_index, value in enumerate(row))
        for row_index, row in enumerate(features)
    )
    outcomes: tuple[int, ...] = tuple(labels)
    for index, label in enumerate(outcomes):
        if type(label) is not int or label not in (0, 1):
            raise ModelError(f"label_{index}_invalid")

    with localcontext() as context:
        context.prec = 50
        context.rounding = ROUND_HALF_EVEN
        weights = [_ZERO for _ in range(width)]
        sample_count = Decimal(len(rows))
        for _ in range(count):
            gradients = [regularization * weight for weight in weights]
            for sample, label in zip(rows, outcomes, strict=True):
                error = sigmoid(linear_score(weights, sample)) - Decimal(label)
                for column, value in enumerate(sample):
                    gradients[column] += error * value / sample_count
            for column in range(width):
                weights[column] -= rate * gradients[column]
        return tuple(+weight for weight in weights)


def fit_logistic_calibration(
    logits: Sequence[Decimal],
    labels: Sequence[int],
    *,
    l2: Decimal = Decimal("0.02"),
    learning_rate: Decimal = Decimal("0.05"),
    iterations: int = 100,
) -> Decimal:
    """Fit a nonnegative, zero-intercept calibration slope.

    A zero intercept preserves exact player-order symmetry. The constrained slope
    cannot reverse the ordering learned by the base model.
    """
    if not logits or len(logits) != len(labels):
        raise ModelError("samples_invalid")
    values = tuple(_decimal(value, f"logit_{index}") for index, value in enumerate(logits))
    outcomes = tuple(labels)
    for index, label in enumerate(outcomes):
        if type(label) is not int or label not in (0, 1):
            raise ModelError(f"label_{index}_invalid")
    regularization = _positive_decimal(l2, "l2", allow_zero=True)
    rate = _positive_decimal(learning_rate, "learning_rate")
    count = _iterations(iterations)

    with localcontext() as context:
        context.prec = 50
        context.rounding = ROUND_HALF_EVEN
        slope = _ONE
        sample_count = Decimal(len(values))
        for _ in range(count):
            gradient = regularization * slope
            for value, label in zip(values, outcomes, strict=True):
                gradient += (sigmoid(slope * value) - Decimal(label)) * value / sample_count
            slope = max(_ZERO, slope - rate * gradient)
        return +slope
