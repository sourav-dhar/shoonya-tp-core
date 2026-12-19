"""Pure helpers of the generic document record (design spec B.1): key slugs, cell cleaning, hashes.

These tests need no database. ``dataset/document_records.py`` imports nothing from Django (an AST scan below checks
it), so the same rules can later run in the import worker.
"""

import ast
import datetime
import json
import pathlib
import unicodedata
from unittest import TestCase

from dataset import document_records as dr

KEY_PATTERN = r"^[a-z][a-z0-9_]{0,63}$"

NFC_TEXT = "caf\u00e9 \u0985\u09cd\u09af"  # "caf\u00e9" and a Bengali conjunct
NFD_TEXT = unicodedata.normalize("NFD", NFC_TEXT)

WORDS = (
    "river bridge market morning village teacher paper window garden letter song rice "
    "monsoon harvest school road lamp story neighbour festival season language mountain "
    "travel kitchen music cloud border village clock medicine farmer evening winter "
    "festival bicycle valley forest island ticket doctor library coffee station tower "
    "mirror pencil engine harbour orchard bakery lantern compass blanket pottery meadow "
    "thunder whisper journey anchor lantern shelter canvas ribbon summit harvest copper"
).split()


def make_text(seed, words=700):
    """A deterministic pseudo-text (no random module: the same words on every Python)."""
    state = seed * 2654435761 + 12345
    out = []
    for _ in range(words):
        state = (state * 6364136223846793005 + 1442695040888963407) % (1 << 64)
        out.append(WORDS[(state >> 33) % len(WORDS)])
    return " ".join(out)


def gibberish(seed, words=700):
    """Words made of random letters: text that shares no vocabulary with anything else."""
    out = []
    state = seed * 40503 + 7
    for _ in range(words):
        state = (state * 6364136223846793005 + 1442695040888963407) % (1 << 64)
        length = 3 + (state >> 60) % 6
        word = ""
        for _ in range(length):
            state = (state * 6364136223846793005 + 1442695040888963407) % (1 << 64)
            word += chr(97 + (state >> 40) % 26)
        out.append(word)
    return " ".join(out)


def lcg_values(count, seed=1):
    state = seed
    for _ in range(count):
        state = (state * 6364136223846793005 + 1442695040888963407) % (1 << 64)
        yield state


def signed(value):
    return value - (1 << 64) if value >= (1 << 63) else value


class PurityTests(TestCase):
    def test_the_module_imports_nothing_from_django(self):
        source = pathlib.Path(dr.__file__).read_text()
        names = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                names.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                names.add(node.module.split(".")[0])
        self.assertNotIn("django", names)
        self.assertNotIn("rest_framework", names)


class SlugKeyTests(TestCase):
    def test_examples_from_the_card(self):
        self.assertEqual(dr.slug_key("Lang Score"), "lang_score")
        self.assertEqual(dr.slug_key("=cmd"), "cmd")
        self.assertEqual(dr.slug_key("text"), "text")
        self.assertEqual(dr.slug_key("URL"), "url")

    def test_punctuation_runs_and_edges_collapse(self):
        self.assertEqual(dr.slug_key("  Weird--Name!!  "), "weird_name")
        self.assertEqual(dr.slug_key("a.b/c"), "a_b_c")

    def test_accents_are_folded_and_other_scripts_fall_back(self):
        self.assertEqual(dr.slug_key("Caf\u00e9 Name"), "cafe_name")
        self.assertEqual(
            dr.slug_key("\u09ad\u09be\u09b7\u09be"), "col"
        )  # a Bengali header
        self.assertEqual(dr.slug_key(""), "col")
        self.assertEqual(dr.slug_key("   "), "col")
        self.assertEqual(dr.slug_key("\u202e\u0000"), "col")

    def test_a_digit_start_gets_a_letter_first(self):
        self.assertEqual(dr.slug_key("2nd column"), "c_2nd_column")
        self.assertEqual(dr.slug_key("_x"), "x")

    def test_every_result_is_a_valid_key_and_at_most_64_long(self):
        for name in [
            "x" * 200,
            "a b " * 50,
            "\u00df" * 80,
            "0" * 70,
            "-" * 5,
            "A_" * 40,
            None,
            12,
            "\n",
        ]:
            with self.subTest(name=repr(name)[:30]):
                key = dr.slug_key(name)
                self.assertRegex(key, KEY_PATTERN)

    def test_slug_keys_are_unique_within_one_file(self):
        keys = dr.slug_keys(["Lang Score", "lang-score", "lang_score", "text"])
        self.assertEqual(keys, ["lang_score", "lang_score_2", "lang_score_3", "text"])

    def test_suffixes_keep_long_keys_inside_64_characters(self):
        keys = dr.slug_keys(["x" * 100, "X" * 100, "x" * 64])
        self.assertEqual(len(set(keys)), 3)
        for key in keys:
            self.assertRegex(key, KEY_PATTERN)

    def test_empty_headers_get_distinct_keys(self):
        self.assertEqual(dr.slug_keys(["", "\u09ad", "!!"]), ["col", "col_2", "col_3"])


