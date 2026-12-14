from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import posixpath
import re
import shutil
import subprocess
import sys
import uuid
import zipfile
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote
from xml.etree import ElementTree as ET


MALE_VOICE = "en-US-AndrewNeural"
FEMALE_VOICE = "en-US-AvaNeural"

SIDE_VOICES = {"D": MALE_VOICE, "H": FEMALE_VOICE}     # letter in the heading -> voice
SIDE_NAMES = {"D": "male", "H": "female"}
DEFAULT_SIDE = "H"                                      # text before the first heading

SAMPLE_RATE = 24000


# ════════════════════════════════════════════════════════════════════════════
#  PROSODY (rate / pitch / volume tweaks for edge-tts)
# ════════════════════════════════════════════════════════════════════════════
@dataclass(frozen=True)
class Style:
    rate: int = 0
    pitch: int = 0
    volume: int = 0

    def __add__(self, o: "Style") -> "Style":
        return Style(self.rate + o.rate, self.pitch + o.pitch, self.volume + o.volume)

    def fmt(self) -> tuple[str, str, str]:
        r = max(-50, min(100, self.rate))
        p = max(-30, min(30, self.pitch))
        v = max(-60, min(60, self.volume))
        return f"{r:+d}%", f"{p:+d}Hz", f"{v:+d}%"


NARRATION_BASE = Style(rate=-2, pitch=-1, volume=0)
DIALOGUE_BASE = Style()
HEADING_STYLE = Style(rate=-8, pitch=-3, volume=0)

# Stress on an emphasised word: a bit slower, higher and louder.
EMPHASIS_STYLE = Style(rate=-10, pitch=8, volume=18)
EMPHASIS_GAP_MS = 40           # tiny gap around a stressed word
MAX_EMPHASIS_WORDS = 4         # longer italic passages (thoughts, letters, titles) are read normally

_QUIET = Style(-8, -3, -25)
_LOUD = Style(8, 4, 25)
_SAD = Style(-10, -4, -10)
_ANGRY = Style(6, -2, 14)
_HAPPY = Style(6, 4, 5)
VERB_STYLES: dict[str, Style] = {
    **{v: _QUIET for v in ("whispered", "murmured", "breathed", "muttered", "mumbled")},
    **{v: _LOUD for v in ("shouted", "yelled", "screamed", "shrieked", "roared", "bellowed",
                          "cried", "exclaimed", "barked", "cheered", "squealed", "yelped")},
    **{v: _SAD for v in ("sobbed", "wept", "whimpered", "sniffled", "sighed", "groaned", "moaned")},
    **{v: _ANGRY for v in ("snapped", "snarled", "growled", "hissed", "demanded", "sneered", "retorted")},
    **{v: _HAPPY for v in ("laughed", "giggled", "chuckled", "grinned", "teased")},
    "gasped": Style(5, 3, 5),
    "pleaded": Style(-3, 4, 0),
    "begged": Style(-3, 4, 0),
    "asked": Style(0, 1, 0),
    "wondered": Style(-4, 1, -8),
    "thought": Style(-4, 0, -12),
}

VERBS = ("said|asked|replied|answered|whispered|shouted|yelled|cried|exclaimed|muttered|murmured|"
         "snapped|demanded|called|added|continued|began|suggested|insisted|declared|sighed|laughed|"
         "growled|hissed|snarled|screamed|breathed|stammered|stuttered|remarked|observed|explained|"
         "warned|pleaded|begged|sobbed|retorted|interrupted|whimpered|grumbled|ordered|announced|"
         "offered|agreed|admitted|wondered|thought|roared|bellowed|giggled|chuckled|scoffed|sneered|"
         "complained|protested|barked|blurted|gasped|groaned|moaned|mumbled|cheered|teased|urged|"
         "promised|shrieked|squealed|yelped|whined|cooed|purred|concluded|resumed|panted|sniffled|"
         "wept|smiled|grinned|nodded|shrugged")
ADV = r"(?:\s+(?:out|on|back|up|again|then|also|just|finally|\w+ly))*"
AFTER_1 = re.compile(rf"^\s*[,.;:—-]?\s*(?:(?:he|she|they|we|you|it|I|[A-Z][a-z]+)\s+)?(?P<verb>{VERBS}){ADV}\b")
BEFORE_2 = re.compile(rf"(?P<verb>{VERBS}){ADV}(?:\s+\w+)?\s*[,:—-]?\s*$")
SENT_SPLIT = re.compile(r"(?<=[.!?])\s+")


