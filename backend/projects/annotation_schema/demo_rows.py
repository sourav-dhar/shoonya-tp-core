"""Twenty made-up rows for each preset, for the ``pipeline_demo`` command (never real data).

Each row is ``(language, fields)`` where ``fields`` has exactly the ``source`` keys of the preset's fields, so a demo
project's tasks show every field. The rows are short English and Bengali sentences written for the demo, a few
low-quality documents (spam, a cookie notice, mixed languages) so "drop" has something to be used on, and one row
that is HTML and script text: it must be shown to the annotator as plain text (it is the visible proof that
nothing a document contains is ever run). The "dialect" rows are standard Bengali sentences on purpose: the right
answer to "is this the claimed dialect?" is "standard Bengali", and the demo does not pretend to know a dialect.

The rows of ``compare_two_texts`` and ``dialect_writing`` also say so in the text the annotator reads: each one starts
with "Example:" (or its Bengali word). The writing preset gives only a standard sentence and the name of a dialect; the
dialect text is what a person who speaks it writes.

Pure Python, no Django.
"""

HOSTILE = (
    '<script>alert("this is document text, not code")</script> <b>not bold</b> '
    '<img src=x onerror=alert(1)> &amp; <iframe src="https://example.test/"></iframe> '
    "The text after the markup."
)

ENGLISH = [
    "The river near our village floods every year in the monsoon.",
    "Farmers in the hills grow rice, pineapple and bamboo.",
    "The school opens at nine and closes at four in the afternoon.",
    "Please bring your identity card to the health centre.",
    "The market is busiest on Saturday morning.",
    "Children were singing a folk song under the old banyan tree.",
    "The bus to the district town leaves every hour.",
    "Our library has new books in Bengali, English and Kokborok.",
    "Heavy rain is expected over the next two days.",
    "The festival begins with a procession through the main road.",
    "Agartala is the capital of Tripura.",
    "I drink tea every morning.",
    "Khichuri is good to eat on a rainy day.",
    "Mother has brought fresh fish from the market.",
    "The boys are playing football in the field.",
    "The sky is cloudy today and it may rain in the evening.",
    "Grandmother tells us fairy tales.",
    "Many birds have come to the river bank.",
    "On winter mornings fog covers everything.",
    "We are all getting ready for the festival together.",
]

BENGALI = [
    "আমাদের গ্রামের পাশের নদীতে প্রতি বর্ষায় বন্যা হয়।",
    "পাহাড়ের চাষিরা ধান, আনারস আর বাঁশ চাষ করেন।",
    "স্কুল নয়টায় খোলে এবং বিকেল চারটায় বন্ধ হয়।",
    "স্বাস্থ্যকেন্দ্রে আসার সময় পরিচয়পত্র সঙ্গে আনবেন।",
    "শনিবার সকালে বাজারে সবচেয়ে বেশি ভিড় হয়।",
    "পুরোনো বটগাছের নিচে শিশুরা একটি লোকগান গাইছিল।",
    "জেলা শহরের বাস প্রতি ঘণ্টায় ছাড়ে।",
    "আমাদের পাঠাগারে বাংলা, ইংরেজি ও ককবরকে নতুন বই এসেছে।",
    "আগামী দুই দিন ভারী বৃষ্টির সম্ভাবনা আছে।",
    "প্রধান সড়কে শোভাযাত্রা দিয়ে উৎসব শুরু হয়।",
    "আগরতলা ত্রিপুরার রাজধানী।",
    "আমি রোজ সকালে চা খাই।",
    "বৃষ্টির দিনে খিচুড়ি খেতে ভালো লাগে।",
    "মা বাজার থেকে তাজা মাছ এনেছেন।",
    "ছেলেরা মাঠে ফুটবল খেলছে।",
    "আজ আকাশ মেঘলা, সন্ধ্যায় বৃষ্টি হতে পারে।",
    "দিদিমা আমাদের রূপকথার গল্প শোনান।",
    "নদীর ধারে অনেক পাখি এসেছে।",
    "শীতের সকালে কুয়াশায় সবকিছু ঢেকে যায়।",
    "আমরা সবাই মিলে উৎসবের প্রস্তুতি নিচ্ছি।",
]