class CleanCellTests(TestCase):
    def test_plain_scalars_pass_unchanged_with_no_flags(self):
        for value in ["hello", "", 0, 7, -3, 1.5, True, False, None]:
            with self.subTest(value=value):
                cleaned, flags = dr.clean_cell(value)
                self.assertEqual(cleaned, value)
                self.assertIs(type(cleaned), type(value))
                self.assertEqual(flags, ())

    def test_nul_becomes_the_replacement_character(self):
        cleaned, flags = dr.clean_cell("a\x00b\x00")
        self.assertEqual(cleaned, "a\ufffdb\ufffd")
        self.assertEqual(flags, ("nul",))

    def test_lone_surrogates_become_the_replacement_character(self):
        cleaned, flags = dr.clean_cell("x\ud800y\udc00z")
        self.assertEqual(cleaned, "x\ufffdy\ufffdz")
        self.assertEqual(flags, ("surrogate",))
        cleaned.encode("utf-8")  # must be storable

    def test_a_real_astral_character_is_kept(self):
        text = "emoji \U0001f600 and Chakma \U00011103"
        cleaned, flags = dr.clean_cell(text)
        self.assertEqual(cleaned, text)
        self.assertEqual(flags, ())

    def test_bengali_joiners_and_marks_are_kept(self):
        text = "\u0995\u09cd\u200d\u09b7 \u0995\u09cd\u09b7"
        self.assertEqual(dr.clean_cell(text), (text, ()))

    def test_strings_are_cut_at_one_hundred_thousand_characters(self):
        cleaned, flags = dr.clean_cell("a" * 100000)
        self.assertEqual((len(cleaned), flags), (100000, ()))
        cleaned, flags = dr.clean_cell("a" * 100001)
        self.assertEqual(len(cleaned), 100000)
        self.assertEqual(flags, ("truncated",))

    def test_cutting_counts_code_points_and_never_splits_a_character(self):
        cleaned, flags = dr.clean_cell("\U0001f600" * 100001)
        self.assertEqual(len(cleaned), 100000)
        cleaned.encode("utf-8")

    def test_replacement_is_one_for_one_so_length_decisions_are_stable(self):
        cleaned, flags = dr.clean_cell("\x00" * 100001)
        self.assertEqual(len(cleaned), 100000)
        self.assertEqual(flags, ("nul", "truncated"))

    def test_lists_and_objects_become_compact_json_text(self):
        cleaned, flags = dr.clean_cell({"b": [1, 2], "a": "\u0995"})
        self.assertEqual(cleaned, '{"a":"\u0995","b":[1,2]}')
        self.assertEqual(flags, ("json",))
        cleaned, flags = dr.clean_cell([1, "x", None])
        self.assertEqual(cleaned, '[1,"x",null]')
        self.assertEqual(flags, ("json",))

    def test_json_text_is_cleaned_and_cut_like_any_other_string(self):
        cleaned, flags = dr.clean_cell({"k": "a\x00", "s": "x\ud800"})
        self.assertNotIn(
            "\x00", cleaned
        )  # JSON writes a NUL as the six characters \u0000
        self.assertIn("\\u0000", cleaned)
        self.assertNotIn("\ud800", cleaned)
        self.assertEqual(flags, ("json", "surrogate"))
        cleaned, flags = dr.clean_cell(["x" * 100001])
        self.assertEqual(len(cleaned), 100000)
        self.assertEqual(flags, ("json", "truncated"))

    def test_a_spreadsheet_date_becomes_text(self):
        cleaned, flags = dr.clean_cell(datetime.datetime(2026, 1, 2, 3, 4, 5))
        self.assertEqual(cleaned, "2026-01-02T03:04:05")
        self.assertEqual(flags, ("converted",))
        cleaned, _ = dr.clean_cell(datetime.date(2026, 1, 2))
        self.assertEqual(cleaned, "2026-01-02")

    def test_bidi_controls_are_flagged_and_never_removed(self):
        for code in list(range(0x202A, 0x202F)) + list(range(0x2066, 0x206A)):
            with self.subTest(code=hex(code)):
                text = "a" + chr(code) + "b"
                self.assertEqual(dr.clean_cell(text), (text, ("bidi_control",)))

    def test_joiners_and_marks_need_no_flag(self):
        for text in [
            "a\u200db",
            "a\u200cb",
            "\u0995\u09cd\u200d\u09b7",
            "a\u200eb",
            "a\u200fb",
        ]:
            with self.subTest(text=text):
                self.assertEqual(dr.clean_cell(text), (text, ()))

    def test_the_flag_joins_the_others_in_order(self):
        self.assertEqual(
            dr.clean_cell("a\u202eb\x00"), ("a\u202eb\ufffd", ("bidi_control", "nul"))
        )

    def test_numbers_that_json_cannot_store_become_null(self):
        for value in [float("nan"), float("inf"), float("-inf")]:
            with self.subTest(value=value):
                self.assertEqual(dr.clean_cell(value), (None, ("non_finite",)))

    def test_bytes_and_other_objects_become_text_not_errors(self):
        cleaned, flags = dr.clean_cell(b"abc")
        self.assertIsInstance(cleaned, str)
        cleaned, flags = dr.clean_cell(object())
        self.assertIsInstance(cleaned, str)


