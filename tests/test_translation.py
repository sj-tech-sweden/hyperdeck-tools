"""Every text on the page needs a line in swedish.js, or a reason not to have one."""

import ast
import functools
import re
from html.parser import HTMLParser
from pathlib import Path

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
    "Nextcloud", "Amazon S3", "SharePoint / OneDrive", "YouTube Live",
    "localhost", "- .mov/.mp4", "- MM (01-12)", "- DD (01-31)",
    "Gateway", "Server", "Region", "Access Key ID", "Secret Access Key", "{0} Mbit/s", "{0} kbit/s", "H.264High",
    "{0} min", "{0} h {0} min", "Stagewire", "stagewire.example.com",
    # Names on the pages of Google, which the YouTube guide points to.
    "Google Cloud Console", "APIs & Services > Library", "APIs & Services > Credentials", "Create", "Enable",
    "Create Credentials > OAuth client ID", "User Type:", "External", "Web application", "Authorized redirect URIs",
    "Under",
}  # fmt: skip
LOOKS_LIKE_CODE = re.compile(r"^(\{\w+\}|(VU|PPM) \(.*|\w+://.*|xxxx.*|redirect_uri_mismatch)$")
EXAMPLES = re.compile("^(ssh |/mnt/|event_001)")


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


@functools.cache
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
    assert not missing, sorted(missing)


def test_translations_keep_the_names_and_numbers():
    for english, swedish in _swedish().items():
        wanted = set(re.findall(r"\{(\d)\}", english))
        used = set(re.findall(r"\{t?(\d)\}", swedish))
        assert used <= wanted, english


def _is_known(text: str) -> bool:
    """Whether the text has a translation. ``{0}`` stands for each part that is filled in."""
    text = " ".join(text.split())
    swedish = _swedish()
    if text in swedish or text in SAME_IN_SWEDISH or LOOKS_LIKE_CODE.match(text) or EXAMPLES.match(text):
        return True
    if not re.search("[A-Za-z]{2}", text.replace("{0}", "")):
        return True
    patterns = (re.sub(r"\\\{\d\\\}", ".+?", re.escape(english)) for english in swedish if "{0}" in english)
    return any(re.fullmatch(pattern, text) for pattern in patterns)


def _script_texts(source: str) -> list[tuple[str, str, str]]:
    """Return the texts between quotes in a script, each with the code just before and after it."""
    found: list[tuple[str, str, str]] = []

    def _scan(i: int, end: str) -> int:
        last = ""
        while i < len(source) and source[i] != end:
            c = source[i]
            if source.startswith("//", i):
                i = source.index("\n", i)
            elif source.startswith("/*", i):
                i = source.index("*/", i) + 2
            elif c in "'\"`":
                start, text = i, ""
                i += 1
                while source[i] != c:
                    if source[i] == "\\":
                        text += source[i + 1]
                        i += 2
                    elif c == "`" and source.startswith("${", i):
                        text += "{0}"
                        i = _scan(i + 2, "}") + 1
                    else:
                        text += source[i]
                        i += 1
                i += 1
                found.append((text, source[max(0, start - 40) : start], source[i : i + 1]))
                last = c
            elif c == "/" and (not last or last in "(,=:[!&|?{};"):
                # A regular expression.
                while True:
                    i += 1
                    if source[i] == "\\":
                        i += 1
                    elif source[i] == "[":
                        i = re.compile(r"(?:[^\]\\]|\\.)*").match(source, i + 1).end()
                    elif source[i] == "/":
                        break
                i += 1
                last = "/"
            elif c == "{":
                i = _scan(i + 1, "}") + 1
                last = "}"
            else:
                if not c.isspace():
                    last = c
                i += 1
        return i

    _scan(0, "")
    return found


def test_every_text_in_the_script_has_a_translation():
    # Only for the browser's log, or the name of a setting of a device, of a key or of a new device.
    not_shown = re.compile(r"(console\.\w+\(|\w\[|key === )$")
    technical = {
        "New_HyperDeck", "New_Web_Presenter", "Escape", "Tab",
        "Schedule API returned {0}.", "Schedule API returned an invalid response.", "State request returned {0}.",
    }  # fmt: skip
    source = Path(program_path("frontend", "app.js")).read_text(encoding="utf-8")
    texts = set()
    for text, before, after in _script_texts(source):
        if re.search(r"<\w", text):
            parser = _Texts()
            parser.feed(text)
            texts |= parser.found
        elif re.match("[A-Z{]", text) and re.search("[a-z]{2}", text) and not not_shown.search(before) and after != ":":
            texts.add(text)
    assert len(texts) > 300
    missing = {text for text in texts - technical if " " in text.strip() or text.isalpha() if not _is_known(text)}
    assert not missing, sorted(missing)


def _server_texts() -> dict[str, str]:
    """Return the texts that the server sends to the page, each with the place where it is."""

    def _texts(node: ast.AST | None) -> list[str]:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return [node.value]
        if isinstance(node, ast.JoinedStr):
            return ["".join(str(v.value) if isinstance(v, ast.Constant) else "{0}" for v in node.values)]
        if isinstance(node, ast.IfExp):
            return _texts(node.body) + _texts(node.orelse)
        return []

    shown = {"detail", "message", "error", "label", "description", "help"}
    found = {}
    backend = Path(program_path("backend"))
    for path in backend.rglob("*.py"):
        # These answer other programs, talk to the devices or write the log.
        if path.name in ("stagewire_integration.py", "hyperdeck_control.py", "wp_control.py", "wp_daemon.py"):
            continue
        name = str(path.relative_to(backend))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            values: list[ast.AST | None] = []
            if isinstance(node, ast.Call):
                values = [k.value for k in node.keywords if k.arg in shown]
                if isinstance(node.func, ast.Name) and node.func.id == "HTTPException":
                    values += node.args[1:2]
            elif isinstance(node, ast.Dict):
                keys = [k.value if isinstance(k, ast.Constant) else None for k in node.keys]
                values = [value for key, value in zip(keys, node.values, strict=True) if key in shown]
            elif isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") in (
                "PLUGIN_LABEL", "PLUGIN_DESCRIPTION", "_UPLOAD_ERRORS",
            ):  # fmt: skip
                values = list(node.value.values) if isinstance(node.value, ast.Dict) else [node.value]
            elif isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call) and "storage" in path.as_posix():
                values = list(node.exc.args)
            for value in values:
                found.update({text: f"{name}:{value.lineno}" for text in _texts(value)})
    return found


def test_every_message_from_the_server_has_a_translation():
    # These answer a request that the page never makes. They name a part of the request, such as slot_id.
    about_the_request = re.compile(r"\w_\w|^[a-z]+ (must|is required)|^index must|\(IP\) is required")
    texts = {t: place for t, place in _server_texts().items() if re.match("[A-Z{]", t) or " " in t}
    assert len(texts) > 100
    not_shown = {
        "Set a new HyperDeck Tools password, for example when it has been forgotten.",
        "device streaming; force required",
        "Unexpected apply-settings result type.",
    }
    missing = {
        place: text for text, place in texts.items()
        if text not in not_shown and not about_the_request.search(text) and not _is_known(text)
    }
    assert not missing, sorted(missing)
