"""Exact source values for JSON reals. Private to this package (v0.1.9).

``json.loads`` turns every JSON real into a float before any arithmetic, so
two reals a cent apart can become one float (``-100000000000000.01`` decodes
to ``-100000000000000.02``), and equal JSON numbers spelled as an integer and
as a real can compare unequal. The client's decoder therefore keeps, next to
each finite real's float, the token's exact decimal value in an
:class:`ExactReal`. Duplicate-row comparison and report arithmetic read the
exact value; everything else sees the same float.

An :class:`ExactReal` never leaves the package: every public client return
is materialized to plain floats with :func:`plain`, and the projections and
:func:`~mercury_multiorg_mcp.projections.scalar` convert any that reach them.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any


class ExactReal(float):
    """A float that also carries the exact decimal value of the JSON token it was decoded from."""

    __slots__ = ("exact",)

    exact: Decimal

    def __new__(cls, value: float, exact: Decimal) -> ExactReal:
        obj = super().__new__(cls, value)
        obj.exact = exact
        return obj

    def __getnewargs__(self) -> tuple[float, Decimal]:  # copy and pickle keep the exact value
        return (float(self), self.exact)


def exact_value(value: Any) -> Decimal | None:
    """The exact decimal of a JSON number; ``None`` for anything else (booleans included).

    A wire real gives its token's decimal, an integer its own value, and a
    plain float (from a direct caller) the decimal of its shortest repr,
    which is the number a JSON serializer writes for it.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, ExactReal):
        return value.exact
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        return Decimal(repr(value))
    return None


def source_truth(value: Any) -> bool:
    """Truth of a Mercury value where it selects a report branch.

    A number is false only when its exact source value is zero: a real such
    as ``1e-400``, whose float is zero, is true. Every other JSON type keeps
    Python's truth.
    """
    if isinstance(value, ExactReal):
        return not value.exact.is_zero()
    return bool(value)


def plain_scalar(value: Any) -> Any:
    """``value`` with a private exact real replaced by its plain float."""
    return float(value) if type(value) is ExactReal else value


def plain(root: Any) -> Any:
    """Replace every :class:`ExactReal` in ``root`` with its plain float, in place; return ``root``.

    Iterative, so no nesting depth the decoder accepted can exhaust the
    stack. Containers keep their identity (a ``RowList`` keeps its
    metadata); only dict values and list items are replaced.
    """
    if type(root) is ExactReal:
        return float(root)
    stack = [root]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for key, child in node.items():
                if type(child) is ExactReal:
                    node[key] = float(child)
                elif isinstance(child, (dict, list)):
                    stack.append(child)
        elif isinstance(node, list):
            for index, child in enumerate(node):
                if type(child) is ExactReal:
                    node[index] = float(child)
                elif isinstance(child, (dict, list)):
                    stack.append(child)
    return root