class PackFieldsTests(TestCase):
    def test_pairs_become_a_flat_object_with_slugged_keys(self):
        fields, cleaned = dr.pack_fields(
            [("text", "hello"), ("Lang Score", 0.9), ("=cmd", "x"), ("url", None)]
        )
        self.assertEqual(
            fields, {"text": "hello", "lang_score": 0.9, "cmd": "x", "url": None}
        )
        self.assertEqual(cleaned, {})

    def test_colliding_keys_are_kept_apart(self):
        fields, _ = dr.pack_fields([("A b", "1"), ("a-b", "2")])
        self.assertEqual(fields, {"a_b": "1", "a_b_2": "2"})

    def test_cleaning_flags_are_reported_per_key(self):
        fields, cleaned = dr.pack_fields(
            [("text", "a\x00"), ("n", 1), ("meta", {"k": 1})]
        )
        self.assertEqual(cleaned, {"text": ["nul"], "meta": ["json"]})

    def test_at_most_64_keys(self):
        dr.pack_fields([("k%d" % i, "v") for i in range(64)])
        with self.assertRaises(dr.RecordTooLarge) as caught:
            dr.pack_fields([("k%d" % i, "v") for i in range(65)])
        self.assertIn("64", str(caught.exception))

    def test_a_row_over_512_kilobytes_is_refused(self):
        big = "a" * 100000
        dr.pack_fields([("c%d" % i, big) for i in range(5)])  # 500,000 bytes
        with self.assertRaises(dr.RecordTooLarge):
            dr.pack_fields([("c%d" % i, big) for i in range(6)])  # 600,000 bytes

    def row_of_size(self, size):
        pairs = [("c%d" % i, "a" * 100000) for i in range(5)] + [("pad", "")]
        base = dr.row_bytes(dr.pack_fields(pairs)[0])
        pairs[-1] = ("pad", "a" * (size - base))
        return pairs

    def test_a_row_of_exactly_512_kilobytes_is_allowed_and_one_byte_more_is_not(self):
        limit = 512 * 1024
        fields, _ = dr.pack_fields(self.row_of_size(limit))
        self.assertEqual(dr.row_bytes(fields), limit)
        self.assertEqual(dr.fields_problems(fields), [])
        with self.assertRaises(dr.RecordTooLarge):
            dr.pack_fields(self.row_of_size(limit + 1))
        fields["pad"] += "a"
        self.assertEqual(dr.row_bytes(fields), limit + 1)
        self.assertTrue(dr.fields_problems(fields))

    def test_the_size_is_counted_in_bytes_not_characters(self):
        three_bytes = "\u0995" * 100000  # 300,000 bytes
        with self.assertRaises(dr.RecordTooLarge):
            dr.pack_fields([("a", three_bytes), ("b", three_bytes)])

    def test_the_error_names_no_cell_content(self):
        with self.assertRaises(dr.RecordTooLarge) as caught:
            dr.pack_fields([("secret_%d" % i, "v" * 100000) for i in range(6)])
        self.assertNotIn("vvvv", str(caught.exception))


