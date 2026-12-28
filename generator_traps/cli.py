"""Scan Python for generator and iterator mistakes that bite silently.

A generator is not a list that happens to be lazy. It is a
one-shot cursor: iterate it once and it is empty, test it and
it is always truthy, call the function and none of its body
has run yet. ``for row in rows: ...`` followed by
``list(rows)`` gives ``[]`` with no error. ``if rows:`` is
True for an exhausted generator and for one that would yield
nothing. ``len(rows)`` and ``rows[0]`` raise ``TypeError``.
``return total`` at the end of a generator function is not
returned to a ``for`` loop; it rides out on ``StopIteration``
and ordinary iteration throws it away. A ``raise
StopIteration`` inside a generator has been a ``RuntimeError``
since PEP 479. ``gen.send(value)`` before the first ``next()``
raises ``TypeError: can't send non-None value to a
just-started generator``. Mutating a list or dict while
iterating it skips elements or raises ``RuntimeError``.
``zip`` stops at the shorter side without a word, ``x in gen``
consumes everything up to the match, and ``list`` of an
``itertools.count()`` never comes back.

generator-traps parses Python source with the standard
library ``ast`` module and flags those shapes, explaining
what the iterator protocol actually does with the code and
what to use instead: materialize with ``list()`` when you
need it twice, ``yield from`` instead of a manual loop,
``strict=True`` on ``zip``, a default on ``next()``, closing
generators that hold files, and so on. It never imports or
executes the code it scans. Standard library only, Python
3.9+.

Detection is name- and shape-based. It tracks, per scope,
names bound to generator expressions, calls to generator
functions defined in the same file, ``iter()``/``map()``/
``filter()``/``enumerate()``/``zip()`` results and common
``itertools`` iterators, and follows how each such name is
consumed. It has no types and follows no imports into other
files, so a generator arriving as an unannotated parameter
or returned from another module is invisible unless its
annotation says ``Iterator``/``Generator``. That trade is
deliberate and documented in the README: the alternative
would mean importing the code being scanned.
"""

import argparse
import ast
import json
import os
import sys
from typing import NamedTuple

__version__ = "0.1.0"

SEVERITY_RANK = {"error": 0, "warning": 1, "info": 2}

# Stable rule codes. The slug is the human-readable name; the
# code never changes once shipped, so CI baselines can key on it.
RULES = {
    "GT001": "syntax-error",
    "GT002": "exhausted-iterator-reuse",
    "GT003": "generator-truthiness",
    "GT004": "len-on-generator",
    "GT005": "index-or-slice-generator",
    "GT006": "generator-return-value-lost",
    "GT007": "yield-in-try-finally",
    "GT008": "yield-in-finally",
    "GT009": "generator-not-closed",
    "GT010": "manual-yield-loop",
    "GT011": "send-before-first-next",
    "GT012": "throw-close-misuse",
    "GT013": "stopiteration-in-generator",
    "GT014": "next-without-default-in-generator",
    "GT015": "next-without-default-in-genexp",
    "GT016": "generator-never-iterated",
    "GT017": "generator-expected-sequence",
    "GT018": "mutate-collection-while-iterating",
    "GT019": "delete-dict-while-iterating",
    "GT020": "zip-truncation",
    "GT021": "enumerate-index-arithmetic",
    "GT022": "tee-original-used-after",
    "GT023": "infinite-iterator-consumed",
    "GT024": "next-without-default",
    "GT025": "iter-on-iterator",
    "GT026": "reversed-on-generator",
    "GT027": "partial-consumption-then-reuse",
    "GT028": "membership-test-consumes",
    "GT029": "any-all-short-circuit",
    "GT030": "async-generator-misuse",
    "GT031": "async-generator-not-aclosed",
    "GT032": "yield-in-lambda",
    "GT033": "genexp-late-binding",
    "GT034": "yield-from-non-iterable",
    "GT035": "generator-function-not-called",
    "GT036": "yield-after-generatorexit",
    "GT037": "generator-compared-to-sequence",
    "GT038": "contextmanager-yield-without-finally",
    "GT039": "groupby-group-stored",
    "GT040": "same-iterator-twice",
}

SKIP_DIRS = {".git", "__pycache__", "venv", ".venv", ".tox",
             "node_modules", ".mypy_cache", ".pytest_cache",
             ".eggs", "dist", "build"}
# Builtins that consume an iterator argument completely.
FULL_CONSUMERS = {"list", "tuple", "set", "frozenset", "sorted",
                  "sum", "min", "max"}
# Builtins returning a one-shot iterator.
ITERATOR_BUILTINS = {"iter", "map", "filter", "enumerate", "zip",
                     "reversed"}
ITERTOOLS_ITERATORS = {
    "count", "cycle", "repeat", "chain", "islice", "groupby",
    "takewhile", "dropwhile", "filterfalse", "starmap",
    "accumulate", "compress", "pairwise", "batched", "product",
    "permutations", "combinations", "combinations_with_replacement",
}
INFINITE_ITERTOOLS = {"count", "cycle"}
RESOURCE_CALLS = {"open", "socket", "connect", "urlopen",
                  "create_connection", "Session", "Popen"}
MUTATING_METHODS = {"append", "extend", "insert", "pop", "clear",
                    "update", "add", "remove", "discard", "popitem",
                    "sort", "reverse", "setdefault"}
SEQUENCE_ANNOTATIONS = {"list", "tuple", "set", "frozenset", "dict",
                        "str", "bytes", "Sequence", "MutableSequence"}
ITERATOR_ANNOTATIONS = {"Iterator", "Generator", "AsyncIterator",
                        "AsyncGenerator"}


class Finding(NamedTuple):
    file: str
    line: int
    col: int
    severity: str  # "error", "warning" or "info"
    code: str       # stable code, e.g. "GT002"
    rule: str       # slug, e.g. "exhausted-iterator-reuse"
    message: str

    def __str__(self):
        return "%s:%d:%d: %s %s %s: %s" % (
            self.file, self.line, self.col, self.severity,
            self.code, self.rule, self.message)

    def as_dict(self):
        return {"file": self.file, "line": self.line,
                "col": self.col, "severity": self.severity,
                "code": self.code, "rule": self.rule,
                "message": self.message}


def _dotted(node):
    parts = []
    cur = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return ".".join(reversed(parts))
    return None


def _call_short(node):
    """Short name of the callable in a Call, else None."""
    if not isinstance(node, ast.Call):
        return None
    dotted = _dotted(node.func)
    if dotted:
        return dotted.rsplit(".", 1)[-1]
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def _names_in(node):
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _target_names(node):
    if isinstance(node, ast.Name):
        return {node.id}
    if isinstance(node, (ast.Tuple, ast.List)):
        out = set()
        for elt in node.elts:
            out |= _target_names(elt)
        return out
    if isinstance(node, ast.Starred):
        return _target_names(node.value)
    return set()


def _scope_nodes(root):
    """Own-scope nodes of a module/function/class root."""
    out = []
    stack = list(ast.iter_child_nodes(root)) \
        if isinstance(root, ast.Module) else list(root.body) \
        if hasattr(root, "body") and isinstance(root.body, list) \
        else []
    if isinstance(root, (ast.FunctionDef, ast.AsyncFunctionDef)):
        stack = list(root.body)
    while stack:
        node = stack.pop()
        out.append(node)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                             ast.ClassDef, ast.Lambda)):
            # A nested definition is its own scope; do not
            # descend into its body from here.
            continue
        stack.extend(ast.iter_child_nodes(node))
    return out


def _has_yield(func):
    return any(isinstance(n, (ast.Yield, ast.YieldFrom))
               for n in _scope_nodes(func))


def _is_infinite_gen(func):
    for node in _scope_nodes(func):
        if isinstance(node, ast.While) and isinstance(
                node.test, ast.Constant) and node.test.value in (True, 1):
            body = []
            stack = list(node.body)
            while stack:
                n = stack.pop()
                body.append(n)
                for c in ast.iter_child_nodes(n):
                    if isinstance(c, (ast.FunctionDef,
                                      ast.AsyncFunctionDef,
                                      ast.ClassDef, ast.Lambda,
                                      ast.For, ast.AsyncFor,
                                      ast.While)):
                        continue
                    stack.append(c)
            if any(isinstance(n, (ast.Yield, ast.YieldFrom))
                   for n in body) and not any(
                    isinstance(n, ast.Break) for n in body):
                return True
    return False


