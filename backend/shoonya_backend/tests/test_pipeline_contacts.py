"""P5-1a: what the contact removal of a public export takes out of a text, and what it leaves (``hub.contacts``).

Every address and number here is made up. The lists of what is NOT caught are tests too: they are what the
manifest of an export tells its reader.
"""

from django.test import SimpleTestCase

from hub import contacts

EMAILS = (
    "ram.das@example.com",
    "RAM+kok_borok@mail.example.co.in",
    "mailto:ram@example.org",
    # Bengali letters and digits
    "রাম@উদাহরণ.বাংলা",
    "ram১২৩@example.com",
    # full width, a zero width space, a soft hyphen
    "ｒａｍ＠ｅｘａｍｐｌｅ．ｃｏｍ",
    "ram\u200b@exam\u00adple.com",
    # written so that a robot does not see it
    "ram [at] example [dot] com",
    "ram(at)example.com",
    "ram {at} example {dot} co {dot} in",
    "ram [AT] example [DOT] org",
    "ram at gmail dot com",
    "ram AT yahoo DOT co DOT in",
    "ram অ্যাট gmail ডট com",
    "ram @ example . com",
    "ram @example.com",
    "ram%40example.com",
    "ram&#64;example.com",
    # one name in two scripts
    "rahul.রায়@example.com",
    "রাহুল-das@example.com",
    # as it is said in India, and written without its ending or with a comma
    "rahul at the rate gmail.com",
    "rahul(at the rate)example.com",
    "rahul@gmail",
    "rahul@gmail,com",
    # payment ids
    "ram.das@okaxis",
    "9876543210@ybl",
    "ramdas@paytm",
    # Devanagari, a quoted name, underscores and quotes around the words
    "राम@example.com",
    "राम.das@उदाहरण.भारत",
    '"ram das"@example.com',
    "ram_at_gmail_dot_com",
    "ram_at_yahoo.co.in",
    "ram \"at\" example \"dot\" com",
    "ram 'at' example 'dot' com",
)

PHONES = (
    # Indian mobile
    "9876543210",
    "98765 43210",
    "98765-43210",
    "987-654-3210",
    "09876543210",
    "919876543210",
    "+91 98765 43210",
    "+91-9876543210",
    "(+91) 98765-43210",
    "0091 98765 43210",
    "+91 (987) 654 3210",
    # Indian landline with its area code
    "0381-2324455",
    "0381 232 4455",
    "(0381) 232-4455",
    "+91 381 232 4455",
    # Bangladesh
    "01712345678",
    "01712-345678",
    "8801712345678",
    "+880 1712-345678",
    "02-9876543",
    # elsewhere, with the country code (E.164)
    "+14155552671",
    "+1 (415) 555-2671",
    "+44 20 7946 0958",
    # Bengali digits
    "৯৮৭৬৫৪৩২১০",
    "+৮৮০ ১৭১২-৩৪৫৬৭৮",
    "০৩৮১-২৩২৪৪৫৫",
    "৯৮৭৬৫ ৪৩২১০",
    # mixed, full width, spaced out, dotted, with invisible characters
    "98765৪৩২১০",
    "９８７６５４３２１０",
    "9 8 7 6 5 4 3 2 1 0",
    "9.8.7.6.5.4.3.2.1.0",
    "987.654.3210",
    "98765\u200b43210",
    "98765\u00a043210",
    "98765_43210",
    "98765  -  43210",
    "98765/43210",
    "880 2 9661920",
    # keycap digits, and other invisible characters between them
    "9\ufe0f\u20e38\ufe0f\u20e37\ufe0f\u20e36543210",
    "98765\u206343210",
    "98765\u034f43210",
    "98765%2043210",
    "%2B91%2098765%2043210",
    "98765,43210",
    "98765~43210",
    "987~654~3210",
    # other characters that show nothing
    "98765\u180e43210",
    "98765\U000e002043210",
    "98765\u316443210",
    "98765\u280043210",
    "98765\ufe0143210",
)

#: text that looks a little like a contact and must come through unchanged
UNTOUCHED = (
    "",
    "In 2019, 2020 and 2021 the river flooded.",
    "২০১৯ ২০২০ ২০২১ সালে",
    "Dated 12-03-2024, time 10:30:45.",
    "2024-03-12 2024-03-13",
    "PIN 799001, Agartala. Population 3673917.",
    "₹12,50,000 and Rs 100000",
    "ISBN 978-3-16-148410-0",
    "server 192.168.100.200 and version 1.2.3.4",
    "pi is 3.14159265358979",
    "score 0.9876543210",
    "id 123456789012345678",
    "1700000000",
    "We met at noon. The dot was red.",
    "look at the dot com boom",
    "price @ 5.50 each",
    "follow @ramdas and me @ram.official",
    "কক্ষ র‍্যাব বাংলা 🙂 Kókborok",
    # a full stop is not the dot of an address
    "I stayed @ Taj. In the morning we left.",
    "আজ @ আগরতলা. In the evening we left.",
    "Dinner @ home. Me and Ram went.",
    "Watch him at Live. Me and my friends went.",
    "He works at Proton. Co-founder of it.",
    "logo@2x.png and icon@3x.webp",
    # rows of short numbers are not phone numbers
    "7.5 8.0 8.5 9.0 9.5",
    "৭.৫ ৮.০ ৮.৫ ৯.০ ৯.৫",
    "Marks: 75 80 85 90 95",
    "পৃষ্ঠা 72 73 74 75 76",
    "(60) (70) (80) (90) (95)",
    "C++ 11 14 17 20 23",
    "ISBN 81-7530-123-4 and 984-458-123-4",
    # commas of large numbers and lists
    "9,876,543,210 and 91,234,567,890",
    "1,23,45,678 votes in 2019, 2020, 2021",
    "70000, 80000",
    "ভোট দিলেন। राम गया।",
    "meet@upside down",
)

