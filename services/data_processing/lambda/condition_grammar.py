# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Condition grammar for FWE CONDITION_BASED campaigns (spec 2026-12-02 §D2, D3, D10).

Public API
----------
parse_condition_tree(expr, *, manifest_signal_ids, string_signal_ids)
    Returns (tree, depth, signal_ids, window_periods) or raises ConditionError.

ConditionError
    ValueError subclass with a `code` attribute.
"""
from __future__ import annotations

import math
import re

# ---------------------------------------------------------------------------
# Public error class
# ---------------------------------------------------------------------------

class ConditionError(ValueError):
    """Raised by parse_condition_tree on any validation failure.

    Attributes
    ----------
    code : str
        Machine-readable code, e.g. ``CONDITION_SYNTAX``.
    """

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_SIGNAL_ID_MAX: int = 2 ** 31 - 1
_MAX_EXPR_LEN: int = 2048
_MAX_NESTING: int = 32
_MAX_DEPTH: int = 10
_WINDOW_PERIOD_MIN: int = 100
_WINDOW_PERIOD_MAX: int = 3_600_000

_WINDOW_NAMES: frozenset = frozenset({
    "last_window_min", "last_window_max", "last_window_avg",
    "prev_last_window_min", "prev_last_window_max", "prev_last_window_avg",
})
_MATH_UNARY: frozenset = frozenset({"abs", "ceil", "floor"})
_MATH_BINARY: frozenset = frozenset({"pow", "log"})
_MATH_VARIADIC: frozenset = frozenset({"min", "max"})
_MATH_FUNCS: frozenset = _MATH_UNARY | _MATH_BINARY | _MATH_VARIADIC
_BFUNC_NAME: str = "multi_rising_edge_trigger"
_CUSTOM_FUNC: str = "custom_function"

# custom_function(alias, ...) -> real function name
_CUSTOM_ALIASES: dict = {
    "abs": "abs", "ceil": "ceil", "floor": "floor",
    "pow": "pow", "log": "log", "min": "min", "max": "max",
    "MULTI_RISING_EDGE_TRIGGER": _BFUNC_NAME,
    "python": "python",
}

# custom_function('python', '<s3Prefix>', '<module>' [, arg]{0,8}) (spec p481 D3)
_PYTHON_ALIAS: str = "python"
_PYTHON_MAX_ARGS: int = 8
_RE_PYTHON_PREFIX = re.compile(r"scripts/[a-z0-9][a-z0-9-]{0,62}/", re.ASCII)
_RE_PYTHON_MODULE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}", re.ASCII)

# ---------------------------------------------------------------------------
# Token kinds
# ---------------------------------------------------------------------------

_T_NUMBER = "NUMBER"
_T_STRING = "STRING"
_T_NAME = "NAME"
_T_AND = "AND"
_T_OR = "OR"
_T_NOT = "NOT"
_T_CMP = "CMP"
_T_PLUS = "+"
_T_MINUS = "-"
_T_STAR = "*"
_T_SLASH = "/"
_T_LPAREN = "("
_T_RPAREN = ")"
_T_COMMA = ","
_T_EOF = "EOF"

# ---------------------------------------------------------------------------
# Compiled patterns (re.ASCII on every pattern)
# ---------------------------------------------------------------------------

_RE_NUMBER = re.compile(r"-?\d+(?:\.\d+)?", re.ASCII)
_RE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*", re.ASCII)
_RE_CMP = re.compile(r">=|<=|!=|==|[><]", re.ASCII)
_RE_STRING = re.compile(r"'([A-Za-z0-9_.\-]{1,64})'", re.ASCII)
# Any printable-ASCII string literal except a quote.  Only the s3Prefix and module
# positions of custom_function('python', ...) accept it; the parser's own prefix
# and module rules then decide (CONDITION_PYTHON_PREFIX / _MODULE).  Every other
# string still has to match _RE_STRING, checked right after tokenizing.
_RE_STRING_ANY = re.compile(r"'([\x20-\x26\x28-\x7e]*)'", re.ASCII)


class _Tok:
    __slots__ = ("kind", "value")

    def __init__(self, kind: str, value: str) -> None:
        self.kind = kind
        self.value = value


# ---------------------------------------------------------------------------
# Iterative tokenizer
# ---------------------------------------------------------------------------

def _tokenize(text: str) -> list:
    """Iterative tokenizer; returns a list of _Tok ending with _T_EOF."""
    tokens: list = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]

        if c in " \t\n\r\f\v":
            i += 1
            continue

        if ord(c) > 127:
            raise ConditionError("CONDITION_SYNTAX",
                "conditionExpression: non-ASCII character in expression")

        # CMP operators (try multi-char first)
        m = _RE_CMP.match(text, i)
        if m:
            tokens.append(_Tok(_T_CMP, m.group()))
            i = m.end()
            continue

        if c == '&':
            if i + 1 < n and text[i + 1] == '&':
                tokens.append(_Tok(_T_AND, "&&"))
                i += 2
                continue
            raise ConditionError("CONDITION_SYNTAX",
                "conditionExpression: unexpected '&'")

        if c == '|':
            if i + 1 < n and text[i + 1] == '|':
                tokens.append(_Tok(_T_OR, "||"))
                i += 2
                continue
            raise ConditionError("CONDITION_SYNTAX",
                "conditionExpression: unexpected '|'")

        if c == '!':
            tokens.append(_Tok(_T_NOT, "!"))
            i += 1
            continue

        # Negative number: '-' immediately (no space) followed by digit
        if c == '-' and i + 1 < n and text[i + 1].isdigit():
            m = _RE_NUMBER.match(text, i)
            if m:
                tokens.append(_Tok(_T_NUMBER, m.group()))
                i = m.end()
                continue

        if c == '-':
            tokens.append(_Tok(_T_MINUS, "-"))
            i += 1
            continue

        if c in "+*/(),":
            tokens.append(_Tok(c, c))
            i += 1
            continue

        if c == "'":
            m = _RE_STRING_ANY.match(text, i)
            if m:
                tokens.append(_Tok(_T_STRING, m.group(1)))
                i = m.end()
                continue
            raise ConditionError("CONDITION_SYNTAX",
                "conditionExpression: invalid string literal "
                "(use 'A-Za-z0-9_.-', 1-64 chars)")

        if c.isdigit():
            m = _RE_NUMBER.match(text, i)
            if m:
                tokens.append(_Tok(_T_NUMBER, m.group()))
                i = m.end()
                continue

        if c.isalpha() or c == '_':
            m = _RE_NAME.match(text, i)
            if m:
                name = m.group()
                if name == "AND":
                    tokens.append(_Tok(_T_AND, name))
                elif name == "OR":
                    tokens.append(_Tok(_T_OR, name))
                elif name == "NOT":
                    tokens.append(_Tok(_T_NOT, name))
                else:
                    tokens.append(_Tok(_T_NAME, name))
                i = m.end()
                continue

        raise ConditionError("CONDITION_SYNTAX",
            f"conditionExpression: unexpected character {c!r}")

    tokens.append(_Tok(_T_EOF, ""))
    _check_string_tokens(tokens)
    return tokens


def _check_string_tokens(tokens: list) -> None:
    """Refuse string literals outside the python prefix/module slots that break _RE_STRING.

    Keeps the pre-p481 rule (CONDITION_SYNTAX at tokenize time) for every other string.
    """
    free: set = set()
    n = len(tokens)
    for i in range(n - 4):
        if (tokens[i].kind == _T_NAME and tokens[i].value == _CUSTOM_FUNC
                and tokens[i + 1].kind == _T_LPAREN
                and tokens[i + 2].kind == _T_STRING and tokens[i + 2].value == _PYTHON_ALIAS
                and tokens[i + 3].kind == _T_COMMA):
            free.add(i + 4)  # s3Prefix
            if i + 6 < n and tokens[i + 4].kind == _T_STRING and tokens[i + 5].kind == _T_COMMA:
                free.add(i + 6)  # module
    for i, t in enumerate(tokens):
        if t.kind == _T_STRING and i not in free and not _RE_STRING.fullmatch(f"'{t.value}'"):
            raise ConditionError("CONDITION_SYNTAX",
                "conditionExpression: invalid string literal "
                "(use 'A-Za-z0-9_.-', 1-64 chars)")


# ---------------------------------------------------------------------------
# Recursive-descent parser
# ---------------------------------------------------------------------------

class _Parser:
    def __init__(
        self,
        tokens: list,
        manifest_signal_ids: frozenset,
        string_signal_ids: frozenset,
    ) -> None:
        self.tokens = tokens
        self.pos = 0
        self._manifest = manifest_signal_ids
        self._strings = string_signal_ids
        self._nesting = 0

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _cur(self) -> _Tok:
        return self.tokens[self.pos]

    def _consume(self) -> _Tok:
        t = self.tokens[self.pos]
        self.pos += 1
        return t

    def _expect(self, kind: str) -> _Tok:
        t = self._cur()
        if t.kind != kind:
            raise ConditionError("CONDITION_SYNTAX",
                f"conditionExpression: expected {kind!r}, got {t.kind!r} "
                f"({t.value[:64]!r})")
        return self._consume()

    def _enter_nesting(self) -> None:
        self._nesting += 1
        if self._nesting > _MAX_NESTING:
            raise ConditionError("CONDITION_NESTING",
                f"conditionExpression: exceeds {_MAX_NESTING} levels of nesting")
        # No recursion-limit guard: the per-node _check_built_depth calls
        # inside parse_term / parse_sum / parse_not refuse before the tree
        # reaches depth 11, keeping recursion bounded at the default limit.

    def _leave_nesting(self) -> None:
        self._nesting -= 1

    def _check_built_depth(self, node: dict) -> None:
        """Refuse with CONDITION_DEPTH if *node*'s built depth exceeds MAX_DEPTH.

        Called immediately after every composite node is assembled so that no
        later recursive pass ever processes a tree deeper than MAX_DEPTH.
        """
        d = _tree_depth(node)
        if d > _MAX_DEPTH:
            raise ConditionError("CONDITION_DEPTH",
                f"conditionExpression: built tree depth {d} exceeds the "
                f"{_MAX_DEPTH}-level limit (F1)")

    # ------------------------------------------------------------------
    # Grammar productions
    # ------------------------------------------------------------------

    def parse_expr(self) -> dict:
        node = self.parse_or()
        if self._cur().kind != _T_EOF:
            raise ConditionError("CONDITION_SYNTAX",
                "conditionExpression: unexpected token after expression end")
        return node

    def parse_or(self) -> dict:
        children: list = []
        self._flatten_or(children, self.parse_and())
        while self._cur().kind == _T_OR:
            self._consume()
            self._flatten_or(children, self.parse_and())
        if len(children) == 1:
            return children[0]
        # Per-child check: refuse if any direct child is already too deep.
        # This fires regardless of nesting since a child at depth >= MAX_DEPTH
        # would leave no room for even this list node.
        _max_child = max(_tree_depth(c) for c in children)
        if 1 + _max_child > _MAX_DEPTH:
            raise ConditionError("CONDITION_DEPTH",
                f"conditionExpression: built tree depth {1 + _max_child} exceeds the "
                f"{_MAX_DEPTH}-level limit (F1)")
        node = {"or": children}
        # Full balanced-depth check only once the list can no longer grow:
        # at nesting level 0 this OR will not be absorbed into a sibling OR
        # via flattening.  Inside a paren group (_nesting > 0) a sibling OR
        # context may still extract these children, so defer the check there.
        if self._nesting == 0:
            self._check_built_depth(node)
        return node

    def _flatten_or(self, children: list, node: dict) -> None:
        if isinstance(node, dict) and "or" in node:
            children.extend(node["or"])
        else:
            children.append(node)

    def parse_and(self) -> dict:
        children: list = []
        self._flatten_and(children, self.parse_not())
        while self._cur().kind == _T_AND:
            self._consume()
            self._flatten_and(children, self.parse_not())
        if len(children) == 1:
            return children[0]
        # Per-child check: refuse if any direct child is already too deep.
        _max_child = max(_tree_depth(c) for c in children)
        if 1 + _max_child > _MAX_DEPTH:
            raise ConditionError("CONDITION_DEPTH",
                f"conditionExpression: built tree depth {1 + _max_child} exceeds the "
                f"{_MAX_DEPTH}-level limit (F1)")
        node = {"and": children}
        # Full balanced-depth check only when this AND list can no longer grow:
        # at _nesting == 0 it won't be absorbed by a sibling AND via flattening.
        if self._nesting == 0:
            self._check_built_depth(node)
        return node

    def _flatten_and(self, children: list, node: dict) -> None:
        if isinstance(node, dict) and "and" in node:
            children.extend(node["and"])
        else:
            children.append(node)

    def parse_not(self) -> dict:
        """Iterative NOT chain; refuses when the chain length exceeds MAX_DEPTH."""
        not_count = 0
        while self._cur().kind == _T_NOT:
            self._consume()
            not_count += 1
            if not_count > _MAX_DEPTH:
                raise ConditionError("CONDITION_DEPTH",
                    f"conditionExpression: NOT chain of {not_count} exceeds the "
                    f"{_MAX_DEPTH}-level depth limit")
        node = self.parse_cmp()
        for _ in range(not_count):
            node = {"not": node}
            self._check_built_depth(node)
        return node

    def parse_cmp(self) -> dict:
        left = self.parse_sum()
        t = self._cur()
        if t.kind == _T_CMP:
            op = self._consume().value
            right = self.parse_sum()
            if self._cur().kind == _T_CMP:
                raise ConditionError("CONDITION_SYNTAX",
                    "conditionExpression: chained comparisons like a < b < c are not allowed")
            node = {"cmp": op, "left": left, "right": right}
            self._check_built_depth(node)
            return node
        return left  # bare sum; type-check catches it if the root is not boolean

    def parse_sum(self) -> dict:
        left = self.parse_term()
        chain_len = 0
        while self._cur().kind in (_T_PLUS, _T_MINUS):
            chain_len += 1
            if chain_len > _MAX_DEPTH:
                raise ConditionError("CONDITION_DEPTH",
                    f"conditionExpression: arithmetic chain exceeds the "
                    f"{_MAX_DEPTH}-level depth limit")
            op = self._consume().value
            right = self.parse_term()
            left = {"arith": op, "left": left, "right": right}
            self._check_built_depth(left)
        return left

    def parse_term(self) -> dict:
        left = self.parse_factor()
        chain_len = 0
        while self._cur().kind in (_T_STAR, _T_SLASH):
            chain_len += 1
            if chain_len > _MAX_DEPTH:
                raise ConditionError("CONDITION_DEPTH",
                    f"conditionExpression: arithmetic chain exceeds the "
                    f"{_MAX_DEPTH}-level depth limit")
            op = self._consume().value
            right = self.parse_factor()
            left = {"arith": op, "left": left, "right": right}
            self._check_built_depth(left)
        return left

    def parse_factor(self) -> dict:  # noqa: C901
        t = self._cur()

        if t.kind == _T_NUMBER:
            self._consume()
            v = float(t.value)
            if not math.isfinite(v):
                raise ConditionError("CONDITION_VALUE_RANGE",
                    "conditionExpression: constant value is too large to represent")
            return {"const": v}

        if t.kind == _T_STRING:
            # String literal outside mret — allowed by parser; type-check rejects it
            self._consume()
            return {"name_literal": t.value}

        if t.kind == _T_LPAREN:
            self._consume()
            self._enter_nesting()
            node = self.parse_or()
            self._leave_nesting()
            self._expect(_T_RPAREN)
            return node

        if t.kind == _T_NAME:
            name = t.value
            if name == "signal":
                return self._parse_signal()
            if name in _WINDOW_NAMES:
                return self._parse_window(name)
            if name in _MATH_FUNCS:
                return self._parse_nfunc(name)
            if name == _BFUNC_NAME:
                return self._parse_mret()
            if name == _CUSTOM_FUNC:
                return self._parse_custom_func()
            # Unknown name: function call or bare identifier?
            next_kind = self.tokens[self.pos + 1].kind if self.pos + 1 < len(self.tokens) else _T_EOF
            if next_kind == _T_LPAREN:
                self._consume()  # consume the name
                raise ConditionError("CONDITION_FUNCTION_UNSUPPORTED",
                    f"conditionExpression: unknown function {name[:64]!r}")
            raise ConditionError("CONDITION_SYNTAX",
                f"conditionExpression: unexpected identifier {name[:64]!r}")

        raise ConditionError("CONDITION_SYNTAX",
            f"conditionExpression: unexpected token {t.kind!r} ({t.value[:64]!r})")

    # ------------------------------------------------------------------
    # Leaf parsers
    # ------------------------------------------------------------------

    def _parse_signal(self) -> dict:
        self._consume()  # 'signal'
        self._expect(_T_LPAREN)
        t = self._expect(_T_NUMBER)
        # Signal IDs are plain non-negative integers (grammar: ID := DIGITS)
        if '-' in t.value or '.' in t.value:
            raise ConditionError("CONDITION_SYNTAX",
                "conditionExpression: signal() ID must be a positive integer, not "
                f"{t.value[:64]!r}")
        sig_id = int(t.value)
        if sig_id < 1 or sig_id > _SIGNAL_ID_MAX:
            raise ConditionError("SIGNAL_ID_RANGE",
                f"conditionExpression: signal ID {str(sig_id)[:64]} out of range "
                f"[1, {_SIGNAL_ID_MAX}]")
        # Signal-existence checks (only when caller provided non-empty sets)
        if sig_id in self._strings:
            raise ConditionError("CONDITION_SIGNAL_STRING",
                f"conditionExpression: signal {sig_id} is a STRING signal and "
                "cannot be used in numeric conditions")
        if self._manifest and sig_id not in self._manifest:
            raise ConditionError("CONDITION_SIGNAL_UNDECODABLE",
                f"conditionExpression: signal {sig_id} is not in the manifest "
                "(the condition can never fire)")
        self._expect(_T_RPAREN)
        return {"signal": sig_id}

    def _parse_window(self, name: str) -> dict:
        self._consume()  # name token
        self._enter_nesting()
        self._expect(_T_LPAREN)
        # First arg: signal(...)
        if self._cur().kind != _T_NAME or self._cur().value != "signal":
            raise ConditionError("CONDITION_SYNTAX",
                f"conditionExpression: {name}() first argument must be signal(...)")
        signal_node = self._parse_signal()
        self._expect(_T_COMMA)
        # Second arg: window period (integer)
        t = self._expect(_T_NUMBER)
        try:
            period = int(t.value)
        except ValueError:
            raise ConditionError("CONDITION_SYNTAX",
                f"conditionExpression: {name}() period must be an integer")
        if period < _WINDOW_PERIOD_MIN or period > _WINDOW_PERIOD_MAX:
            raise ConditionError("CONDITION_VALUE_RANGE",
                f"conditionExpression: {name}() period {str(period)[:64]} out of range "
                f"[{_WINDOW_PERIOD_MIN}, {_WINDOW_PERIOD_MAX}]")
        self._expect(_T_RPAREN)
        self._leave_nesting()
        return {"window": name.upper(), "signal": signal_node["signal"], "periodMs": period}

    def _parse_nfunc(self, name: str) -> dict:
        self._consume()  # name token
        self._enter_nesting()
        self._expect(_T_LPAREN)
        args = self._nfunc_args(name)
        self._expect(_T_RPAREN)
        self._leave_nesting()
        node = {"fn": name, "args": args}
        self._check_built_depth(node)
        return node

    def _nfunc_args(self, name: str) -> list:
        """Parse arguments for a named math function and return the arg list."""
        if self._cur().kind == _T_RPAREN:
            raise ConditionError("CONDITION_ARITY",
                f"conditionExpression: {name}() requires at least 1 argument, got 0")

        if name in _MATH_UNARY:  # abs, ceil, floor: exactly 1
            args = [self.parse_sum()]
            if self._cur().kind == _T_COMMA:
                raise ConditionError("CONDITION_ARITY",
                    f"conditionExpression: {name}() requires exactly 1 argument")
            return args

        if name in _MATH_BINARY:  # pow, log: exactly 2
            args = [self.parse_sum()]
            if self._cur().kind != _T_COMMA:
                raise ConditionError("CONDITION_ARITY",
                    f"conditionExpression: {name}() requires exactly 2 arguments")
            self._consume()
            args.append(self.parse_sum())
            if self._cur().kind == _T_COMMA:
                raise ConditionError("CONDITION_ARITY",
                    f"conditionExpression: {name}() requires exactly 2 arguments")
            return args

        # min, max: 2 or more
        args = [self.parse_sum()]
        while self._cur().kind == _T_COMMA:
            self._consume()
            args.append(self.parse_sum())
        if len(args) < 2:
            raise ConditionError("CONDITION_ARITY",
                f"conditionExpression: {name}() requires at least 2 arguments")
        return args

    def _parse_mret(self) -> dict:
        """Parse multi_rising_edge_trigger(NAME, cond [, NAME, cond]*)."""
        self._consume()  # _BFUNC_NAME token
        self._enter_nesting()
        self._expect(_T_LPAREN)

        if self._cur().kind == _T_RPAREN:
            raise ConditionError("CONDITION_ARITY",
                f"conditionExpression: {_BFUNC_NAME}() requires at least one "
                "(name, condition) pair")

        pairs: list = []
        seen_names: set = set()
        while True:
            # Expect string name
            if self._cur().kind != _T_STRING:
                if pairs:
                    raise ConditionError("CONDITION_ARITY",
                        f"conditionExpression: {_BFUNC_NAME}() expected string "
                        f"name, got {self._cur().kind!r}")
                raise ConditionError("CONDITION_SYNTAX",
                    f"conditionExpression: {_BFUNC_NAME}() first argument must "
                    "be a string name like 'ALARM'")
            trig_name = self._consume().value
            if trig_name in seen_names:
                raise ConditionError("CONDITION_TRIGGER_DUPLICATE",
                    f"conditionExpression: duplicate trigger name {trig_name!r} "
                    f"in {_BFUNC_NAME}()")
            seen_names.add(trig_name)
            # Expect comma before condition
            if self._cur().kind != _T_COMMA:
                raise ConditionError("CONDITION_ARITY",
                    f"conditionExpression: {_BFUNC_NAME}() expected ',' after "
                    f"name {trig_name!r}")
            self._consume()
            cond = self.parse_or()
            pairs.append([trig_name, cond])
            if self._cur().kind != _T_COMMA:
                break
            self._consume()

        self._expect(_T_RPAREN)
        self._leave_nesting()
        node = {"mret": pairs}
        self._check_built_depth(node)
        return node

    def _parse_custom_func(self) -> dict:
        """Parse custom_function('alias', ...) → delegates to nfunc or mret."""
        self._consume()  # 'custom_function'
        self._enter_nesting()
        self._expect(_T_LPAREN)

        if self._cur().kind != _T_STRING:
            raise ConditionError("CONDITION_SYNTAX",
                "conditionExpression: custom_function() first argument must be "
                "a string alias")
        alias = self._consume().value

        if alias not in _CUSTOM_ALIASES:
            raise ConditionError("CONDITION_FUNCTION_UNSUPPORTED",
                f"conditionExpression: custom_function({alias!r}) is not a "
                "known function")
        real_name = _CUSTOM_ALIASES[alias]

        if real_name == _PYTHON_ALIAS:
            return self._parse_python_args()

        self._expect(_T_COMMA)

        if real_name == _BFUNC_NAME:
            # Parse MRET args (already past 'custom_function(' and alias ',')
            pairs: list = []
            seen_names: set = set()
            while True:
                if self._cur().kind != _T_STRING:
                    if pairs:
                        raise ConditionError("CONDITION_ARITY",
                            f"conditionExpression: {real_name}() expected string name")
                    raise ConditionError("CONDITION_SYNTAX",
                        f"conditionExpression: {real_name}() expected string name")
                trig_name = self._consume().value
                if trig_name in seen_names:
                    raise ConditionError("CONDITION_TRIGGER_DUPLICATE",
                        f"conditionExpression: duplicate trigger name {trig_name!r}")
                seen_names.add(trig_name)
                if self._cur().kind != _T_COMMA:
                    raise ConditionError("CONDITION_ARITY",
                        f"conditionExpression: {real_name}() expected ',' after name")
                self._consume()
                cond = self.parse_or()
                pairs.append([trig_name, cond])
                if self._cur().kind != _T_COMMA:
                    break
                self._consume()
            self._expect(_T_RPAREN)
            self._leave_nesting()
            node = {"mret": pairs}
            self._check_built_depth(node)
            return node

        # Math function
        args = self._nfunc_args(real_name)
        self._expect(_T_RPAREN)
        self._leave_nesting()
        node = {"fn": real_name, "args": args}
        self._check_built_depth(node)
        return node

    def _python_arg_count(self) -> int:
        """Top-level commas from the cursor to the call's closing ')' (no tokens consumed)."""
        depth = 0
        count = 0
        for t in self.tokens[self.pos:]:
            if t.kind == _T_LPAREN:
                depth += 1
            elif t.kind == _T_RPAREN:
                if depth == 0:
                    break
                depth -= 1
            elif t.kind == _T_COMMA and depth == 0:
                count += 1
            elif t.kind == _T_EOF:
                break
        return count

    def _parse_python_args(self) -> dict:
        """Parse the rest of custom_function('python', '<s3Prefix>', '<module>' [, arg]{0,8}).

        Called just after the 'python' alias; nesting was entered by the caller.
        """
        def _python_string(what: str) -> str:
            if self._cur().kind != _T_COMMA:
                raise ConditionError("CONDITION_ARITY",
                    f"conditionExpression: custom_function('python') requires a {what}")
            self._consume()
            if self._cur().kind != _T_STRING:
                raise ConditionError("CONDITION_ARITY",
                    f"conditionExpression: custom_function('python') {what} must be a string")
            return self._consume().value

        prefix = _python_string("script prefix")
        module = _python_string("module name")
        # Count the args before parsing them, so >8 args is CONDITION_ARITY even when an
        # arg would fail its own (signal) check first.
        if self._python_arg_count() > _PYTHON_MAX_ARGS:
            raise ConditionError("CONDITION_ARITY",
                f"conditionExpression: custom_function('python') takes at most "
                f"{_PYTHON_MAX_ARGS} arguments after the module")
        if not _RE_PYTHON_PREFIX.fullmatch(prefix):
            raise ConditionError("CONDITION_PYTHON_PREFIX",
                f"conditionExpression: python script prefix {prefix[:80]!r} must look like "
                "'scripts/<name>/' (lower-case letters, digits and '-')")
        if not _RE_PYTHON_MODULE.fullmatch(module):
            raise ConditionError("CONDITION_PYTHON_MODULE",
                f"conditionExpression: python module {module[:64]!r} must be a Python "
                "identifier of at most 64 characters")

        args: list = []
        while self._cur().kind == _T_COMMA:
            self._consume()
            if len(args) == _PYTHON_MAX_ARGS:  # unreachable after _python_arg_count; kept as a guard
                raise ConditionError("CONDITION_ARITY",
                    f"conditionExpression: custom_function('python') takes at most "
                    f"{_PYTHON_MAX_ARGS} arguments after the module")
            args.append(self.parse_or())
        self._expect(_T_RPAREN)
        self._leave_nesting()
        node = {"python": {"s3Prefix": prefix, "module": module, "args": args}}
        self._check_built_depth(node)
        return node


