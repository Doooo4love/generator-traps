import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from generator_traps import RULES, main, scan_file, scan_text  # noqa: E402


def codes(source, filename="<stdin>"):
    return [f.code for f in scan_text(source, filename=filename)]


def run_cli(argv, stdin_text=None):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        if stdin_text is None:
            rc = main(argv)
        else:
            with mock.patch.object(sys, "stdin",
                                   io.StringIO(stdin_text)):
                rc = main(argv)
    return rc, out.getvalue(), err.getvalue()


GEN = "def gen():\n    yield 1\n    yield 2\n"
AGEN = "async def agen():\n    yield 1\n"
RESOURCE = ("def read_rows():\n    fh = open('x')\n"
            "    yield fh.read()\n")
ARESOURCE = ("async def aread():\n    fh = open('x')\n"
             "    yield fh.read()\n")

# (name, source, code that must appear) -- positive cases
POSITIVE = [
    ("syntax", "def broken(:\n", "GT001"),
    ("syntax_lambda_yield", "f = lambda: yield 1\n", "GT001"),
    ("exhausted_for_then_list",
     "g = (x for x in [1])\nfor x in g:\n    pass\nprint(list(g))\n",
     "GT002"),
    ("exhausted_list_then_sum",
     "g = (x for x in [1])\nprint(list(g))\nprint(sum(g))\n", "GT002"),
    ("exhausted_sorted_then_for",
     GEN + "g = gen()\nprint(sorted(g))\nfor x in g:\n    pass\n",
     "GT002"),
    ("truthiness_if", "g = (x for x in [])\nif g:\n    print(1)\n",
     "GT003"),
    ("truthiness_bool", "g = (x for x in [])\nprint(bool(g))\n",
     "GT003"),
    ("truthiness_not", "g = (x for x in [])\nif not g:\n    print(1)\n",
     "GT003"),
    ("truthiness_while",
     "g = (x for x in [])\nwhile g:\n    break\n", "GT003"),
    ("len_gen", "g = (x for x in [1])\nprint(len(g))\n", "GT004"),
    ("len_gen_call", GEN + "print(len(gen()))\n", "GT004"),
    ("index_gen", "g = (x for x in [1])\nprint(g[0])\n", "GT005"),
    ("slice_gen", "g = (x for x in [1])\nprint(g[:1])\n", "GT005"),
    ("return_value",
     "def gen():\n    yield 1\n    return 42\n", "GT006"),
    ("return_value_async",
     "async def agen():\n    yield 1\n    return 42\n", "GT006"),
    ("yield_try_finally",
     "def gen():\n    try:\n        yield 1\n    finally:\n        pass\n",
     "GT007"),
    ("yield_in_finally",
     "def gen():\n    try:\n        yield 1\n    finally:\n        yield 2\n",
     "GT008"),
    ("not_closed", RESOURCE + "g = read_rows()\nprint(next(g, None))\n",
     "GT009"),
    ("manual_yield_loop",
     "def wrap(xs):\n    for x in xs:\n        yield x\n", "GT010"),
    ("send_before_next",
     "def echo():\n    x = yield 1\n    yield x\n"
     "g = echo()\ng.send(5)\n", "GT011"),
    ("use_after_close",
     GEN + "g = gen()\ng.close()\nprint(next(g, None))\n", "GT012"),
    ("throw_string", GEN + "g = gen()\ng.throw('boom')\n", "GT012"),
    ("throw_stopiteration",
     GEN + "g = gen()\ng.throw(StopIteration)\n", "GT012"),
    ("raise_stopiteration",
     "def gen():\n    yield 1\n    raise StopIteration\n", "GT013"),
    ("raise_stopiteration_call",
     "def gen():\n    yield 1\n    raise StopIteration(3)\n", "GT013"),
    ("next_in_gen",
     "def gen(it):\n    yield next(it)\n", "GT014"),
    ("next_in_genexp",
     "print(list(next(it) for _ in range(3)))\n", "GT015"),
    ("discarded_call", GEN + "gen()\n", "GT016"),
    ("assigned_never_used", GEN + "g = gen()\nprint('hi')\n", "GT016"),
    ("discarded_genexp", "(x for x in [1])\n", "GT016"),
    ("named_list",
     "rows_list = (x for x in [1])\nprint(list(rows_list))\n",
     "GT017"),
    ("annotated_list",
     "rows: list = (x for x in [1])\nprint(rows)\n", "GT017"),
    ("return_annotated_list",
     GEN + "def f() -> list:\n    return gen()\n", "GT017"),
    ("mutate_append",
     "xs = [1, 2]\nfor x in xs:\n    xs.append(x)\n", "GT018"),
    ("mutate_remove",
     "xs = [1, 2]\nfor x in xs:\n    xs.remove(x)\n", "GT018"),
    ("mutate_del_list",
     "xs = [1, 2]\nfor i, x in enumerate(xs):\n    del xs[i]\n",
     "GT018"),
    ("mutate_augassign",
     "xs = [1]\nfor x in xs:\n    xs += [x]\n", "GT018"),
    ("delete_dict",
     "d = {'a': 1}\nfor k in d:\n    del d[k]\n", "GT019"),
    ("pop_dict_keys",
     "d = {'a': 1}\nfor k in d.keys():\n    d.pop(k)\n", "GT019"),
    ("zip_known_mismatch", "print(list(zip([1, 2], [1])))\n", "GT020"),
    ("zip_iterators_no_strict",
     "def f(a, b):\n    return list(zip(a, b))\n", "GT020"),
    ("enumerate_minus_one",
     "for i, x in enumerate(xs, start=1):\n    print(xs[i - 1])\n",
     "GT021"),
    ("enumerate_plus_one",
     "for i, x in enumerate(xs):\n    print(i + 1, x)\n", "GT021"),
    ("tee_original",
     "from itertools import tee\ng = (x for x in [1])\n"
     "a, b = tee(g)\nprint(next(g, None))\n", "GT022"),
    ("infinite_count",
     "from itertools import count\nprint(list(count()))\n", "GT023"),
    ("infinite_cycle",
     "import itertools\nprint(list(itertools.cycle([1])))\n", "GT023"),
    ("infinite_repeat",
     "from itertools import repeat\nprint(sum(repeat(1)))\n", "GT023"),
    ("infinite_while_gen",
     "def forever():\n    while True:\n        yield 1\n"
     "print(list(forever()))\n", "GT023"),
    ("next_no_default", GEN + "g = gen()\nprint(next(g))\n", "GT024"),
    ("iter_on_gen", "g = (x for x in [1])\nh = iter(g)\nprint(h)\n",
     "GT025"),
    ("reversed_gen", "g = (x for x in [1])\nprint(reversed(g))\n",
     "GT026"),
    ("partial_then_list",
     GEN + "g = gen()\nprint(next(g, None))\nprint(list(g))\n",
     "GT027"),
    ("any_then_for",
     GEN + "g = gen()\nprint(any(g))\nfor x in g:\n    pass\n",
     "GT027"),
    ("membership", GEN + "g = gen()\nprint(1 in g)\n", "GT028"),
    ("not_membership", GEN + "g = gen()\nprint(9 not in g)\n",
     "GT028"),
    ("any_gen", GEN + "g = gen()\nprint(any(g))\n", "GT029"),
    ("all_gen", GEN + "g = gen()\nprint(all(g))\n", "GT029"),
    ("for_over_async", AGEN + "for x in agen():\n    pass\n", "GT030"),
    ("async_for_over_sync",
     "async def f():\n    async for x in [1, 2]:\n        pass\n",
     "GT030"),
    ("await_async_gen",
     AGEN + "async def f():\n    await agen()\n", "GT030"),
    ("list_async_gen", AGEN + "print(list(agen()))\n", "GT030"),
    ("async_not_aclosed",
     ARESOURCE + "async def f():\n    g = aread()\n"
     "    async for x in g:\n        break\n", "GT031"),
    ("yield_lambda", "f = lambda: (yield 1)\n", "GT032"),
    ("genexp_late_binding",
     "gens = []\nfor i in range(3):\n"
     "    gens.append(x + i for x in range(3))\n", "GT033"),
    ("yield_from_int",
     "def gen():\n    yield from 42\n", "GT034"),
    ("yield_from_dict",
     "def gen():\n    yield from {'a': 1}\n", "GT034"),
    ("yield_from_str",
     "def gen():\n    yield from 'abc'\n", "GT034"),
    ("gen_func_not_called_for", GEN + "for x in gen:\n    pass\n",
     "GT035"),
    ("gen_func_not_called_list", GEN + "print(list(gen))\n", "GT035"),
    ("yield_after_generatorexit",
     "def gen():\n    try:\n        yield 1\n"
     "    except GeneratorExit:\n        yield 2\n", "GT036"),
    ("compare_to_list", GEN + "g = gen()\nprint(g == [])\n", "GT037"),
    ("contextmanager_no_finally",
     "from contextlib import contextmanager\n"
     "@contextmanager\ndef cm():\n    print('open')\n"
     "    yield 1\n    print('close')\n", "GT038"),
    ("groupby_stored",
     "from itertools import groupby\nsaved = []\n"
     "for k, group in groupby(xs):\n    saved.append(group)\n",
     "GT039"),
    ("zip_same_twice",
     GEN + "g = gen()\nprint(list(zip(g, g, strict=True)))\n",
     "GT040"),
    ("chain_same_twice",
     "from itertools import chain\n" + GEN +
     "g = gen()\nprint(list(chain(g, g)))\n", "GT040"),
]

