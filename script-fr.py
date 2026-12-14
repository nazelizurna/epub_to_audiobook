import re

import chapter_voice_audiobook as base

# ── Voices ──────────────────────────────────────────────────────────────────
MALE_VOICE = "fr-FR-HenriNeural"
FEMALE_VOICE = "fr-FR-VivienneMultilingualNeural"
base.SIDE_VOICES = {"D": MALE_VOICE, "H": FEMALE_VOICE}

# ── Headings ────────────────────────────────────────────────────────────────
_ATOM = ("dix|onze|douze|treize|quatorze|quinze|seize|vingt|trente|quarante|cinquante|soixante|"
         "quatre|cinq|six|sept|huit|neuf|une?|deux|trois|cent")
_NUM = rf"(?:\d+|{base._ROMAN}|premier|(?:{_ATOM})(?:[- ](?:et[- ])?(?:{_ATOM}))*s?)"
_ORD = r"(?:premi[eè]re|derni[eè]re|seconde|\w+i[eè]me)"
base.HEADING_RE = re.compile(
    rf"^\s*(?P<label>(?:chapitre|partie)\s+{_NUM}(?<!\s)|{_ORD}\s+partie|prologue|[ée]pilogue|"
    rf"interlude|avant-propos)\b(?P<rest>.*)$", re.I)

base.SKIP_RE = re.compile(
    r"^(?:(?:notes?(?: de (?:l['’]auteure?|fin(?: de chapitre)?))?)\s*:?|texte du chapitre\s*:?)\s*$",
    re.I)

# ── Speech verbs ────────────────────────────────────────────────────────────
def _er(*infinitives):
    forms = []
    for inf in infinitives:
        stem = inf[:-2]
        soft = stem + "e" if stem.endswith("g") else stem[:-1] + "ç" if stem.endswith("c") else stem
        forms += [stem + e for e in ("e", "ent", "é", "ée", "èrent")]
        forms += [soft + e for e in ("a", "ait", "ai", "aient")]
    return forms


S = base.Style
_GROUPS = [
    (S(-8, -3, -25), _er("murmurer", "chuchoter", "souffler", "marmonner", "susurrer")),
    (S(8, 4, 25), _er("crier", "hurler", "écrier", "exclamer", "vociférer", "beugler")
     + ["rugit", "rugissait"]),
    (S(-10, -4, -10), _er("sangloter", "pleurer", "soupirer") + ["gémit", "gémissait"]),
    (S(6, -2, 14), _er("grogner", "gronder", "siffler", "exiger", "rétorquer", "fulminer", "cracher")),
    (S(6, 4, 5), _er("plaisanter", "glousser", "taquiner", "pouffer")
     + ["rit", "riait", "sourit", "souriait"]),
    (S(-3, 4, 0), _er("supplier", "implorer")),
    (S(0, 1, 0), _er("demander", "interroger", "questionner")),
    (S(-4, 0, -12), _er("penser", "songer")),
    (S(), _er("ajouter", "continuer", "lancer", "expliquer", "déclarer", "affirmer", "répliquer",
              "balbutier", "bégayer", "annoncer", "avouer", "protester", "insister", "proposer",
              "ordonner", "assurer", "préciser", "commencer")
     + ["dit", "disait", "répondit", "répond", "répondait", "reprit", "reprend", "fit"]),
]
base.VERB_STYLES = {verb: style for style, verbs in _GROUPS for verb in verbs}

_V = "|".join(sorted(map(re.escape, base.VERB_STYLES), key=len, reverse=True))
_CLITIC = r"(?:(?:me|te|se|lui|nous|vous|leur)\s+|[mtsl]['’])*"
_PRON = r"(?:il|elle|ils|elles|on|je|tu|nous|vous)"
_AFTER = re.compile(
    rf"^\s*[,.;:—–-]?\s*(?:(?:{_PRON}|[A-ZÉÈ][\w-]+)\s+)?{_CLITIC}(?P<verb>{_V})\b", re.I)
_BEFORE = re.compile(rf"\b(?P<verb>{_V})\b[^.!?…:]{{0,40}}:\s*$", re.I)


def find_verb(before, after):
    m = _AFTER.match(after[:80]) or _BEFORE.search(before[-100:])
    return m.group("verb").lower() if m else None


base.find_verb = find_verb

# ── Dialogue with dashes:  — Tu viens ? demanda-t-il. Je t'attends. ─────────
_DASH = re.compile(r"^[\x01\x02\s]*[—–―-]\s+")
# an "incise" (dit-il, murmura Paul, répondit la femme) is read as narration
_INCISE = re.compile(
    rf"(?<=[,?!.…])\s*(?<![\w-]){_CLITIC}(?i:{_V})"
    rf"(?:(?:-t)?-{_PRON}\b|\s+(?:[A-ZÉÈ][\w-]+|(?:le|la|un|une|son|sa)\s+\w+|l['’]\w+))")
_INCISE_END = re.compile(r"[.!?…]+|,(?=\s)|\s[—–]")
_quote_segments = base.split_segments


def _split_incises(text, seg):
    out, pos = [], seg.s
    while True:
        m = _INCISE.search(text, pos, seg.e)
        if not m:
            break
        end = _INCISE_END.search(text, m.end(), seg.e)
        stop = end.end() if end else seg.e
        out += [base.Seg(True, pos, m.start()), base.Seg(False, m.start(), stop)]
        pos = stop
    out.append(base.Seg(True, pos, seg.e))
    return [x for x in out if re.search(r"\w", text[x.s:x.e])]


def split_segments(text):
    dash = _DASH.match(text)
    segs = [base.Seg(True, dash.end(), len(text))] if dash else _quote_segments(text)
    out = []
    for sg in segs:
        out += _split_incises(text, sg) if sg.is_quote else [sg]
    return out


base.split_segments = split_segments

# ── Capitals, abbreviations, French spacing, encodings ──────────────────────
_UP = "A-ZÀÂÄÇÉÈÊËÎÏÔÖÙÛÜŸŒÆ"
base.CAPS_WORD = re.compile(rf"(?<![\w])[{_UP}][{_UP}'’]*[{_UP}](?![\w'’])")
base.ACRONYMS = {"OK", "TV", "SNCF", "RER", "TGV", "ONU", "UE", "USA", "ADN", "PDG", "BD", "VIP",
                 "SMS", "GPS", "FBI", "CIA", "II", "III", "IV", "VI", "VII", "VIII", "IX", "XI", "XII"}
base.ABBREV = {"m", "mm", "mme", "mmes", "mlle", "dr", "pr", "st", "ste", "etc", "cf", "av", "bd",
               "no", "vol", "p", "env"}


def decode_text(data):
    for enc in ("utf-8-sig", "cp1252", "mac_roman"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


base.decode_text = decode_text
_read_lines = base.read_lines


def read_lines(path):
    lines, line_mode = _read_lines(path)
    # French puts non-breaking spaces before ? ! : ; and inside « »
    return [ln.replace("\u00a0", " ").replace("\u202f", " ") for ln in lines], line_mode


base.read_lines = read_lines

if __name__ == "__main__":
    base.main()