def find_verb(before: str, after: str) -> str | None:
    """Look for a speech verb ('roared', 'whispered', ...) right around a quote."""
    m = AFTER_1.match(after[:60])
    if not m:
        tail = SENT_SPLIT.split(before.strip()[-140:])[-1] if before.strip() else ""
        m = BEFORE_2.search(tail)
    return m.group("verb").lower() if m else None


def is_shouted(sent: str) -> bool:
    letters = [c for c in sent if c.isalpha()]
    return len(letters) >= 3 and all(c.isupper() for c in letters)


def punct_style(sent: str) -> Style:
    t = sent.rstrip("\"”’) ")
    st = Style()
    if re.search(r"(\?!|!\?|!{2,}|\?{2,})$", t):
        st += Style(4, 3, 10)
    elif t.endswith("!"):
        st += Style(3, 2, 12)
    elif t.endswith("?"):
        st += Style(0, 2, 0)
    elif t.endswith(("...", "…")):
        st += Style(-8, -1, -5)
    if is_shouted(sent):
        st += Style(5, 3, 25)
    return st


# ════════════════════════════════════════════════════════════════════════════
#  Emphasis markers
#  Italic/bold/*word* are turned into two invisible control characters while
#  reading the book, and used later to stress those words.
# ════════════════════════════════════════════════════════════════════════════
EM_OPEN, EM_CLOSE = "\x01", "\x02"
_MARKS = re.compile(r"[\x01\x02]")
_MD_EMPH = re.compile(r"(?<![\w*_])([*_]{1,2})(?=[^\s*_])(.+?)(?<=[^\s*_])\1(?![\w*_])")

# Words in capitals that must stay capitals (read as letters). Everything else in
# CAPS is spoken as a normal word, otherwise the voice may spell it out ("N-O").
ACRONYMS = {"OK", "TV", "FBI", "CIA", "NSA", "USA", "UK", "EU", "UN", "DNA", "CEO", "AM", "PM", "ID",
            "DJ", "NYC", "LA", "BBC", "CNN", "IQ", "GPS", "PC", "AI", "ATM", "SUV", "MRI", "ER", "ICU",
            "CPR", "PR", "HR", "IT", "VIP", "RSVP", "ASAP", "NASA", "FAQ", "PS", "II", "III", "IV",
            "VI", "VII", "VIII", "IX", "XI", "XII"}
CAPS_WORD = re.compile(r"(?<![\w'’])[A-Z][A-Z'’]*[A-Z](?![\w'’])")


def strip_marks(s: str) -> str:
    return _MARKS.sub("", s)


def markdown_emphasis(line: str) -> str:
    """*word*, **word**, _word_ -> emphasis markers (a '* * *' scene break is left alone)."""
    return _MD_EMPH.sub(lambda m: f"{EM_OPEN}{m.group(2)}{EM_CLOSE}", line)


def mark_caps(sent: str) -> str:
    """A single SHOUTED word inside a normal sentence is emphasised."""
    return CAPS_WORD.sub(lambda m: m.group(0) if m.group(0) in ACRONYMS
                         else f"{EM_OPEN}{m.group(0)}{EM_CLOSE}", sent)


def speakable(s: str) -> str:
    """Text actually sent to the voice: no markers, CAPS words in lower case."""
    s = strip_marks(s)
    return CAPS_WORD.sub(lambda m: m.group(0) if m.group(0) in ACRONYMS else m.group(0).lower(), s)


def emphasis_pieces(sent: str, emph: bool) -> tuple[list[tuple[str, bool]], bool]:
    """Split a sentence into (text, emphasised) pieces. `emph` is the state carried
    over from the previous sentence (italics can span sentences)."""
    raw: list[list] = []
    buf: list[str] = []
    for ch in sent:
        if ch in (EM_OPEN, EM_CLOSE):
            new = ch == EM_OPEN
            if new != emph:
                if buf:
                    raw.append(["".join(buf), emph])
                    buf = []
                emph = new
            continue
        buf.append(ch)
    if buf:
        raw.append(["".join(buf), emph])

    out: list[list] = []
    prefix = ""
    for text, e in raw:
        if not re.search(r"\w", text):                 # bare punctuation/space: glue to a neighbour
            if out:
                out[-1][0] += text
            else:
                prefix += text
            continue
        if out and out[-1][1] == e:
            out[-1][0] += text
        else:
            out.append([prefix + text, e])
        prefix = ""
    pieces = [(t.strip(), e) for t, e in out if t.strip()]
    return pieces, emph