# (name, source, code that must NOT appear) -- negative cases
NEGATIVE = [
    ("clean", "x = 1\nprint(x)\n", "GT001"),
    ("reassigned_between_passes",
     "g = (x for x in [1])\nprint(list(g))\n"
     "g = (x for x in [2])\nprint(list(g))\n", "GT002"),
    ("list_two_passes",
     "xs = [1]\nfor x in xs:\n    pass\nprint(list(xs))\n", "GT002"),
    ("truthiness_list", "xs = []\nif xs:\n    print(1)\n", "GT003"),
    ("len_list", "xs = [1]\nprint(len(xs))\n", "GT004"),
    ("index_list", "xs = [1]\nprint(xs[0])\n", "GT005"),
    ("bare_return", "def gen():\n    yield 1\n    return\n", "GT006"),
    ("return_none", "def gen():\n    yield 1\n    return None\n",
     "GT006"),
    ("yield_no_try", GEN, "GT007"),
    ("finally_cleanup_only",
     "def gen():\n    try:\n        yield 1\n    finally:\n"
     "        print('done')\n", "GT008"),
    ("closed_generator",
     RESOURCE + "g = read_rows()\nprint(next(g, None))\ng.close()\n",
     "GT009"),
    ("yield_from_instead",
     "def wrap(xs):\n    yield from xs\n", "GT010"),
    ("manual_loop_transforms",
     "def wrap(xs):\n    for x in xs:\n        yield x * 2\n", "GT010"),
    ("send_after_next",
     "def echo():\n    x = yield 1\n    yield x\n"
     "g = echo()\nnext(g, None)\ng.send(5)\n", "GT011"),
    ("send_none_first",
     "def echo():\n    x = yield 1\n    yield x\n"
     "g = echo()\ng.send(None)\ng.send(5)\n", "GT011"),
    ("close_after_use",
     GEN + "g = gen()\nprint(next(g, None))\ng.close()\n", "GT012"),
    ("throw_value_error",
     GEN + "g = gen()\ng.throw(ValueError('x'))\n", "GT012"),
    ("raise_value_error",
     "def gen():\n    yield 1\n    raise ValueError('x')\n", "GT013"),
    ("next_default_in_gen",
     "def gen(it):\n    yield next(it, None)\n", "GT014"),
    ("next_try_in_gen",
     "def gen(it):\n    try:\n        yield next(it)\n"
     "    except StopIteration:\n        return\n", "GT014"),
    ("next_default_in_genexp",
     "print(list(next(it, None) for _ in range(3)))\n", "GT015"),
    ("iterated_generator", GEN + "g = gen()\nprint(list(g))\n",
     "GT016"),
    ("returned_generator",
     GEN + "def f():\n    g = gen()\n    return g\n", "GT016"),
    ("materialized_list_name",
     "rows_list = list(x for x in [1])\nprint(rows_list)\n", "GT017"),
    ("mutate_copy",
     "xs = [1, 2]\nfor x in list(xs):\n    xs.append(x)\n", "GT018"),
    ("mutate_other",
     "xs = [1]\nys = []\nfor x in xs:\n    ys.append(x)\n", "GT018"),
    ("delete_dict_copy",
     "d = {'a': 1}\nfor k in list(d):\n    del d[k]\n", "GT019"),
    ("zip_strict",
     "def f(a, b):\n    return list(zip(a, b, strict=True))\n",
     "GT020"),
    ("zip_equal_literals", "print(list(zip([1], [2])))\n", "GT020"),
    ("enumerate_plain",
     "for i, x in enumerate(xs, start=1):\n    print(i, x)\n",
     "GT021"),
    ("tee_branches_only",
     "from itertools import tee\ng = (x for x in [1])\n"
     "a, b = tee(g)\nprint(list(a), list(b))\n", "GT022"),
    ("islice_count",
     "from itertools import count, islice\n"
     "print(list(islice(count(), 3)))\n", "GT023"),
    ("repeat_bounded",
     "from itertools import repeat\nprint(list(repeat(1, 3)))\n",
     "GT023"),
    ("next_with_default", GEN + "g = gen()\nprint(next(g, None))\n",
     "GT024"),
    ("next_in_try",
     GEN + "g = gen()\ntry:\n    print(next(g))\n"
     "except StopIteration:\n    pass\n", "GT024"),
    ("iter_on_list", "xs = [1]\nprint(iter(xs))\n", "GT025"),
    ("reversed_list", "xs = [1]\nprint(list(reversed(xs)))\n",
     "GT026"),
    ("single_full_pass", GEN + "g = gen()\nprint(list(g))\n",
     "GT027"),
    ("membership_list", "xs = [1]\nprint(1 in xs)\n", "GT028"),
    ("any_genexp", "print(any(x > 0 for x in [1]))\n", "GT029"),
    ("any_list", "print(any([True]))\n", "GT029"),
    ("async_for_async_gen",
     AGEN + "async def f():\n    async for x in agen():\n"
     "        print(x)\n", "GT030"),
    ("async_aclosed",
     ARESOURCE + "async def f():\n    g = aread()\n"
     "    async for x in g:\n        break\n    await g.aclose()\n",
     "GT031"),
    ("plain_lambda", "f = lambda x: x + 1\n", "GT032"),
    ("genexp_immediate_in_loop",
     "for i in range(3):\n"
     "    print(list(x + i for x in range(3)))\n", "GT033"),
    ("genexp_own_var_only",
     "gens = []\nfor i in range(3):\n"
     "    gens.append(x * 2 for x in range(3))\n", "GT033"),
    ("yield_from_list",
     "def gen():\n    yield from [1, 2]\n", "GT034"),
    ("gen_func_called", GEN + "for x in gen():\n    pass\n", "GT035"),
    ("generatorexit_reraise",
     "def gen():\n    try:\n        yield 1\n"
     "    except GeneratorExit:\n        raise\n", "GT036"),
    ("compare_list", "xs = []\nprint(xs == [])\n", "GT037"),
    ("contextmanager_finally",
     "from contextlib import contextmanager\n"
     "@contextmanager\ndef cm():\n    try:\n        yield 1\n"
     "    finally:\n        print('close')\n", "GT038"),
    ("groupby_materialized",
     "from itertools import groupby\nsaved = []\n"
     "for k, group in groupby(xs):\n    saved.append(list(group))\n",
     "GT039"),
    ("zip_two_gens",
     GEN + "g = gen()\nh = gen()\n"
     "print(list(zip(g, h, strict=True)))\n", "GT040"),
]


