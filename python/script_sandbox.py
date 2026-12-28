"""Sandboxed compile/exec for user strategy scripts.

A user script is ordinary Python that defines `decide(ctx)` (plus optional
`on_start(state)` / `on_fill(position, state)` / `on_settle(position, state)`
hooks). In the default sandboxed mode the script is validated at the AST
level BEFORE it is compiled: no imports, no dunder access, no classes, and
every free name must resolve to something the sandbox injects (curated
builtins, `math`, `statistics`, `state`, `log`, `ctx`). Execution is wrapped
in a line-count + wall-clock budget (sys.settrace) so a busy-loop script is
killed deterministically instead of wedging the engine loop.

HONESTY: this is a guardrail against accidental damage and naive-malicious
scripts, not a hard security boundary — CPython sandboxes are escapable by a
determined attacker. Trusted mode ("full Python") skips the AST validation
entirely and runs with the same privileges as the trading engine, in the
process that holds the decrypted Kalshi API key. The UI says exactly that before
letting a user flip a script to trusted.
"""
from __future__ import annotations

import ast
import builtins as _builtins
import hashlib
import math
import statistics
import sys
import time
from typing import Any, Callable, Optional

MAX_CODE_BYTES = 128 * 1024
# The end of the import error below. Trusted mode exists in the app (the
# Sandboxed / Trusted switch on a script, Strategies page), so the hint is true
# for the user at the desk. An AI agent's scripts are always sandboxed, so
# mcp_workbench cuts exactly this text from what an agent reads.
# It used to read "flip the script to Trusted for full Python": the error a new
# user meets first told them to switch the sandbox off, with no word on what that means.
TRUSTED_HINT = ("; Trusted mode allows imports but takes the safety sandbox off, "
                "so use it only for code you wrote or have read")
HOOK_NAMES = ("decide", "manage", "decide_signal", "supervise",
              "on_start", "on_fill", "on_settle")
# A script must define at least one of these to DO anything.
ENTRY_HOOKS = ("decide", "manage", "decide_signal", "supervise")

# Line-event budget per hook call. ~200k trace events is far beyond any sane
# per-tick strategy computation but is hit in <100ms by a busy loop.
MAX_TRACE_EVENTS = 200_000


class ScriptError(Exception):
    """A script failed validation, compilation, or raised at runtime."""


class ScriptBudgetExceeded(ScriptError):
    """A hook call exceeded its CPU/time budget (busy loop guard)."""


# ───────── curated builtins ──────────────────────────────────────────────
# Whitelist-first: the validator rejects any free name not in this set (plus
# the injected globals), so the docs list below can never drift from what
# actually runs — the context pack renders it from this dict.

SAFE_BUILTINS: dict[str, Any] = {
    "abs": abs, "min": min, "max": max, "sum": sum, "len": len,
    "round": round, "sorted": sorted, "reversed": reversed,
    "enumerate": enumerate, "range": range, "zip": zip, "map": map,
    "filter": filter, "any": any, "all": all,
    "int": int, "float": float, "str": str, "bool": bool,
    "list": list, "dict": dict, "set": set, "tuple": tuple,
    "divmod": divmod, "pow": pow, "isinstance": isinstance,
    "repr": repr, "print": None,  # replaced per-script with the log() sink
    # exceptions so try/except/raise work
    "Exception": Exception, "ValueError": ValueError, "TypeError": TypeError,
    "KeyError": KeyError, "IndexError": IndexError,
    "ZeroDivisionError": ZeroDivisionError, "StopIteration": StopIteration,
    "ArithmeticError": ArithmeticError, "RuntimeError": RuntimeError,
    "True": True, "False": False, "None": None,
}

# Names the sandbox injects into every script's module globals.
INJECTED_GLOBALS = ("math", "statistics", "state", "log", "ctx")

_FORBIDDEN_CALLS = {
    "eval", "exec", "compile", "open", "input", "getattr", "setattr",
    "delattr", "vars", "globals", "locals", "type", "super", "breakpoint",
    "object", "memoryview", "bytearray", "bytes", "__import__", "help",
    "exit", "quit", "dir", "id", "hash", "iter", "next", "callable",
    "classmethod", "staticmethod", "property", "frozenset", "format",
}

