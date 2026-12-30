# Copyright (C) 2026 MushMush Foundation
#
# This program is free software; you can redistribute it and/or
# modify it under the terms of the GNU General Public License
# as published by the Free Software Foundation; either version 2
# of the License, or (at your option) any later version.

"""Restricted evaluation of template expressions and class paths (#709).

Templates are often downloaded or shared, so loading one must not run
arbitrary Python. Expressions are limited to literals, arithmetic,
comparisons, list comprehensions and calls to a small allow-list of
functions. Class paths must point to a class defined under an allowed
package.
"""

import ast
import functools
import importlib
import random
import time

# Upper bound for sequences that allow-listed calls create from a size.
MAX_SEQUENCE_LENGTH = 1 << 20


class UnsafeExpressionError(ValueError):
    """The expression uses syntax or names outside the allowed subset."""


def _bounded_range(*args):
    result = range(*args)
    if len(result) > MAX_SEQUENCE_LENGTH:
        raise ValueError("range longer than {}".format(MAX_SEQUENCE_LENGTH))
    return result


def _bounded_bytearray(*args):
    if args and isinstance(args[0], int) and args[0] > MAX_SEQUENCE_LENGTH:
        raise ValueError("bytearray longer than {}".format(MAX_SEQUENCE_LENGTH))
    return bytearray(*args)


def _bounded_mult(left, right):
    # Sequence repetition makes a huge value from short input, like
    # range() and bytearray() above, so it gets the same bound.
    for sequence, count in ((left, right), (right, left)):
        if isinstance(sequence, (str, bytes, bytearray, list, tuple)) and isinstance(
            count, int
        ):
            if count > 0 and len(sequence) * count > MAX_SEQUENCE_LENGTH:
                raise ValueError("sequence longer than {}".format(MAX_SEQUENCE_LENGTH))
    return left * right


class _BoundMultiplication(ast.NodeTransformer):
    def visit_BinOp(self, node):
        self.generic_visit(node)
        if isinstance(node.op, ast.Mult):
            return ast.copy_location(
                ast.Call(
                    func=ast.Name(id="_bounded_mult", ctx=ast.Load()),
                    args=[node.left, node.right],
                    keywords=[],
                ),
                node,
            )
        return node


_CALLABLES = {
    "abs": abs,
    "bool": bool,
    "bytearray": _bounded_bytearray,
    "float": float,
    "int": int,
    "len": len,
    "list": list,
    "max": max,
    "min": min,
    "range": _bounded_range,
    "round": round,
    "str": str,
    "tuple": tuple,
}
_MODULES = {"random": random, "time": time}
# module name -> attributes an expression may use
_ATTRIBUTES = {
    "random": frozenset({"randint", "uniform", "random", "choice"}),
    "time": frozenset({"time", "strftime", "localtime", "gmtime"}),
}
_GLOBALS = {
    "__builtins__": {},
    "_bounded_mult": _bounded_mult,
    **_CALLABLES,
    **_MODULES,
}

# No Pow or shifts: they make huge integers from short input.
_ALLOWED_NODES = (
    ast.Expression,
    ast.Constant,
    ast.Name,
    ast.Load,
    ast.Store,
    ast.List,
    ast.Tuple,
    ast.Set,
    ast.Dict,
    ast.UnaryOp,
    ast.UAdd,
    ast.USub,
    ast.Not,
    ast.Invert,
    ast.BinOp,
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.FloorDiv,
    ast.Mod,
    ast.BitAnd,
    ast.BitOr,
    ast.BitXor,
    ast.BoolOp,
    ast.And,
    ast.Or,
    ast.Compare,
    ast.Eq,
    ast.NotEq,
    ast.Lt,
    ast.LtE,
    ast.Gt,
    ast.GtE,
    ast.In,
    ast.NotIn,
    ast.IfExp,
    ast.Call,
    ast.keyword,
    ast.Attribute,
    ast.ListComp,
    ast.comprehension,
)


def _reject(expression, reason):
    raise UnsafeExpressionError(
        "Template expression {!r} is not allowed: {}".format(expression, reason)
    )


def _validate(tree, expression):
    bound = {
        node.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
    }
    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED_NODES):
            _reject(expression, "{} is not supported".format(type(node).__name__))
        if isinstance(node, ast.Name):
            if node.id.startswith("_"):
                _reject(expression, "name {!r}".format(node.id))
            if isinstance(node.ctx, ast.Load) and node.id not in (
                bound | _CALLABLES.keys() | _MODULES.keys()
            ):
                _reject(expression, "unknown name {!r}".format(node.id))
        elif isinstance(node, ast.Attribute):
            if not (
                isinstance(node.value, ast.Name)
                and node.attr in _ATTRIBUTES.get(node.value.id, ())
            ):
                _reject(expression, "attribute {!r}".format(node.attr))
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                if func.id not in _CALLABLES:
                    _reject(expression, "call to {!r}".format(func.id))
            elif not isinstance(func, ast.Attribute):
                _reject(expression, "only named functions can be called")
        elif isinstance(node, ast.keyword):
            if node.arg is None:
                _reject(expression, "** arguments")
        elif isinstance(node, ast.comprehension):
            if node.is_async:
                _reject(expression, "async comprehension")


@functools.lru_cache(maxsize=256)
def _compile(expression):
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError as e:
        _reject(expression, e.msg)
    _validate(tree, expression)
    tree = _BoundMultiplication().visit(tree)
    ast.fix_missing_locations(tree)
    return compile(tree, "<template expression>", "eval")


def check_expression(expression):
    """Raise UnsafeExpressionError unless expression is in the allowed subset."""
    _compile(expression)


def safe_eval(expression):
    """Evaluate a template expression in the restricted subset.

    :raises UnsafeExpressionError: the expression is not allowed.
    """
    return eval(_compile(expression), dict(_GLOBALS))


def load_allowed_class(path, allowed_prefixes, base_class=None):
    """Import and return the class named by a dotted path from a template.

    The class must be defined in a module under one of ``allowed_prefixes``
    (for example ``"conpot.emulators."``) and, if given, subclass
    ``base_class``. Nothing is instantiated here.

    :raises ValueError: the path is not allowed or does not name a class.
    """
    module_name, _, class_name = path.rpartition(".")
    if not module_name or not class_name:
        raise ValueError("{!r} is not a module.Class path".format(path))
    if not any((module_name + ".").startswith(prefix) for prefix in allowed_prefixes):
        raise ValueError(
            "{!r} is not allowed; classes must be under {}".format(
                path, ", ".join(allowed_prefixes)
            )
        )
    if any(part.startswith("_") for part in path.split(".")):
        raise ValueError("{!r} is not allowed: private name".format(path))
    module = importlib.import_module(module_name)
    cls = getattr(module, class_name, None)
    if not isinstance(cls, type):
        raise ValueError("{!r} is not a class".format(path))
    # Reject classes that an allowed module only imported from elsewhere.
    if not any(
        (cls.__module__ + ".").startswith(prefix) for prefix in allowed_prefixes
    ):
        raise ValueError(
            "{!r} is defined in {}, which is not allowed".format(path, cls.__module__)
        )
    if base_class is not None and not issubclass(cls, base_class):
        raise ValueError(
            "{!r} is not a subclass of {}".format(path, base_class.__name__)
        )
    return cls
