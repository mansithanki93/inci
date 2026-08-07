"""Frozen, causal in-match point model for paper-only tennis research."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_HALF_EVEN, localcontext
import re

from .canonical import digest, record_id
from .contracts import PlayerSide, ProviderObservation, Terminal, TerminalStatus, Transition, TransitionKind
from .live_tennis import LiveTennisScore
from .math_model import linear_score, sigmoid
from .tennis_transition import classify_transition


_ZERO = Decimal("0")
_ONE = Decimal("1")
_HALF = Decimal("0.5")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_CONTEXT_PRECISION = 50

# Every learned quantity is signed in Player-A orientation unless it is an
# explicit named proxy.  The order itself is an artifact contract.
ADAPTIVE_FEATURE_ORDER = (
    "point_winner_a", "server_a", "sets_advantage_a", "games_advantage_a",
    "points_advantage_a", "break_advantage_a", "deciding_set", "break_point_a",
    "game_point_a", "tiebreak", "late_set_a", "recent_server_residual_a",
    "recent_return_residual_a", "surprise_a", "elapsed_seconds_proxy",
    "points_played_proxy", "long_game_proxy", "consecutive_pressure_proxy",
    "conservation_returning_leader_low_pressure",
)
POINT_FEATURE_ORDER = (
    "server_a", "sets_advantage_a", "games_advantage_a", "points_advantage_a",
    "break_advantage_a", "recent_server_residual_a", "recent_return_residual_a",
)
ARTIFACT_VERSION = "adaptive-artifact-v1"
NO_EDGE_CLAIM = "NO_EDGE_CLAIM"


class AdaptiveError(ValueError):
    """Raised when adaptive evidence would leak, mutate, or become ambiguous."""


def _utc(value: object, name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None or value.utcoffset().total_seconds() != 0:
        raise AdaptiveError(f"{name}_must_be_utc")
    return value


def _decimal(value: object, name: str, *, low: Decimal | None = None, high: Decimal | None = None) -> Decimal:
    if type(value) is not Decimal or not value.is_finite() or (low is not None and value < low) or (high is not None and value > high):
        raise AdaptiveError(f"{name}_invalid")
    return value


@dataclass(frozen=True, slots=True)
class AdaptiveArtifact:
    artifact_version: str
    training_kind: str
    claim_status: str
    edge_claim: bool
    cutoff: datetime
    source_digests: tuple[str, ...]
    feature_order: tuple[str, ...]
    coefficients: tuple[Decimal, ...]
    point_coefficients: tuple[Decimal, ...]
    artifact_digest: str

    @classmethod
    def create(cls, *, cutoff: datetime, source_digests: tuple[str, ...], coefficients: tuple[Decimal, ...], point_coefficients: tuple[Decimal, ...] | None = None, training_kind: str = "trained") -> "AdaptiveArtifact":
        values = dict(
            artifact_version=ARTIFACT_VERSION, training_kind=training_kind, claim_status=NO_EDGE_CLAIM,
            edge_claim=False, cutoff=_utc(cutoff, "cutoff"), source_digests=source_digests,
            feature_order=ADAPTIVE_FEATURE_ORDER, coefficients=coefficients,
            point_coefficients=tuple(_ZERO for _ in POINT_FEATURE_ORDER) if point_coefficients is None else point_coefficients,
        )
        return cls(artifact_digest=digest("adaptive_artifact", values), **values)

    def __post_init__(self) -> None:
        if self.artifact_version != ARTIFACT_VERSION or self.training_kind not in {"trained", "bootstrap"} or self.claim_status != NO_EDGE_CLAIM or self.edge_claim is not False:
            raise AdaptiveError("artifact_metadata_invalid")
        object.__setattr__(self, "cutoff", _utc(self.cutoff, "cutoff"))
        if type(self.source_digests) is not tuple or any(type(item) is not str or _DIGEST.fullmatch(item) is None for item in self.source_digests):
            raise AdaptiveError("source_digests_invalid")
        if self.feature_order != ADAPTIVE_FEATURE_ORDER or type(self.coefficients) is not tuple or type(self.point_coefficients) is not tuple or len(self.coefficients) != len(self.feature_order) or len(self.point_coefficients) != len(POINT_FEATURE_ORDER):
            raise AdaptiveError("feature_schema_invalid")
        for index, value in enumerate(self.coefficients):
            _decimal(value, f"coefficient_{index}")
        for index, value in enumerate(self.point_coefficients):
            _decimal(value, f"point_coefficient_{index}")
        if self.training_kind == "bootstrap" and (self.source_digests or any(value != _ZERO for value in self.coefficients) or any(value != _ZERO for value in self.point_coefficients)):
            raise AdaptiveError("bootstrap_artifact_not_neutral")
        if self.training_kind == "trained" and not self.source_digests:
            raise AdaptiveError("trained_artifact_source_missing")
        payload = {
            "artifact_version": self.artifact_version, "training_kind": self.training_kind,
            "claim_status": self.claim_status, "edge_claim": self.edge_claim, "cutoff": self.cutoff,
            "source_digests": self.source_digests, "feature_order": self.feature_order,
            "coefficients": self.coefficients, "point_coefficients": self.point_coefficients,
        }
        if _DIGEST.fullmatch(self.artifact_digest or "") is None or digest("adaptive_artifact", payload) != self.artifact_digest:
            raise AdaptiveError("artifact_digest_invalid")


def bootstrap_adaptive_artifact(*, cutoff: datetime) -> AdaptiveArtifact:
    return AdaptiveArtifact.create(cutoff=cutoff, source_digests=(), coefficients=tuple(_ZERO for _ in ADAPTIVE_FEATURE_ORDER), training_kind="bootstrap")


@dataclass(frozen=True, slots=True)
class AdaptivePrediction:
    prediction_id: str
    artifact_digest: str
    probability_a: Decimal
    delta: Decimal
    point_weight: Decimal
    point_probability_a: Decimal
    match_id: str
    prematch_probability: Decimal
    point_winner: PlayerSide
    features: tuple[tuple[str, Decimal], ...]

    def feature(self, name: str) -> Decimal:
        return dict(self.features)[name]


@dataclass(frozen=True, slots=True)
class AdaptiveTrainingRow:
    match_id: str
    artifact_digest: str
    prematch_probability: Decimal
    transition_id: str
    features: tuple[Decimal, ...]
    label: int
    point_winner: PlayerSide
    point_weight: Decimal
    point_probability_a: Decimal

    def __post_init__(self) -> None:
        if type(self.match_id) is not str or not self.match_id or type(self.transition_id) is not str or not self.transition_id:
            raise AdaptiveError("training_row_identity_invalid")
        if type(self.artifact_digest) is not str or _DIGEST.fullmatch(self.artifact_digest) is None:
            raise AdaptiveError("training_row_artifact_invalid")
        _decimal(self.prematch_probability, "training_row_prematch_probability", low=Decimal("1e-24"), high=_ONE - Decimal("1e-24"))
        _decimal(self.point_weight, "training_row_point_weight", low=_ZERO)
        if self.point_weight <= _ZERO:
            raise AdaptiveError("training_row_point_weight_invalid")
        _decimal(self.point_probability_a, "training_row_point_probability", low=Decimal("1e-24"), high=_ONE - Decimal("1e-24"))
        if type(self.features) is not tuple or len(self.features) != len(ADAPTIVE_FEATURE_ORDER) or any(type(value) is not Decimal or not value.is_finite() for value in self.features) or type(self.label) is not int or self.label not in (0, 1) or not isinstance(self.point_winner, PlayerSide):
            raise AdaptiveError("training_row_invalid")


class AdaptiveSession:
    """A match-local mutable accumulator with a pinned immutable artifact."""

    __slots__ = ("_artifact", "_break_a", "_consecutive_pressure", "_elapsed", "_last_probability", "_last_snapshot", "_match_id", "_points", "_pre_states", "_prematch", "_recent_return", "_recent_server", "_started")

    def __init__(self, artifact: AdaptiveArtifact, *, prematch_probability: Decimal, started_at: datetime) -> None:
        if type(artifact) is not AdaptiveArtifact:
            raise AdaptiveError("artifact_invalid")
        # Construction revalidates a potentially replace()-tampered artifact.
        artifact.__post_init__()
        self._artifact = artifact
        self._prematch = _decimal(prematch_probability, "prematch_probability", low=Decimal("1e-24"), high=Decimal("1") - Decimal("1e-24"))
        self._started = _utc(started_at, "started_at")
        if artifact.cutoff >= self._started:
            raise AdaptiveError("artifact_cutoff_not_before_match")
        self._break_a = _ZERO
        self._recent_server = _ZERO
        self._recent_return = _ZERO
        self._consecutive_pressure = 0
        self._points = 0
        self._elapsed = _ZERO
        self._last_probability = self._prematch
        self._match_id: str | None = None
        self._last_snapshot: LiveTennisScore | None = None
        self._pre_states: dict[LiveTennisScore, tuple[Decimal, Decimal, Decimal, int, int, Decimal]] = {}

    def require_artifact(self, artifact: AdaptiveArtifact) -> None:
        if type(artifact) is not AdaptiveArtifact or artifact.artifact_digest != self._artifact.artifact_digest:
            raise AdaptiveError("artifact_change_refused")

    def rebase(self, snapshot: LiveTennisScore) -> None:
        """Advance the trusted snapshot boundary without discarding online state."""
        if type(snapshot) is not LiveTennisScore or snapshot.received_at < self._started:
            raise AdaptiveError("rebase_snapshot_invalid")
        if self._match_id is not None:
            if snapshot.match.match_id != self._match_id or self._last_snapshot is None or snapshot.received_at <= self._last_snapshot.received_at:
                raise AdaptiveError("rebase_chain_invalid")
        self._match_id = snapshot.match.match_id
        self._last_snapshot = snapshot
        self._pre_states[snapshot] = self._state()

    def predict(self, previous: LiveTennisScore, current: LiveTennisScore) -> AdaptivePrediction:
        """Predict and update only under the pinned Decimal context."""
        with localcontext() as context:
            context.prec = _CONTEXT_PRECISION
            context.rounding = ROUND_HALF_EVEN
            return self._predict_pinned(previous, current)

    def _predict_pinned(self, previous: LiveTennisScore, current: LiveTennisScore) -> AdaptivePrediction:
        classification = classify_transition(previous, current)
        if not classification.actionable or classification.point_winner is None or previous.match.match_id != current.match.match_id:
            raise AdaptiveError("transition_not_adjacent")
        if previous.received_at < self._started or current.received_at <= previous.received_at:
            raise AdaptiveError("transition_time_invalid")
        if self._match_id is not None and (previous.match.match_id != self._match_id or current.match.match_id != self._match_id or previous != self._last_snapshot):
            raise AdaptiveError("session_chain_invalid")
        self._pre_states[previous] = self._state()
        features = self._features(previous, current, classification.point_winner)
        with localcontext() as context:
            context.prec = _CONTEXT_PRECISION
            context.rounding = ROUND_HALF_EVEN
            baseline = (self._prematch / (_ONE - self._prematch)).ln()
            point_probability = _point_expectation(self._artifact, features)
            features["surprise_a"] = (_ONE if classification.point_winner is PlayerSide.A else _ZERO) - point_probability
            probability = sigmoid(+(baseline + linear_score(self._artifact.coefficients, tuple(features[name] for name in ADAPTIVE_FEATURE_ORDER))))
            delta = +(probability - self._prematch)
        output = AdaptivePrediction(
            prediction_id=record_id("adaptive_prediction", {"artifact_digest": self._artifact.artifact_digest, "match_id": previous.match.match_id, "previous": previous, "current": current, "features": tuple(features.items()), "prematch": self._prematch, "point_probability": point_probability, "point_weight": _weight(features, self._prematch), "points": self._points, "break": self._break_a}),
            artifact_digest=self._artifact.artifact_digest, probability_a=probability, delta=delta, point_weight=_weight(features, self._prematch), point_probability_a=point_probability, match_id=previous.match.match_id, prematch_probability=self._prematch, point_winner=classification.point_winner,
            features=tuple(features.items()),
        )
        self._update_after(previous, current, classification.point_winner, point_probability, features)
        self._match_id, self._last_snapshot = previous.match.match_id, current
        self._pre_states[current] = self._state()
        return output

    def mirrored_prediction(self, previous: LiveTennisScore, current: LiveTennisScore) -> AdaptivePrediction:
        """Evaluate the same frozen model under swapped player identities without mutating this session."""
        state = self._pre_states.get(previous)
        if state is None:
            if self._match_id is not None:
                raise AdaptiveError("mirror_prestate_missing")
            state = self._state()
        mirror = AdaptiveSession(self._artifact, prematch_probability=_ONE - self._prematch, started_at=self._started)
        break_a, recent_server, recent_return, consecutive, points, last_probability = state
        mirror._break_a = -break_a
        mirror._recent_server = -recent_return
        mirror._recent_return = -recent_server
        mirror._consecutive_pressure = consecutive
        mirror._points = points
        mirror._last_probability = _ONE - last_probability
        mirror._match_id = previous.match.match_id
        mirror._last_snapshot = _swap_live(previous)
        return mirror.predict(_swap_live(previous), _swap_live(current))

    def _state(self) -> tuple[Decimal, Decimal, Decimal, int, int, Decimal]:
        return (self._break_a, self._recent_server, self._recent_return, self._consecutive_pressure, self._points, self._last_probability)

    def _features(self, previous: LiveTennisScore, current: LiveTennisScore, winner: PlayerSide) -> dict[str, Decimal]:
        score = previous.score
        elapsed = Decimal(str((current.received_at - self._started).total_seconds()))
        pressure = _pressure(score)
        points_a, points_b = _point_values(score)
        orientation = _ONE if winner is PlayerSide.A else -_ONE
        deciding = orientation if score.sets_a == score.sets_b == 1 else _ZERO
        leader_a = score.games_a > score.games_b or (score.games_a == score.games_b and score.sets_a > score.sets_b)
        leader_b = score.games_b > score.games_a or (score.games_a == score.games_b and score.sets_b > score.sets_a)
        returning_leader = (leader_a and score.server is PlayerSide.B) or (leader_b and score.server is PlayerSide.A)
        conservation = _ZERO
        if deciding and self._break_a != _ZERO and returning_leader and not pressure["any"]:
            if (leader_a and self._break_a > _ZERO) or (leader_b and self._break_a < _ZERO):
                conservation = _ONE if leader_a else -_ONE
        return {
            "point_winner_a": orientation,
            "server_a": _ONE if score.server is PlayerSide.A else -_ONE,
            "sets_advantage_a": Decimal(score.sets_a - score.sets_b),
            "games_advantage_a": Decimal(score.games_a - score.games_b),
            "points_advantage_a": Decimal(points_a - points_b),
            "break_advantage_a": self._break_a,
            "deciding_set": deciding,
            "break_point_a": pressure["break_a"], "game_point_a": pressure["game_a"],
            "tiebreak": orientation * pressure["tiebreak"], "late_set_a": Decimal((score.games_a >= 4) - (score.games_b >= 4)),
            "recent_server_residual_a": self._recent_server + self._recent_return,
            "recent_return_residual_a": (_ONE if score.server is PlayerSide.A else -_ONE) * (self._recent_server - self._recent_return),
            "surprise_a": (_ONE if winner is PlayerSide.A else _ZERO) - _HALF,
            "elapsed_seconds_proxy": orientation * elapsed, "points_played_proxy": orientation * Decimal(self._points),
            "long_game_proxy": orientation if points_a + points_b >= 5 else _ZERO,
            "consecutive_pressure_proxy": orientation * Decimal(self._consecutive_pressure),
            "conservation_returning_leader_low_pressure": conservation,
        }

    def _update_after(self, previous: LiveTennisScore, current: LiveTennisScore, winner: PlayerSide, point_probability: Decimal, features: dict[str, Decimal]) -> None:
        outcome = _ONE if winner is PlayerSide.A else _ZERO
        residual = outcome - point_probability
        if previous.score.server is PlayerSide.A:
            self._recent_server += residual
        else:
            self._recent_return += residual
        if _pressure(previous.score)["any"]:
            self._consecutive_pressure += 1
        else:
            self._consecutive_pressure = 0
        if current.score.sets_a != previous.score.sets_a or current.score.sets_b != previous.score.sets_b:
            self._break_a = _ZERO
        elif current.score.games_a != previous.score.games_a or current.score.games_b != previous.score.games_b:
            game_winner = PlayerSide.A if current.score.games_a > previous.score.games_a else PlayerSide.B
            if game_winner is not previous.score.server:
                self._break_a += _ONE if game_winner is PlayerSide.A else -_ONE
        self._points += 1
        self._elapsed = features["elapsed_seconds_proxy"]
        self._last_probability = point_probability


def _point_values(score: object) -> tuple[int, int]:
    raw_a, raw_b = score.points_a, score.points_b  # type: ignore[union-attr]
    if raw_a.startswith("TB:"):
        return int(raw_a[3:]), int(raw_b[3:])
    values = {"0": 0, "15": 1, "30": 2, "40": 3, "AD": 4}
    return values[raw_a], values[raw_b]


def _pressure(score: object) -> dict[str, object]:
    points_a, points_b = _point_values(score)
    tiebreak = score.points_a.startswith("TB:")  # type: ignore[union-attr]
    if tiebreak:
        return {"break_a": _ZERO, "game_a": _ZERO, "tiebreak": _ONE, "any": True}
    server = score.server  # type: ignore[union-attr]
    break_a = _ONE if server is PlayerSide.B and points_a >= 3 and points_a > points_b else (-_ONE if server is PlayerSide.A and points_b >= 3 and points_b > points_a else _ZERO)
    game_a = _ONE if points_a >= 3 and points_a > points_b else (-_ONE if points_b >= 3 and points_b > points_a else _ZERO)
    return {"break_a": break_a, "game_a": game_a, "tiebreak": _ZERO, "any": break_a != _ZERO or game_a != _ZERO}


def _point_expectation(artifact: AdaptiveArtifact, features: dict[str, Decimal]) -> Decimal:
    """Frozen pre-point Bernoulli model; outcome/surprise terms are excluded."""
    pre_point = tuple(features[name] for name in POINT_FEATURE_ORDER)
    return sigmoid(linear_score(artifact.point_coefficients, pre_point))


def _weight(features: dict[str, Decimal], prematch: Decimal = _HALF) -> Decimal:
    pressure = abs(features["break_point_a"]) + abs(features["game_point_a"]) + abs(features["tiebreak"])
    uncertainty = _ONE - abs(prematch - _HALF) * Decimal("2")
    return _ONE + pressure * Decimal("0.5") + uncertainty * Decimal("0.1")




def _swap_score(value: object):
    score = value
    from .contracts import Score
    return Score(score.sets_b, score.sets_a, score.games_b, score.games_a, score.points_b, score.points_a, PlayerSide.B if score.server is PlayerSide.A else PlayerSide.A)


def _swap_live(value: LiveTennisScore) -> LiveTennisScore:
    from .live_tennis import LiveTennisMatch
    return LiveTennisScore(LiveTennisMatch(value.match.match_id, value.match.tour, value.match.player_b_id, value.match.player_b_name, value.match.player_a_id, value.match.player_a_name, value.match.best_of, value.match.status, value.match.surface, value.match.scheduled_at), _swap_score(value.score), value.provider_at, value.received_at)


def build_training_rows(*, artifact: AdaptiveArtifact, prematch_probability: Decimal, started_at: datetime, evidence: tuple[tuple[object, ...], ...], terminal: Terminal) -> tuple[AdaptiveTrainingRow, ...]:
    if type(terminal) is not Terminal or terminal.status is not TerminalStatus.COMPLETED or terminal.result is None or type(evidence) is not tuple or not evidence:
        raise AdaptiveError("training_evidence_invalid")
    session = AdaptiveSession(artifact, prematch_probability=prematch_probability, started_at=started_at)
    rows: list[AdaptiveTrainingRow] = []
    previous_at: datetime | None = None
    transition_ids: set[str] = set()
    for item in evidence:
        if type(item) is not tuple or len(item) != 5:
            raise AdaptiveError("training_observations_required")
        before, after, before_observation, after_observation, transition = item
        if (
            not isinstance(before, LiveTennisScore) or not isinstance(after, LiveTennisScore)
            or not isinstance(before_observation, ProviderObservation) or not isinstance(after_observation, ProviderObservation)
            or before_observation.match_id != before.match.match_id or after_observation.match_id != after.match.match_id
            or before_observation.score != before.score or after_observation.score != after.score
            or before_observation.received_at != before.received_at or after_observation.received_at != after.received_at
            or before_observation.observed_at != before.provider_at or after_observation.observed_at != after.provider_at
            or not isinstance(transition, Transition)
            or transition.previous_observation_digest != before_observation.raw_digest
            or transition.current_observation_digest != after_observation.raw_digest
        ):
            raise AdaptiveError("training_observation_provenance_invalid")
        classification = classify_transition(before, after)
        if (
            type(transition) is not Transition
            or transition.kind not in {TransitionKind.ADJACENT_A, TransitionKind.ADJACENT_B}
            or classification.kind is not transition.kind
            or transition.record_id in transition_ids
            or before.match.match_id != terminal.match_id or after.match.match_id != terminal.match_id
            or transition.match_id != terminal.match_id or transition.occurred_at != after.received_at
            or terminal.ended_at <= after.received_at
            or (previous_at is not None and before.received_at <= previous_at)
        ):
            raise AdaptiveError("training_transition_invalid")
        prediction = session.predict(before, after)
        rows.append(AdaptiveTrainingRow(terminal.match_id, artifact.artifact_digest, prematch_probability, transition.record_id, tuple(value for _, value in prediction.features), 1 if terminal.result is PlayerSide.A else 0, prediction.point_winner, prediction.point_weight, prediction.point_probability_a))
        previous_at = after.received_at
        transition_ids.add(transition.record_id)
    return tuple(rows)