# ---------------------------------------------------------------------------
# Type classification
# ---------------------------------------------------------------------------

def _type_of(node: object) -> str:
    """Return 'bool', 'num', or 'str' for a parse-tree node."""
    if not isinstance(node, dict):
        return "num"
    k = next(iter(node))
    if k in ("and", "or", "not", "cmp", "mret", "python"):
        return "bool"
    if k in ("signal", "const", "arith", "fn", "window"):
        return "num"
    if k == "name_literal":
        return "str"
    return "num"


def _type_check(node: dict) -> None:  # noqa: C901
    """Recursively type-check a parse tree. Raises ConditionError on violations."""
    if not isinstance(node, dict):
        return
    if "and" in node or "or" in node:
        op = "and" if "and" in node else "or"
        for child in node[op]:
            if _type_of(child) != "bool":
                raise ConditionError("CONDITION_TYPE",
                    f"conditionExpression: {op.upper()} operands must be boolean "
                    "(use a comparison, e.g. signal(2) == 1)")
            _type_check(child)
    elif "not" in node:
        child = node["not"]
        if _type_of(child) != "bool":
            raise ConditionError("CONDITION_TYPE",
                "conditionExpression: NOT operand must be boolean "
                "(use a comparison, e.g. NOT signal(2) == 1)")
        _type_check(child)
    elif "cmp" in node:
        for side in (node["left"], node["right"]):
            t = _type_of(side)
            if t == "bool":
                raise ConditionError("CONDITION_TYPE",
                    "conditionExpression: comparison operands must be numeric, "
                    "not boolean")
            if t == "str":
                raise ConditionError("CONDITION_TYPE",
                    "conditionExpression: string names can only appear as "
                    "multi_rising_edge_trigger() arguments")
            _type_check(side)
    elif "arith" in node:
        for side in (node["left"], node["right"]):
            if _type_of(side) != "num":
                raise ConditionError("CONDITION_TYPE",
                    "conditionExpression: arithmetic operands must be numeric")
            _type_check(side)
    elif "fn" in node:
        for arg in node["args"]:
            if _type_of(arg) != "num":
                raise ConditionError("CONDITION_TYPE",
                    f"conditionExpression: {node['fn']}() arguments must be numeric")
            _type_check(arg)
    elif "mret" in node:
        for _, cond in node["mret"]:
            if _type_of(cond) != "bool":
                raise ConditionError("CONDITION_TYPE",
                    f"conditionExpression: {_BFUNC_NAME}() conditions must be "
                    "boolean (use a comparison)")
            _type_check(cond)
    elif "python" in node:
        for arg in node["python"]["args"]:
            if _type_of(arg) not in ("num", "bool"):
                raise ConditionError("CONDITION_TYPE",
                    "conditionExpression: custom_function('python') arguments must be "
                    "numeric or boolean")
            _type_check(arg)


