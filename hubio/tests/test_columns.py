"""The columns of a dataset as the rest of the platform sees them: label numbers as names, one level of nested columns
flattened. The feature descriptions are written by hand in the shape `datasets` serialises them
(`datasets/features`: Value, ClassLabel, List, Sequence, Translation, a struct is a plain object)."""

import json
import tracemalloc

import pytest

from hubio import columns


def value(dtype="string"):
    return {"dtype": dtype, "_type": "Value"}


def labels(*names):
    return {"names": list(names), "_type": "ClassLabel"}


def features(*pairs):
    return [{"feature_idx": i, "name": name, "type": kind} for i, (name, kind) in enumerate(pairs)]


def run(described, row):
    planned = columns.plan(described)
    return [(column.name, column.type) for column in planned], columns.flatten(planned, row)


def test_plain_columns_pass_unchanged():
    listed, row = run(features(("text", value()), ("score", value("float64"))), {"text": "a", "score": 0.5})
    assert listed == [("text", "string"), ("score", "float64")]
    assert row == {"text": "a", "score": 0.5}


def test_label_numbers_become_names():
    described = features(("label", labels("neg", "pos")))
    assert run(described, {"label": 1}) == ([("label", "class_label")], {"label": "pos"})
    assert run(described, {"label": 0})[1] == {"label": "neg"}
    # -1 is how `datasets` writes "no label"
    assert run(described, {"label": -1})[1] == {"label": None}
    assert run(described, {"label": None})[1] == {"label": None}


def test_a_number_without_a_name_stays_a_number():
    described = features(("label", labels("neg", "pos")), ("bare", {"num_classes": 3, "_type": "ClassLabel"}))
    assert run(described, {"label": 7, "bare": 2})[1] == {"label": 7, "bare": 2}
    assert run(described, {"label": -2, "bare": True})[1] == {"label": -2, "bare": True}


def test_labels_inside_lists_become_names():
    described = features(
        ("many", {"feature": labels("a", "b"), "_type": "List"}),
        ("older", {"feature": labels("a", "b"), "_type": "Sequence"}),
        ("oldest", [labels("a", "b")]),
    )
    listed, row = run(described, {"many": [1, 0, -1], "older": [0], "oldest": [1]})
    assert [kind for _, kind in listed] == ["list", "list", "list"]
    assert row == {"many": '["b","a",null]', "older": '["a"]', "oldest": '["b"]'}


def test_a_translation_column_is_flattened():
    described = features(("translation", {"languages": ["bn", "en"], "_type": "Translation"}))
    listed, row = run(described, {"translation": {"en": "water", "bn": "জল"}})
    assert listed == [("translation_bn", "string"), ("translation_en", "string")]
    assert row == {"translation_bn": "জল", "translation_en": "water"}


def test_a_struct_is_flattened_one_level_and_deeper_values_stay_json_text():
    meta = {
        "source": value(),
        "kind": labels("news", "speech"),
        "extra": {"a": value("int64"), "b": labels("x", "y")},
        "spans": {"feature": {"at": value("int64")}, "_type": "List"},
    }
    listed, row = run(
        features(("meta", meta)),
        {"meta": {"source": "web", "kind": 1, "extra": {"a": 1, "b": 0}, "spans": [{"at": 3}]}},
    )
    assert listed == [
        ("meta_source", "string"),
        ("meta_kind", "class_label"),
        ("meta_extra", "struct"),
        ("meta_spans", "list"),
    ]
    assert row == {
        "meta_source": "web",
        "meta_kind": "speech",
        "meta_extra": '{"a":1,"b":"x"}',
        "meta_spans": '[{"at":3}]',
    }


def test_the_older_sequence_of_a_struct_is_a_struct_of_lists():
    answers = {"feature": {"text": value(), "start": value("int32")}, "_type": "Sequence"}
    listed, row = run(features(("answers", answers)), {"answers": {"text": ["a"], "start": [3]}})
    assert listed == [("answers_text", "list"), ("answers_start", "list")]
    assert row == {"answers_text": '["a"]', "answers_start": "[3]"}


def test_a_translation_with_variable_languages_keeps_its_two_lists():
    described = features(("translation", {"languages": ["en", "fr"], "_type": "TranslationVariableLanguages"}))
    listed, row = run(described, {"translation": {"language": ["en"], "translation": ["cat"]}})
    assert listed == [("translation_language", "list"), ("translation_translation", "list")]
    assert row == {"translation_language": '["en"]', "translation_translation": '["cat"]'}


def test_an_empty_or_missing_nested_value_gives_empty_columns():
    described = features(("translation", {"languages": ["en"], "_type": "Translation"}))
    assert run(described, {"translation": None})[1] == {"translation_en": None}
    assert run(described, {})[1] == {"translation_en": None}
    assert run(described, {"translation": "cut off"})[1] == {"translation_en": None}


def test_a_struct_without_fields_stays_one_column():
    listed, row = run(features(("nothing", {})), {"nothing": {}})
    assert listed == [("nothing", "struct")]
    assert row == {"nothing": "{}"}


