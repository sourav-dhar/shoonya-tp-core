"""Strings shared by the tests of the configurable annotation schemas (P1-1, and later P1-2, P3-1 and P3-3).

``HOSTILE``: strings no owner-written text slot may ever accept (any slot, single line or not).
``ALLOWED``: strings every slot must accept unchanged (already in Unicode NFC) and that later cards must carry through
the generator without change.
``MULTILINE_ONLY``: accepted only where line breaks are allowed (instructions and descriptions); in a title, a label,
a placeholder or a scale label they are refused.

No address, host name or secret is allowed in this file: the URLs below use the reserved ``.invalid`` domain.
"""

# name -> string; every one is refused everywhere
HOSTILE = {
    # markup and XML
    "script_after_quote": '"><script>alert(1)</script>',
    "bold_tag": "<b>",
    "closing_angle_only": "a > b",
    "cdata_end": "]]>",
    "xml_comment": "<!-- x -->",
    # Label Studio substitution: `$name` is replaced by task data inside labels
    "dollar_variable": "$text",
    "dollar_field": "$f_url",
    "dollar_in_sentence": "Pay $f_url now",
    "dollar_alone": "price: 5$",
    # Label Studio turns an attribute that is exactly true or false into a boolean (the whole form goes blank)
    "boolean_true": "true",
    "boolean_false": "false",
    # bidi controls (label spoofing)
    "bidi_override": "abc\u202edef",
    "bidi_isolate": "a\u2066b",
    "bidi_pop_isolate": "a\u2069b",
    "left_to_right_mark": "a\u200eb",
    "right_to_left_mark": "a\u200fb",
    "arabic_letter_mark": "a\u061cb",
    # control characters, surrogates, private use, unassigned, noncharacters
    "nul": "a\x00b",
    "bell": "a\x07b",
    "escape": "a\x1bb",
    "delete": "a\x7fb",
    "c1_control": "a\x85b",
    "carriage_return": "a\rb",
    "lone_surrogate": "a\ud800b",
    "low_surrogate": "a\udfffb",
    "private_use": "a\ue000b",
    "supplementary_private_use": "a\U000f0000b",
    "unassigned": "a\u0378b",
    "noncharacter": "a\uffffb",
    # invisible and look-alike characters
    "zero_width_space": "a\u200bb",
    "word_joiner": "a\u2060b",
    "byte_order_mark": "a\ufeffb",
    "soft_hyphen": "a\xadb",
    "tag_character": "a\U000e0041b",
    "line_separator": "a\u2028b",
    "paragraph_separator": "a\u2029b",
    "no_break_space": "a\xa0b",
    "ideographic_space": "a\u3000b",
    "combining_flood": "a" + "́" * 50,
    # the patterns the label-config policy refuses
    "javascript_url": "javascript:alert(1)",
    "javascript_mixed_case_space": "JaVaScRiPt :x",
    "vbscript_url": "vbscript:x",
    "css_url": "url(http://x.invalid)",
    "css_import": "@import",
    "css_expression": "expression(1)",
    "data_html": "data:text/html,x",
    # the same patterns split by characters a URL parser (or the eye) ignores
    "javascript_split_by_newline": "java\nscript:alert(1)",
    "javascript_split_by_tab": "java\tscript:alert(1)",
    "javascript_split_by_zwj": "java\u200dscript:alert(1)",
    "javascript_split_by_zwnj": "java\u200cscript:alert(1)",
    "css_url_split_by_newline": "ur\nl(x)",
    # edges
    "leading_space": " x",
    "trailing_space": "x ",
    "only_spaces": "   ",
    "too_long": "a" * 10001,
}