SPAM = (
    "BUY NOW!!! Cheap watches, cheap bags, cheap everything. Click here, limited offer, "
    "click here, click here, win a prize today."
)
BOILERPLATE = (
    "Home About Contact Menu. We use cookies on this site. Accept all cookies. Privacy policy. "
    "Terms of use. Subscribe to our newsletter. Home About Contact Menu."
)
MIXED = "Hello বন্ধু, welcome to আমাদের ছোট্ট গ্রাম. Please come আর দেখে যান the river and the hills."

ENTITIES = [
    "Mr Debbarma travelled from Agartala to Dhaka on 5 March.",
    "The Tripura government opened a new school in Udaipur.",
    "Rabindranath Tagore visited the royal palace in Agartala.",
    "Anita met her cousin at the Guwahati railway station.",
    "The Gomati river flows through Udaipur and Sonamura.",
    "Dr Reang from the Tripura University spoke on 12 December.",
    "The Bengali Language Day was held in Silchar.",
    "Chakma weavers from Tripura sold cloth at a fair in Kolkata.",
    "Ms Jamatia works for the Kokborok Language Board.",
    "The Neermahal palace in Melaghar is open every day except Monday.",
    "Mr Rahman and Ms Das opened a bookshop in Dharmanagar on 1 January.",
    "The football match between Agartala and Shillong ends on 20 November.",
    "Our teacher Mr Tripura brought maps of India and Bangladesh.",
    "Chittagong is famous for its port and Sylhet for its tea gardens.",
    "The Kokborok and Bengali dictionaries were printed in Agartala.",
    "Ms Noatia attended the workshop in Guwahati on Tuesday.",
    "Pilak in South Tripura has old statues and temples.",
    "The Tripura Sundari temple in Udaipur gets many visitors in October.",
    "রহিম আগরতলা থেকে ঢাকায় গিয়েছিলেন।",
]

TOXIC = [
    "You are so slow, what a useless team.",
    "Shut up, nobody asked you.",
    "This is the dumbest idea I have ever heard.",
    "Stop talking nonsense, you fool.",
    "I hate how rude you people are.",
]

#: what a text of the two example-labelled presets starts with
LABELS = {"English": "Example: ", "Bengali": "উদাহরণ: "}

#: an English sentence and the same sentence with a mistake in it, for "which text is better?"
ENGLISH_PAIRS = [
    (ENGLISH[0], "The river near our village flood every year in the monsoon."),
    (ENGLISH[1], "Farmers in the hills grows rice, pineapple and bamboo."),
    (ENGLISH[2], "The school open at nine and close at four in the afternoon."),
    (ENGLISH[3], "Please bring you identity card to the health centre."),
    (ENGLISH[4], "The market is most busy in Saturday morning."),
    (ENGLISH[5], "Children was singing a folk song under the old banyan tree."),
    (ENGLISH[6], "The bus to the district town leave in every hour."),
    (ENGLISH[7], "Our library have new book in Bengali, English and Kokborok."),
]


def _documents():
    rows = []
    for number in range(8):
        rows.append(("English", ENGLISH[number] + " " + ENGLISH[number + 10]))
    for number in range(8):
        rows.append(("Bengali", BENGALI[number] + " " + BENGALI[number + 10]))
    rows.append(("English", SPAM))
    rows.append(("English", BOILERPLATE))
    rows.append(("Bengali", MIXED))
    rows.append(("English", HOSTILE))
    return rows


def _web_text_keep_drop():
    scores = [0.99, 0.97, 0.95, 0.98, 0.93, 0.96, 0.94, 0.99]
    rows = []
    for number, (language, text) in enumerate(_documents()):
        rows.append(
            (
                language,
                {
                    "text": text,
                    "url": "https://example.test/demo/page-%d" % (number + 1),
                    "language_score": scores[number % len(scores)]
                    if number < 16
                    else 0.41 + number / 100,
                },
            )
        )
    return rows