class _Scanner:
    def __init__(self, text, filename):
        self.text = text
        self.filename = filename
        self.findings = []
        self.parents = {}
        self.gen_funcs = {}       # name -> node (sync generator)
        self.async_gen_funcs = {}  # name -> node
        self.plain_funcs = {}
        self.resource_gens = set()
        self.infinite_gens = set()
        self.scopes = []          # list of dicts, see _analyze_scope
        self.scope_of = {}        # id(node) -> scope dict

    def add(self, node, severity, code, message):
        line = getattr(node, "lineno", 1) or 1
        col = (getattr(node, "col_offset", 0) or 0) + 1
        self.findings.append(Finding(
            self.filename, line, col, severity, code,
            RULES[code], message))

    # ---------------------------------------------------------- run
    def run(self):
        try:
            tree = ast.parse(self.text, filename=self.filename)
        except SyntaxError as exc:
            line = exc.lineno or 1
            lines = self.text.splitlines()
            src = lines[line - 1] if 0 < line <= len(lines) else ""
            hint = ""
            if "yield" in src and "lambda" in src:
                hint = (" A bare 'yield' cannot be a lambda body; "
                        "'lambda: (yield x)' parses but makes a "
                        "generator function, and calling it runs "
                        "none of the body. Write a named generator "
                        "function instead.")
            self.findings.append(Finding(
                self.filename, line, exc.offset or 1, "error",
                "GT001", RULES["GT001"],
                "syntax error, so nothing in this file was "
                "scanned: %s.%s" % (exc.msg, hint)))
            return self.findings
        self.tree = tree
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                self.parents[id(child)] = node
        self._collect_functions(tree)
        roots = [tree] + [n for n in ast.walk(tree) if isinstance(
            n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
        for root in roots:
            self._analyze_scope(root)
        self._check_functions(tree)
        self._check_expressions(tree)
        self._check_loops(tree)
        # Dedupe identical findings, sort by position then code.
        seen = set()
        uniq = []
        for f in self.findings:
            key = (f.line, f.col, f.code, f.message)
            if key not in seen:
                seen.add(key)
                uniq.append(f)
        uniq.sort(key=lambda f: (f.line, f.col, f.code))
        return uniq

    def _ancestors(self, node):
        out = []
        cur = self.parents.get(id(node))
        while cur is not None:
            out.append(cur)
            cur = self.parents.get(id(cur))
        return out

    def _enclosing_func(self, node):
        for anc in self._ancestors(node):
            if isinstance(anc, (ast.FunctionDef,
                                ast.AsyncFunctionDef, ast.Lambda)):
                return anc
        return None

    def _collect_functions(self, tree):
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef,
                                 ast.AsyncFunctionDef)):
                if _has_yield(node):
                    if isinstance(node, ast.AsyncFunctionDef):
                        self.async_gen_funcs[node.name] = node
                    else:
                        self.gen_funcs[node.name] = node
                    if _is_infinite_gen(node):
                        self.infinite_gens.add(node.name)
                    if any(isinstance(n, ast.Call) and
                           _call_short(n) in RESOURCE_CALLS
                           for n in _scope_nodes(node)):
                        self.resource_gens.add(node.name)
                else:
                    self.plain_funcs[node.name] = node

    # ---------------------------------------------- classification
    def _is_gen_expr(self, node, scope):
        """True if node evaluates to a one-shot iterator/generator."""
        if isinstance(node, ast.GeneratorExp):
            return True
        if isinstance(node, ast.Name):
            return node.id in scope["gens"]
        if isinstance(node, ast.Call):
            short = _call_short(node)
            dotted = _dotted(node.func) or ""
            if isinstance(node.func, ast.Name) and \
                    node.func.id in self.gen_funcs:
                return True
            if short in ITERATOR_BUILTINS and dotted == short:
                # reversed() of a sequence is an iterator too.
                return True
            if short in ITERTOOLS_ITERATORS and (
                    dotted.startswith("itertools.") or
                    short in ("count", "cycle", "chain", "islice",
                              "groupby", "tee")):
                return True
            if short == "open" and dotted == "open":
                return True
            if short == "__iter__":
                return True
        return False

    def _is_async_gen_expr(self, node, scope):
        if isinstance(node, ast.Name):
            return node.id in scope["async_gens"]
        if isinstance(node, ast.Call) and isinstance(
                node.func, ast.Name):
            return node.func.id in self.async_gen_funcs
        return False

    def _is_sequence_expr(self, node, scope):
        if isinstance(node, (ast.List, ast.Tuple, ast.Set,
                             ast.Dict, ast.ListComp, ast.SetComp,
                             ast.DictComp)):
            return True
        if isinstance(node, ast.Constant) and isinstance(
                node.value, (str, bytes)):
            return True
        if isinstance(node, ast.Name):
            return node.id in scope["sequences"]
        if isinstance(node, ast.Call) and isinstance(
                node.func, ast.Name) and node.func.id in (
                "list", "tuple", "set", "frozenset", "dict",
                "str", "range", "sorted"):
            return True
        return False

    def _annotation_names(self, ann):
        if ann is None:
            return set()
        return _names_in(ann)

    # ------------------------------------------------------ scopes
    def _analyze_scope(self, root):
        nodes = _scope_nodes(root)
        scope = {"root": root, "nodes": nodes, "gens": set(),
                 "async_gens": set(), "sequences": set(),
                 "dicts": set(), "lists": set(),
                 "gen_assignments": []}  # (name, node, value)
        self.scopes.append(scope)
        for n in nodes:
            self.scope_of[id(n)] = scope
        # Parameters with iterator annotations.
        if isinstance(root, (ast.FunctionDef,
                             ast.AsyncFunctionDef)):
            args = root.args
            all_args = list(args.posonlyargs) + list(args.args) + \
                list(args.kwonlyargs)
            if args.vararg:
                all_args.append(args.vararg)
            if args.kwarg:
                all_args.append(args.kwarg)
            for arg in all_args:
                ann = self._annotation_names(arg.annotation)
                if ann & ITERATOR_ANNOTATIONS:
                    if "AsyncIterator" in ann or \
                            "AsyncGenerator" in ann:
                        scope["async_gens"].add(arg.arg)
                    else:
                        scope["gens"].add(arg.arg)
                elif ann & SEQUENCE_ANNOTATIONS:
                    scope["sequences"].add(arg.arg)
        # Assignments, in source order, iterated to a fixpoint so
        # aliases (b = a) resolve regardless of order quirks.
        assigns = []
        for n in nodes:
            if isinstance(n, ast.Assign):
                for t in n.targets:
                    for name in _target_names(t):
                        assigns.append((name, n, n.value, t))
            elif isinstance(n, ast.AnnAssign) and n.value is not None:
                for name in _target_names(n.target):
                    assigns.append((name, n, n.value, n.target))
            elif isinstance(n, ast.NamedExpr):
                assigns.append((n.target.id, n, n.value, n.target))
        assigns.sort(key=lambda a: (a[1].lineno, a[1].col_offset))
        scope["assigns"] = assigns
        scope["assigned_names"] = {a[0] for a in assigns}
        scope["param_names"] = set()
        if isinstance(root, (ast.FunctionDef,
                             ast.AsyncFunctionDef)):
            _args = root.args
            for _a in list(_args.posonlyargs) + list(_args.args) + \
                    list(_args.kwonlyargs):
                scope["param_names"].add(_a.arg)
        for _ in range(3):
            for name, node, value, _t in assigns:
                if self._is_async_gen_expr(value, scope):
                    scope["async_gens"].add(name)
                elif self._is_gen_expr(value, scope):
                    scope["gens"].add(name)
                elif self._is_sequence_expr(value, scope):
                    scope["sequences"].add(name)
                    if isinstance(value, ast.Dict) or (
                            isinstance(value, ast.Call) and
                            _call_short(value) == "dict"):
                        scope["dicts"].add(name)
                    if isinstance(value, (ast.List, ast.ListComp)) or (
                            isinstance(value, ast.Call) and
                            _call_short(value) == "list"):
                        scope["lists"].add(name)
        for name, node, value, _t in assigns:
            if name in scope["gens"] or name in scope["async_gens"]:
                scope["gen_assignments"].append((name, node, value))
        self._check_scope_rules(scope)
        self._check_consumption(scope)

    def _scope_for(self, node):
        cur = node
        while cur is not None:
            if id(cur) in self.scope_of:
                return self.scope_of[id(cur)]
            cur = self.parents.get(id(cur))
        return self.scopes[0] if self.scopes else {
            "gens": set(), "async_gens": set(), "sequences": set(),
            "dicts": set(), "lists": set(), "nodes": [],
            "assigns": [], "gen_assignments": [], "root": None}

    # ------------------------------------------- per-scope checks
    def _check_scope_rules(self, scope):
        nodes = scope["nodes"]
        used_names = set()
        for n in nodes:
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load):
                used_names.add(n.id)
        returned = set()
        for n in nodes:
            if isinstance(n, (ast.Return, ast.Yield, ast.YieldFrom)) \
                    and n.value is not None:
                returned |= _names_in(n.value)
        closed = set()
        aclosed = set()
        for n in nodes:
            if isinstance(n, ast.Call) and isinstance(
                    n.func, ast.Attribute) and isinstance(
                    n.func.value, ast.Name):
                if n.func.attr == "close":
                    closed.add(n.func.value.id)
                if n.func.attr == "aclose":
                    aclosed.add(n.func.value.id)
            if isinstance(n, ast.Call) and _call_short(n) in (
                    "closing", "aclosing") and n.args and isinstance(
                    n.args[0], ast.Name):
                closed.add(n.args[0].id)
                aclosed.add(n.args[0].id)

        for name, node, value in scope["gen_assignments"]:
            # GT017: bound where a sequence is expected.
            ann_names = set()
            if isinstance(node, ast.AnnAssign):
                ann_names = self._annotation_names(node.annotation)
            if ann_names & SEQUENCE_ANNOTATIONS:
                self.add(node, "warning", "GT017",
                         "'%s' is annotated as a sequence but bound "
                         "to a generator: it has no len(), no "
                         "indexing, and is empty after one pass, so "
                         "code trusting the annotation breaks. "
                         "Materialize it with list(...) or change "
                         "the annotation to Iterator" % name)
            elif name.endswith(("_list", "_tuple", "_set", "_dict")) \
                    and name not in scope["sequences"]:
                self.add(node, "warning", "GT017",
                         "'%s' is named like a materialized "
                         "collection but holds a one-shot generator: "
                         "len() and indexing will raise TypeError "
                         "and a second pass yields nothing. Wrap "
                         "the right-hand side in list(...) or "
                         "rename it" % name)
            # GT016: assigned and never loaded again.
            loads_after = [n for n in nodes
                           if isinstance(n, ast.Name)
                           and n.id == name
                           and isinstance(n.ctx, ast.Load)
                           and (n.lineno, n.col_offset) >
                           (node.lineno, node.col_offset)]
            if not loads_after and name not in returned:
                self.add(node, "warning", "GT016",
                         "generator '%s' is created but never "
                         "iterated: calling a generator function "
                         "runs none of its body, so its side effects "
                         "(writes, requests, validation) never "
                         "happen and no error says so. Iterate it, "
                         "return it, or delete the call" % name)
            # GT009: resource-holding generator never closed.
            if isinstance(value, ast.Call) and isinstance(
                    value.func, ast.Name) and \
                    value.func.id in self.resource_gens and \
                    name not in closed and name not in returned:
                self.add(node, "warning", "GT009",
                         "'%s' comes from '%s', which opens a "
                         "resource: if iteration stops early "
                         "(break, exception, return) the cleanup "
                         "after the yield runs only when the "
                         "generator is closed or garbage-collected, "
                         "which may be never or at interpreter "
                         "shutdown. Exhaust it, call %s.close(), "
                         "or wrap it in contextlib.closing"
                         % (name, value.func.id, name))
            # GT031: async generator from resource func, no aclose.
            if isinstance(value, ast.Call) and isinstance(
                    value.func, ast.Name) and \
                    value.func.id in self.async_gen_funcs and \
                    value.func.id in self.resource_gens and \
                    name not in aclosed and name not in returned:
                self.add(node, "warning", "GT031",
                         "async generator '%s' holds a resource "
                         "and is never aclose()d: breaking out of "
                         "'async for' does not run its finally "
                         "block promptly, it waits for the event "
                         "loop's async-generator finalizer. Use "
                         "'async with contextlib.aclosing(%s)' or "
                         "await %s.aclose()" % (name, name, name))

        # GT016, discarded-expression form: gen() as a statement.
        for n in nodes:
            if isinstance(n, ast.Expr) and isinstance(n.value, ast.Call):
                call = n.value
                if isinstance(call.func, ast.Name) and (
                        call.func.id in self.gen_funcs or
                        call.func.id in self.async_gen_funcs):
                    self.add(n, "warning", "GT016",
                             "the generator from '%s(...)' is "
                             "discarded without being iterated: "
                             "calling a generator function runs none "
                             "of its body, so this statement does "
                             "nothing at all. Iterate the result "
                             "(for/list/next) or remove the call"
                             % call.func.id)
            if isinstance(n, ast.Expr) and isinstance(
                    n.value, ast.GeneratorExp):
                self.add(n, "warning", "GT016",
                         "this generator expression is created and "
                         "discarded: none of its body ever runs. "
                         "Consume it (list/for/any) or delete it")

        # GT022: original iterator used after tee().
        tee_sources = {}  # name -> tee node
        for name, node, value, _t in scope["assigns"]:
            if isinstance(value, ast.Call) and \
                    _call_short(value) == "tee" and value.args and \
                    isinstance(value.args[0], ast.Name):
                tee_sources[value.args[0].id] = node
        for n in nodes:
            if isinstance(n, ast.Call) and _call_short(n) == "tee" \
                    and n.args and isinstance(n.args[0], ast.Name):
                tee_sources[n.args[0].id] = n
        for src, tee_node in tee_sources.items():
            for n in nodes:
                if isinstance(n, ast.Name) and n.id == src and \
                        isinstance(n.ctx, ast.Load) and \
                        (n.lineno, n.col_offset) > \
                        (tee_node.lineno, tee_node.col_offset):
                    # Ignore the tee call's own argument and the
                    # assignment target side.
                    anc = self._ancestors(n)
                    if any(isinstance(a, ast.Call) and
                           _call_short(a) == "tee" for a in anc):
                        continue
                    self.add(n, "warning", "GT022",
                             "'%s' is used after being passed to "
                             "itertools.tee: tee splits the stream "
                             "into its branches, so advancing the "
                             "original steals items from every "
                             "branch and they silently miss values. "
                             "Use only the tee branches, or tee "
                             "into one more branch for this use"
                             % src)
                    break

        # GT035: generator function used where iteration happens.
        for n in nodes:
            target = None
            where = None
            if isinstance(n, (ast.For, ast.AsyncFor)) and isinstance(
                    n.iter, ast.Name) and n.iter.id in (
                    set(self.gen_funcs) | set(self.async_gen_funcs)):
                target, where = n.iter, "iterated over"
            elif isinstance(n, ast.Call) and _call_short(n) in (
                    FULL_CONSUMERS | {"iter", "any", "all",
                                      "next", "reversed"}) and \
                    n.args and isinstance(n.args[0], ast.Name) and \
                    n.args[0].id in (set(self.gen_funcs) |
                                     set(self.async_gen_funcs)):
                target, where = n.args[0], "passed to %s()" % \
                    _call_short(n)
            elif isinstance(n, ast.YieldFrom) and isinstance(
                    n.value, ast.Name) and n.value.id in (
                    set(self.gen_funcs) | set(self.async_gen_funcs)):
                target, where = n.value, "yielded from"
            if target is not None and target.id not in \
                    scope.get("assigned_names", set()) and \
                    target.id not in scope.get("param_names", set()):
                self.add(target, "error", "GT035",
                         "'%s' is a generator function, and it is "
                         "%s without being called: a function "
                         "object is not iterable, so this raises "
                         "TypeError. Did you mean %s(...)?"
                         % (target.id, where, target.id))

        # GT011: send(non-None) before any next/send(None).
        events = []
        for n in nodes:
            if isinstance(n, ast.Call) and isinstance(
                    n.func, ast.Attribute) and isinstance(
                    n.func.value, ast.Name) and n.func.attr in (
                    "send", "__next__"):
                events.append((n.lineno, n.col_offset, n))
            if isinstance(n, ast.Call) and _call_short(n) == "next" \
                    and n.args and isinstance(n.args[0], ast.Name):
                events.append((n.lineno, n.col_offset, n))
        primed = set()
        for _l, _c, n in sorted(events):
            if isinstance(n.func, ast.Attribute):
                name = n.func.value.id
                if n.func.attr == "__next__":
                    primed.add(name)
                elif n.func.attr == "send":
                    arg = n.args[0] if n.args else None
                    is_none = isinstance(arg, ast.Constant) and \
                        arg.value is None
                    if not is_none and name not in primed and \
                            name in scope["gens"]:
                        self.add(n, "error", "GT011",
                                 "'%s.send(...)' sends a non-None "
                                 "value before the generator has "
                                 "been advanced: a just-started "
                                 "generator has no suspended yield "
                                 "to receive it, so this raises "
                                 "TypeError: can't send non-None "
                                 "value to a just-started "
                                 "generator. Prime it with "
                                 "next(%s) or %s.send(None) first"
                                 % (name, name, name))
                    primed.add(name)
            else:  # next(name)
                primed.add(n.args[0].id)
        # A for-loop / full consumption also primes (and exhausts).
        # send() after that is GT012 territory via consumption
        # state, handled below.

    # -------------------------------------- consumption tracking
    def _check_consumption(self, scope):
        nodes = scope["nodes"]
        # events: (line, col, kind, name, node)
        # kind: assign, full, partial, close
        events = []
        seen_nodes = set()

        def emit(kind, name, node):
            key = (kind, name, id(node))
            if key in seen_nodes:
                return
            seen_nodes.add(key)
            events.append((node.lineno, node.col_offset, kind,
                           name, node))

        for name, node, _value, _t in scope["assigns"]:
            emit("assign", name, node)
        for n in nodes:
            if isinstance(n, (ast.For, ast.AsyncFor)) and isinstance(
                    n.iter, ast.Name) and n.iter.id in scope["gens"]:
                emit("full", n.iter.id, n)
            elif isinstance(n, ast.comprehension) and isinstance(
                    n.iter, ast.Name) and n.iter.id in scope["gens"]:
                emit("full", n.iter.id, n.iter)
            elif isinstance(n, ast.YieldFrom) and isinstance(
                    n.value, ast.Name) and n.value.id in scope["gens"]:
                emit("full", n.value.id, n)
            elif isinstance(n, ast.Call):
                short = _call_short(n)
                arg = n.args[0] if n.args else None
                if short in FULL_CONSUMERS and isinstance(
                        arg, ast.Name) and arg.id in scope["gens"]:
                    emit("full", arg.id, n)
                elif short in ("any", "all") and isinstance(
                        arg, ast.Name) and arg.id in scope["gens"]:
                    emit("partial", arg.id, n)
                elif short == "next" and isinstance(
                        arg, ast.Name) and arg.id in scope["gens"]:
                    emit("partial", arg.id, n)
                elif short == "join" and isinstance(
                        arg, ast.Name) and arg.id in scope["gens"]:
                    emit("full", arg.id, n)
                elif isinstance(n.func, ast.Attribute) and \
                        isinstance(n.func.value, ast.Name) and \
                        n.func.value.id in scope["gens"]:
                    if n.func.attr in ("__next__", "send"):
                        emit("partial", n.func.value.id, n)
                    elif n.func.attr == "close":
                        emit("close", n.func.value.id, n)
            elif isinstance(n, ast.Starred) and isinstance(
                    n.value, ast.Name) and n.value.id in scope["gens"]:
                emit("full", n.value.id, n)
            elif isinstance(n, ast.Compare):
                for op, comp in zip(n.ops, n.comparators):
                    if isinstance(op, (ast.In, ast.NotIn)) and \
                            isinstance(comp, ast.Name) and \
                            comp.id in scope["gens"]:
                        emit("partial", comp.id, n)
            elif isinstance(n, ast.Assign) and isinstance(
                    n.value, ast.Name) and n.value.id in scope["gens"] \
                    and any(isinstance(t, (ast.Tuple, ast.List))
                            for t in n.targets):
                emit("full", n.value.id, n)

        state = {}  # name -> fresh|partial|full|closed
        reported = set()
        for _l, _c, kind, name, node in sorted(
                events, key=lambda e: (e[0], e[1])):
            cur = state.get(name, "fresh")
            if kind == "assign":
                # An alias assignment (b = a) is not a fresh
                # iterator for `a`; only the target resets, and
                # only if it is a generator name.
                if name in scope["gens"]:
                    state[name] = "fresh"
                continue
            if cur == "closed" and kind in ("full", "partial"):
                key = ("GT012", name, node.lineno)
                if key not in reported:
                    reported.add(key)
                    self.add(node, "warning", "GT012",
                             "'%s' is advanced after %s.close(): a "
                             "closed generator stays closed, so "
                             "next()/send() raise StopIteration and "
                             "a for loop over it silently runs "
                             "zero times. Create a fresh generator "
                             "instead of reusing the closed one"
                             % (name, name))
            elif cur == "full" and kind in ("full", "partial"):
                key = ("GT002", name, node.lineno)
                if key not in reported:
                    reported.add(key)
                    self.add(node, "warning", "GT002",
                             "'%s' was already consumed to "
                             "exhaustion earlier in this scope and "
                             "is consumed again here: a generator "
                             "is a one-shot cursor, so this pass "
                             "sees zero items and fails silently "
                             "(empty list, loop body never runs, "
                             "sum is 0). Materialize it once with "
                             "list(...) and reuse the list, or "
                             "create a fresh generator" % name)
            elif cur == "partial" and kind == "full":
                key = ("GT027", name, node.lineno)
                if key not in reported:
                    reported.add(key)
                    self.add(node, "warning", "GT027",
                             "'%s' was already partly consumed "
                             "(next()/any()/all()/'in' advance it) "
                             "before this full pass: the items "
                             "already pulled are gone, so this "
                             "sees only the remainder, silently. "
                             "Materialize with list(...) up front "
                             "if both the peek and the full pass "
                             "are needed" % name)
            if kind == "full":
                state[name] = "full"
            elif kind == "partial" and cur in ("fresh", "partial"):
                state[name] = "partial"
            elif kind == "close":
                state[name] = "closed"

    # ------------------------------------------- function checks
    def _check_functions(self, tree):
        for node in ast.walk(tree):
            if isinstance(node, ast.Lambda):
                if any(isinstance(n, (ast.Yield, ast.YieldFrom))
                       for n in ast.walk(node)):
                    self.add(node, "warning", "GT032",
                             "yield inside a lambda: "
                             "'lambda: (yield x)' is legal and "
                             "makes a generator function, so "
                             "calling it returns a generator and "
                             "runs none of the body, which is "
                             "almost never what a reader expects "
                             "from a lambda. Write a named "
                             "generator function with def")
                continue
            if not isinstance(node, (ast.FunctionDef,
                                     ast.AsyncFunctionDef)):
                continue
            is_gen = _has_yield(node)
            decorators = {_dotted(d) or _call_short(d) or ""
                          for d in node.decorator_list}
            is_contextmanager = any(
                d.rsplit(".", 1)[-1] in ("contextmanager",
                                         "asynccontextmanager")
                for d in decorators)
            if is_contextmanager and is_gen:
                yields = [n for n in _scope_nodes(node)
                          if isinstance(n, (ast.Yield, ast.YieldFrom))]
                guarded = False
                for n in _scope_nodes(node):
                    if isinstance(n, ast.Try) and n.finalbody:
                        if any(y in list(ast.walk(stmt))
                               for stmt in n.body for y in yields):
                            guarded = True
                if yields and not guarded:
                    self.add(node, "warning", "GT038",
                             "@contextmanager generator '%s' "
                             "yields outside a try/finally: when "
                             "the with-block raises, the exception "
                             "is thrown in at the yield and any "
                             "cleanup written after it is skipped. "
                             "Wrap the yield in try: yield finally: "
                             "cleanup" % node.name)
            if not is_gen:
                continue
            for n in _scope_nodes(node):
                # GT006 return value lost
                if isinstance(n, ast.Return) and n.value is not None \
                        and not (isinstance(n.value, ast.Constant)
                                 and n.value.value is None):
                    self.add(n, "warning", "GT006",
                             "'return <value>' in generator '%s': "
                             "ordinary iteration (for, list, "
                             "yield from without capturing) throws "
                             "this value away; it only surfaces as "
                             "StopIteration.value to a caller "
                             "driving next() by hand, or as the "
                             "value of 'yield from'. If callers "
                             "need it, yield it, store it, or "
                             "split this into a plain function "
                             "returning (items, value)" % node.name)
                # GT013 raise StopIteration
                if isinstance(n, ast.Raise) and n.exc is not None:
                    exc_name = _dotted(n.exc.func) if isinstance(
                        n.exc, ast.Call) else _dotted(n.exc)
                    if exc_name and exc_name.rsplit(
                            ".", 1)[-1] == "StopIteration":
                        self.add(n, "error", "GT013",
                                 "raising StopIteration inside "
                                 "generator '%s': since PEP 479 "
                                 "this is converted to RuntimeError "
                                 "('generator raised StopIteration') "
                                 "instead of ending iteration. Use "
                                 "a bare 'return' to finish"
                                 % node.name)
                # GT008 yield in finally / GT007 yield in try-finally
                if isinstance(n, ast.Try) and n.finalbody:
                    for stmt in n.finalbody:
                        for sub in ast.walk(stmt):
                            if isinstance(sub, (ast.Yield,
                                                ast.YieldFrom)):
                                self.add(sub, "error", "GT008",
                                         "yield inside a finally "
                                         "block: when the generator "
                                         "is closed, GeneratorExit is "
                                         "raised at the suspended "
                                         "yield and the finally runs; "
                                         "yielding there raises "
                                         "RuntimeError ('generator "
                                         "ignored GeneratorExit'). "
                                         "Finally blocks in "
                                         "generators may only clean "
                                         "up, never yield")
                    for stmt in n.body:
                        for sub in ast.walk(stmt):
                            if isinstance(sub, (ast.Yield,
                                                ast.YieldFrom)) and \
                                    self._enclosing_func(sub) is node:
                                self.add(sub, "info", "GT007",
                                         "yield inside try/finally "
                                         "in '%s': the finally runs "
                                         "not only at the end but "
                                         "also when the consumer "
                                         "breaks, raises, or closes "
                                         "the generator, and possibly "
                                         "much later (at garbage "
                                         "collection). That is the "
                                         "right cleanup shape; just "
                                         "make sure the finally "
                                         "tolerates running early "
                                         "and never yields"
                                         % node.name)
                # GT036 yield in except GeneratorExit
                if isinstance(n, ast.ExceptHandler) and n.type is not None:
                    exc_names = _names_in(n.type)
                    if "GeneratorExit" in exc_names:
                        for stmt in n.body:
                            for sub in ast.walk(stmt):
                                if isinstance(sub, (ast.Yield,
                                                    ast.YieldFrom)):
                                    self.add(sub, "error", "GT036",
                                             "yield after catching "
                                             "GeneratorExit: close() "
                                             "requires the generator "
                                             "to exit, so yielding "
                                             "again raises "
                                             "RuntimeError "
                                             "('generator ignored "
                                             "GeneratorExit'). Clean "
                                             "up and re-raise or "
                                             "return")
                # GT010 manual yield loop
                if isinstance(n, (ast.For, ast.AsyncFor)) and \
                        len(n.body) == 1 and isinstance(
                            n.body[0], ast.Expr) and isinstance(
                            n.body[0].value, ast.Yield) and \
                        isinstance(n.body[0].value.value, ast.Name) \
                        and isinstance(n.target, ast.Name) and \
                        n.body[0].value.value.id == n.target.id and \
                        not n.orelse:
                    self.add(n, "warning", "GT010",
                             "'for %s in ...: yield %s' re-yields "
                             "by hand: values sent in with send() "
                             "and exceptions thrown in with throw() "
                             "stop at this loop instead of reaching "
                             "the inner generator, and its return "
                             "value is lost. Use 'yield from' so "
                             "the delegation is transparent"
                             % (n.target.id, n.target.id))
                # GT034 yield from non-iterable / dict / str
                if isinstance(n, ast.YieldFrom):
                    v = n.value
                    scope = self._scope_for(n)
                    if isinstance(v, (ast.Constant,)) and isinstance(
                            v.value, (int, float, bool, type(None))):
                        self.add(n, "error", "GT034",
                                 "'yield from' a non-iterable "
                                 "literal: this raises TypeError "
                                 "when the generator is first "
                                 "advanced, not when it is created. "
                                 "Yield the value itself, or yield "
                                 "from an iterable")
                    elif isinstance(v, ast.Dict) or (
                            isinstance(v, ast.Name) and
                            v.id in scope["dicts"]):
                        self.add(n, "info", "GT034",
                                 "'yield from' a dict iterates its "
                                 "keys only, silently dropping the "
                                 "values. Use .items() if pairs "
                                 "were meant, .keys() to say so")
                    elif isinstance(v, ast.Constant) and isinstance(
                            v.value, (str, bytes)):
                        self.add(n, "info", "GT034",
                                 "'yield from' a string yields one "
                                 "character at a time. If the whole "
                                 "string was meant as one item, use "
                                 "plain 'yield'")

    # ----------------------------------------- expression checks
    def _check_expressions(self, tree):
        for node in ast.walk(tree):
            scope = self._scope_for(node)
            if isinstance(node, ast.Call):
                self._check_call(node, scope)
            elif isinstance(node, ast.Subscript):
                if self._is_gen_expr(node.value, scope) or \
                        self._is_async_gen_expr(node.value, scope):
                    self.add(node, "error", "GT005",
                             "indexing/slicing a generator: "
                             "generators are not subscriptable, "
                             "so this raises TypeError ('generator' "
                             "object is not subscriptable). "
                             "Materialize with list(...) first, "
                             "or use itertools.islice(gen, start, "
                             "stop) for a lazy slice")
            elif isinstance(node, (ast.If, ast.While, ast.IfExp)):
                self._check_truthiness(node.test, scope)
            elif isinstance(node, ast.UnaryOp) and isinstance(
                    node.op, ast.Not):
                self._check_truthiness(node.operand, scope,
                                       negated=True)
            elif isinstance(node, ast.Compare):
                self._check_compare(node, scope)
            elif isinstance(node, ast.GeneratorExp):
                self._check_genexp(node, scope)
            elif isinstance(node, ast.Await):
                if self._is_async_gen_expr(node.value, scope):
                    self.add(node, "error", "GT030",
                             "awaiting an async generator: it is "
                             "not awaitable, so this raises "
                             "TypeError. Drive it with 'async "
                             "for' or await anext(agen)")
            elif isinstance(node, ast.Return) and node.value is not None:
                func = self._enclosing_func(node)
                if isinstance(func, (ast.FunctionDef,
                                     ast.AsyncFunctionDef)) and \
                        not _has_yield(func):
                    ann = self._annotation_names(func.returns)
                    if ann & SEQUENCE_ANNOTATIONS and \
                            self._is_gen_expr(node.value, scope):
                        self.add(node, "warning", "GT017",
                                 "'%s' is annotated to return a "
                                 "sequence but returns a generator: "
                                 "callers trusting the annotation "
                                 "get no len(), no indexing, and an "
                                 "empty second pass. Return "
                                 "list(...) or annotate Iterator"
                                 % func.name)

    def _check_truthiness(self, test, scope, negated=False):
        # Direct gen, bool(gen) handled in _check_call, not gen.
        target = test
        if isinstance(target, ast.UnaryOp) and isinstance(
                target.op, ast.Not):
            target = target.operand
        if self._is_gen_expr(target, scope) or \
                self._is_async_gen_expr(target, scope):
            name = target.id if isinstance(target, ast.Name) \
                else "this generator"
            self.add(test, "warning", "GT003",
                     "truthiness test on %s: a generator object "
                     "is always truthy, even when it will yield "
                     "nothing or is already exhausted, so this "
                     "branch does not mean 'has items'. Peek "
                     "with next(gen, sentinel), or materialize "
                     "with list(...) and test that" % name)

    def _check_compare(self, node, scope):
        operands = [node.left] + list(node.comparators)
        for op, left, right in zip(node.ops, operands, operands[1:]):
            if isinstance(op, (ast.In, ast.NotIn)):
                if self._is_gen_expr(right, scope):
                    name = right.id if isinstance(right, ast.Name) \
                        else "the generator"
                    self.add(node, "warning", "GT028",
                             "'in' test against %s consumes it: "
                             "membership pulls items until a match "
                             "or exhaustion, so everything up to "
                             "the match is gone for any later pass "
                             "(and a miss drains it completely). "
                             "Materialize to a list/set first if "
                             "the items are needed afterwards"
                             % name)
            if isinstance(op, (ast.Eq, ast.NotEq)):
                for a, b in ((left, right), (right, left)):
                    if self._is_gen_expr(a, scope) and isinstance(
                            b, (ast.List, ast.Tuple, ast.Set)):
                        self.add(node, "warning", "GT037",
                                 "comparing a generator to a "
                                 "list/tuple/set is always False "
                                 "(generators compare by identity), "
                                 "even when it would yield exactly "
                                 "those items. Compare list(gen) "
                                 "instead, remembering that consumes "
                                 "it")
                        break

    def _check_genexp(self, node, scope):
        # GT015 next() without default inside a genexp.
        for sub in ast.walk(node):
            if isinstance(sub, ast.Call) and _call_short(sub) == "next" \
                    and len(sub.args) == 1 and not sub.keywords:
                self.add(sub, "warning", "GT015",
                         "next() without a default inside a "
                         "generator expression: when the inner "
                         "iterator runs out, its StopIteration is "
                         "converted to RuntimeError by PEP 479 "
                         "instead of ending the genexp. Pass a "
                         "default, next(it, None), and filter it")
        # GT033 late binding: genexp created in a loop, stored,
        # capturing the loop variable.
        loop_vars = set()
        stored = False
        parent = self.parents.get(id(node))
        if isinstance(parent, ast.Call) and _call_short(parent) in (
                FULL_CONSUMERS | {"any", "all", "join", "next"}):
            return  # consumed immediately, no late binding
        for anc in self._ancestors(node):
            if isinstance(anc, (ast.For, ast.AsyncFor)):
                loop_vars |= _target_names(anc.target)
            if isinstance(anc, (ast.Assign, ast.AnnAssign,
                                ast.Return, ast.Yield, ast.YieldFrom)):
                stored = True
            if isinstance(anc, ast.Call) and _call_short(anc) in (
                    "append", "extend", "insert", "add"):
                stored = True
            if isinstance(anc, (ast.FunctionDef,
                                ast.AsyncFunctionDef)):
                break
        if loop_vars and stored:
            comp_targets = set()
            for gen in node.generators:
                comp_targets |= _target_names(gen.target)
            captured = (_names_in(node.elt) & loop_vars) - comp_targets
            # The outermost iterable is evaluated immediately,
            # so capture there is fine; only elt/conditions count.
            for gen in node.generators[1:]:
                captured |= (_names_in(gen.iter) & loop_vars) - \
                    comp_targets
            if captured:
                self.add(node, "warning", "GT033",
                         "generator expression created in a loop "
                         "captures loop variable(s) %s by "
                         "reference: it is lazy, so by the time "
                         "it is consumed the variable holds its "
                         "final value and every stored genexp "
                         "sees the same thing. Bind it now, e.g. "
                         "(... for _ in [0] for ... ) with a "
                         "default-arg trick, or materialize "
                         "inside the loop"
                         % ", ".join(sorted(captured)))

    def _check_call(self, node, scope):
        short = _call_short(node)
        arg = node.args[0] if node.args else None

        # GT004 len(gen) / GT003 bool(gen) / GT026 reversed(gen)
        if short == "len" and arg is not None and (
                self._is_gen_expr(arg, scope) or
                self._is_async_gen_expr(arg, scope)):
            self.add(node, "error", "GT004",
                     "len() on a generator: generators have no "
                     "length (it is unknown until consumed), so "
                     "this raises TypeError. Materialize with "
                     "list(...) and take len of that, or count "
                     "while iterating")
        if short == "bool" and arg is not None and \
                self._is_gen_expr(arg, scope):
            self.add(node, "warning", "GT003",
                     "bool() on a generator is always True, even "
                     "for one that yields nothing or is "
                     "exhausted; it says nothing about whether "
                     "items remain. Peek with next(gen, sentinel) "
                     "or materialize with list(...)")
        if short == "reversed" and arg is not None and (
                self._is_gen_expr(arg, scope) and not (
                    isinstance(arg, ast.Call) and
                    _call_short(arg) == "reversed")):
            self.add(node, "error", "GT026",
                     "reversed() on a generator: reversing needs "
                     "a sequence with __len__/__getitem__ or "
                     "__reversed__, so this raises TypeError. "
                     "Use reversed(list(gen)), accepting that it "
                     "materializes and consumes the generator")

        # GT025 iter(iterator)
        if short == "iter" and arg is not None and \
                self._is_gen_expr(arg, scope):
            self.add(node, "info", "GT025",
                     "iter() on something that is already an "
                     "iterator returns the same object, not a "
                     "fresh pass: items already consumed stay "
                     "gone. If a restart was intended, recreate "
                     "the generator or materialize a list and "
                     "iter() that")

        # GT023 infinite iterator fully consumed.
        if short in FULL_CONSUMERS or short == "join":
            if arg is not None and self._is_infinite(arg, scope):
                self.add(node, "error", "GT023",
                         "%s() on an infinite iterator: it will "
                         "consume forever, growing memory until "
                         "the process is killed, with no error. "
                         "Bound it first with "
                         "itertools.islice(it, n) or takewhile"
                         % short)

        # GT020 zip truncation (info) / known mismatch (warning).
        if short == "zip" and len(node.args) >= 2:
            has_strict = any(kw.arg == "strict"
                             for kw in node.keywords)
            lengths = [self._known_len(a, scope) for a in node.args]
            known = [x for x in lengths if x is not None]
            if len(known) >= 2 and len(set(known)) > 1 and \
                    not has_strict:
                self.add(node, "warning", "GT020",
                         "zip() over inputs of known different "
                         "lengths (%s): zip stops at the shortest "
                         "and silently drops the tail of the "
                         "others. Fix the lengths, use "
                         "itertools.zip_longest, or pass "
                         "strict=True to make the mismatch raise"
                         % ", ".join(str(x) for x in lengths))
            elif not has_strict and not all(
                    self._is_sequence_expr(a, scope)
                    for a in node.args):
                self.add(node, "info", "GT020",
                         "zip() without strict=True stops at the "
                         "shortest input and silently drops the "
                         "tail of the others; with iterators the "
                         "lengths are not visible here. Pass "
                         "strict=True (Python 3.10+) if unequal "
                         "lengths are a bug, or zip_longest if "
                         "padding is intended")

        # GT021 enumerate index arithmetic.
        # (Handled in _check_loops, where the loop target is known.)

        # GT024 / GT014 next() without default.
        if short == "next" and len(node.args) == 1 and \
                not node.keywords:
            func = self._enclosing_func(node)
            in_genexp = any(isinstance(a, ast.GeneratorExp)
                            for a in self._ancestors(node))
            in_try = any(isinstance(a, ast.Try)
                         for a in self._ancestors(node))
            if in_genexp:
                pass  # GT015 already reports it
            elif isinstance(func, (ast.FunctionDef,
                                   ast.AsyncFunctionDef)) and \
                    _has_yield(func) and not in_try:
                self.add(node, "warning", "GT014",
                         "next() without a default inside "
                         "generator '%s': if the inner iterator "
                         "is exhausted, its StopIteration is "
                         "converted to RuntimeError by PEP 479 "
                         "instead of ending this generator. Pass "
                         "a default and return when you see it, "
                         "or guard with try/except StopIteration"
                         % func.name)
            elif not in_try:
                self.add(node, "info", "GT024",
                         "next() without a default raises "
                         "StopIteration when the iterator is "
                         "empty, which is easy to forget at a "
                         "call site that assumed an item exists. "
                         "Pass a default, next(it, None), if "
                         "empty is possible, or keep it inside "
                         "try/except StopIteration")

        # GT029 any/all over a generator name.
        if short in ("any", "all") and arg is not None and \
                self._is_gen_expr(arg, scope) and not isinstance(
                    arg, ast.GeneratorExp):
            self.add(node, "info", "GT029",
                     "%s() over a generator short-circuits: it "
                     "stops pulling at the first decisive item "
                     "and leaves the generator partly consumed, "
                     "so a later pass sees only the remainder. "
                     "Fine if that is intended; materialize "
                     "first if the rest is needed" % short)

        # GT040 same iterator twice in one call.
        if short in ("zip", "chain") and len(node.args) >= 2:
            names = [a.id for a in node.args
                     if isinstance(a, ast.Name) and
                     a.id in scope["gens"]]
            dupes = {n for n in names if names.count(n) > 1}
            for name in sorted(dupes):
                self.add(node, "warning", "GT040",
                         "the same iterator '%s' is passed twice "
                         "to %s(): both slots pull from one "
                         "cursor, so items interleave between "
                         "the slots (zip) or the second pass is "
                         "empty (chain). Use itertools.tee(%s) "
                         "for two independent passes"
                         % (name, short, name))

        # GT012 throw() misuse: non-exception / StopIteration.
        if isinstance(node.func, ast.Attribute) and \
                node.func.attr == "throw" and node.args:
            exc = node.args[0]
            exc_name = _dotted(exc.func) if isinstance(
                exc, ast.Call) else _dotted(exc)
            short_exc = exc_name.rsplit(".", 1)[-1] if exc_name \
                else None
            if isinstance(exc, ast.Constant):
                self.add(node, "error", "GT012",
                         "throw() with a non-exception value: "
                         "throw expects an exception type or "
                         "instance, so this raises TypeError at "
                         "the throw site. Pass e.g. "
                         "throw(ValueError('...'))")
            elif short_exc in ("StopIteration", "GeneratorExit"):
                self.add(node, "warning", "GT012",
                         "throw(%s) into a generator: %s is the "
                         "iterator protocol's own control flow, "
                         "so this ends the generator in ways "
                         "callers rarely expect (and PEP 479 "
                         "turns a propagated StopIteration into "
                         "RuntimeError). Use close() to finish "
                         "it, or throw a domain exception"
                         % (short_exc, short_exc))

        # GT030 await on async generator / list(async gen).
        if short in FULL_CONSUMERS and arg is not None and \
                self._is_async_gen_expr(arg, scope):
            self.add(node, "error", "GT030",
                     "%s() on an async generator: async "
                     "generators only support 'async for' and "
                     "anext(), so this raises TypeError. "
                     "Collect with '[x async for x in agen]'"
                     % short)

    def _is_infinite(self, node, scope):
        if isinstance(node, ast.Call):
            short = _call_short(node)
            if short in INFINITE_ITERTOOLS:
                return True
            if short == "repeat" and len(node.args) < 2 and not \
                    any(kw.arg == "times" for kw in node.keywords):
                return True
            if isinstance(node.func, ast.Name) and \
                    node.func.id in self.infinite_gens:
                return True
            if short == "islice":
                return False
        if isinstance(node, ast.Name):
            for name, _n, value, _t in scope.get("assigns", []):
                if name == node.id and self._is_infinite(value, scope):
                    return True
        if isinstance(node, ast.GeneratorExp):
            return any(self._is_infinite(g.iter, scope)
                       for g in node.generators)
        return False

    def _known_len(self, node, scope):
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            return len(node.elts)
        if isinstance(node, ast.Constant) and isinstance(
                node.value, (str, bytes)):
            return len(node.value)
        if isinstance(node, ast.Call) and _call_short(node) == "range" \
                and node.args and all(
                    isinstance(a, ast.Constant) and
                    isinstance(a.value, int) for a in node.args):
            try:
                return len(range(*[a.value for a in node.args]))
            except (TypeError, ValueError):
                return None
        if isinstance(node, ast.Name):
            for name, _n, value, _t in reversed(scope.get("assigns", [])):
                if name == node.id:
                    return self._known_len(value, scope)
        return None

    # ------------------------------------------------ loop checks
    def _check_loops(self, tree):
        for node in ast.walk(tree):
            if isinstance(node, ast.AsyncFor):
                scope = self._scope_for(node)
                if (self._is_gen_expr(node.iter, scope) or
                        self._is_sequence_expr(node.iter, scope)) \
                        and not self._is_async_gen_expr(
                            node.iter, scope):
                    self.add(node, "error", "GT030",
                             "'async for' over a synchronous "
                             "iterator/generator: it has no "
                             "__aiter__, so this raises TypeError. "
                             "Use plain 'for', or make the "
                             "producer an async generator "
                             "(async def with yield)")
                elif isinstance(node.iter, ast.Name) and \
                        node.iter.id in scope["async_gens"]:
                    if any(isinstance(n, ast.Break)
                           for n in ast.walk(node)):
                        aclosed = any(
                            isinstance(n, ast.Call) and isinstance(
                                n.func, ast.Attribute) and
                                n.func.attr == "aclose" and isinstance(
                                    n.func.value, ast.Name) and
                                n.func.value.id == node.iter.id
                            for n in scope["nodes"])
                        resource_covered = any(
                            nm == node.iter.id and
                            isinstance(val, ast.Call) and
                            isinstance(val.func, ast.Name) and
                            val.func.id in self.resource_gens
                            for nm, _nd, val in
                            scope["gen_assignments"])
                        if not aclosed and not resource_covered:
                            self.add(node, "warning", "GT031",
                                     "breaking out of 'async for' "
                                     "over '%s' leaves the async "
                                     "generator suspended: its "
                                     "finally/cleanup runs only "
                                     "when the loop finalizes it. "
                                     "Wrap it in 'async with "
                                     "contextlib.aclosing(%s)' or "
                                     "await %s.aclose()"
                                     % (node.iter.id, node.iter.id,
                                        node.iter.id))
                continue
            if not isinstance(node, ast.For):
                continue
            scope = self._scope_for(node)
            # GT030 for over async generator.
            if self._is_async_gen_expr(node.iter, scope):
                self.add(node, "error", "GT030",
                         "plain 'for' over an async generator: "
                         "it has no __iter__, so this raises "
                         "TypeError. Use 'async for' inside an "
                         "async function")
            # GT021 enumerate index arithmetic.
            if isinstance(node.iter, ast.Call) and \
                    _call_short(node.iter) == "enumerate" and \
                    isinstance(node.target, (ast.Tuple, ast.List)) \
                    and node.target.elts and isinstance(
                        node.target.elts[0], ast.Name):
                idx = node.target.elts[0].id
                for sub in ast.walk(node):
                    if isinstance(sub, ast.BinOp) and isinstance(
                            sub.op, (ast.Add, ast.Sub)) and \
                            isinstance(sub.left, ast.Name) and \
                            sub.left.id == idx and isinstance(
                                sub.right, ast.Constant) and \
                            sub.right.value == 1:
                        self.add(sub, "info", "GT021",
                                 "'%s %s 1' inside an enumerate "
                                 "loop usually means the start "
                                 "value is fighting the use site: "
                                 "enumerate(xs, start=1) for "
                                 "human numbering or start=0 "
                                 "(the default) for indexing, and "
                                 "drop the arithmetic"
                                 % (idx, "+" if isinstance(
                                     sub.op, ast.Add) else "-"))
                        break
            # GT018 / GT019 mutation while iterating.
            iterated = None
            iterated_dict = False
            if isinstance(node.iter, ast.Name):
                iterated = node.iter.id
                iterated_dict = iterated in scope["dicts"]
            elif isinstance(node.iter, ast.Call) and \
                    _call_short(node.iter) == "enumerate" and \
                    node.iter.args and isinstance(
                        node.iter.args[0], ast.Name):
                iterated = node.iter.args[0].id
                iterated_dict = iterated in scope["dicts"]
            elif isinstance(node.iter, ast.Call) and isinstance(
                    node.iter.func, ast.Attribute) and \
                    node.iter.func.attr in ("keys", "values",
                                            "items") and isinstance(
                        node.iter.func.value, ast.Name):
                iterated = node.iter.func.value.id
                iterated_dict = True
            if iterated:
                for sub in ast.walk(node):
                    if sub is node:
                        continue
                    # Don't descend into nested functions.
                    func = self._enclosing_func(sub)
                    loop_func = self._enclosing_func(node)
                    if func is not loop_func:
                        continue
                    if isinstance(sub, ast.Call) and isinstance(
                            sub.func, ast.Attribute) and isinstance(
                            sub.func.value, ast.Name) and \
                            sub.func.value.id == iterated and \
                            sub.func.attr in MUTATING_METHODS:
                        if iterated_dict and sub.func.attr in (
                                "pop", "popitem", "clear", "update",
                                "setdefault"):
                            self.add(sub, "error", "GT019",
                                     "'%s.%s(...)' while iterating "
                                     "'%s': changing a dict's size "
                                     "during iteration raises "
                                     "RuntimeError ('dictionary "
                                     "changed size during "
                                     "iteration'). Iterate "
                                     "list(%s) or collect keys to "
                                     "change and apply them after "
                                     "the loop"
                                     % (iterated, sub.func.attr,
                                        iterated, iterated))
                        else:
                            self.add(sub, "warning", "GT018",
                                     "'%s.%s(...)' while iterating "
                                     "'%s': mutating a collection "
                                     "during iteration skips or "
                                     "repeats elements (and can "
                                     "loop forever when appending). "
                                     "Iterate a copy, list(%s), or "
                                     "build a new collection"
                                     % (iterated, sub.func.attr,
                                        iterated, iterated))
                    elif isinstance(sub, ast.Delete):
                        for t in sub.targets:
                            if isinstance(t, ast.Subscript) and \
                                    isinstance(t.value, ast.Name) \
                                    and t.value.id == iterated:
                                if iterated_dict:
                                    self.add(sub, "error", "GT019",
                                             "deleting from '%s' "
                                             "while iterating it: "
                                             "changing a dict's "
                                             "size during iteration "
                                             "raises RuntimeError. "
                                             "Iterate list(%s) or "
                                             "collect keys first"
                                             % (iterated, iterated))
                                else:
                                    self.add(sub, "warning",
                                             "GT018",
                                             "deleting from '%s' "
                                             "while iterating it "
                                             "shifts the remaining "
                                             "elements and skips "
                                             "one. Iterate a copy "
                                             "or build a new list"
                                             % iterated)
                    elif isinstance(sub, ast.AugAssign) and \
                            isinstance(sub.target, ast.Name) and \
                            sub.target.id == iterated:
                        self.add(sub, "warning", "GT018",
                                 "'%s += ...' while iterating "
                                 "'%s' extends the very sequence "
                                 "being walked, so the new items "
                                 "are visited too (or the loop "
                                 "never ends). Iterate a copy or "
                                 "collect separately"
                                 % (iterated, iterated))
            # GT039 groupby group stored.
            if isinstance(node.iter, ast.Call) and \
                    _call_short(node.iter) == "groupby" and \
                    isinstance(node.target, (ast.Tuple, ast.List)) \
                    and len(node.target.elts) == 2 and isinstance(
                        node.target.elts[1], ast.Name):
                group = node.target.elts[1].id
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Call) and \
                            _call_short(sub) in ("append", "extend",
                                                 "insert", "add") \
                            and sub.args and isinstance(
                                sub.args[0], ast.Name) and \
                            sub.args[0].id == group:
                        self.add(sub, "warning", "GT039",
                                 "storing the groupby group '%s' "
                                 "for later: each group is a view "
                                 "into the same underlying iterator "
                                 "and is exhausted as soon as the "
                                 "outer loop advances, so stored "
                                 "groups come out empty. Store "
                                 "list(%s) instead" % (group, group))
                    elif isinstance(sub, ast.Assign) and isinstance(
                            sub.value, ast.Name) and \
                            sub.value.id == group and any(
                                isinstance(t, ast.Subscript)
                                for t in sub.targets):
                        self.add(sub, "warning", "GT039",
                                 "storing the groupby group '%s' "
                                 "for later: it is exhausted when "
                                 "the outer loop advances, so it "
                                 "will be empty when read. Store "
                                 "list(%s) instead" % (group, group))