class HashTests(TestCase):
    def test_normalise_collapses_whitespace_and_composes(self):
        self.assertEqual(dr.normalise_for_hash("  a \t b\n\nc  "), "a b c")
        self.assertEqual(
            dr.normalise_for_hash(NFD_TEXT), dr.normalise_for_hash(NFC_TEXT)
        )
        self.assertEqual(dr.normalise_for_hash(""), "")
        self.assertEqual(dr.normalise_for_hash("a\u00a0b\u2003c"), "a b c")

    def test_the_joiner_is_not_whitespace(self):
        self.assertNotEqual(
            dr.normalise_for_hash("\u0995\u09cd\u200d\u09b7"),
            dr.normalise_for_hash("\u0995\u09cd\u09b7"),
        )

    def test_content_hash_of_the_text_field_ignores_whitespace_and_normal_form(self):
        a = dr.content_hash({"text": NFC_TEXT + "  more   words", "url": "u1"})
        b = dr.content_hash({"text": NFD_TEXT + "\nmore words", "url": "different"})
        self.assertEqual(a, b)
        self.assertRegex(a, r"^[0-9a-f]{64}$")

    def test_a_different_text_has_a_different_hash(self):
        self.assertNotEqual(
            dr.content_hash({"text": "one"}), dr.content_hash({"text": "two"})
        )
        self.assertNotEqual(
            dr.content_hash({"text": "a b"}), dr.content_hash({"text": "ab"})
        )

    def test_without_a_text_field_all_fields_are_hashed_in_a_stable_order(self):
        a = dr.content_hash({"input_text": "x", "output_text": "y"})
        b = dr.content_hash({"output_text": "y", "input_text": "x"})
        self.assertEqual(a, b)
        self.assertNotEqual(a, dr.content_hash({"input_text": "x", "output_text": "z"}))

    def test_a_text_field_that_is_not_text_falls_back_to_all_fields(self):
        self.assertNotEqual(
            dr.content_hash({"text": 5, "a": 1}), dr.content_hash({"text": 5, "a": 2})
        )

    def test_primary_text(self):
        self.assertEqual(dr.primary_text({"text": "x"}), "x")
        self.assertIsNone(dr.primary_text({"body": "x"}))
        self.assertIsNone(dr.primary_text({"text": 3}))

    def test_copy_source_key_is_stable_and_depends_on_every_part(self):
        a = dr.copy_source_key(3, 2, 1)
        self.assertEqual(a, dr.copy_source_key(3, 2, 1))
        self.assertRegex(a, r"^[0-9a-f]{64}$")
        self.assertEqual(
            len(
                {
                    a,
                    dr.copy_source_key(4, 2, 1),
                    dr.copy_source_key(3, 5, 1),
                    dr.copy_source_key(3, 2, 9),
                }
            ),
            4,
        )