# ════════════════════════════════════════════════════════════════════════════
#  Text helpers: quotes, sentences
# ════════════════════════════════════════════════════════════════════════════
OPEN_Q, CLOSE_Q = "“«„", "”»"


@dataclass
class Seg:
    is_quote: bool
    s: int
    e: int


def split_segments(text: str) -> list[Seg]:
    segs: list[Seg] = []
    in_q, start = False, 0
    for i, ch in enumerate(text):
        if not in_q:
            if ch in OPEN_Q or ch == '"':
                if i > start:
                    segs.append(Seg(False, start, i))
                start, in_q = i + 1, True
        elif ch in CLOSE_Q or ch == '"':
            segs.append(Seg(True, start, i))
            start, in_q = i + 1, False
    if start < len(text):
        segs.append(Seg(in_q, start, len(text)))
    for sg in segs:
        if sg.is_quote and not re.search(r"\w", text[sg.s:sg.e]):
            sg.is_quote = False
    return segs


ABBREV = {"mr", "mrs", "ms", "dr", "prof", "sr", "jr", "st", "mt", "vs", "etc", "inc", "ltd", "co", "gen",
          "col", "capt", "lt", "sgt", "rev", "hon", "no", "fig", "vol", "e.g", "i.e"}
SENT_END = re.compile(r"[.!?…]+[\"'”’)\]\x01\x02]*\s+")


def sentence_spans(text: str) -> list[tuple[int, int]]:
    spans, start = [], 0
    for m in SENT_END.finditer(text):
        if m.group(0).startswith(".") and not m.group(0).startswith(".."):
            w = re.search(r"([A-Za-z]+)\.$", text[max(0, m.start() - 8): m.start() + 1])
            if w and w.group(1).lower() in ABBREV:
                continue
        nxt = strip_marks(text[m.end(): m.end() + 2])[:1]
        if nxt and nxt.islower():
            continue
        spans.append((start, m.end()))
        start = m.end()
    if start < len(text):
        spans.append((start, len(text)))
    out = []
    for a, b in spans:
        while a < b and text[a].isspace():
            a += 1
        while b > a and text[b - 1].isspace():
            b -= 1
        if b > a:
            out.append((a, b))
    return out


