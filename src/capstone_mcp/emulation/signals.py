# Copyright 2026 Capstone MCP contributors.
"""Theoretical signal models with controllable measurement noise.

A model is a plain arithmetic expression in ``t`` (seconds since recording
started) plus named parameters, for example
``A*exp(-b*t)*cos(2*pi*f*t + phi)``. Expressions are parsed with :mod:`ast`
and evaluated against a fixed whitelist, never with :func:`eval`.
"""

from __future__ import annotations

import ast
import math
import random
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

_FUNCTIONS: Final[Mapping[str, Callable[..., float]]] = {
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "asin": math.asin,
    "acos": math.acos,
    "atan": math.atan,
    "atan2": math.atan2,
    "sinh": math.sinh,
    "cosh": math.cosh,
    "tanh": math.tanh,
    "exp": math.exp,
    "log": math.log,
    "log10": math.log10,
    "sqrt": math.sqrt,
    "abs": lambda x: float(abs(x)),
    "floor": lambda x: float(math.floor(x)),
    "ceil": lambda x: float(math.ceil(x)),
    "min": lambda *xs: float(min(xs)),
    "max": lambda *xs: float(max(xs)),
    "sign": lambda x: math.copysign(1.0, x) if x else 0.0,
    "step": lambda x: 1.0 if x >= 0 else 0.0,
}
_CONSTANTS: Final[Mapping[str, float]] = {"pi": math.pi, "e": math.e, "g": 9.80665}
_BINARY: Final = {
    ast.Add: lambda a, b: a + b,
    ast.Sub: lambda a, b: a - b,
    ast.Mult: lambda a, b: a * b,
    ast.Div: lambda a, b: a / b,
    ast.Pow: lambda a, b: a**b,
    ast.Mod: lambda a, b: a % b,
}
_UNARY: Final = {ast.USub: lambda a: -a, ast.UAdd: lambda a: a}
MAX_EXPRESSION_LENGTH: Final = 2000
SCALE_PROBE_POINTS: Final = 400


class NoiseLevel(StrEnum):
    """Named noise strengths as a fraction of the signal's peak-to-peak span."""

    NONE = "none"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


NOISE_FRACTIONS: Final[Mapping[NoiseLevel, float]] = {
    NoiseLevel.NONE: 0.0,
    NoiseLevel.LOW: 0.005,
    NoiseLevel.MEDIUM: 0.02,
    NoiseLevel.HIGH: 0.06,
}


class ExpressionError(ValueError):
    """Raised when a model expression is not allowed or cannot be evaluated."""


_ALLOWED_NODES: Final = (
    ast.Expression,
    ast.BinOp,
    ast.UnaryOp,
    ast.Constant,
    ast.Load,
    *_BINARY,
    *_UNARY,
)


def _check_node(node: ast.AST, names: frozenset[str]) -> None:
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name) or node.func.id not in _FUNCTIONS:
            msg = "Only whitelisted math functions may be called."
            raise ExpressionError(msg)
        if node.keywords:
            msg = "Keyword arguments are not allowed in model expressions."
            raise ExpressionError(msg)
    elif isinstance(node, ast.Name):
        if node.id not in names and node.id not in _FUNCTIONS:
            msg = f"Unknown name in model expression: {node.id}."
            raise ExpressionError(msg)
    elif not isinstance(node, _ALLOWED_NODES):
        msg = f"Unsupported syntax in model expression: {type(node).__name__}."
        raise ExpressionError(msg)
    if isinstance(node, ast.Constant) and not isinstance(node.value, (int, float)):
        msg = "Only numeric literals are allowed in model expressions."
        raise ExpressionError(msg)


def _compile(expression: str, names: frozenset[str]) -> ast.Expression:
    if len(expression) > MAX_EXPRESSION_LENGTH:
        msg = "Model expression is too long."
        raise ExpressionError(msg)
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError as error:
        msg = f"Invalid model expression: {error.msg}."
        raise ExpressionError(msg) from error
    for node in ast.walk(tree):
        _check_node(node, names)
    return tree


