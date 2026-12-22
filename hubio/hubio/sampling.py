"""Which rows of a split a fetch asks for, and in what order (spec C.4): a list of `/rows` calls as (offset, length).

The list depends on the options and the number of rows alone, so a job that starts again asks for the same rows. It
goes on past `row_cap` rows when a filter can drop some, and never holds more calls than the call budget.

* `head`: the split from its start.
* `spread`: the blocks of `block_size` rows the split is cut into, in random order.
* `random`: distinct random rows, `row_cap` at a time; rows that are neighbours are one call.
"""

import random

#: the most rows one `/rows` call gives
PAGE = 100


def _distinct(rng, size):
    """The numbers below `size` in random order, one at a time: the first ones do not depend on how many are taken,
    and a split of millions of rows is never listed."""
    seen = set()
    while len(seen) < size:
        number = rng.randrange(size)
        if number not in seen:
            seen.add(number)
            yield number


def _pages(start, end):
    for offset in range(start, end, PAGE):
        yield offset, min(PAGE, end - offset)


def _joined(offsets):
    """Sorted row numbers as calls of neighbouring rows."""
    calls = []
    for offset in offsets:
        if calls and offset == sum(calls[-1]) and calls[-1][1] < PAGE:
            calls[-1] = (calls[-1][0], calls[-1][1] + 1)
        else:
            calls.append((offset, 1))
    return calls


def _head(options, num_rows, rng):
    return _pages(0, num_rows)


def _spread(options, num_rows, rng):
    size = int(options.get("block_size", PAGE))
    for block in _distinct(rng, -(-num_rows // size)):
        yield from _pages(block * size, min((block + 1) * size, num_rows))


def _random(options, num_rows, rng):
    numbers = _distinct(rng, num_rows)
    while True:
        batch = sorted(number for _, number in zip(range(int(options["row_cap"])), numbers))
        if not batch:
            return
        calls = _joined(batch)
        # a filter may end the job inside a later batch: its calls are not taken from the start of the split first
        rng.shuffle(calls)
        yield from calls


MODES = {"head": _head, "spread": _spread, "random": _random}


def plan(options, num_rows, budget):
    """The first `budget` calls of the mode `options["mode"]` over `num_rows` rows. Without a filter every row is
    kept, so they end at `row_cap` rows."""
    rng = random.Random(int(options["seed"]))
    wanted = None if options.get("filters") else int(options["row_cap"])
    made, rows = [], 0
    for offset, length in MODES[options["mode"]](options, num_rows, rng):
        if wanted is not None:
            length = min(length, wanted - rows)
        if len(made) >= budget or length <= 0:
            break
        made.append((offset, length))
        rows += length
    return made