# ════════════════════════════════════════════════════════════════════════════
#  Reading the book (.epub / .docx / .txt)
# ════════════════════════════════════════════════════════════════════════════
def decode_text(data: bytes) -> str:
    for enc in ("utf-8", "utf-8-sig", "mac_roman", "cp1252"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


class _HTMLText(HTMLParser):
    """Turns an (X)HTML chapter file into plain text lines (italic/bold kept as markers)."""
    BLOCK = {"p", "div", "br", "h1", "h2", "h3", "h4", "h5", "h6", "li", "tr",
             "section", "blockquote", "pre"}
    EMPH = {"i", "em", "b", "strong"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head"):
            self.skip += 1
        elif self.skip:
            return
        elif tag == "hr":
            self.out.append("\n* * *\n")                 # scene break
        elif tag in self.BLOCK:
            self.out.append("\n")
        elif tag in self.EMPH:
            self.out.append(EM_OPEN)

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head"):
            self.skip = max(0, self.skip - 1)
        elif self.skip:
            return
        elif tag in self.BLOCK:
            self.out.append("\n")
        elif tag in self.EMPH:
            self.out.append(EM_CLOSE)

    def handle_data(self, data):
        if not self.skip:
            self.out.append(re.sub(r"\s+", " ", data))

    def lines(self) -> list[str]:
        return [ln.strip() for ln in "".join(self.out).split("\n")]


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def read_epub(data: bytes) -> list[str]:
    """Read an EPUB's text in reading (spine) order."""
    z = zipfile.ZipFile(io.BytesIO(data))
    container = ET.fromstring(z.read("META-INF/container.xml"))
    opf_path = next(e.get("full-path") for e in container.iter() if _local(e.tag) == "rootfile")
    opf = ET.fromstring(z.read(opf_path))
    base = posixpath.dirname(opf_path)
    manifest = {e.get("id"): e.get("href") for e in opf.iter() if _local(e.tag) == "item"}
    lines: list[str] = []
    for e in opf.iter():
        if _local(e.tag) != "itemref":
            continue
        href = manifest.get(e.get("idref"))
        if not href or not href.lower().endswith((".xhtml", ".html", ".htm", ".xml")):
            continue
        path = posixpath.normpath(posixpath.join(base, unquote(href)))
        try:
            raw = z.read(path)
        except KeyError:
            continue
        parser = _HTMLText()
        parser.feed(raw.decode("utf-8", errors="replace"))
        lines.extend(parser.lines())
        lines.append("")
    return lines


def docx_paragraph_text(p) -> str:
    """Paragraph text with italic/bold runs wrapped in emphasis markers."""
    runs = p.runs
    if not any((r.italic or r.bold) and r.text.strip() for r in runs):
        return p.text
    parts = []
    for r in runs:
        t = r.text
        parts.append(f"{EM_OPEN}{t}{EM_CLOSE}" if t.strip() and (r.italic or r.bold) else t)
    joined = "".join(parts)
    # runs can miss text inside hyperlinks; fall back to the plain text if anything got lost
    return joined if len(strip_marks(joined)) >= len(p.text) else p.text


def read_lines(path: Path) -> tuple[list[str], bool]:
    """Return (lines, line_mode). line_mode=True means every line is its own paragraph;
    False means paragraphs are separated by blank lines."""
    data = path.read_bytes()
    if data[:2] == b"PK":                                     # zip: .epub or .docx
        names = zipfile.ZipFile(io.BytesIO(data)).namelist()
        if "META-INF/container.xml" in names:                 # EPUB
            return [markdown_emphasis(ln) for ln in read_epub(data)], True
        import docx
        d = docx.Document(io.BytesIO(data))
        lines: list[str] = []
        for p in d.paragraphs:
            lines.extend(docx_paragraph_text(p).split("\n"))
        return [markdown_emphasis(ln) for ln in lines], True
    text = decode_text(data).replace("\r\n", "\n").replace("\r", "\n")
    lines = text.strip("\n").split("\n")
    nonblank = sum(1 for ln in lines if ln.strip())
    blank = len(lines) - nonblank
    return [markdown_emphasis(ln) for ln in lines], blank < 0.2 * max(1, nonblank)


# ════════════════════════════════════════════════════════════════════════════
#  Finding chapters
# ════════════════════════════════════════════════════════════════════════════
_UNITS = "one|two|three|four|five|six|seven|eight|nine"
_TEENS = "ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen"
_TENS = "twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety"
_NUMWORD = rf"(?:{_TEENS}|(?:{_TENS})(?:[- ](?:{_UNITS}))?|{_UNITS}|hundred)"
_ROMAN = r"(?=[ivxlcdm])m{0,3}(?:cm|cd|d?c{0,3})(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3})"

# "Chapter Notes", "Chapter Mix" etc. are NOT headings: only a real number
# (digits, roman numeral or number word) may follow "Chapter" / "Part".
HEADING_RE = re.compile(
    rf"^\s*(?P<label>(?:chapter|part)\s+(?:\d+|{_ROMAN}|{_NUMWORD})|prologue|epilogue|interlude)\b(?P<rest>.*)$",
    re.I,
)
# what may follow the chapter number:  D | H | - D | (D) | : H - Title
MARK_RE = re.compile(
    r"^[\s\-–—:.,(\[]*(?P<side>[DH])(?![A-Za-z0-9])[\s)\]]*(?:[\-–—:.]\s*(?P<title>.*))?$",
    re.I,
)
# label lines copied from fanfiction sites that should not be read aloud
SKIP_RE = re.compile(
    r"^(?:(?:chapter\s+)?(?:end\s+)?notes?\s*:?|see the end of the chapter for more notes\.?|"
    r"chapter text\s*:?|work text\s*:?)\s*$",
    re.I,
)


def parse_heading(line: str) -> tuple[str, str | None, str] | None:
    """-> (label, side 'D'/'H' or None, title) if the line is a chapter heading."""
    s = line.strip()
    if not s or len(s) > 90:
        return None
    m = HEADING_RE.match(s)
    if not m:
        return None
    label = re.sub(r"\s+", " ", m.group("label")).strip().title()
    rest = m.group("rest")
    mm = MARK_RE.match(rest)
    if mm:
        return label, mm.group("side").upper(), (mm.group("title") or "").strip()
    if not rest.strip():
        return label, None, ""
    if re.match(r"^\s*[\-–—:.]\s*\S", rest):                  # "Chapter 7: The Storm" (no letter)
        return label, None, re.sub(r"^\s*[\-–—:.]\s*", "", rest).strip()
    return None                                               # ordinary sentence that starts with "Chapter..."


@dataclass
class Para:
    kind: str            # "text" | "break"
    text: str = ""


@dataclass
class Chapter:
    number: int
    label: str
    title: str
    side: str            # "D" or "H"
    inherited: bool = False
    paras: list[Para] = field(default_factory=list)

    @property
    def heading_text(self) -> str:
        return f"{self.label}. {self.title}." if self.title else f"{self.label}."

    @property
    def chars(self) -> int:
        return sum(len(strip_marks(p.text)) for p in self.paras)


def parse_book(lines: list[str], line_mode: bool) -> list[Chapter]:
    chapters: list[Chapter] = []
    cur: Chapter | None = None
    buf: list[str] = []
    prev_side = DEFAULT_SIDE

    def ensure() -> Chapter:
        nonlocal cur
        if cur is None:
            cur = Chapter(1, "Beginning", "", DEFAULT_SIDE, inherited=True)
            chapters.append(cur)
        return cur

    def flush() -> None:
        nonlocal buf
        if not buf:
            return
        text = " ".join(buf).strip()
        buf = []
        if re.search(r"[^\W_]", text):
            ensure().paras.append(Para("text", text))
        elif text and cur is not None:
            cur.paras.append(Para("break"))

    for raw in lines:
        line = raw.strip()
        plain = strip_marks(line).strip()
        if not plain:                                         # empty, or only an empty <i></i>
            flush()
            continue
        if SKIP_RE.match(plain):
            flush()
            continue
        h = parse_heading(plain)
        if h:
            flush()
            label, side, title = h
            inherited = side is None
            side = side or prev_side
            prev_side = side
            cur = Chapter(len(chapters) + 1, label, title, side, inherited)
            chapters.append(cur)
            continue
        if line_mode:
            flush()
        buf.append(line)
    flush()

    for ch in chapters:                                       # tidy scene-break noise at the edges
        while ch.paras and ch.paras[0].kind == "break":
            ch.paras.pop(0)
        while ch.paras and ch.paras[-1].kind == "break":
            ch.paras.pop()
    kept = [c for c in chapters if c.paras]
    for i, c in enumerate(kept, 1):
        c.number = i
    return kept


# ════════════════════════════════════════════════════════════════════════════
#  Text -> speech units
# ════════════════════════════════════════════════════════════════════════════
@dataclass
class Unit:
    voice: str
    text: str
    style: Style
    pause_ms: int = 0
    joinable: bool = False


def paragraph_units(text: str, voice: str, rate_offset: int, flat: bool, emphasis: bool) -> list[Unit]:
    text = re.sub(r"\x02(\s*)\x01", r"\1", text)              # "<i>a</i> <i>b</i>" -> one span
    segs = split_segments(text) if not flat else [Seg(False, 0, len(text))]
    units: list[Unit] = []
    emph = False                                              # italic state, carried across sentences
    for i, sg in enumerate(segs):
        frag = text[sg.s:sg.e]
        if not re.search(r"\w", frag):
            continue
        last_seg = all(not re.search(r"\w", text[x.s:x.e]) for x in segs[i + 1:])
        if sg.is_quote:
            before = text[segs[i - 1].s:segs[i - 1].e] if i > 0 and not segs[i - 1].is_quote else ""
            after = text[segs[i + 1].s:segs[i + 1].e] if i + 1 < len(segs) and not segs[i + 1].is_quote else ""
            verb = find_verb(strip_marks(before), strip_marks(after))
            base = DIALOGUE_BASE + VERB_STYLES.get(verb or "", Style())
        else:
            base = NARRATION_BASE
        base = base + Style(rate_offset, 0, 0)
        spans = sentence_spans(frag)
        for si, (a, b) in enumerate(spans):
            sent = frag[a:b]
            plain = strip_marks(sent)
            st = base + (punct_style(plain) if sg.is_quote else Style())
            last_sentence = si == len(spans) - 1
            if not last_sentence:
                pause = 180
            elif last_seg:
                pause = 450            # end of paragraph
            else:
                pause = 130            # more of this paragraph follows
            joinable = not last_sentence

            if emphasis and not flat and not is_shouted(plain):
                sent = mark_caps(sent)
            pieces, emph = emphasis_pieces(sent, emph)
            emph_words = sum(len(re.findall(r"\w+", t)) for t, e in pieces if e)
            split = (emphasis and not flat and len(pieces) > 1
                     and 0 < emph_words <= MAX_EMPHASIS_WORDS)
            if not split:
                units.append(Unit(voice, speakable(plain), st, pause, joinable))
                continue
            for pi, (t, e) in enumerate(pieces):
                last_piece = pi == len(pieces) - 1
                units.append(Unit(voice, speakable(t), st + (EMPHASIS_STYLE if e else Style()),
                                  pause if last_piece else EMPHASIS_GAP_MS,
                                  joinable if last_piece else True))
    return units


def merge_units(units: list[Unit], max_chars: int = 900) -> list[Unit]:
    out: list[Unit] = []
    for u in units:
        p = out[-1] if out else None
        if (p and p.joinable and p.text and u.text and p.voice == u.voice and p.style == u.style
                and len(p.text) + len(u.text) < max_chars):
            p.text += " " + u.text
            p.pause_ms, p.joinable = u.pause_ms, u.joinable
        else:
            out.append(u)
    return out


def chapter_units(ch: Chapter, voice: str, rate_offset: int, flat: bool, emphasis: bool) -> list[Unit]:
    units: list[Unit] = []
    if ch.label != "Beginning":                      # text before the first heading has nothing to announce
        units.append(Unit(voice, ch.heading_text, HEADING_STYLE + Style(rate_offset, 0, 0), 900))
    for para in ch.paras:
        if para.kind == "break":
            units.append(Unit("", "", Style(), 1200))
        else:
            units.extend(paragraph_units(para.text, voice, rate_offset, flat, emphasis))
    return merge_units(units)


# ════════════════════════════════════════════════════════════════════════════
#  Audio synthesis / assembly (edge-tts + ffmpeg)
# ════════════════════════════════════════════════════════════════════════════
TRIM_FILTER = ("silenceremove=start_periods=1:start_silence=0.03:start_threshold=-50dB,areverse,"
               "silenceremove=start_periods=1:start_silence=0.06:start_threshold=-50dB,areverse")


def silence(ms: int) -> bytes:
    return b"\x00\x00" * int(SAMPLE_RATE * ms / 1000)


async def synth_to_file(unit: Unit, path: Path, retries: int = 5) -> None:
    import edge_tts

    rate, pitch, volume = unit.style.fmt()
    last: Exception | None = None
    for attempt in range(retries):
        tmp = path.with_name(f"{path.stem}.{uuid.uuid4().hex[:8]}.part")
        try:
            await edge_tts.Communicate(unit.text, unit.voice, rate=rate, pitch=pitch, volume=volume).save(str(tmp))
            if tmp.stat().st_size == 0:
                raise RuntimeError("empty audio")
            tmp.replace(path)
            return
        except Exception as exc:
            last = exc
            tmp.unlink(missing_ok=True)
            await asyncio.sleep(min(30, 2 ** attempt))
    raise RuntimeError(f"TTS failed for {unit.voice} {unit.text[:50]!r}: {last}")


def decode_trimmed(mp3: Path) -> bytes:
    cmd = ["ffmpeg", "-v", "error", "-i", str(mp3), "-af", TRIM_FILTER,
           "-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", "1", "pipe:1"]
    r = subprocess.run(cmd, capture_output=True)
    if r.returncode != 0:
        raise RuntimeError(f"ffmpeg decode failed: {r.stderr.decode(errors='ignore')[:300]}")
    return r.stdout


async def unit_pcm(unit: Unit, cache: Path, sem: asyncio.Semaphore) -> bytes:
    key = hashlib.sha1(f"{unit.voice}|{unit.style.fmt()}|{unit.text}".encode()).hexdigest()
    mp3 = cache / f"{key}.mp3"
    if not (mp3.exists() and mp3.stat().st_size > 0):
        async with sem:
            await synth_to_file(unit, mp3)
    return await asyncio.to_thread(decode_trimmed, mp3)


class Mp3Writer:
    def __init__(self, path: Path, bitrate: str, meta: dict[str, str]) -> None:
        self.final = path
        self.tmp = path.with_name(path.name + ".part")
        cmd = ["ffmpeg", "-y", "-v", "error", "-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", "1", "-i", "pipe:0",
               "-c:a", "libmp3lame", "-b:a", bitrate, "-id3v2_version", "3"]
        for k, v in meta.items():
            cmd += ["-metadata", f"{k}={v}"]
        cmd += ["-f", "mp3", str(self.tmp)]
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)

    def write(self, pcm: bytes) -> None:
        self.proc.stdin.write(pcm)  # type: ignore[union-attr]

    def close(self, ok: bool = True) -> None:
        try:
            self.proc.stdin.close()  # type: ignore[union-attr]
        except Exception:
            pass
        self.proc.wait()
        if ok and self.proc.returncode == 0:
            self.tmp.replace(self.final)
        else:
            self.tmp.unlink(missing_ok=True)


async def render_chapter(units: list[Unit], out_path: Path, cache: Path, sem: asyncio.Semaphore,
                         bitrate: str, meta: dict[str, str]) -> None:
    tasks = [asyncio.create_task(unit_pcm(u, cache, sem)) if u.text else None for u in units]
    writer = Mp3Writer(out_path, bitrate, meta)
    ok = False
    try:
        for i, (u, t) in enumerate(zip(units, tasks), 1):
            if t is not None:
                writer.write(await t)
            writer.write(silence(u.pause_ms))
            if i % 25 == 0 or i == len(units):
                print(f"\r    {i}/{len(units)} clips", end="", flush=True)
        ok = True
    finally:
        for t in tasks:
            if t and not t.done():
                t.cancel()
        writer.close(ok)
    print()


def probe_duration(p: Path) -> float:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                        "-of", "default=nk=1:nw=1", str(p)], capture_output=True, text=True)
    return float(r.stdout.strip() or 0)


