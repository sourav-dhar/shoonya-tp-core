#: every value a language column may hold (the choices of the model fields). What the app offers is
#: ``OFFERED_LANG_CHOICES``, below.
LANG_CHOICES = (
    ("English", "English"),
    ("Assamese", "Assamese"),
    ("Bengali", "Bengali"),
    ("Bodo", "Bodo"),
    ("Dogri", "Dogri"),
    ("Gujarati", "Gujarati"),
    ("Hindi", "Hindi"),
    ("Kannada", "Kannada"),
    ("Kashmiri", "Kashmiri"),
    ("Kokborok", "Kokborok"),
    ("Chakma", "Chakma"),
    ("Mog", "Mog"),
    ("Mizo", "Mizo"),
    ("Garo", "Garo"),
    ("Bishnupriya", "Bishnupriya"),
    ("Halam", "Halam"),
    ("Reang", "Reang"),
    ("Jamatia", "Jamatia"),
    ("Noatia", "Noatia"),
    ("Darlong", "Darlong"),
    ("Kuki", "Kuki"),
    ("Orang", "Orang"),
    ("Uchai", "Uchai"),
    ("Khas Bangla", "Khas Bangla"),
    ("Sylheti", "Sylheti"),
    ("Noakhali", "Noakhali"),
    ("Chittagonian", "Chittagonian"),
    ("Cumilla", "Cumilla"),
    ("Mymensingh", "Mymensingh"),
    ("Dhakaiya", "Dhakaiya"),
    ("Konkani", "Konkani"),
    ("Maithili", "Maithili"),
    ("Malayalam", "Malayalam"),
    ("Manipuri", "Manipuri"),
    ("Marathi", "Marathi"),
    ("Nepali", "Nepali"),
    ("Odia", "Odia"),
    ("Punjabi", "Punjabi"),
    ("Sanskrit", "Sanskrit"),
    ("Santali", "Santali"),
    ("Sindhi", "Sindhi"),
    ("Sinhala", "Sinhala"),
    ("Tamil", "Tamil"),
    ("Telugu", "Telugu"),
    ("Urdu", "Urdu"),
)

#: no longer offered in any list, but still valid where stored: a row, project or profile that holds one can be read,
#: saved and exported. Taking them out of LANG_CHOICES would make the serializers refuse the whole record on edit.
RETIRED_LANGUAGES = ("Mymensingh", "Dhakaiya")

#: the languages the app offers: pickers and new imports
OFFERED_LANG_CHOICES = tuple(
    choice for choice in LANG_CHOICES if choice[0] not in RETIRED_LANGUAGES
)
