# generator-traps

A generator is not a list that happens to be lazy. It is a
one-shot cursor, and most of the bugs come from treating it
like a collection. Somebody iterates `rows` to print them,
then calls `list(rows)` to count them, and gets `[]` with no
error anywhere. Somebody writes `if rows:` to check whether
there is anything to process, and the branch is taken even
when the generator would yield nothing, because a generator
object is always truthy. `len(rows)` and `rows[0]` at least
have the decency to raise `TypeError`. The quieter ones do
not raise at all: `return total` at the end of a generator
function is thrown away by every ordinary `for` loop, a
generator function that is called and never iterated runs
none of its body (so the write it was supposed to do never
happens), `zip(names, scores)` stops at the shorter side and
drops the tail without a word, `4 in stream` consumes
everything up to the match, and `any(stream)` leaves the
rest half-eaten for whoever comes next.

The loud ones are loud in the wrong place. `gen.send(value)`
before the first `next()` raises `TypeError: can't send
non-None value to a just-started generator`. A `raise
StopIteration` inside a generator has been a `RuntimeError`
since PEP 479, and so has a bare `next(it)` inside a
generator when `it` runs out. Yielding inside a `finally`
block, or after catching `GeneratorExit`, raises
`RuntimeError: generator ignored GeneratorExit` exactly when
the consumer tries to close things down cleanly. Deleting
from a dict while iterating it raises `RuntimeError`;
appending to a list while iterating it does something worse,
which is keep going. And `list(itertools.count())` never
raises anything, because it never comes back.

generator-traps parses Python source with the standard
library `ast` module and flags the shapes that produce those
bugs, explaining in plain English what the iterator protocol
actually does with the code and what to use instead:
materialize with `list()` when you need it twice, `yield
from` instead of a hand-written re-yield loop, `strict=True`
on `zip`, a default on `next()`, `contextlib.closing` /
`aclosing` for generators that hold files, `itertools.tee`
when two passes are real. Point it at files, a directory, or
stdin. Standard-library Python 3.9+, no dependencies, and it
never imports or executes the code it scans.

It is a focused trap-finder, not a type checker or a linter.
It tracks, per scope, names bound to generator expressions,
calls to generator functions defined in the same file,
`iter()`/`map()`/`filter()`/`enumerate()`/`zip()` results,
common `itertools` iterators, and open files, and follows how
each such name is consumed. It does not follow imports into
other files, so a generator returned from another module or
passed in as an unannotated parameter is invisible (annotate
it `Iterator`/`Generator` and it is tracked). The alternative,
resolving the whole program, would mean importing the code
being scanned, so the heuristic is deliberate and documented
rather than hidden. A `zip(..., strict=True)`, a `next(gen,
None)`, a generator closed after use, a mutation over
`list(xs)`, and an immediately consumed generator expression
in a loop are all left alone, because all of those are fine.

It's not on PyPI. Install it from GitHub:

```bash
pip install git+https://github.com/Doooo4love/generator-traps
generator-traps report_pipeline.py
```

Or clone it and run from the checkout:

```bash
git clone https://github.com/Doooo4love/generator-traps
cd generator-traps
python3 -m generator_traps report_pipeline.py
```

## What it looks like

There's a deliberately trap-laden report pipeline in
`examples/`. Checking it (output trimmed) gives:

```console
$ generator-traps examples/report_pipeline.py
...
examples/report_pipeline.py:69:5: warning GT009 generator-not-closed: 'rows' comes from 'read_rows', which opens a resource: if iteration stops early (break, exception, return) the cleanup after the yield runs only when the generator is closed or garbage-collected, which may be never or at interpreter shutdown. Exhaust it, call rows.close(), or wrap it in contextlib.closing
...
examples/report_pipeline.py:81:11: warning GT027 partial-consumption-then-reuse: 'fresh' was already partly consumed (next()/any()/all()/'in' advance it) before this full pass: the items already pulled are gone, so this sees only the remainder, silently. Materialize with list(...) up front if both the peek and the full pass are needed
...
examples/report_pipeline.py:133:16: warning GT040 same-iterator-twice: the same iterator 'stream' is passed twice to zip(): both slots pull from one cursor, so items interleave between the slots (zip) or the second pass is empty (chain). Use itertools.tee(stream) for two independent passes
...
generator-traps: 1 file(s), 11 error(s), 24 warning(s), 7 info
```