def make_m4b(files: list[tuple[str, Path]], out: Path, title: str, author: str, bitrate: str) -> None:
    def esc(s: str) -> str:
        return re.sub(r"([=;#\\\n])", r"\\\1", s)

    meta = [";FFMETADATA1", f"title={esc(title)}", f"artist={esc(author)}", "genre=Audiobook"]
    t = 0.0
    for name, p in files:
        d = probe_duration(p)
        meta += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={int(t * 1000)}", f"END={int((t + d) * 1000)}",
                 f"title={esc(name)}"]
        t += d
    meta_f, list_f = out.with_suffix(".ffmeta"), out.with_suffix(".txt")
    meta_f.write_text("\n".join(meta), encoding="utf-8")
    list_f.write_text("\n".join("file '{}'".format(str(p.resolve()).replace("'", "'\\''")) for _, p in files),
                      encoding="utf-8")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(list_f),
                    "-i", str(meta_f), "-map", "0:a", "-map_metadata", "1", "-c:a", "aac", "-b:a", bitrate,
                    "-movflags", "+faststart", str(out)], check=True)
    meta_f.unlink(missing_ok=True)
    list_f.unlink(missing_ok=True)


# ════════════════════════════════════════════════════════════════════════════
#  CLI
# ════════════════════════════════════════════════════════════════════════════
def parse_ranges(spec: str | None, maxn: int) -> set[int]:
    if not spec:
        return set(range(1, maxn + 1))
    out: set[int] = set()
    for part in spec.split(","):
        part = part.strip()
        if "-" in part:
            a, b = part.split("-", 1)
            out.update(range(int(a or 1), int(b or maxn) + 1))
        elif part:
            out.add(int(part))
    return out