def test_a_name_clash_gets_a_suffix_and_the_columns_of_the_dataset_keep_their_names():
    described = features(
        ("translation", {"languages": ["en", "bn"], "_type": "Translation"}),
        ("translation_en", value()),
        ("translation_en_2", value()),
    )
    row = {"translation": {"en": "nested", "bn": "b"}, "translation_en": "own", "translation_en_2": "own 2"}
    listed, flat = run(described, row)
    assert [name for name, _ in listed] == ["translation_en_3", "translation_bn", "translation_en", "translation_en_2"]
    assert flat == {
        "translation_en_3": "nested",
        "translation_bn": "b",
        "translation_en": "own",
        "translation_en_2": "own 2",
    }


def test_two_flattened_names_that_clash():
    described = features(("a_b", {"c": value()}), ("a", {"b_c": value()}))
    listed, flat = run(described, {"a_b": {"c": 1}, "a": {"b_c": 2}})
    assert [name for name, _ in listed] == ["a_b_c", "a_b_c_2"]
    assert flat == {"a_b_c": 1, "a_b_c_2": 2}


def test_names_fit_the_contract():
    long = "n" * 300
    described = features(
        ("bad\x00\nname", value()), (long, value()), (long + "x", value()), ("\ud800", value()), ("", value())
    )
    names = [column.name for column in columns.plan(described)]
    assert names == ["bad__name", "n" * 200, "n" * 198 + "_2", "�", "column"]


def test_a_wide_struct_is_left_as_one_column_rather_than_push_others_out():
    wide = {f"k{i}": value() for i in range(300)}
    described = features(("wide", wide), ("text", value()))
    assert [column.name for column in columns.plan(described)] == ["wide", "text"]


def test_at_most_200_columns():
    described = features(*[(f"c{i}", value()) for i in range(250)])
    assert len(columns.plan(described)) == 200


def test_the_result_does_not_depend_on_what_the_rows_hold():
    described = features(("translation", {"languages": ["en"], "_type": "Translation"}))
    planned = columns.plan(described)
    assert columns.flatten(planned, {"translation": {"en": "a", "xx": "not described"}, "extra": 1}) == {
        "translation_en": "a"
    }


def test_nested_json_keeps_non_latin_text_readable():
    described = features(("list", {"feature": value(), "_type": "List"}))
    text = columns.flatten(columns.plan(described), {"list": ["কক বরক"]})["list"]
    assert text == '["কক বরক"]'
    assert json.loads(text) == ["কক বরক"]


# ---- what a hostile description or row may cost ----


def peak_of(work):
    tracemalloc.start()
    try:
        work()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def test_label_names_are_cut():
    described = features(("label", labels("n" * 1_000_000, "two\nlines")))
    assert run(described, {"label": 0})[1] == {"label": "n" * 200}
    assert run(described, {"label": 1})[1] == {"label": "two_lines"}


def test_a_huge_column_name_is_cut_before_it_is_copied_into_every_child():
    name = "c" * 1_000_000
    described = features((name, {"k%d" % i: value() for i in range(199)}))
    planned = []
    assert peak_of(lambda: planned.extend(columns.plan(described))) < 2_000_000
    assert planned[0].source == name and len(planned[0].name) == 200
    assert columns.flatten(planned, {name: {"k0": 1}})[planned[0].name] == 1


def test_a_row_with_very_many_labels_stops_early():
    planned = columns.plan(features(("tags", {"feature": labels("n" * 200), "_type": "List"})))
    row = {"tags": [0] * 1_000_000}

    def work():
        with pytest.raises(columns.RowTooLarge):
            columns.flatten(planned, row)

    assert peak_of(work) < 5_000_000


@pytest.mark.parametrize(
    "row",
    [
        {"a": [0] * 300_000},
        {"a": "x" * (9 * 1024**2)},
        {"a": ["x" * 1_000_000] * 9},
        {"a": [{"k" * 1_000_000: 1}] * 9},
    ],
)
def test_the_budget_of_a_row(row):
    planned = columns.plan(features(("a", value())))
    with pytest.raises(columns.RowTooLarge):
        columns.flatten(planned, row)


def test_the_budget_is_per_row():
    planned = columns.plan(features(("a", value())))
    for _ in range(3):
        assert len(columns.flatten(planned, {"a": "x" * (5 * 1024**2)})["a"]) == 5 * 1024**2


def test_the_fields_of_a_feature_are_worked_out_once(monkeypatch):
    item = {"k": labels("a", "b")}
    planned = columns.plan(features(("many", {"feature": item, "_type": "List"}), ("meta", {"deeper": item})))
    monkeypatch.setattr(columns, "_children", lambda feature: pytest.fail("worked out again for a row"))
    flat = columns.flatten(planned, {"many": [{"k": 1}] * 3, "meta": {"deeper": {"k": 0}}})
    assert flat == {"many": '[{"k":"b"},{"k":"b"},{"k":"b"}]', "meta_deeper": '{"k":"a"}'}


def test_sequences_of_structs_nested_deep_do_not_take_exponential_time():
    feature = value()
    for _ in range(60):
        feature = {"feature": {"a": feature}, "_type": "Sequence"}
    assert [column.name for column in columns.plan(features(("deep", feature)))] == ["deep_a"]