class SimHashTests(TestCase):
    def test_equal_texts_and_normal_form_variants_have_equal_hashes(self):
        base = make_text(1)
        self.assertEqual(dr.simhash64(base), dr.simhash64(base))
        self.assertEqual(
            dr.simhash64(base), dr.simhash64("  " + base.replace(" ", "  ", 20) + "\n")
        )
        self.assertEqual(dr.simhash64(NFC_TEXT * 5), dr.simhash64(NFD_TEXT * 5))

    @staticmethod
    def reference_simhash(text):
        """The documented definition, written the slow way: 5-grams of the normalised text, each counted once per
        occurrence, 8-byte BLAKE2b of each gram, a bit is set when the votes for it are above zero.
        """
        import hashlib

        text = dr.normalise_for_hash(text)[:20000]
        grams = [text[i : i + 5] for i in range(max(1, len(text) - 4))]
        votes = [0] * 64
        for gram in grams:
            digest = int.from_bytes(
                hashlib.blake2b(gram.encode("utf-8"), digest_size=8).digest(), "big"
            )
            for bit in range(64):
                votes[bit] += 1 if (digest >> bit) & 1 else -1
        value = sum(1 << bit for bit in range(64) if votes[bit] > 0)
        return value - (1 << 64) if value >= (1 << 63) else value

    def test_the_hash_follows_its_definition(self):
        """Includes texts of two shingles, where every differing bit is a tie (a tie is a zero bit)."""
        for text in [
            "ab",
            "abcde",
            "abcdef",
            "abcdefg",
            "kokborok kokborok",
            NFC_TEXT * 3,
            "\u0995\u09cd\u200d\u09b7 " * 6,
            make_text(11, 60),
            make_text(12, 700),
            gibberish(13, 50),
        ]:
            with self.subTest(text=text[:20]):
                self.assertEqual(dr.simhash64(text), self.reference_simhash(text))

    def test_the_value_fits_a_signed_64_bit_column(self):
        for seed in range(40):
            value = dr.simhash64(make_text(seed, 80))
            self.assertGreaterEqual(value, -(1 << 63))
            self.assertLess(value, 1 << 63)

    def test_a_near_duplicate_is_within_three_bits_and_unrelated_text_is_far(self):
        base = make_text(2)
        near = base.replace("river", "stream", 1)
        self.assertNotEqual(base, near)
        self.assertLessEqual(dr.hamming(dr.simhash64(base), dr.simhash64(near)), 3)
        for seed in (3, 4, 5, 6):
            self.assertGreater(
                dr.hamming(dr.simhash64(base), dr.simhash64(gibberish(seed))), 10
            )

    def test_text_with_no_words_has_no_hash(self):
        self.assertIsNone(dr.simhash64(""))
        self.assertIsNone(dr.simhash64("   \n\t"))

    def test_very_short_text_still_has_a_hash(self):
        self.assertIsInstance(dr.simhash64("ab"), int)
        self.assertIsInstance(dr.simhash64("abcde"), int)
        self.assertNotEqual(dr.simhash64("ab"), dr.simhash64("ba"))

    def test_only_the_first_part_of_a_huge_text_is_hashed(self):
        head = make_text(7, 4000)
        self.assertEqual(dr.simhash64(head[: dr.SIMHASH_MAX_CHARS]), dr.simhash64(head))
        self.assertEqual(dr.simhash64(head), dr.simhash64(head + " tail " * 500))

    def test_hamming(self):
        self.assertEqual(dr.hamming(5, 5), 0)
        self.assertEqual(dr.hamming(0, 1), 1)
        self.assertEqual(dr.hamming(-1, 0), 64)
        self.assertEqual(dr.hamming(-(1 << 63), (1 << 63) - 1), 64)
        self.assertEqual(dr.hamming(0b1011, 0b0001), 2)
        self.assertEqual(dr.hamming(7, 12), dr.hamming(12, 7))

    def test_bands_are_four_16_bit_numbers(self):
        self.assertEqual(dr.bands(0), (0, 0, 0, 0))
        self.assertEqual(dr.bands(-1), (65535, 65535, 65535, 65535))
        self.assertEqual(dr.bands(0x0001000200030004), (1, 2, 3, 4))
        self.assertEqual(dr.bands(signed(0xFFFF000000000001)), (65535, 0, 0, 1))

    def test_a_pair_within_three_bits_always_shares_a_band(self):
        """Four bands and at most three differing bits: pigeonhole, so a lookup by band finds every near duplicate."""
        values = list(lcg_values(400))
        for index, value in enumerate(values):
            positions = []
            for spot in lcg_values(3, seed=index + 7):
                pos = spot % 64
                while pos in positions:
                    pos = (pos + 1) % 64
                positions.append(pos)
            for flips in range(0, 4):
                other = value
                for pos in positions[:flips]:
                    other ^= 1 << pos
                a, b = signed(value), signed(other)
                self.assertEqual(dr.hamming(a, b), flips)
                shared = any(x == y for x, y in zip(dr.bands(a), dr.bands(b)))
                self.assertTrue(shared, (value, other, flips))

    def test_four_differing_bits_can_share_no_band(self):
        """The guarantee ends at three: one flip in each band shares nothing (so the test above is not vacuous)."""
        a = 0
        b = (1 << 0) | (1 << 16) | (1 << 32) | (1 << 48)
        self.assertEqual(dr.hamming(a, b), 4)
        self.assertFalse(any(x == y for x, y in zip(dr.bands(a), dr.bands(b))))