def parse_rate(s: str) -> int:
    m = re.fullmatch(r"\s*([+-]?\d+)\s*%?\s*", s)
    if not m:
        sys.exit(f"Bad --rate {s!r}; use e.g. +10% or -5%")
    return int(m.group(1))


def safe_name(s: str, limit: int = 60) -> str:
    return re.sub(r"\s+", " ", re.sub(r'[\\/:*?"<>|]+', "", s)).strip()[:limit] or "untitled"


def ask_for_book() -> Path:
    while True:
        try:
            raw = input("Path to the book (.epub/.txt/.docx) - drag the file here and press Enter "
                        "(q to quit): ").strip()
        except (EOFError, KeyboardInterrupt):
            sys.exit("\nCancelled.")
        if not raw:
            continue
        if raw.lower() in {"q", "quit", "exit"}:
            sys.exit("Cancelled.")
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "'\"":
            raw = raw[1:-1]
        raw = re.sub(r"\\([ ()'&])", r"\1", raw)
        p = Path(raw).expanduser()
        if p.is_file():
            return p
        print(f"  Not found: {p}\n  Try again.")


def print_chapters(chapters: list[Chapter], voices: dict[str, str]) -> None:
    print(f"\n{'#':>3}  {'HEADING':<28} {'VOICE':<7} {'CHARS':>8}")
    for c in chapters:
        name = f"{c.label}{' - ' + c.title if c.title else ''}"[:28]
        note = "  (no letter - kept previous voice)" if c.inherited and c.label != "Beginning" else ""
        if c.label == "Beginning":
            note = f"  (text before the first heading - default {SIDE_NAMES[c.side]})"
        print(f"{c.number:>3}  {name:<28} {SIDE_NAMES[c.side] + ' ' + c.side:<7} {c.chars:>8}{note}")
    males = sum(1 for c in chapters if c.side == "D")
    print(f"\n{len(chapters)} chapters: {males} male ({voices['D']}), "
          f"{len(chapters) - males} female ({voices['H']})")