# Non-underscore attributes that expose interpreter internals. The generic
# ".attr starts with '_'" rule below does NOT catch these, and they are a real
# escape: a *running* generator's `gi_frame.f_back` walks up into the sandbox's
# own caller frames, whose `f_builtins` is the REAL builtins dict (with
# __import__/eval/open) — i.e. full RCE, verified. So frame / generator /
# coroutine / traceback / function introspection attributes are denied by name.
# Also `.format`/`.format_map`: their format-spec reaches `__class__`/
# `__globals__` at RUNTIME, inside a string literal the AST never inspects, so
# they leak object internals past every other check. f-strings and `%` are fine
# — their fields are parsed into the AST and caught there.
_FORBIDDEN_ATTRS = {
    "f_back", "f_globals", "f_locals", "f_builtins", "f_code", "f_trace",
    "f_lineno", "f_lasti", "f_valuestack", "f_restricted",
    "gi_frame", "gi_code", "gi_yieldfrom", "gi_running", "gi_suspended",
    "cr_frame", "cr_code", "cr_await", "cr_running", "cr_origin", "cr_suspended",
    "ag_frame", "ag_code", "ag_await", "ag_running",
    "tb_frame", "tb_next", "tb_lasti", "tb_lineno",
    "func_globals", "func_code", "func_dict", "func_closure",
    "func_defaults", "func_builtins", "mro",
    "format", "format_map",
}


# ───────── header / metadata ─────────────────────────────────────────────


def parse_header(code: str) -> dict:
    """Read the `# krypt-script v1` metadata header from the top comment
    block: name / description lines. Missing header is not fatal (the save
    path fills defaults) but the AI import flow requires it."""
    meta = {"version": None, "name": "", "description": ""}
    for line in code.splitlines()[:15]:
        s = line.strip()
        if not s.startswith("#"):
            if s:  # first non-comment, non-blank line ends the header block
                break
            continue
        body = s.lstrip("#").strip()
        low = body.lower()
        if low.startswith("krypt-script"):
            meta["version"] = body.split()[-1] if len(body.split()) > 1 else "v1"
        elif low.startswith("name:"):
            meta["name"] = body[5:].strip()
        elif low.startswith("description:"):
            meta["description"] = body[12:].strip()
    return meta


def find_ctx_fields(code: str) -> list[str]:
    """Static scan of the ctx fields a script reads (`ctx["x"]` and
    `ctx.get("x")`), so validation can warn when a field isn't recorded in
    ticks (it would be None in backtest — fail-closed, same as rules)."""
    fields: set[str] = set()
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Subscript)
                and isinstance(node.value, ast.Name) and node.value.id == "ctx"
                and isinstance(node.slice, ast.Constant)
                and isinstance(node.slice.value, str)):
            fields.add(node.slice.value)
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "get"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "ctx"
                and node.args and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)):
            fields.add(node.args[0].value)
    return sorted(fields)


def find_key_reads(code: str, names) -> list[str]:
    """Which of `names` the script reads as a key of ANY variable: x["name"] or
    x.get("name"). find_ctx_fields only sees a variable spelt `ctx`, so the same
    read inside a helper, `def pick(c): c["quoteMs"]`, got no warning. Only for
    a short list of known names: on any name it would report state and position
    keys as fields."""
    names, found = set(names), set()
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    for node in ast.walk(tree):
        key = None
        if isinstance(node, ast.Subscript):
            key = node.slice
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
              and node.func.attr == "get" and node.args):
            key = node.args[0]
        if isinstance(key, ast.Constant) and key.value in names:
            found.add(key.value)
    return sorted(found)


# ───────── AST validation (sandboxed mode) ───────────────────────────────


def _bound_names(tree: ast.Module) -> set[str]:
    """Every name the script itself binds anywhere (coarse module-wide scope:
    good enough to decide whether a loaded name is the script's own)."""
    bound: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            bound.add(node.name)
            args = node.args
            for a in (args.args + args.posonlyargs + args.kwonlyargs):
                bound.add(a.arg)
            if args.vararg:
                bound.add(args.vararg.arg)
            if args.kwarg:
                bound.add(args.kwarg.arg)
        elif isinstance(node, ast.Lambda):
            args = node.args
            for a in (args.args + args.posonlyargs + args.kwonlyargs):
                bound.add(a.arg)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            bound.add(node.id)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bound.add(node.name)
        elif isinstance(node, (ast.comprehension,)):
            for t in ast.walk(node.target):
                if isinstance(t, ast.Name):
                    bound.add(t.id)
    return bound