def _evaluate(node: ast.AST, scope: Mapping[str, float]) -> float:
    if isinstance(node, ast.Expression):
        return _evaluate(node.body, scope)
    if isinstance(node, ast.Constant):
        if not isinstance(node.value, (int, float)):
            msg = "Only numeric literals are allowed in model expressions."
            raise ExpressionError(msg)
        return float(node.value)
    if isinstance(node, ast.Name):
        return float(scope[node.id])
    if isinstance(node, ast.UnaryOp):
        return _UNARY[type(node.op)](_evaluate(node.operand, scope))
    if isinstance(node, ast.BinOp):
        left = _evaluate(node.left, scope)
        right = _evaluate(node.right, scope)
        return float(_BINARY[type(node.op)](left, right))
    if isinstance(node, ast.Call):
        assert isinstance(node.func, ast.Name)  # noqa: S101 - guaranteed by _compile
        args = [_evaluate(arg, scope) for arg in node.args]
        return float(_FUNCTIONS[node.func.id](*args))
    msg = f"Unsupported syntax in model expression: {type(node).__name__}."
    raise ExpressionError(msg)


@dataclass
class SignalModel:
    """A theoretical curve plus measurement noise for one measurement."""

    expression: str
    parameters: dict[str, float] = field(default_factory=dict)
    noise: NoiseLevel = NoiseLevel.NONE
    noise_sigma: float | None = None
    offset_drift_per_s: float = 0.0
    seed: int | None = None
    _tree: ast.Expression = field(init=False, repr=False)
    _random: random.Random = field(init=False, repr=False)
    _sigma: float = field(init=False, repr=False)

    def __post_init__(self) -> None:
        """Validate the expression and derive the noise standard deviation."""
        bad = set(self.parameters) & ({"t"} | set(_CONSTANTS) | set(_FUNCTIONS))
        if bad:
            msg = f"Parameter names clash with reserved names: {sorted(bad)}."
            raise ExpressionError(msg)
        names = frozenset({"t", *_CONSTANTS, *self.parameters})
        self._tree = _compile(self.expression, names)
        self._random = random.Random(self.seed)  # noqa: S311 - simulation noise
        self.ideal(0.0)
        if self.noise_sigma is not None:
            if self.noise_sigma < 0 or not math.isfinite(self.noise_sigma):
                msg = "noise_sigma must be a finite non-negative number."
                raise ExpressionError(msg)
            self._sigma = self.noise_sigma
        else:
            self._sigma = NOISE_FRACTIONS[self.noise] * self.span()

    @property
    def sigma(self) -> float:
        """Standard deviation of the added Gaussian noise."""
        return self._sigma

    def ideal(self, t: float) -> float:
        """Noise-free model value at time ``t``."""
        scope = {**_CONSTANTS, **self.parameters, "t": t}
        try:
            value = _evaluate(self._tree, scope)
        except (ArithmeticError, ValueError, TypeError) as error:
            msg = f"Model cannot be evaluated at t={t:g} s: {error}."
            raise ExpressionError(msg) from error
        if not math.isfinite(value):
            msg = f"Model is not finite at t={t:g} s."
            raise ExpressionError(msg)
        return value

    def span(self, duration: float = 10.0) -> float:
        """Peak-to-peak span over the first ``duration`` seconds (at least 1e-9)."""
        values = [
            self.ideal(duration * k / (SCALE_PROBE_POINTS - 1))
            for k in range(SCALE_PROBE_POINTS)
        ]
        span = max(values) - min(values)
        if span <= 0:
            span = abs(values[0])
        return max(span, 1e-9)

    def sample(self, t: float) -> float:
        """Model value at ``t`` with drift and Gaussian noise applied."""
        value = self.ideal(t) + self.offset_drift_per_s * t
        if self._sigma > 0:
            value += self._random.gauss(0.0, self._sigma)
        return value