# ---------------------------------------------------------------------------
# Signal/window collection
# ---------------------------------------------------------------------------

def _collect(node: dict, signal_ids: set, window_periods: dict) -> None:
    """Collect signal IDs and window period sets from a tree."""
    if not isinstance(node, dict):
        return
    if "and" in node or "or" in node:
        for child in (node.get("and") or node.get("or")):
            _collect(child, signal_ids, window_periods)
    elif "not" in node:
        _collect(node["not"], signal_ids, window_periods)
    elif "cmp" in node:
        _collect(node["left"], signal_ids, window_periods)
        _collect(node["right"], signal_ids, window_periods)
    elif "arith" in node:
        _collect(node["left"], signal_ids, window_periods)
        _collect(node["right"], signal_ids, window_periods)
    elif "fn" in node:
        for a in node["args"]:
            _collect(a, signal_ids, window_periods)
    elif "mret" in node:
        for _, cond in node["mret"]:
            _collect(cond, signal_ids, window_periods)
    elif "python" in node:
        for a in node["python"]["args"]:
            _collect(a, signal_ids, window_periods)
    elif "window" in node:
        sig_id = node["signal"]
        signal_ids.add(sig_id)
        window_periods.setdefault(sig_id, set()).add(node["periodMs"])
    elif "signal" in node:
        signal_ids.add(node["signal"])