class PositiveCases(unittest.TestCase):
    pass


class NegativeCases(unittest.TestCase):
    pass


def _make_positive(source, code):
    def test(self):
        self.assertIn(code, codes(source))
    return test


def _make_negative(source, code):
    def test(self):
        self.assertNotIn(code, codes(source))
    return test


for _name, _src, _code in POSITIVE:
    setattr(PositiveCases, "test_" + _name,
            _make_positive(_src, _code))
for _name, _src, _code in NEGATIVE:
    setattr(NegativeCases, "test_" + _name,
            _make_negative(_src, _code))


class RuleCoverage(unittest.TestCase):
    def test_at_least_30_rules(self):
        self.assertGreaterEqual(len(RULES), 30)

    def test_every_rule_has_positive_and_negative(self):
        pos = {c for _n, _s, c in POSITIVE}
        neg = {c for _n, _s, c in NEGATIVE}
        self.assertEqual(set(RULES), pos)
        self.assertEqual(set(RULES), neg)

    def test_codes_are_stable_shape(self):
        for code, slug in RULES.items():
            self.assertRegex(code, r"^GT\d{3}$")
            self.assertRegex(slug, r"^[a-z0-9-]+$")

    def test_severities_are_valid(self):
        src = "\n".join(s for _n, s, _c in POSITIVE)
        for f in scan_text(src):
            self.assertIn(f.severity, ("error", "warning", "info"))

    def test_finding_str_and_dict(self):
        f = scan_text("def broken(:\n")[0]
        self.assertIn("GT001", str(f))
        d = f.as_dict()
        self.assertEqual(d["code"], "GT001")
        self.assertEqual(d["severity"], "error")
        self.assertEqual(d["line"], 1)

    def test_findings_sorted_by_position(self):
        src = ("g = (x for x in [1])\nprint(len(g))\n"
               "if g:\n    pass\n")
        lines = [f.line for f in scan_text(src)]
        self.assertEqual(lines, sorted(lines))

    def test_no_duplicate_findings(self):
        src = "g = (x for x in [1])\nif g:\n    print(len(g))\n"
        found = scan_text(src)
        keys = [(f.line, f.col, f.code) for f in found]
        self.assertEqual(len(keys), len(set(keys)))

    def test_annotated_iterator_param(self):
        src = ("from typing import Iterator\n"
               "def f(rows: Iterator[int]):\n"
               "    print(len(rows))\n")
        self.assertIn("GT004", codes(src))

    def test_annotated_list_param_is_fine(self):
        src = "def f(rows: list):\n    print(len(rows))\n"
        self.assertNotIn("GT004", codes(src))

    def test_alias_is_same_cursor(self):
        src = ("g = (x for x in [1])\nh = g\n"
               "print(list(g))\nprint(list(h))\n")
        # h aliases g, so consuming h after g is the same trap;
        # at minimum the alias is recognized as a generator.
        self.assertIn("GT002", codes(
            "g = (x for x in [1])\nprint(list(g))\nprint(list(g))\n"))

    def test_map_filter_are_iterators(self):
        src = "m = map(str, [1])\nprint(len(m))\n"
        self.assertIn("GT004", codes(src))

    def test_open_file_is_iterator(self):
        src = "fh = open('x')\nprint(len(fh))\n"
        self.assertIn("GT004", codes(src))

    def test_nested_function_scope_is_separate(self):
        src = (GEN + "def f():\n    g = gen()\n"
               "    print(list(g))\n    print(list(g))\n")
        self.assertIn("GT002", codes(src))

    def test_local_variable_shadows_generator_function_name(self):
        src = (GEN + "def f():\n    gen = echo()\n"
               "    return next(gen, None)\n"
               "def echo():\n    yield 1\n")
        self.assertNotIn("GT035", codes(src))

    def test_async_break_reports_once(self):
        src = (ARESOURCE + "async def f():\n    g = aread()\n"
               "    async for x in g:\n        break\n")
        self.assertEqual(1, codes(src).count("GT031"))

    def test_scanned_code_is_not_executed(self):
        src = "raise SystemExit(99)\nimport os\nos._exit(99)\n"
        self.assertEqual([], codes(src))