# name -> string; accepted in every slot, byte for byte
ALLOWED = {
    "plain": "Keep",
    "bengali_with_zwj": "র\u200d্য",  # RA + ZWJ + virama + YA
    "bengali_with_zwnj": "ক\u200cষ",
    "bengali_sentence": "এটি একটি বাংলা বাক্য।",
    "bengali_digits": "১২৩",
    "kokborok_latin_diacritics": "Ang Kókbórók tòng, nwng kâi?",
    "chakma": "𑄌𑄋𑄴𑄟𑄳𑄦",
    "garo_with_bullet": "Na•a gital, chu•a",
    "mizo_circumflex": "Ka lawm e, ṭhahnem â ê î ô û",
    "emoji": "😀 👍🏽",
    "emoji_zwj_sequence": "👨\u200d👩\u200d👧",
    "double_quote": 'say "hi"',
    "single_quote": "it's",
    # an ampersand is plain text (it is escaped when the XML is written): these are NOT markup
    "ampersand": "Tom & Jerry",
    "ampersand_entity_text": "&lt;x&gt;",
    "numeric_entity_text": "&#60;b&#62;",
    # braces are special only inside a Repeater, which is never emitted
    "double_braces": "{{idx}}",
    "punctuation": "colon: semi; comma, (paren) [bracket] 50% #1 *star* a/b a|b ~tilde_ ^caret",
    "mixed_scripts": "Keep (রাখুন) / Drop",
    "words_that_contain_true": "untrue truest false-ish",
    "capital_true": "True",
}

# name -> string; accepted only where line breaks are allowed
MULTILINE_ONLY = {
    "newline": "line one\nline two",
    "tab": "col one\tcol two",
    "blank_line": "para one\n\npara two",
}

# The "Keep or drop" preset of design spec B.2, verbatim (the "..." in the instructions is part of the string).
SPEC_EXAMPLE = {
    "format": 1,
    "title": "Keep or drop (web text quality)",
    "instructions": "Keep documents that are real, readable text in the stated language. Drop spam, boilerplate ...",
    "fields": [
        {
            "name": "text",
            "title": "Document",
            "type": "long_text",
            "source": "text",
            "primary": True,
            "max_display_chars": 20000,
        },
        {"name": "url", "title": "Source address", "type": "metadata", "source": "url"},
        {
            "name": "language_score",
            "title": "Language score",
            "type": "metadata",
            "source": "language_score",
        },
    ],
    "questions": [
        {
            "name": "decision",
            "title": "Keep this document?",
            "type": "single_choice",
            "required": True,
            "layout": "inline",
            "options": [
                {
                    "code": "keep",
                    "label": "Keep",
                    "hotkey": "k",
                    "colour": "green",
                    "description": "Readable text in the stated language",
                },
                {"code": "drop", "label": "Drop", "hotkey": "d", "colour": "red"},
            ],
        },
        {
            "name": "drop_reasons",
            "title": "Why drop it?",
            "type": "multi_choice",
            "required": True,
            "min_selected": 1,
            "visible_when": {"question": "decision", "any_of": ["drop"]},
            "options": [
                {"code": "spam_ads", "label": "Spam or advertising"},
                {"code": "boilerplate", "label": "Menus, cookie notices, boilerplate"},
                {
                    "code": "machine_generated",
                    "label": "Machine-generated or machine-translated",
                },
                {"code": "wrong_language", "label": "Wrong language"},
                {"code": "mixed_language", "label": "Mixed languages"},
                {"code": "adult", "label": "Adult content"},
                {"code": "hate_or_toxic", "label": "Hateful or toxic"},
                {"code": "personal_data", "label": "Personal data"},
                {"code": "garbled", "label": "Garbled or truncated"},
                {"code": "other", "label": "Other"},
            ],
        },
        {
            "name": "quality",
            "title": "Content quality",
            "type": "rating",
            "min": 1,
            "max": 5,
            "widget": "scale",
            "scale_labels": {"1": "Very poor", "3": "Acceptable", "5": "Excellent"},
        },
        {
            "name": "note",
            "title": "Comment (optional)",
            "type": "text",
            "rows": 2,
            "max_chars": 1000,
            "publishable": False,
        },
    ],
}
