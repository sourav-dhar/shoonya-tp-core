"""What a Label Studio label config (the XML that describes an annotation screen) may contain.

The label config is rendered by the browser by the annotation screens; Label Studio's ``HyperText`` tag puts
its value into the page as HTML and ``Style`` puts CSS in it, so anybody who can write a label config can run
script in the annotators' sessions (review 5, I2). The config is therefore derived by the server from the
project type (``projects/registry_helper.py``) and never taken from a request; this policy is the second line:
it is applied to the registry's own templates when the registry loads and to every stored value before it is
served.
"""
import re

from lxml import etree

#: tags that put markup, script, CSS or external content into the page
FORBIDDEN_TAGS = frozenset(
    [
        "hypertext",
        "script",
        "style",
        "iframe",
        "frame",
        "frameset",
        "object",
        "embed",
        "applet",
        "link",
        "meta",
        "base",
        "form",
        "svg",
        "math",
        "html",
        "body",
        "head",
    ]
)
#: the one CSS rule the shipped templates carry in a ``<Style>`` tag (font size of the text boxes)
ALLOWED_STYLE_RULES = frozenset([".ant-input { font-size: large; }"])
_DANGEROUS_VALUE = re.compile(
    r"javascript\s*:|vbscript\s*:|data\s*:\s*text/html|expression\s*\(|url\s*\(|@import|<|>", re.I
)
MAX_LENGTH = 200000


class LabelConfigRefused(ValueError):
    pass


def check_label_config(config):
    """Raises ``LabelConfigRefused`` unless ``config`` is empty or a label config that contains no
    ``HyperText``, ``Style`` (other than the shipped rule), script, event-handler attribute, or inline
    value that carries markup or a script URL."""
    if config is None or config == "":
        return config
    if not isinstance(config, str) or len(config) > MAX_LENGTH:
        raise LabelConfigRefused("The label config must be text of reasonable size.")
    if re.search(r"<!\s*(DOCTYPE|ENTITY)|<\?|<!\[CDATA\[", config, re.I):
        raise LabelConfigRefused("Entities, processing instructions and CDATA are not allowed.")
    try:
        root = etree.fromstring(
            config.encode("utf-8"),
            parser=etree.XMLParser(
                resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False
            ),
        )
    except etree.XMLSyntaxError:
        raise LabelConfigRefused("The label config is not well-formed XML.")
    for node in root.iter():
        if not isinstance(node.tag, str):
            raise LabelConfigRefused("Comments and processing instructions are not allowed.")
        tag = node.tag.split("}")[-1].lower()
        if tag == "style":
            rule = " ".join((node.text or "").split())
            if rule not in ALLOWED_STYLE_RULES or len(node):
                raise LabelConfigRefused("<Style> is not allowed.")
        elif tag in FORBIDDEN_TAGS:
            raise LabelConfigRefused(f"<{node.tag}> is not allowed.")
        for name, value in node.attrib.items():
            name = str(name).split("}")[-1].lower()
            if name.startswith("on"):
                raise LabelConfigRefused("Event-handler attributes are not allowed.")
            if _DANGEROUS_VALUE.search(value or ""):
                raise LabelConfigRefused(
                    f"The value of {name} contains markup or a script address."
                )
    return config


def is_acceptable(config):
    try:
        check_label_config(config)
    except LabelConfigRefused:
        return False
    return True