def validate_sandboxed(code: str) -> list[str]:
    """AST whitelist validation for sandboxed scripts. Returns a list of
    human-readable errors (empty = valid). Whitelist-first: unknown free
    names are rejected here, at save time, not at 3am mid-trade."""
    errors: list[str] = []
    if len(code.encode("utf-8", "replace")) > MAX_CODE_BYTES:
        return [f"script exceeds {MAX_CODE_BYTES // 1024}KB"]
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        return [f"syntax error line {e.lineno}: {e.msg}"]

    for node in ast.walk(tree):
        line = getattr(node, "lineno", "?")
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            errors.append(
                f"line {line}: imports are not allowed in sandboxed scripts "
                f"(math and statistics are already available{TRUSTED_HINT})"
            )
        elif isinstance(node, ast.ClassDef):
            errors.append(f"line {line}: classes are not supported — use dicts and functions")
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            errors.append(f"line {line}: global/nonlocal is not allowed — use the `state` dict")
        elif isinstance(node, (ast.AsyncFunctionDef, ast.Await, ast.AsyncFor, ast.AsyncWith)):
            errors.append(f"line {line}: async syntax is not supported")
        elif isinstance(node, ast.Name):
            if node.id.startswith("__"):
                errors.append(f"line {line}: dunder name '{node.id}' is not allowed")
            elif node.id in _FORBIDDEN_CALLS:
                errors.append(f"line {line}: '{node.id}' is not available in sandboxed scripts")
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("_"):
                errors.append(
                    f"line {line}: underscore attribute '.{node.attr}' is not allowed"
                )
            elif node.attr in _FORBIDDEN_ATTRS:
                errors.append(
                    f"line {line}: attribute '.{node.attr}' is not allowed in "
                    "sandboxed scripts (use f-strings instead of .format; frame/"
                    "generator introspection is blocked)"
                )
        elif isinstance(node, ast.arg):
            if node.arg.startswith("__"):
                errors.append(f"line {line}: dunder argument '{node.arg}' is not allowed")
        elif isinstance(node, ast.keyword):
            if node.arg and node.arg.startswith("__"):
                errors.append(f"line {line}: dunder keyword '{node.arg}' is not allowed")

    if not errors:
        allowed = set(SAFE_BUILTINS) | set(INJECTED_GLOBALS)
        bound = _bound_names(tree)
        for node in ast.walk(tree):
            if (isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
                    and node.id not in allowed and node.id not in bound):
                errors.append(
                    f"line {getattr(node, 'lineno', '?')}: unknown name "
                    f"'{node.id}' (not a sandbox builtin and never assigned)"
                )

    # Contract check: at least one actionable hook at module level.
    defined = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
    if not defined & set(ENTRY_HOOKS):
        errors.append(
            "script must define at least one of: decide(ctx), "
            "manage(position, ctx), decide_signal(signal), supervise(app)"
        )
    return errors


def validate(code: str, *, trusted: bool = False) -> list[str]:
    """Full validation for a script in its declared mode. Trusted scripts get
    syntax + contract checks only (they are full Python by design)."""
    if not trusted:
        return validate_sandboxed(code)
    if len(code.encode("utf-8", "replace")) > MAX_CODE_BYTES:
        return [f"script exceeds {MAX_CODE_BYTES // 1024}KB"]
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        return [f"syntax error line {e.lineno}: {e.msg}"]
    defined = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
    if not defined & set(ENTRY_HOOKS):
        return ["script must define at least one of: decide(ctx), "
                "manage(position, ctx), decide_signal(signal), supervise(app)"]
    return []


# ───────── budgeted execution ────────────────────────────────────────────


def _make_tracer(deadline: float, max_events: int):
    count = 0

    def tracer(frame, event, arg):  # noqa: ANN001 - trace signature
        nonlocal count
        count += 1
        if count > max_events:
            raise ScriptBudgetExceeded(
                f"script exceeded its per-call CPU budget ({max_events} steps)"
            )
        if count % 64 == 0 and time.perf_counter() > deadline:
            raise ScriptBudgetExceeded("script exceeded its per-call time budget")
        return tracer

    return tracer


def call_budgeted(fn: Callable, *args: Any, budget_ms: float = 50.0,
                  traced: bool = True) -> Any:
    """Call a script hook under the line/time budget. `traced=False` (trusted
    mode) runs the hook bare — the caller is responsible for coarser
    containment (thread timeouts live, wall caps in backtest)."""
    if not traced:
        return fn(*args)
    deadline = time.perf_counter() + budget_ms / 1000.0
    tracer = _make_tracer(deadline, MAX_TRACE_EVENTS)
    old = sys.gettrace()
    sys.settrace(tracer)
    try:
        return fn(*args)
    finally:
        sys.settrace(old)


def first_answer(fn: Callable, args: list, *, budget_ms: float = 50.0,
                 traced: bool = True) -> tuple[int, Any]:
    """fn(a) for each of `args` until one answers something other than None:
    (its index, the answer), or (len(args), None). Every call has its own full
    budget, exactly as in call_budgeted. For backtests: switching tracing on and
    off costs more than a typical script, and this does it once per snapshot
    instead of once per coin."""
    count, deadline = 0, 0.0

    def tracer(frame, event, arg):  # noqa: ANN001 - trace signature
        nonlocal count
        count += 1
        if count > MAX_TRACE_EVENTS:
            raise ScriptBudgetExceeded(
                f"script exceeded its per-call CPU budget ({MAX_TRACE_EVENTS} steps)")
        if count % 64 == 0 and time.perf_counter() > deadline:
            raise ScriptBudgetExceeded("script exceeded its per-call time budget")
        return tracer

    old = sys.gettrace()
    if traced:
        sys.settrace(tracer)
    try:
        for i, a in enumerate(args):
            count, deadline = 0, time.perf_counter() + budget_ms / 1000.0
            answer = fn(a)
            if answer is not None:
                return i, answer
        return len(args), None
    finally:
        if traced:
            sys.settrace(old)