def _translation_correctness():
    rows = []
    for number in range(10):
        rows.append(
            (
                "English",
                {
                    "source": ENGLISH[number],
                    "translation": BENGALI[number],
                    "target_language": "Bengali",
                },
            )
        )
    for number in range(10, 15):
        rows.append(
            (
                "Bengali",
                {
                    "source": BENGALI[number],
                    "translation": ENGLISH[number],
                    "target_language": "English",
                },
            )
        )
    # the last five are wrong on purpose: the translation belongs to another sentence
    for number in range(15, 19):
        rows.append(
            (
                "Bengali",
                {
                    "source": BENGALI[number],
                    "translation": ENGLISH[(number + 3) % 20],
                    "target_language": "English",
                },
            )
        )
    rows.append(
        (
            "English",
            {
                "source": HOSTILE,
                "translation": BENGALI[0],
                "target_language": "Bengali",
            },
        )
    )
    return rows


def _dialect_validation():
    claimed = ["Sylheti", "Noakhali", "Khas Bangla", "Chittagonian", "Cumilla"]
    rows = []
    for number in range(19):
        rows.append(
            (
                "Bengali",
                {
                    "standard_bengali": BENGALI[number],
                    "dialect_text": BENGALI[number],
                    "claimed_dialect": claimed[number % len(claimed)],
                },
            )
        )
    rows.append(
        (
            "Bengali",
            {
                "standard_bengali": BENGALI[19],
                "dialect_text": HOSTILE,
                "claimed_dialect": "Sylheti",
            },
        )
    )
    return rows


def _toxicity():
    rows = [("English", {"text": text}) for text in TOXIC]
    for number in range(9):
        rows.append(("English", {"text": ENGLISH[number]}))
    for number in range(5):
        rows.append(("Bengali", {"text": BENGALI[number]}))
    rows.append(("English", {"text": HOSTILE}))
    return rows


def _entity_spans():
    rows = []
    for number, text in enumerate(ENTITIES):
        rows.append(
            ("Bengali" if number == len(ENTITIES) - 1 else "English", {"text": text})
        )
    rows.append(("English", {"text": HOSTILE}))
    return rows


def _example(language, text):
    return (language, LABELS[language] + text)


def _compare_two_texts():
    # (language, the better or first text, the other text)
    pairs = [("English", good, flawed) for good, flawed in ENGLISH_PAIRS]
    # the other Bengali text is the same sentence with its last two words cut off
    pairs += [("Bengali", text, " ".join(text.split()[:-2])) for text in BENGALI[8:16]]
    # the better text is not always A
    pairs = [
        (language, other, first) if number % 2 else (language, first, other)
        for number, (language, first, other) in enumerate(pairs)
    ]
    # nothing to choose between
    pairs += [
        ("English", ENGLISH[16], ENGLISH[16]),
        ("Bengali", BENGALI[17], BENGALI[17]),
        ("Bengali", BENGALI[18], BENGALI[18]),
        ("English", HOSTILE, ENGLISH[19]),
    ]
    return [
        (
            language,
            {
                "text_a": LABELS[language] + text_a,
                "text_b": LABELS[language] + text_b,
            },
        )
        for language, text_a, text_b in pairs
    ]


def _dialect_writing():
    dialects = [
        "Khas Bangla",
        "Sylheti",
        "Noakhali",
        "Chittagonian",
        "Cumilla",
        "Mymensingh",
        "Dhakaiya",
    ]
    sources = [_example("Bengali", text) for text in BENGALI[:10]]
    sources += [_example("English", text) for text in ENGLISH[10:19]]
    sources.append(_example("English", HOSTILE))
    return [
        (language, {"source": text, "target_dialect": dialects[number % len(dialects)]})
        for number, (language, text) in enumerate(sources)
    ]


_BUILDERS = {
    "web_text_keep_drop": _web_text_keep_drop,
    "translation_correctness": _translation_correctness,
    "dialect_validation": _dialect_validation,
    "toxicity": _toxicity,
    "entity_spans": _entity_spans,
    "compare_two_texts": _compare_two_texts,
    "dialect_writing": _dialect_writing,
}


def demo_rows(preset_id):
    """Twenty ``(language, fields)`` rows for the preset; ``KeyError`` for a preset without demo rows."""
    rows = _BUILDERS[preset_id]()
    assert len(rows) == 20, (preset_id, len(rows))
    return rows