## Usage

```bash
generator-traps report_pipeline.py        # one file
generator-traps a.py b.py                 # several
generator-traps src/                      # a directory: *.py, recursively
generator-traps - < report_pipeline.py    # stdin
generator-traps --json report_pipeline.py # machine-readable findings
generator-traps --format json report_pipeline.py  # same thing
```

Findings print as `file:line:col: severity CODE rule-id:
explanation`, followed by a one-line summary. Rule codes
(`GT001` and friends) are stable, so a CI baseline can key on
them even if a message is reworded later. Exit codes: 0 if
everything is clean (info findings don't count), 1 if any
warning or error trap was found, 2 for usage problems and
unreadable files. That makes it easy to drop into CI or a
pre-commit hook. A file that does not parse is reported as a
`GT001` finding rather than silently skipped. Directory scans
skip `.git`, `__pycache__`, `venv`/`.venv` and friends.

There is also a small Python API:

```python
from generator_traps import scan_text, scan_file, RULES

findings = scan_text(source, filename="pipeline.py")
for f in findings:
    print(f.file, f.line, f.severity, f.code, f.message)
```

## What it checks

| Code | Rule | Severity | What it catches |
| --- | --- | --- | --- |
| `GT001` | `syntax-error` | error | The file does not parse, so nothing in it was scanned; reported instead of skipped. A bare `yield` as a lambda body gets a specific hint |
| `GT002` | `exhausted-iterator-reuse` | warning | The same generator consumed to exhaustion twice in one scope (`for` then `list()`, `sorted()` then a loop): the second pass silently sees zero items. Reassigning a fresh generator in between is exempt |
| `GT003` | `generator-truthiness` | warning | `if gen:`, `while gen:`, `not gen`, `bool(gen)`: a generator object is always truthy, even empty or exhausted. Peek with `next(gen, sentinel)` or materialize |
| `GT004` | `len-on-generator` | error | `len(gen)` raises `TypeError`; the length is unknown until consumed. Materialize with `list()` or count while iterating |
| `GT005` | `index-or-slice-generator` | error | `gen[0]` / `gen[:2]` raise `TypeError`. Use `list(gen)[0]` or `itertools.islice` for a lazy slice |
| `GT006` | `generator-return-value-lost` | warning | `return <value>` in a (async) generator function: ordinary iteration throws it away; it only surfaces as `StopIteration.value` or the value of `yield from`. Yield it, store it, or split the function |
| `GT007` | `yield-in-try-finally` | info | Yield inside `try`/`finally`: the finally also runs on break, exception, and `close()`, possibly much later at garbage collection. Right cleanup shape; make sure it tolerates running early |
| `GT008` | `yield-in-finally` | error | Yield inside a `finally` block raises `RuntimeError: generator ignored GeneratorExit` when the generator is closed. Finally blocks may only clean up |
| `GT009` | `generator-not-closed` | warning | A generator from a function that opens a resource (`open`, socket, session) that is never `close()`d, `closing()`-wrapped, or returned: cleanup waits for garbage collection. Exhaust it, close it, or wrap it |
| `GT010` | `manual-yield-loop` | warning | `for x in xs: yield x` instead of `yield from xs`: `send()`/`throw()` stop at the loop and the inner return value is lost. Transforming loops (`yield x * 2`) are exempt |
| `GT011` | `send-before-first-next` | error | `gen.send(value)` with a non-`None` value before any `next()`/`send(None)`: `TypeError: can't send non-None value to a just-started generator`. Prime it first |
| `GT012` | `throw-close-misuse` | warning/error | Advancing a generator after `close()` (it stays closed, loops run zero times), `throw()` with a non-exception, or `throw(StopIteration/GeneratorExit)` hijacking the protocol's own control flow |
| `GT013` | `stopiteration-in-generator` | error | `raise StopIteration` inside a generator: PEP 479 converts it to `RuntimeError`. Use a bare `return` |
| `GT014` | `next-without-default-in-generator` | warning | `next(it)` with no default inside a generator: exhaustion becomes `RuntimeError` under PEP 479 instead of ending iteration. Pass a default or guard with `try` |
| `GT015` | `next-without-default-in-genexp` | warning | The same inside a generator expression, where the converted `RuntimeError` is even harder to trace |
| `GT016` | `generator-never-iterated` | warning | A generator call discarded as a statement, a genexp created and dropped, or a generator assigned and never loaded: none of the body ever runs, side effects included |
| `GT017` | `generator-expected-sequence` | warning | A generator bound to a `*_list`-style name, a `list`-annotated variable, or returned from a `-> list` function: callers trusting the name/annotation get no `len()`, no indexing, and an empty second pass |
| `GT018` | `mutate-collection-while-iterating` | warning | `xs.append/remove/...`, `del xs[i]`, or `xs += ...` inside `for x in xs` (including under `enumerate`): elements are skipped or repeated, and appending can loop forever. Iterate a copy |
| `GT019` | `delete-dict-while-iterating` | error | `del d[k]`, `d.pop(k)` and friends while iterating `d` or `d.keys()`: `RuntimeError: dictionary changed size during iteration`. Iterate `list(d)` or collect keys first |
| `GT020` | `zip-truncation` | warning/info | `zip` over inputs of known different lengths (warning), or over iterators without `strict=True` (info): zip stops at the shortest and drops the tail silently. `strict=True` and equal-length literals are exempt |
| `GT021` | `enumerate-index-arithmetic` | info | `i - 1` / `i + 1` on the enumerate index inside the loop: the `start=` value is fighting the use site. Pick the start that matches and drop the arithmetic |
| `GT022` | `tee-original-used-after` | warning | Using the original iterator after `itertools.tee(it)`: advancing it steals items from every branch. Use only the branches, or tee into one more |
| `GT023` | `infinite-iterator-consumed` | error | `list()`/`sum()`/`sorted()`/... over `itertools.count`/`cycle`, unbounded `repeat`, a `while True: yield` generator, or a genexp over one: it consumes forever. Bound with `islice`/`takewhile` first |
| `GT024` | `next-without-default` | info | `next(gen)` outside a `try`: raises `StopIteration` when empty. Pass a default if empty is possible |
| `GT025` | `iter-on-iterator` | info | `iter(gen)` returns the same cursor, not a fresh pass; consumed items stay gone. Recreate the generator or materialize |
| `GT026` | `reversed-on-generator` | error | `reversed(gen)` raises `TypeError`; reversing needs a sequence. `reversed(list(gen))` works and consumes it |
| `GT027` | `partial-consumption-then-reuse` | warning | `next()`/`any()`/`all()`/`in` partly consumes a generator, then a full pass sees only the remainder, silently |
| `GT028` | `membership-test-consumes` | warning | `x in gen` pulls items until a match or exhaustion; everything up to the match is gone for later passes, and a miss drains it |
| `GT029` | `any-all-short-circuit` | info | `any(gen)`/`all(gen)` stops at the first decisive item and leaves the generator partly consumed. A genexp argument is exempt |
| `GT030` | `async-generator-misuse` | error | Plain `for` over an async generator, `async for` over a sync iterator/sequence, `await agen()`, or `list(agen())`: all `TypeError`. Use `async for` / `anext()` / an async comprehension |
| `GT031` | `async-generator-not-aclosed` | warning | An async generator holding a resource, or broken out of in `async for`, with no `aclose()`/`aclosing()`: cleanup waits for the event loop's finalizer |
| `GT032` | `yield-in-lambda` | warning | `lambda: (yield x)` is legal and makes a generator function, so calling it runs none of the body. Write a named `def` |
| `GT033` | `genexp-late-binding` | warning | A generator expression created in a loop, stored for later, and capturing the loop variable by reference: every stored genexp sees the final value. Immediately consumed genexps are exempt |
| `GT034` | `yield-from-non-iterable` | error/info | `yield from 42` (error, `TypeError` on first advance), `yield from dict` (keys only, values dropped), `yield from "abc"` (one character at a time) |
| `GT035` | `generator-function-not-called` | error | Iterating, `list()`-ing, `next()`-ing, or `yield from`-ing a generator function without calling it: a function object is not iterable. A local variable shadowing the name is exempt |
| `GT036` | `yield-after-generatorexit` | error | Yielding after catching `GeneratorExit`: `close()` requires exit, so this raises `RuntimeError`. Clean up and re-raise or return |
| `GT037` | `generator-compared-to-sequence` | warning | `gen == []` is always `False` (identity comparison), even if it would yield exactly those items. Compare `list(gen)` |
| `GT038` | `contextmanager-yield-without-finally` | warning | A `@contextmanager`/`@asynccontextmanager` generator yielding outside `try`/`finally`: cleanup after the yield is skipped when the `with` block raises |
| `GT039` | `groupby-group-stored` | warning | Storing an `itertools.groupby` group for later: it is a view into the shared iterator and is empty once the outer loop advances. Store `list(group)` |
| `GT040` | `same-iterator-twice` | warning | `zip(g, g)` / `chain(g, g)`: both slots pull from one cursor, so items interleave or the second pass is empty. Use `itertools.tee` |

## What it is not

It is not a dataflow analysis, a type checker, or a
substitute for knowing the iterator protocol. It will not
tell you whether a generator should have been a list in the
first place, whether `yield from` delegation is the right
design, or whether a lazy pipeline is worth its complexity
(a style question with no trap in it, deliberately not
attempted). It finds the places where an iterator is
exhausted, partly eaten, tested as if it were a collection,
closed and reused, fed to something that will never return,
or confused with the function that makes it, and explains
what each one costs.

## Limitations

Honest ones, so you know where the edges are:

- Detection is name- and shape-based only. It never imports
  or executes scanned code, has no types, and follows no
  imports into other files. A generator defined in another
  module, returned from a helper, stored in an attribute or
  a container, or passed as an unannotated parameter is
  invisible; annotating parameters `Iterator`/`Generator`
  makes them tracked. Generator functions are matched by
  bare name within the file, so two same-named functions in
  different classes can be confused (a local variable or
  parameter shadowing the name is handled).
- Consumption tracking is per scope and linear by source
  position. It does not model branches: a generator consumed
  in one `if` branch and again in the `else` branch looks
  like two passes, and consumption inside a nested function
  or a callback is a separate scope. Passing a generator to
  an unknown function is treated as escaping, not consuming,
  so exhaustion through a helper is missed. Aliases
  (`h = g`) are recognized as generators but their
  consumption is tracked under each name separately.
- Some rules are heuristics by design. `GT020` (info) fires
  on any `zip` over non-sequences without `strict=True`,
  including correct ones; `GT024`, `GT025`, `GT029`, and
  `GT021` flag shapes that are often deliberate; `GT009`
  and `GT031` guess "holds a resource" from `open`/socket/
  session calls in the generator body and cannot see a
  `try`/`finally` that makes early exit safe, or a caller
  that closes it. `GT017` trusts names like `rows_list`.
  `GT023` knows `count`/`cycle`/unbounded `repeat` and
  `while True: yield` without a `break`; an infinite
  generator hidden behind a helper or a condition it cannot
  see slips through.
- Mutation detection (`GT018`/`GT019`) covers the iterated
  name itself, including under `enumerate` and dict views.
  Mutating through an alias, an attribute (`self.xs`), or a
  helper call is not seen, and neither is mutating a
  collection while iterating a generator that reads from it.
- Only `*.py` files are picked up when scanning a directory.
  Notebooks and templates have to be extracted first, or
  piped in through stdin.

## Contributing

Issues and pull requests are welcome. A new rule needs a
positive and a negative test, a stable `GT` code (take the
next free number; codes are never reused), and a message that
explains the actual behavior -- what exhaustion, closing,
`send`/`throw`, or PEP 479 does with this code -- plus the
fix. Rules that would fire on ordinary single-pass iteration,
guarded `next()` calls, or deliberate short-circuiting will
be asked to narrow themselves by name or shape first; keeping
false positives low is the whole point.

## Development

```bash
python3 -m unittest discover -s tests -v
# or, if you have pytest:
python3 -m pytest tests/
```

MIT licensed.
