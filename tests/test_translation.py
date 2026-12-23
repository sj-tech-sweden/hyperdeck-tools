"""Every text on the page needs a line in swedish.js, or a reason not to have one."""

import re
from html.parser import HTMLParser

import pytest

from app.backend.paths import program_path

# Names, codes and examples that are the same in both languages.
SAME_IN_SWEDISH = {
    "HyperDeck Tools", "HyperDeck", "HyperDecks", "Web Presenter", "Web Presenter Main",
    "YouTube", "Twitch", "Facebook", "Restream.IO", "Client ID", "Client Secret", "Slate", "Video", "Port",
    "Streaming High", "Streaming Medium", "Streaming Low", "HyperDeck High", "HyperDeck Medium", "HyperDeck Low",
    "QuickTime ProRes", "QuickTime ProRes HQ", "QuickTime DNxHD", "QuickTime DNxHR", "H.264 High", "H.265 High",
    "HDMI", "SDI", "Component", "Embedded", "XLR", "RCA", "PCM", "AAC", "RTMP", "SRT", "exFAT", "HFS+",
    "WS", "MS", "CU", "BCU", "MCU", "ECU", "PU", "VFX", "SER",
    "localhost", "- .mov/.mp4", "- MM (01-12)", "- DD (01-31)",
}  # fmt: skip
LOOKS_LIKE_CODE = re.compile(r"^(\{\w+\}|(VU|PPM) \(.*|\w+://.*|xxxx.*|redirect_uri_mismatch)$")


class _Texts(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.found: set[str] = set()
        self.in_script = False

    def handle_starttag(self, tag, attrs):
        self.in_script = tag in ("script", "style")
        for name, value in attrs:
            if name in ("title", "placeholder", "aria-label", "label") and value:
                self.found.add(value)

    def handle_endtag(self, tag):
        self.in_script = False

    def handle_data(self, data):
        text = " ".join(data.split())
        if not self.in_script and re.search("[A-Za-z]{2}", text):
            self.found.add(text)


def _swedish() -> dict[str, str]:
    script = open(program_path("frontend", "swedish.js"), encoding="utf-8").read()
    lines = re.findall(r"^    '((?:[^'\\]|\\.)*)': '((?:[^'\\]|\\.)*)',$", script, re.M)
    return {english.replace("\\'", "'"): swedish for english, swedish in lines}


@pytest.mark.parametrize("page", ["index.html", "login.html"])
def test_every_text_on_the_page_has_a_translation(page):
    parser = _Texts()
    parser.feed(open(program_path("frontend", page), encoding="utf-8").read())
    known = _swedish().keys() | SAME_IN_SWEDISH
    missing = {t for t in parser.found - known if re.search("[A-Za-z]{2}", t) and not LOOKS_LIKE_CODE.match(t)}
    assert not missing


def test_translations_keep_the_names_and_numbers():
    for english, swedish in _swedish().items():
        wanted = set(re.findall(r"\{(\d)\}", english))
        used = set(re.findall(r"\{t?(\d)\}", swedish))
        assert used <= wanted, english