# ---------------------------------------------------------------------------
# Zero-divisor check
# ---------------------------------------------------------------------------

def _check_zero_div(node: dict) -> None:
    """Raise CONDITION_CONST_ZERO_DIV if any arith '/' has a constant 0 right side."""
    if not isinstance(node, dict):
        return
    if "arith" in node:
        if (node["arith"] == "/"
                and isinstance(node.get("right"), dict)
                and "const" in node["right"]
                and node["right"]["const"] == 0.0):
            raise ConditionError("CONDITION_CONST_ZERO_DIV",
                "conditionExpression: constant divisor of zero")
        _check_zero_div(node.get("left"))
        _check_zero_div(node.get("right"))
    elif "and" in node or "or" in node:
        for child in (node.get("and") or node.get("or")):
            _check_zero_div(child)
    elif "not" in node:
        _check_zero_div(node["not"])
    elif "cmp" in node:
        _check_zero_div(node["left"])
        _check_zero_div(node["right"])
    elif "fn" in node:
        for a in node["args"]:
            _check_zero_div(a)
    elif "mret" in node:
        for _, cond in node["mret"]:
            _check_zero_div(cond)
    elif "python" in node:
        for a in node["python"]["args"]:
            _check_zero_div(a)


# ---------------------------------------------------------------------------
# Built-depth (balanced binary tree per spec D3)
# ---------------------------------------------------------------------------