# ───────── compile / module container ────────────────────────────────────


def code_hash(code: str, trusted: bool) -> str:
    h = hashlib.sha256()
    h.update(b"trusted:" if trusted else b"sandboxed:")
    h.update(code.encode("utf-8", "replace"))
    return h.hexdigest()


class CompiledScript:
    """A compiled script module: its hooks, persistent state dict, and log
    sink. One instance per (script, code-hash, trusted-flag)."""

    def __init__(self, script_id: str, code: str, *, trusted: bool,
                 log_sink: Optional[Callable[[str], None]] = None,
                 state: Optional[dict] = None):
        self.script_id = script_id
        self.trusted = bool(trusted)
        self.hash = code_hash(code, trusted)
        self.state: dict = state if isinstance(state, dict) else {}
        self._log_lines: list[str] = []
        self._log_sink = log_sink
        self._log_count = 0

        errors = validate(code, trusted=trusted)
        if errors:
            raise ScriptError("; ".join(errors[:5]))

        def _log(*parts: Any) -> None:
            # Rate/volume-capped: a chatty script can't flood the event bus
            # or the backtest payload.
            self._log_count += 1
            if self._log_count > 2000:
                return
            msg = " ".join(str(p) for p in parts)[:400]
            self._log_lines.append(msg)
            if len(self._log_lines) > 200:
                del self._log_lines[:100]
            if self._log_sink:
                try:
                    self._log_sink(msg)
                except Exception:
                    pass

        if trusted:
            g: dict[str, Any] = {"__builtins__": _builtins.__dict__}
        else:
            builtins = dict(SAFE_BUILTINS)
            builtins["print"] = _log
            g = {"__builtins__": builtins}
        g.update({
            "math": math, "statistics": statistics,
            "state": self.state, "log": _log,
        })
        self.globals = g

        # The name the script's own lines carry in a traceback (see _where).
        self._file = f"<script:{script_id[:8]}>"
        code_obj = compile(code, self._file, "exec")
        # Module body executes once, under the same budget as a hook call.
        call_budgeted(
            eval, code_obj, g, budget_ms=100.0, traced=not trusted,
        )
        self.hooks: dict[str, Callable] = {}
        for name in HOOK_NAMES:
            fn = g.get(name)
            if callable(fn):
                self.hooks[name] = fn
        if not set(self.hooks) & set(ENTRY_HOOKS):
            raise ScriptError(
                "script must define at least one of: decide, manage, "
                "decide_signal, supervise")

    def drain_logs(self) -> list[str]:
        out = self._log_lines[:]
        self._log_lines.clear()
        return out

    def call(self, hook: str, *args: Any, budget_ms: float = 50.0) -> Any:
        """Invoke a hook under budget. Raises ScriptError subclasses on any
        failure — callers isolate (disable the script), never crash."""
        fn = self.hooks.get(hook)
        if fn is None:
            return None
        return self._guard(hook, call_budgeted, fn, *args, budget_ms=budget_ms)

    def first_answer(self, hook: str, args: list, budget_ms: float = 50.0) -> tuple[int, Any]:
        fn = self.hooks.get(hook)
        if fn is None:
            return len(args), None
        return self._guard(hook, first_answer, fn, args, budget_ms=budget_ms)

    def _guard(self, hook: str, how: Callable, *args: Any, budget_ms: float) -> Any:
        try:
            return how(*args, budget_ms=budget_ms, traced=not self.trusted)
        except ScriptBudgetExceeded:
            raise
        except Exception as e:
            raise ScriptError(f"{hook}() raised {type(e).__name__}: {e}{self._where(e)}") from e

    def _where(self, e: BaseException) -> str:
        """" (line N of the script)" for an error a hook raised: the innermost
        line of the script's own code in the traceback. An AI was told "decide()
        raised KeyError: 'cashUsd'" and had to guess where, at the cost of
        another test run. Read here, outside the sandbox, from an exception
        that is already caught: the script itself still cannot reach a frame or
        a traceback (_FORBIDDEN_ATTRS). Empty when no line of the script is in
        it."""
        line, tb = None, e.__traceback__
        while tb is not None:
            if tb.tb_frame.f_code.co_filename == self._file:
                line = tb.tb_lineno
            tb = tb.tb_next
        return f" (line {line} of the script)" if line else ""