def main() -> None:
    ap = argparse.ArgumentParser(description="Book -> audiobook; each chapter heading says which of 2 voices reads it.")
    ap.add_argument("book", nargs="?", help="book file (.epub/.txt/.docx); asked for if omitted")
    ap.add_argument("-o", "--output", help="output folder (default: <file name>_audiobook)")
    ap.add_argument("--title", default=None, help="book title for MP3 tags (default: file name)")
    ap.add_argument("--author", default="Unknown", help="author name for MP3/M4B tags")
    ap.add_argument("--rate", default="+0%", help="global speed offset, e.g. +10%% or -5%%")
    ap.add_argument("--bitrate", default="64k")
    ap.add_argument("--concurrency", type=int, default=5, help="parallel TTS requests (default 5)")
    ap.add_argument("--chapters", help="chapters to render, e.g. 1-3,7")
    ap.add_argument("--m4b", action="store_true", help="also build a single .m4b with chapter markers")
    ap.add_argument("--swap", action="store_true", help="swap the voices: D = female, H = male")
    ap.add_argument("--flat", action="store_true", help="no special delivery for dialogue (read everything evenly)")
    ap.add_argument("--no-emphasis", action="store_true",
                    help="don't stress italic/bold/*marked*/CAPS words (smoothest, flattest reading)")
    ap.add_argument("--overwrite", action="store_true", help="re-render chapters whose MP3 already exists")
    ap.add_argument("--dry-run", action="store_true", help="only show the chapters and their voices")
    args = ap.parse_args()

    voices = dict(SIDE_VOICES)
    if args.swap:
        voices = {"D": SIDE_VOICES["H"], "H": SIDE_VOICES["D"]}

    if not args.dry_run:
        if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
            sys.exit("ffmpeg/ffprobe not found on PATH - install ffmpeg first.")
        try:
            import edge_tts  # noqa: F401
        except ImportError:
            sys.exit("Missing package: pip install edge-tts")

    src = Path(args.book).expanduser() if args.book else ask_for_book()
    if not src.is_file():
        sys.exit(f"File not found: {src}")

    lines, line_mode = read_lines(src)
    chapters = parse_book(lines, line_mode)
    if not chapters:
        sys.exit("No text found in the book.")
    if len(chapters) == 1 and chapters[0].label == "Beginning":
        print("! No chapter headings like 'Chapter 1 D' / 'Chapter 2 H' were found - "
              f"the whole book will be read in the {SIDE_NAMES[DEFAULT_SIDE]} voice.")
    print_chapters(chapters, voices)
    if args.dry_run:
        return

    out_dir = Path(args.output or f"{src.stem}_audiobook")
    out_dir.mkdir(parents=True, exist_ok=True)
    cache = out_dir / ".cache"
    cache.mkdir(exist_ok=True)
    title = args.title or src.stem
    rate_offset = parse_rate(args.rate)
    wanted = parse_ranges(args.chapters, len(chapters))
    emphasis = not args.no_emphasis

    async def run() -> list[tuple[str, Path]]:
        sem = asyncio.Semaphore(max(1, args.concurrency))
        produced: list[tuple[str, Path]] = []
        for ch in chapters:
            if ch.number not in wanted:
                continue
            name = ch.label + (f" {ch.title}" if ch.title else "")
            path = out_dir / f"{ch.number:03d} - {safe_name(name)} {ch.side}.mp3"
            if path.exists() and not args.overwrite:
                print(f"[{ch.number}/{len(chapters)}] {name} ({SIDE_NAMES[ch.side]})  (exists, skipped)")
            else:
                print(f"[{ch.number}/{len(chapters)}] {name} ({SIDE_NAMES[ch.side]})")
                units = chapter_units(ch, voices[ch.side], rate_offset, args.flat, emphasis)
                meta = {"album": title, "artist": args.author, "genre": "Audiobook",
                        "title": name, "track": str(ch.number)}
                await render_chapter(units, path, cache, sem, args.bitrate, meta)
            produced.append((name, path))
        return produced

    try:
        files = asyncio.run(run())
    except KeyboardInterrupt:
        sys.exit("\nInterrupted - re-run the same command to resume (finished clips are cached).")

    if args.m4b and files:
        m4b = out_dir / f"{safe_name(title, 100)}.m4b"
        print(f"Building {m4b.name} ...")
        make_m4b(files, m4b, title, args.author, args.bitrate)
    print(f"\nDone -> {out_dir.resolve()}")


if __name__ == "__main__":
    main()