def scan_text(text, filename="<stdin>"):
    """Scan Python source *text* and return a list of Finding.

    A file that does not parse yields one ``GT001`` finding
    rather than an exception or a silent skip.
    """
    return _Scanner(text, filename).run()


def scan_file(path):
    """Read and scan one file. Raises OSError if unreadable."""
    with open(path, "rb") as fh:
        raw = fh.read()
    return scan_text(raw.decode("utf-8", errors="replace"),
                     filename=path)


def _collect_paths(paths):
    """Expand directories to their *.py files, recursively."""
    files = []
    errors = []
    for path in paths:
        if path == "-":
            files.append(path)
        elif os.path.isdir(path):
            found = []
            for root, dirs, names in os.walk(path):
                dirs[:] = sorted(d for d in dirs
                                 if d not in SKIP_DIRS)
                for name in sorted(names):
                    if name.endswith(".py"):
                        found.append(os.path.join(root, name))
            if not found:
                errors.append("generator-traps: no *.py files "
                              "under %s" % path)
            files.extend(found)
        elif os.path.isfile(path):
            files.append(path)
        else:
            errors.append(
                "generator-traps: %s: no such file or directory"
                % path)
    return files, errors


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="generator-traps",
        description="Scan Python for generator and iterator "
                    "mistakes that bite silently: exhausted "
                    "iterators reused, truthiness tests that are "
                    "always True, len()/indexing a generator, "
                    "return values iteration throws away, "
                    "send() before the first next(), "
                    "StopIteration inside a generator becoming "
                    "RuntimeError, mutating a collection while "
                    "iterating it, zip truncation, infinite "
                    "iterators fed to list(), async-generator "
                    "mixups, and more. Exit code: 0 clean (info "
                    "findings don't count), 1 warning or error "
                    "findings, 2 usage problems or unreadable "
                    "files.")
    parser.add_argument("paths", nargs="*", metavar="PATH",
                        help="Python files to scan; a directory "
                             "is scanned recursively for *.py, "
                             "and - reads standard input")
    parser.add_argument("--json", action="store_true",
                        help="machine-readable JSON output")
    parser.add_argument("--format", choices=("text", "json"),
                        default=None, help="output format")
    parser.add_argument("--version", action="version",
                        version="generator-traps " + __version__)
    args = parser.parse_args(argv)
    if not args.paths:
        parser.error("give at least one Python file, directory, "
                     "or - for stdin")
    as_json = args.json or args.format == "json"

    files, errors = _collect_paths(args.paths)
    for message in errors:
        print(message, file=sys.stderr)
    unreadable = bool(errors)

    all_findings = []
    scanned = 0
    for path in files:
        try:
            if path == "-":
                found = scan_text(sys.stdin.read(),
                                  filename="<stdin>")
            else:
                found = scan_file(path)
        except OSError as exc:
            print("generator-traps: %s: %s"
                  % (path, exc.strerror or exc), file=sys.stderr)
            unreadable = True
            continue
        scanned += 1
        all_findings.extend(found)

    counts = {"error": 0, "warning": 0, "info": 0}
    for finding in all_findings:
        counts[finding.severity] += 1

    if as_json:
        print(json.dumps({
            "files": scanned,
            "findings": [f.as_dict() for f in all_findings],
            "summary": counts,
        }, indent=2, ensure_ascii=True))
    else:
        for finding in all_findings:
            print(finding)
        print("generator-traps: %d file(s), %d error(s), %d "
              "warning(s), %d info"
              % (scanned, counts["error"], counts["warning"],
                 counts["info"]))

    if unreadable:
        return 2
    if counts["error"] or counts["warning"]:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