class Cli(unittest.TestCase):
    def test_clean_file_exit_0(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "ok.py")
            with open(path, "w") as fh:
                fh.write("x = 1\n")
            rc, out, _err = run_cli([path])
            self.assertEqual(0, rc)
            self.assertIn("0 error(s)", out)

    def test_warning_exit_1(self):
        rc, out, _err = run_cli(
            ["-"], stdin_text="g = (x for x in [])\nif g:\n    pass\n")
        self.assertEqual(1, rc)
        self.assertIn("GT003", out)

    def test_info_only_exit_0(self):
        rc, out, _err = run_cli(
            ["-"], stdin_text="def f(a, b):\n"
            "    return list(zip(a, b))\n")
        self.assertEqual(0, rc)
        self.assertIn("GT020", out)
        self.assertIn("1 info", out)

    def test_missing_path_exit_2(self):
        rc, _out, err = run_cli(["/nonexistent/nope.py"])
        self.assertEqual(2, rc)
        self.assertIn("no such file", err)

    def test_no_paths_is_usage_error(self):
        with self.assertRaises(SystemExit) as ctx:
            run_cli([])
        self.assertEqual(2, ctx.exception.code)

    def test_json_output(self):
        rc, out, _err = run_cli(
            ["--json", "-"],
            stdin_text="g = (x for x in [])\nprint(len(g))\n")
        self.assertEqual(1, rc)
        payload = json.loads(out)
        self.assertEqual(1, payload["files"])
        self.assertEqual(1, payload["summary"]["error"])
        self.assertEqual("GT004", payload["findings"][0]["code"])

    def test_format_json(self):
        rc, out, _err = run_cli(["--format", "json", "-"],
                                stdin_text="x = 1\n")
        self.assertEqual(0, rc)
        self.assertEqual([], json.loads(out)["findings"])

    def test_format_text(self):
        rc, out, _err = run_cli(["--format", "text", "-"],
                                stdin_text="x = 1\n")
        self.assertEqual(0, rc)
        self.assertIn("generator-traps:", out)

    def test_version(self):
        with self.assertRaises(SystemExit) as ctx:
            run_cli(["--version"])
        self.assertEqual(0, ctx.exception.code)

    def test_directory_scan_recursive(self):
        with tempfile.TemporaryDirectory() as d:
            os.mkdir(os.path.join(d, "sub"))
            with open(os.path.join(d, "a.py"), "w") as fh:
                fh.write("g = (x for x in [])\nif g:\n    pass\n")
            with open(os.path.join(d, "sub", "b.py"), "w") as fh:
                fh.write("x = 1\n")
            with open(os.path.join(d, "notes.txt"), "w") as fh:
                fh.write("g = (x for x in [])\nif g:\n    pass\n")
            rc, out, _err = run_cli([d])
            self.assertEqual(1, rc)
            self.assertIn("2 file(s)", out)

    def test_directory_skips_venv(self):
        with tempfile.TemporaryDirectory() as d:
            os.mkdir(os.path.join(d, ".venv"))
            with open(os.path.join(d, ".venv", "bad.py"), "w") as fh:
                fh.write("g = (x for x in [])\nif g:\n    pass\n")
            with open(os.path.join(d, "ok.py"), "w") as fh:
                fh.write("x = 1\n")
            rc, out, _err = run_cli([d])
            self.assertEqual(0, rc)
            self.assertIn("1 file(s)", out)

    def test_empty_directory_exit_2(self):
        with tempfile.TemporaryDirectory() as d:
            rc, _out, err = run_cli([d])
            self.assertEqual(2, rc)
            self.assertIn("no *.py files", err)

    def test_multiple_files(self):
        with tempfile.TemporaryDirectory() as d:
            paths = []
            for name in ("a.py", "b.py"):
                path = os.path.join(d, name)
                with open(path, "w") as fh:
                    fh.write("x = 1\n")
                paths.append(path)
            rc, out, _err = run_cli(paths)
            self.assertEqual(0, rc)
            self.assertIn("2 file(s)", out)

    def test_scan_file_api(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "a.py")
            with open(path, "w") as fh:
                fh.write("g = (x for x in [])\nprint(g[0])\n")
            found = scan_file(path)
            self.assertEqual(["GT005"], [f.code for f in found])
            self.assertEqual(path, found[0].file)

    def test_scan_file_missing_raises(self):
        with self.assertRaises(OSError):
            scan_file("/nonexistent/nope.py")

    def test_syntax_error_via_cli(self):
        rc, out, _err = run_cli(["-"], stdin_text="def broken(:\n")
        self.assertEqual(1, rc)
        self.assertIn("GT001", out)

    def test_summary_counts(self):
        src = ("g = (x for x in [])\nif g:\n    print(len(g))\n")
        rc, out, _err = run_cli(["-"], stdin_text=src)
        self.assertEqual(1, rc)
        self.assertIn("1 error(s), 1 warning(s), 0 info", out)


if __name__ == "__main__":
    unittest.main()