#: contacts this removal does not find: the limits it states
MISSED = (
    "nine eight seven six five four three two one zero",
    "নয় আট সাত ছয় পাঁচ চার তিন দুই এক শূন্য",
    "987654321O",
    "my number is 2324455",
    "ram at example dot com",
    "@ramdas",
    "Ram Das, 12 Market Road, Agartala",
    "98 765 43210",
)


class FindingTests(SimpleTestCase):
    def test_email_addresses_are_replaced(self):
        for written in EMAILS:
            with self.subTest(written=written):
                text, found = contacts.scrub("আগে " + written + " পরে")
                kept = "mailto:" if written.startswith("mailto:") else ""
                self.assertEqual(text, "আগে " + kept + "<EMAIL> পরে")
                self.assertEqual(found, {"email": 1, "phone": 0})

    def test_phone_numbers_are_replaced(self):
        for written in PHONES:
            with self.subTest(written=written):
                text, found = contacts.scrub("ফোন: " + written + " (বাড়ি)")
                self.assertEqual(text, "ফোন: <PHONE> (বাড়ি)")
                self.assertEqual(found, {"email": 0, "phone": 1})

    def test_ordinary_text_is_left_alone(self):
        for written in UNTOUCHED:
            with self.subTest(written=written):
                self.assertEqual(contacts.scrub(written), (written, {"email": 0, "phone": 0}))

    def test_what_is_not_caught_is_what_it_says(self):
        for written in MISSED:
            with self.subTest(written=written):
                self.assertEqual(contacts.scrub(written)[0], written)
        stated = " ".join(contacts.CANNOT_CATCH).lower()
        for word in (
            "words", "letter o", "area code", "name", "address", "handle", "image", "groups", "payment", "script",
            "encoded", "between",
        ):
            self.assertIn(word, stated)

    def test_several_in_one_text(self):
        text, found = contacts.scrub(
            "Ram: 9876543210 / 9123456780, call 9876543210 2 times in 2024 or write ram@example.com."
        )
        self.assertEqual(
            text, "Ram: <PHONE> / <PHONE>, call <PHONE> 2 times in 2024 or write <EMAIL>."
        )
        self.assertEqual(found, {"email": 1, "phone": 3})

    def test_the_items_of_a_numbered_list(self):
        for written, expected in (
            ("No.1.9876543210", "No.1.<PHONE>"),
            ("2.৯৮৭৬৫৪৩২১০", "2.<PHONE>"),
            ("১.০১৭১২৩৪৫৬৭৮", "১.<PHONE>"),
            ("9876543210.9123456780", "<PHONE>.<PHONE>"),
        ):
            with self.subTest(written=written):
                self.assertEqual(contacts.scrub(written)[0], expected)

    def test_a_number_after_a_foreign_one_is_not_left_half(self):
        text = contacts.scrub("+65 9123 4567 98765 43210 end")[0]
        self.assertNotRegex(text, "[0-9]")
        self.assertTrue(text.endswith(" end"))

    def test_two_numbers_side_by_side(self):
        self.assertEqual(contacts.scrub("9876543210 9123456780")[0], "<PHONE> <PHONE>")

    def test_a_number_inside_bengali_words(self):
        self.assertEqual(contacts.scrub("ফোন৯৮৭৬৫৪৩২১০এ")[0], "ফোন<PHONE>এ")

    def test_a_very_long_text_is_quick(self):
        text = ("1 " * 100000) + ("a@" * 50000) + ("x." * 50000) + (" at " * 20000)
        contacts.scrub(text)


class OffsetTests(SimpleTestCase):
    """Span marks count code points of the text; they must still mark the same words after a replacement."""

    def check(self, before, marked, expected):
        start = before.index(marked)
        replaced = contacts.replacements(before)
        after = contacts.apply(before, replaced)
        new_start, new_end = contacts.moved(start, start + len(marked), replaced)
        self.assertEqual(after[new_start:new_end], expected)

    def test_a_mark_after_a_replacement_moves(self):
        self.check("mail ram@example.com in Agartala today", "Agartala", "Agartala")
        self.check("🙂 9 8 7 6 5 4 3 2 1 0 then Agartala", "Agartala", "Agartala")

    def test_a_mark_before_a_replacement_stays(self):
        self.check("Agartala, 9876543210", "Agartala", "Agartala")

    def test_a_mark_inside_a_contact_covers_the_placeholder(self):
        self.check("write to ramdas@example.com now", "ramdas", "<EMAIL>")
        self.check("write to ramdas@example.com now", "example.com", "<EMAIL>")

    def test_a_mark_across_the_edge_of_a_contact(self):
        self.check("write to ram@example.com now", "to ram@", "to <EMAIL>")
        self.check("call 9876543210 now", "3210 now", "<PHONE> now")

    def test_a_mark_up_to_a_contact_does_not_take_it_in(self):
        self.check("call 9876543210 now", "call ", "call ")
        self.check("call 9876543210 now", " now", " now")