def _tree_depth(node: object) -> int:
    """Return the built depth of a node (spec D3: n-ary and/or use balanced build)."""
    if not isinstance(node, dict):
        return 0
    if "and" in node or "or" in node:
        children = node.get("and") or node.get("or")
        return _balanced_depth(children)
    if "not" in node:
        return 1 + _tree_depth(node["not"])
    if "cmp" in node:
        return 1 + max(_tree_depth(node["left"]), _tree_depth(node["right"]))
    if "arith" in node:
        return 1 + max(_tree_depth(node["left"]), _tree_depth(node["right"]))
    if "fn" in node:
        args = node["args"]
        return 1 + (max(_tree_depth(a) for a in args) if args else 0)
    if "mret" in node:
        pairs = node["mret"]
        return 1 + (max(_tree_depth(c) for _, c in pairs) if pairs else 0)
    if "python" in node:
        args = node["python"]["args"]
        return 1 + max([1] + [_tree_depth(a) for a in args])
    # Leaf nodes: signal, const, window, name_literal
    return 1


def _balanced_depth(children: list) -> int:
    """Depth of the balanced binary build of n children (spec D3)."""
    n = len(children)
    if n == 0:
        return 0
    if n == 1:
        return _tree_depth(children[0])
    half = (n + 1) // 2  # ceil(n / 2)
    return 1 + max(_balanced_depth(children[:half]), _balanced_depth(children[half:]))


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def parse_condition_tree(
    expr: str,
    *,
    manifest_signal_ids: object,
    string_signal_ids: object,
) -> tuple:
    """Parse a FWE condition expression.

    Parameters
    ----------
    expr:
        The raw ``conditionExpression`` string.
    manifest_signal_ids:
        Signal IDs the decoder manifest can decode.  When non-empty, any
        signal absent from this set raises ``CONDITION_SIGNAL_UNDECODABLE``.
        Pass ``frozenset()`` to skip the manifest check.
    string_signal_ids:
        Signal IDs whose data type is STRING.  Any such signal in an
        expression raises ``CONDITION_SIGNAL_STRING``.

    Returns
    -------
    tuple
        ``(tree, depth, signal_ids, window_periods)`` where:
        - ``tree``: parse tree dict (spec D2 format, n-ary and/or)
        - ``depth``: built depth (balanced binary, spec D3)
        - ``signal_ids``: set of integer signal IDs found
        - ``window_periods``: dict mapping signal_id -> set of window periods

    Raises
    ------
    ConditionError
        On any grammar, type, limit, or signal constraint violation.
    """
    if not isinstance(expr, str) or not expr.strip():
        raise ConditionError("CONDITION_MISSING",
            "conditionExpression is empty")

    if len(expr) > _MAX_EXPR_LEN:
        raise ConditionError("CONDITION_TOO_LONG",
            f"conditionExpression exceeds {_MAX_EXPR_LEN} characters")

    # 1. Tokenize (iterative)
    tokens = _tokenize(expr)

    # 2. Parse (recursive descent; nesting bound checked before each descent)
    parser = _Parser(tokens, frozenset(manifest_signal_ids), frozenset(string_signal_ids))
    tree = parser.parse_expr()

    # 3. Root must be boolean
    if _type_of(tree) != "bool":
        raise ConditionError("CONDITION_TYPE",
            "conditionExpression: the whole expression must be boolean "
            "(use a comparison operator, e.g. signal(40) > 0.3)")

    # 4. Type-check the whole tree
    _type_check(tree)

    # 5. Collect signals and window periods
    signal_ids: set = set()
    window_periods: dict = {}
    _collect(tree, signal_ids, window_periods)

    # 6. At least one signal required
    if not signal_ids:
        raise ConditionError("CONDITION_NO_SIGNAL",
            "conditionExpression: at least one signal() is required")

    # 7. Constant zero divisor check
    _check_zero_div(tree)

    # 8. Window period conflict (same signal, different periods)
    for sig_id, periods in window_periods.items():
        if len(periods) > 1:
            sorted_p = sorted(periods)
            raise ConditionError("WINDOW_PERIOD_CONFLICT",
                f"conditionExpression: signal {sig_id} used with multiple "
                f"window periods {sorted_p}")

    # 9. Built-depth check
    depth = _tree_depth(tree)
    if depth > _MAX_DEPTH:
        raise ConditionError("CONDITION_DEPTH",
            f"conditionExpression: built tree depth {depth} exceeds the "
            f"{_MAX_DEPTH}-level limit (F1)")

    return tree, depth, signal_ids, window_periods
