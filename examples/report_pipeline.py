"""A deliberately trap-laden report pipeline.

Every function here looks reasonable at a glance and quietly
does the wrong thing, because a generator is a one-shot
cursor, not a lazy list. Run:

    generator-traps examples/report_pipeline.py
"""

import itertools
from contextlib import contextmanager
from itertools import count, groupby, tee


def read_rows(path):
    fh = open(path)
    for line in fh:
        yield line.strip()
    fh.close()


def totals(rows):
    total = 0
    for row in rows:
        total += len(row)
        yield row
    return total


def wrap(rows):
    for row in rows:
        yield row


def echo():
    received = yield "ready"
    yield received


def heartbeat():
    while True:
        yield "tick"


async def stream_rows():
    fh = open("rows.txt")
    yield fh.readline()


@contextmanager
def session():
    print("connecting")
    yield "session"
    print("disconnecting")


async def consume_stream():
    rows = stream_rows()
    async for row in rows:
        break                             # never aclose()d


def peek():
    gen = echo()
    return next(gen)                      # StopIteration if empty


def main():
    rows = read_rows("rows.txt")
    for row in rows:
        print(row)
    print("again:", list(rows))          # exhausted: always []
    if rows:                              # always True
        print("has rows")
    print(len(rows))                      # TypeError
    print(rows[0])                        # TypeError
    print(reversed(rows))                 # TypeError

    fresh = read_rows("rows.txt")
    print(next(fresh, None))              # resource, never closed
    print(list(fresh))                    # remainder only

    gen = echo()
    gen.send("hello")                     # before first next()

    closed = echo()
    closed.close()
    print(next(closed, None))             # stays closed

    print(list(heartbeat()))              # never returns
    print(list(count()))                  # never returns either

    names = ["a", "b", "c"]
    scores = [10, 20]
    print(list(zip(names, scores)))       # "c" silently dropped
    for i, name in enumerate(names, start=1):
        print(names[i - 1])

    items = [1, 2, 3]
    for item in items:
        items.append(item * 10)           # mutating while iterating

    lookup = {"a": 1, "b": 2}
    for key in lookup:
        del lookup[key]                   # RuntimeError

    stream = (x * 2 for x in range(10))
    print(4 in stream)                    # consumes up to the match
    print(any(stream))                    # short-circuits
    print(list(stream))                   # only the remainder

    doubled_list = (x * 2 for x in range(3))
    print(doubled_list == [0, 2, 4])      # always False
    again = iter(doubled_list)            # same cursor, no reset
    print(again)

    left, right = tee((x for x in range(3)))
    print(list(left), list(right))

    source = (x for x in range(3))
    a, b = tee(source)
    print(next(source, None))             # steals from a and b
    print(list(a), list(b))

    saved = []
    for key, group in groupby(names):
        saved.append(group)               # empty by the time read

    pipelines = []
    for factor in range(3):
        pipelines.append(x * factor for x in range(3))

    print(list(zip(stream, stream, strict=True)))
    print(list(agen_rows()))              # async gen, sync list()
    totals(["a", "bb"])                   # body never runs
    for row in echo:                      # forgot the ()
        print(row)


async def agen_rows():
    yield 1


def stop_early(it):
    def gen():
        yield next(it)                    # PEP 479 RuntimeError risk
        raise StopIteration               # definitely RuntimeError

    return gen


def cleanup():
    try:
        yield 1
    finally:
        yield 2                           # RuntimeError on close


def delegate():
    yield from {"a": 1, "b": 2}           # keys only
    yield from "abc"                      # one char at a time


make = lambda: (yield 1)                  # a generator function


if __name__ == "__main__":
    main()
