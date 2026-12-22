"""Which rows a fetch asks for (`hubio.sampling`): the order depends on the options and the row count alone, so a job
that starts again asks for the same rows."""

import pytest

from hubio import sampling

PINNED_SPREAD = [(410, 10), (190, 10), (500, 10)]
PINNED_RANDOM = [(331, 1), (666, 1), (404, 1)]


def plan(mode, num_rows, cap=50, seed=7, block_size=100, filtered=False, budget=3000):
    options = {"row_cap": cap, "mode": mode, "seed": seed, "block_size": block_size}
    if filtered:
        options["filters"] = [{"column": "text", "op": "len_min", "value": 1}]
    return sampling.plan(options, num_rows, budget)


def offsets(calls):
    return [index for offset, length in calls for index in range(offset, offset + length)]


@pytest.mark.parametrize("mode", ["head", "random", "spread"])
def test_plan_is_deterministic_for_a_seed_and_has_no_duplicates(mode):
    first = plan(mode, 100_000, cap=2000, block_size=50)
    assert first == plan(mode, 100_000, cap=2000, block_size=50)
    asked = offsets(first)
    assert len(asked) == len(set(asked))
    assert all(0 <= index < 100_000 for index in asked)
    assert all(1 <= length <= 100 for _, length in first)
    if mode != "head":
        assert first != plan(mode, 100_000, cap=2000, block_size=50, seed=8)


def test_head_is_the_start_of_the_split_in_calls_of_100():
    assert plan("head", 1000, cap=250) == [(0, 100), (100, 100), (200, 50)]
    assert plan("head", 80, cap=250) == [(0, 80)]


def test_random_takes_distinct_rows_and_joins_neighbours_into_one_call():
    calls = plan("random", 222, cap=50)
    assert len(set(offsets(calls))) == 50 == len(offsets(calls))
    # no call ends where another starts: neighbours are one call
    assert not {offset + length for offset, length in calls} & {offset for offset, _ in calls}
    assert len(calls) < 50


def test_the_order_of_a_seed_is_pinned():
    # a changed algorithm would make a resumed job ask for other rows: change these only on purpose
    assert plan("spread", 1000, cap=30, block_size=10)[:3] == PINNED_SPREAD
    assert plan("random", 1000, cap=5)[:3] == PINNED_RANDOM


def test_random_needs_only_the_number_of_rows_of_a_very_large_split():
    calls = plan("random", 15_244_820, cap=20_000)
    assert len(calls) == 3000  # the call budget: one call per row, mostly
    assert len(set(offsets(calls))) == len(offsets(calls))


def test_spread_takes_whole_blocks_of_a_grid():
    calls = plan("spread", 1000, cap=30, block_size=10)
    assert all(offset % 10 == 0 and length == 10 for offset, length in calls)


def test_a_block_over_100_rows_is_several_calls_and_the_last_block_ends_with_the_split():
    calls = plan("spread", 1050, cap=2000, block_size=250)
    assert sorted(offsets(calls)) == list(range(1050))
    assert max(length for _, length in calls) == 100


@pytest.mark.parametrize("mode", ["head", "random", "spread"])
def test_a_plan_covers_the_whole_split_for_filters_and_never_passes_the_budget(mode):
    assert sorted(offsets(plan(mode, 300, cap=10, block_size=20, filtered=True))) == list(range(300))
    assert len(plan(mode, 10**6, cap=20_000, block_size=1, budget=17)) == 17


@pytest.mark.parametrize("mode", ["head", "random", "spread"])
def test_an_empty_split_has_an_empty_plan(mode):
    assert plan(mode, 0) == []
