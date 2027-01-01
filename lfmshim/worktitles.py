"""What the title of a classical composition says about it.

MusicBrainz leaves many fields of a work empty that its title spells out, in
whatever language the composer's editors chose:

    Nocturne no. 4 in F major, op. 15 no. 1: Andante cantabile
    6 Klavierstücke, op. 118: Nr. 4. Intermezzo in f-Moll. Allegretto
    Symphony no. 41 in C major, K. 551 "Jupiter"

Everything here only reads what is written. What is not there stays empty.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import re
import unicodedata

_HYPHENS = re.compile("[‐‑‒−]")
_SPACES = re.compile(r"\s+")


def tidy(text: str | None) -> str:
    """Plain hyphens and spaces; accidentals as words ("B♭" -> "B-flat")."""
    text = _HYPHENS.sub("-", unicodedata.normalize("NFC", text or ""))
    text = text.replace("♭", "-flat").replace("♯", "-sharp").replace("--", "-")
    return _SPACES.sub(" ", text).strip()


# ---- keys -------------------------------------------------------------------
_MODES = {"major": "major", "dur": "major", "dúr": "major", "majeur": "major", "maggiore": "major", "mayor": "major",
          "мажор": "major", "duur": "major",
          "minor": "minor", "moll": "minor", "mineur": "minor", "minore": "minor", "menor": "minor", "минор": "minor"}
_GERMAN = {"ces": "C-flat", "c": "C", "cis": "C-sharp", "des": "D-flat", "d": "D", "dis": "D-sharp", "es": "E-flat",
           "e": "E", "eis": "E-sharp", "fes": "F-flat", "f": "F", "fis": "F-sharp", "ges": "G-flat", "g": "G",
           "gis": "G-sharp", "as": "A-flat", "a": "A", "ais": "A-sharp", "b": "B-flat", "h": "B"}
_SOLFEGE = {"ut": "C", "do": "C", "ré": "D", "re": "D", "mi": "E", "fa": "F", "sol": "G", "la": "A", "si": "B",
            "до": "C", "ре": "D", "ми": "E", "фа": "F", "соль": "G", "ля": "A", "си": "B"}
_ACCIDENTALS = {"flat": "flat", "sharp": "sharp", "bémol": "flat", "dièse": "sharp", "bemolle": "flat",
                "diesis": "sharp", "bemol": "flat", "sostenido": "sharp", "бемоль": "flat", "диез": "sharp"}
_ENGLISH_KEY = re.compile(r"\b([A-G])(?:[- ]?(flat|sharp)|([b#]))?[- ](major|minor)\b", re.IGNORECASE)
_GERMAN_KEY = re.compile(r"\b(" + "|".join(sorted(_GERMAN, key=len, reverse=True)) + r")[- ]?(dur|moll|dúr|duur)\b",
                         re.IGNORECASE)
_SOLFEGE_KEY = re.compile(
    r"\b(" + "|".join(sorted(_SOLFEGE, key=len, reverse=True)) + r")(?:[- ]("
    + "|".join(a for a in _ACCIDENTALS if a not in ("flat", "sharp")) + r"))?[- ]"
    r"(majeur|mineur|maggiore|minore|mayor|menor|мажор|минор)\b", re.IGNORECASE)


def _english_key(m: re.Match[str]) -> str:
    accidental = (m.group(2) or {"b": "flat", "#": "sharp"}.get(m.group(3) or "", "")).lower()
    return f"{m.group(1).upper()}{'-' + accidental if accidental else ''} {m.group(4).lower()}"


# A case-insensitive pattern also matches letters that lower() turns into something else ("ſol", "FİS").
def _german_key(m: re.Match[str]) -> str:
    if m.group(1).lower() not in _GERMAN:
        return ""
    return f"{_GERMAN[m.group(1).lower()]} {_MODES[m.group(2).lower()]}"


def _solfege_key(m: re.Match[str]) -> str:
    if m.group(1).lower() not in _SOLFEGE or (m.group(2) or "bemol").lower() not in _ACCIDENTALS \
            or m.group(3).lower() not in _MODES:
        return ""
    accidental = _ACCIDENTALS[m.group(2).lower()] if m.group(2) else ""
    return f"{_SOLFEGE[m.group(1).lower()]}{'-' + accidental if accidental else ''} {_MODES[m.group(3).lower()]}"


_KEYS = ((_ENGLISH_KEY, _english_key), (_GERMAN_KEY, _german_key), (_SOLFEGE_KEY, _solfege_key))


def _first_key(text: str) -> tuple[str, int]:
    """(key, where it starts) of the first key named in the text, or ("", -1)."""
    found = [(m.start(), key) for pattern, write in _KEYS if (m := pattern.search(text)) and (key := write(m))]
    return (lambda f: (f[1], f[0]))(min(found)) if found else ("", -1)


def without_key(text: str) -> str:
    for pattern, _ in _KEYS:
        text = pattern.sub(" ", text)
    return text


def key_of(text: str) -> str:
    """The first key a text names, as MusicBrainz writes it ("C-sharp minor"), or ""."""
    return _first_key(tidy(text))[0]


# ---- opus and catalogue numbers ---------------------------------------------
_NO = r"(?:nos?|nrs?|n[°º]|№|num|número|numéro|#)"
_OPUS = re.compile(
    r"\b(?:op(?:us|p)?|соч)\b\.?\s*(?:(posth(?:umous|ume)?)\b\.?\s*)?(\d+[a-z]?\b)?"
    r"(?:\s?/\s?(\d+[a-z]?)\b|[\s,]*" + _NO + r"\.?\s*(\d+[a-z]?)\b)?", re.IGNORECASE)
# Catalogue abbreviations. The single letters are common words or note names
# elsewhere, so those count only after a comma, slash or bracket.
_CATALOGUES = ("BuxWV|BWV|HWV|SWV|TWV|LWV|GWV|FWV|MWV|RWV|TrV|BeRI|KWV|KV|WoO|WAB|Hob|Hess|Wq|FP|JW|TH|ČW|Sz|BB|BV|BC|RV|"
               "CNW|FS|MH|KK|CD|BI|WN|JB|IJH|CT|Kk|RO|AV|IV|VB|EG|QV|GP|WD|WV")
_CATALOGUE = re.compile(
    r"(?:(?<![\w.])(" + _CATALOGUES + r")|(?:(?<=[,(/] )|(?<=[,(/]))([A-Z])|(?<![\w.,])([KDS])(?=\.? ?\d{2}))\b\.?\s?"
    r"((?:Anh\.?\s?)?(?:[IVXL]+[a-d]?[:/ ]\s?)?(?:[A-Z]\s?)?\d+[a-z]?\b(?:[:.,/][A-Z]?\d+[a-z]?\b)*(?:[-–]\d{2,}[a-z]?\b)?"
    r"(?:\s?/\s?(?:(?:K[V\d]?|Anh)\.? ?)+\d+[a-z]?\b|\s/\s\d+[a-z]?\b)*|deest\b)")
_MAIN_PREFIX = {"KV": "K"}
_CODE_RANGE = re.compile(r"(\d+)([a-z]?)[-–](\d+)([a-z]?)")


def _range_or_movement(number: str, after: str) -> str:
    """"1046-1051" and "1046-51" are ranges; the "-10" of "988-10. Fughetta" is a movement's number."""
    def write(m: re.Match[str]) -> str:
        first, last = m.group(1), m.group(3)
        ranges = int(last) > int(first[-len(last):]) and not (len(last) < len(first) and re.match(r"\.\s+[^\W\d_]", after))
        return f"{first}{m.group(2)}–{last}{m.group(4)}" if ranges else first + m.group(2)
    return _CODE_RANGE.sub(write, number)


@dataclass(frozen=True, slots=True)
class Code:
    """A catalogue number: ("K", "467"), ("BWV", "988"), ("BWV", "1046–1051")."""

    prefix: str
    number: str

    def __str__(self) -> str:
        return f"{self.prefix}{'.' if len(self.prefix) == 1 or self.prefix in ('Hob', 'Sz') else ''} {self.number}"


# ---- genres and instruments -------------------------------------------------
# Spellings of each word, as patterns for a whole lower-case word.
_FORMS = {
    "sinfonia": "sinfonia|sinfonias",  # Bach's three-part inventions, Vivaldi's for strings
    "symphony": "symphon(?:y|ie|ies|ien)|sinfonien?|sinfonía|симфони[яи]|szimfónia|symfoni[ae]?",
    "concerto": "concerto?s?|concerti|konzerte?|концерт|koncert",
    "sonata": "sonat[ae]s?|sonaten|соната|szonáta",
    "sonatina": "sonatin[ae]s?|sonatinen",
    "duo": "duos?|duets?|duette?",
    "trio": "trios?|трио",
    "quartet": "quartett?[eios]?|quatuors?|квартет",
    "quintet": "quintett?[eios]?|квинтет",
    "sextet": "sextett?[eos]?|sextuor|sestetto|секстет",
    "septet": "septett?[eos]?|septuor|settimino",
    "octet": "octett?[eos]?|oktett[eo]?|octuor|ottetto",
    "nonet": "nonett?[eos]?|nonetto",
    "nocturne": "nocturnes?|notturn[oi]|ноктюрн|nokturn",
    "prelude": "preludes?|préludes?|präludi(?:um|en)|praeludium|preludi[oi]?|прелюдия",
    "étude": "[eé]tudes?|etüden?|stud(?:y|ies)|этюд",
    "mazurka": "mazurk[ai]s?|mazurken|mazurek",
    "polonaise": "polona[iï]ses?|polonez|polonäsen?|polacca",
    "waltz": "walt(?:z|zes)|walzer|valses?|valse|вальс",
    "ballade": "ballad[ae]s?|balladen",
    "scherzo": "scherz[oi]s?",
    "impromptu": "impromptus?",
    "intermezzo": "intermezz[oi]s?",
    "rhapsody": "rhapsod(?:y|ies|ie|ien)|rapsodi[ae]s?",
    "fantasia": "fantasi(?:a|as|e|en|es)|phantasien?|fantas(?:y|ies)|fantaisies?|phantasy",
    "rondo": "rondos?|rondeaux?|rondò",
    "toccata": "toccat[ae]s?|toccaten",
    "invention": "inventions?|inventionen|inventio",
    "fugue": "fug(?:a|e|ue|ues|en)",
    "suite": "suites?|suiten|сюита",
    "partita": "partit[ae]s?|partiten",
    "overture": "ouvertüren?|ouvertures?|overtures?|увертюра",
    "serenade": "serenad(?:e|en|es)|sérénades?|serenata|серенада",
    "divertimento": "divertiment[oi]s?|divertissements?",
    "cassation": "cassations?|kassation",
    "variations": "variation(?:s|en)?|variazioni",
    "bagatelle": "bagatell(?:e|en|es)",
    "barcarolle": "barcaroll?es?",
    "berceuse": "berceuses?",
    "romance": "roman[cz](?:e|es|en)|romanz[ae]|романс",
    "capriccio": "capricci[oi]|caprices?",
    "arabesque": "arabesques?|arabesken?",
    "humoresque": "humoresques?|humoresken?",
    "novelette": "novelett?en?|novelettes?",
    "moment musical": "",
    "mass": "mass|masses|messe|messa|missa",
    "requiem": "requiem",
    "motet": "motets?|motette[n]?|mottetto",
    "cantata": "cantat[ae]s?|kantaten?|кантата",
    "oratorio": "oratori(?:o|um|en)",
    "opera": "opéra|oper|опера",
    "magnificat": "magnificat",
    "march": "march(?:e|es)?|märsche|marsch|marcia",
    "minuet": "minuets?|menuette?|menuets?|minuetto",
    "gigue": "gigues?|giguen",
    "ländler": "ländler",
    "écossaise": "[eé]cossaisen?|écossaises",
    "song": "songs?|lied|lieder|mélodies?",
    "aria": "arias?|arien|arie",
    "canon": "canons?|kanons?|canone",
}
_INSTRUMENTS = {
    "piano": "pianos?|klavier|klaviere|pianoforte|фортепиано|фортепьяно|zongorára|zongora|piánsky",
    "keyboard": "keyboards?|clavier",
    "harpsichord": "harpsichords?|cembalo|cembali|clavecins?",
    "organ": "organ|orgel|orgue|organo",
    "violin": "violins?|violin[eo]|violon|geigen?|violini|скрипки|hegedű",
    "viola": "violas?|viole|bratschen?",
    "cello": "cello|celli|cellos|violoncell[oi]s?|violoncelles?|виолончели",
    "double bass": "contrabass(?:es)?|kontrabass|contrebasse",
    "basset horn": "bassetthorns?",
    "english horn": "englischhorn",
    "viola da gamba": "gamba",
    "saxophone": "saxophone",
    "bass clarinet": "bassklarinette",
    "flute": "flutes?|flöten?|flûtes?|flaut[oi]",
    "recorder": "recorders?|blockflöten?",
    "oboe": "oboes?|oboen|hautbois|obo[ei]",
    "clarinet": "clarinets?|klarinetten?|clarinettes?|clarinett[oi]",
    "bassoon": "bassoons?|fagotte?|bassons?|fagott[oi]",
    "horn": "horns?|hörner|cors?|corn[oi]",
    "trumpet": "trumpets?|trompeten?|trompettes?|tromb[ae]",
    "trombone": "trombones?|posaunen?",
    "harp": "harps?|harfen?|harpe|arpa",
    "guitar": "guitars?|gitarren?|guitares?|chitarra",
    "mandolin": "mandolins?|mandolin[eo]",
    "strings": "strings?|streicher|cordes|archi|streich",
    "winds": "winds?|bläser",
    "brass": "brass",
    "orchestra": "orchest(?:ra|er|re)|orkest|оркестра|orkestra",
    "choir": "choirs?|chorus|chor|chœur|coro",
    "voice": "voices?|stimmen?|singstimmen?|voix|gesang|voce",
    "soprano": "sopranos?|sopran",
    "tenor": "tenors?",
    "baritone": "baritones?|bariton",
    "mezzo-soprano": "mezzo-sopranos?|mezzosopran",
    "alto": "altos?|alt|contraltos?",
    "bass": "bass|bassus|basso|basse",
}
_FILLERS = re.compile(
    r"(?:for|für|fur|pour|per|für|para|для|and|und|et|ed?|и|y|with|mit|avec|a|à|the|der|die|das|le|la|solo|unaccompanied|ensemble|"
    r"in|en|es|\d+|two|three|four|zwei|deux|continuo|basso|four-hands|hands?|händen)", re.IGNORECASE)
_PHRASES = ((re.compile(r"double bass(?:es)?", re.IGNORECASE), "contrabass"),
            (re.compile(r"basset horns?", re.IGNORECASE), "bassetthorn"),
            (re.compile(r"french horn", re.IGNORECASE), "horn"),
            (re.compile(r"viol(?:as?|e[ns]?) da gamba", re.IGNORECASE), "gamba"),
            (re.compile(r"english horns?|cors? anglais|englischhorn|corno inglese", re.IGNORECASE), "englischhorn"),
            (re.compile(r"(?:(?:soprano|alto|tenor|baritone|bass)[- ])?saxophones?", re.IGNORECASE), "saxophone"),
            (re.compile(r"bass clarinets?|bassklarinette", re.IGNORECASE), "bassklarinette"),
            # Only an accompaniment: a sonata for flute and continuo is a flute sonata.
            (re.compile(r"(?:\b(?:and|und|et|ed?|with|mit)\s+|[,&]\s*)?\b(?:(?:basso|bass|basse)[- ])?(?:continuo|continue)\b",
                        re.IGNORECASE), " "))
_VOLUME = re.compile(r"\b(?:livre|book|buch|heft|volume|vol\.|band|teil|part)\s+(?:[IVX]+|\d+)\b", re.IGNORECASE)
_WORD = re.compile(r"[^\W\d_]+(?:-[^\W\d_]+)*|\d+", re.UNICODE)
_COMPOUND_INSTRUMENTS = {"klavier": "piano", "streich": "strings", "violin": "violin", "violoncello": "cello",
                         "cello": "cello", "viola": "viola", "bratschen": "viola", "horn": "horn", "flöten": "flute",
                         "oboen": "oboe", "klarinetten": "clarinet", "fagott": "bassoon", "orgel": "organ",
                         "trompeten": "trumpet", "harfen": "harp"}
# Chamber music: how many players, so that the instruments name the ensemble.
_ENSEMBLES = ("duo", "trio", "quartet", "quintet", "sextet", "septet", "octet", "nonet")
_STRINGS = frozenset({"strings", "violin", "viola", "cello", "double bass"})
_ACCOMPANIMENT = frozenset({"orchestra", "strings"})


def _any_of(spellings: dict[str, str]) -> tuple[re.Pattern[str], list[str]]:
    """One pattern for all of the words, and the word that each of its groups stands for."""
    words = [word for word, pattern in spellings.items() if pattern]
    return re.compile("|".join(f"({spellings[word]})" for word in words)), words


_FORM, _FORM_NAMES = _any_of(_FORMS)
_INSTRUMENT, _INSTRUMENT_NAMES = _any_of(_INSTRUMENTS)


@lru_cache(maxsize=4096)
def _word(word: str) -> tuple[str, str]:
    """(form, instrument) a lower-case word stands for; "klaviersonate" stands for both."""
    if m := _FORM.fullmatch(word):
        return _FORM_NAMES[m.lastindex - 1], ""
    if m := _INSTRUMENT.fullmatch(word):
        return "", _INSTRUMENT_NAMES[m.lastindex - 1]
    for prefix, instrument in _COMPOUND_INSTRUMENTS.items():
        if word.startswith(prefix) and (m := _FORM.fullmatch(word, len(prefix))):
            return _FORM_NAMES[m.lastindex - 1], instrument
    return "", ""


# Titles that announce several pieces: "Nocturnes", "6 Klavierstücke", "Trois
# Gymnopédies". Sets of dances played in one go ("12 Ländler", "6 Minuets",
# "Danses gothiques") and variations are not in here, nor are names of cycles
# ("Kinderszenen").
_PLURALS = re.compile(
    r"nocturnes|notturni|préludes|preludes|präludien|études|etudes|etüden|studies|mazurkas|mazurken|polonaises|"
    r"ballades|balladen|intermezzi|intermezzos|rhapsodies|rhapsodien|fantasias|fantasien|phantasien|scherzos|"
    r"impromptus|bagatelles|bagatellen|novelletten|romances|romanzen|caprices|capricci|barcarolles|"
    r"sonatas|sonaten|sonates|sonate|sonatinas|sonatinen|concertos|concerti|konzerte|symphonies|sinfonien|symphonien|"
    r"trios|quartets|quartette|quartetti|quintets|quintette|suites|suiten|partitas|partiten|cantatas|kantaten|motets|"
    r"motetten|toccatas|toccaten|fugues|fugen|rondos|overtures|ouvertüren|serenades|divertimenti|"
    r"songs|lieder|gesänge|gedichte|mélodies|duette|duets|terzette|romanzas|hymns|carols|chorales|choräle|"
    r"(?:klavier|orgel|violin|fantasie|phantasie|charakter|orchester|choral)?(?:stücke|vorspiele)|pieces|pièces|piezas|pezzi|"
    r"gymnopédies|gnossiennes|sarabandes|arabesques|canons|kanons|chöre|choruses|psalms|"
    r"пьесы|романсы|песни|прелюдии|этюды|мазурки|вальсы", re.IGNORECASE)
_DANCES = re.compile(r"\b(?:hungarian|ungarische|slavonic|slawische|slovanské|norwegian|norwegische)\s+"
                     r"(?:dances|tänze|tance)\b", re.IGNORECASE)
_SEVERAL = re.compile(r"(?:\d+|two|three|four|five|six|seven|eight|nine|ten|twelve|twenty|twenty-four|zwei|drei|vier|fünf|"
                      r"sechs|sieben|acht|neun|zehn|zwölf|deux|trois|quatre|cinq|sept|huit|neuf|dix|douze|due|tre|quattro|"
                      r"sei|dodici|nouvelles|neue|new|le|les|the|die)$", re.IGNORECASE)

_ORDINALS = {"première": 1, "premier": 1, "deuxième": 2, "seconde": 2, "second": 2, "troisième": 3, "quatrième": 4,
             "cinquième": 5, "sixième": 6, "septième": 7, "huitième": 8, "first": 1, "third": 3, "fourth": 4, "fifth": 5,
             "erste": 1, "zweite": 2, "dritte": 3, "vierte": 4}
_NUMBER = re.compile(r"(?<!\w)" + _NO + r"\.?\s*(\d+)\b(?![/.]\d)", re.IGNORECASE)
_QUOTED = re.compile("[\"“”„«»‟]\\s?([^\"“”„«»‟]+?)\\s?[\"“”«»‟]")
_BRACKETED = re.compile(r"\([^()]*\)|\[[^\[\]]*\]")


@dataclass(frozen=True, slots=True)
class Title:
    head: str = ""            # up to the colon that starts a movement, tempo or first line
    rest: str = ""            # after that colon
    key: str = ""
    opus: str = ""            # "15", "27", "posth."
    opus_number: str = ""     # the 1 of "op. 15 no. 1"
    codes: tuple[Code, ...] = ()
    number: int = 0           # the 4 of "Nocturne no. 4"; not a number within an opus
    genre: str = ""           # "Nocturne", "Piano Sonata": what the number counts
    form: str = ""            # "nocturne", "sonata"
    instruments: tuple[str, ...] = ()
    nickname: str = ""
    several: bool = False     # announces several pieces ("3 Sonatas")


def opus_text(opus: str, number: str = "") -> str:
    return (f"op. {opus}" + (f" no. {number}" if number else "")) if opus else ""


def _split(text: str) -> tuple[str, str]:
    """(head, rest): the rest starts at the first colon after the catalogue number, else at the first colon."""
    if ":" not in text:
        return text, ""
    masked = _QUOTED.sub(lambda m: "\0" * len(m.group()), _BRACKETED.sub(lambda m: "\0" * len(m.group()), text))
    codes = [m.end() for pattern in (_OPUS, _CATALOGUE) for m in pattern.finditer(masked)
             if m.group().strip(" .").lower() not in ("op", "opus", "opp", "соч")]
    for m in re.finditer(r"\s?:\s", masked):
        if not codes or m.start() >= min(codes):
            return text[:m.start()].strip(), text[m.end():].strip()
    return text, ""


@lru_cache(maxsize=1024)
def parse(title: str) -> Title:
    text = tidy(title)
    head, rest = _split(text)
    quoted = [m for m in _QUOTED.finditer(head) if m.start() > 0]
    plain = _QUOTED.sub(" ", head) if quoted else head

    opus = opus_number = ""
    ends = []  # where the number of a set can no longer come
    for m in _OPUS.finditer(plain):
        posth, number = m.group(1), (m.group(2) or "").lower()
        if number or posth:
            opus = ("posth. " if posth else "") + number if number else "posth."
            opus_number = (m.group(3) or m.group(4) or "").lower()
            ends.append(m.start())
            break
    codes = []
    for m in _CATALOGUE.finditer(plain):
        prefix = m.group(1) or m.group(2) or m.group(3)
        codes.append(Code(_MAIN_PREFIX.get(prefix, prefix), _range_or_movement(m.group(4).strip(), plain[m.end():])))
        ends.append(m.start())
    key, key_at = _first_key(plain)

    name = plain[:min(ends)] if ends else plain
    numbered = _NUMBER.search(name)
    number = int(numbered.group(1)) if numbered else 0
    subject = name[:numbered.start()] if numbered else name
    if 0 <= key_at < len(subject):
        subject = subject[:key_at]
    after = name[numbered.end():] if numbered else ""
    first, _, others = subject.strip().partition(" ")
    if not number and first.lower() in _ORDINALS and len(others.split()) == 1:
        number, subject = _ORDINALS[first.lower()], others
    subject = subject.rpartition(": ")[2]  # "9 kleine Präludien: Präludium g-Moll, BWV 930"
    genre, form, instruments = _describe(subject, after, bool(number))
    return Title(head, rest, key, opus, opus_number, tuple(codes), number, genre, form, instruments,
                 quoted[0].group(1).strip() if quoted else "", _several(subject))


def _several(subject: str) -> bool:
    subject = _BRACKETED.sub(" ", subject)
    if _DANCES.search(subject):
        return True
    words = [w for w in _WORD.findall(subject) if not _SEVERAL.match(w)]
    counted = bool(re.match(r"\s*\d+\s", subject)) or bool(words) and _SEVERAL.match(subject.split()[0]) is not None
    for i, word in enumerate(words):
        if word.lower() == "sonate" and not counted:  # one in French and German, several in Italian
            continue
        if _PLURALS.fullmatch(word):
            # "Songs of a Wayfarer" and "Lieder eines fahrenden Gesellen" are names.
            follows = words[i + 1].lower() if i + 1 < len(words) else ""
            return counted or follows not in ("of", "from", "eines", "einer", "aus", "ohne", "de", "du", "des", "d")
    return False


def _describe(subject: str, after: str, numbered: bool) -> tuple[str, str, tuple[str, ...]]:
    """(genre, form, instruments) from the words before the number, key and opus."""
    subject = _VOLUME.sub(" ", _BRACKETED.sub(" ", subject)).strip(" ,-–—.")
    written = subject
    for pattern, word in _PHRASES:
        subject, after = pattern.sub(word, subject), pattern.sub(word, after)
    text = subject + " " + after
    forms: list[str] = []
    instruments: list[str] = []
    unknown = False
    for i, word in enumerate(_WORD.findall(subject)):
        form, instrument = _word(word.lower())
        if form:
            forms.append(form)
        if instrument and instrument not in instruments:
            instruments.append(instrument)
        if not form and not instrument and not _FILLERS.fullmatch(word):
            unknown = True
    # "Divertimento no. 10 for 2 Horns, 2 Violins ...", "... für Klavier und Orchester"
    scored = re.search(r"\b(?:for|für|pour|per|для)\b(.*)", after, re.IGNORECASE)
    for word in _WORD.findall(scored.group(1)) if scored else ():
        instrument = _word(word.lower())[1]
        if instrument and instrument not in instruments:
            instruments.append(instrument)
    players = subject + " " + (scored.group(1) if scored else "")
    form = forms[0] if forms else ""
    if "prelude" in forms and "fugue" in forms:
        form = "prelude and fugue"
    if re.search(r"\b(?:cadenza|cadenzas|kadenz|kadenzen)\b", text, re.IGNORECASE):
        return "Cadenza", "cadenza", tuple(instruments)
    if not unknown and len(set(forms)) == 1 or form == "prelude and fugue" and not unknown:
        genre = _genre(form, instruments, _several_players(players))
    elif numbered:
        genre = written
    else:
        genre = ""
    return genre, form, tuple(instruments)


def named_form(text: str) -> tuple[str, str]:
    """(genre, form) of a piece that is only named after its number: "in D minor. Capriccio. Presto energico"."""
    for words in re.split(r"[.:;,]\s", without_key(tidy(text)) + " ")[:3]:
        genre, form, _ = _describe(re.sub(r"^\s*(?:in|en)\b", " ", words), "", False)
        if genre:
            return genre, form
    return "", ""


_COUNTED_WORD = re.compile(r"\b(?:\d|two|three|four|zwei|drei|vier|deux|trois|due)\s+(?:solo\s+)?([^\W\d_]+)", re.IGNORECASE)
_FOUR_HANDS = re.compile(r"\b(?:4|four|vier|quatre)[- ](?:hand|händ|mains)", re.IGNORECASE)


def _several_players(text: str) -> bool:
    return _FOUR_HANDS.search(text) is not None or any(_word(w.lower())[1] for w in _COUNTED_WORD.findall(text))


def _label(name: str) -> str:
    return name.title().replace(" Da ", " da ")  # viola da gamba


def _genre(form: str, instruments: list[str], several_players: bool) -> str:
    """One name for "Sonata for Piano", "Klaviersonate" and "Piano Sonata"."""
    label = form.title() if form != "étude" else "Étude"
    if form == "prelude and fugue":
        return "Prelude and Fugue"
    if form in _ENSEMBLES and instruments:
        if all(i in _STRINGS for i in instruments):
            return f"String {label}"
        named = [i for i in instruments if i not in _STRINGS]
        return f"{_label(named[0])} {label}" if len(named) == 1 else label
    if several_players and form in ("sonata", "concerto"):
        return label  # a concerto for two violins does not count among the violin concertos
    if form == "sonata" and instruments:
        solo = [i for i in instruments if i not in ("piano", "harpsichord")] or instruments[:1]
        return f"{' and '.join(_label(i) for i in solo)} {label}"
    if form in ("concerto", "suite", "partita"):
        solo = [i for i in instruments if i not in _ACCOMPANIMENT]
        if solo and (form == "concerto" or not {"piano", "keyboard", "harpsichord"} & set(solo)):
            return f"{' and '.join(_label(i) for i in solo)} {label}"
    return label


# ---- movements --------------------------------------------------------------
_DIVISION = (r"act|akt|atto|acte|scene|szene|scena|scène|part|teil|parte|partie|book|buch|heft|livre|satz|mov(?:ement)?|"
             r"variation|variatio|var|contrapunctus|canon")
_ROMAN = re.compile(r"(?:(?i:" + _DIVISION + r")\.?\s+)?"
                    r"(?=[IVXLC])((?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3}))(?:[.:)]|\s?[-–—]\s|$)\s*")
_COUNTED = re.compile(r"(?:(?:" + _DIVISION + r")\.?\s+|" + _NO + r"\.?\s*)?((\d+)[a-z]?)\b(?:[.:),]|\s?[-–—]\s|\s|$)\s*", re.IGNORECASE)
_ROMAN_VALUES = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100}


def roman_value(text: str) -> int:
    total = 0
    for a, b in zip(text, text[1:] + " "):
        value = _ROMAN_VALUES[a]
        total += -value if b in _ROMAN_VALUES and _ROMAN_VALUES[b] > value else value
    return total


def _plain_words(text: str) -> list[str]:
    bare = "".join(c for c in unicodedata.normalize("NFKD", text.casefold()) if not unicodedata.combining(c))
    return re.findall(r"\w+", bare)


def under(title: str, parents: list[str]) -> str:
    """A part's title without the name of what it is part of; the whole title if that is not repeated.

    "Symphony no. 5 in C minor, op. 67: II. Andante con moto" -> "II. Andante con moto"
    """
    text = tidy(title)
    head, rest = _split(text)
    for i, parent in enumerate(parents):  # the nearest one first
        whole = tidy(parent)
        if (len(whole) >= len(head) or not rest or i == 0 and _only_numbered(head[len(whole):], rest)) and len(text) > len(whole) \
                and text.casefold().startswith(whole.casefold()) and not text[len(whole)].isalnum():
            return text[len(whole):].lstrip(" :,.-–—").strip() or text
        # "Die Zauberflöte: Akt I. No. 2 Arie" in "Die Zauberflöte, K. 620: Akt I"
        division = _split(whole)[1]
        if division and rest.casefold().startswith(division.casefold()) and not rest[len(division):][:1].isalnum():
            return rest[len(division):].lstrip(" :,.-–—").strip() or rest
    if not rest:
        return text
    words = _plain_words(head)
    for parent in parents:
        other = _plain_words(_split(tidy(parent))[0])
        # The same beginning is enough: parents are often named in full
        # ("Il dissoluto punito, ossia il Don Giovanni"), parts briefly.
        if words and (words[:2] == other[:2] or _contains(other, words) or _contains(words, other)):
            return rest
    return text


def _only_numbered(more: str, rest: str) -> bool:
    """Whether a number is all that the head has after the parent's name: ", No. 1" and "Gute Nacht"."""
    more = more.strip(" :,.-–—")
    return any(p.fullmatch(more) for p in (_ROMAN, _COUNTED)) and not _designation(rest) if more else False


def _designation(name: str) -> re.Match[str] | None:
    m = _ROMAN.match(name)
    return m if m and m.group(1) else _COUNTED.match(name)


def _contains(words: list[str], part: list[str]) -> bool:
    return bool(part) and any(words[i:i + len(part)] == part for i in range(len(words) - len(part) + 1))


def movement(title: str, parents: list[str]) -> tuple[str, int, str]:
    """(numeral as written, its value, name) of a part: ("II", 2, "Andante con moto")."""
    name = under(title, parents)
    m = _ROMAN.match(name)
    if m and m.group(1):
        return m.group(1), roman_value(m.group(1)), name[m.end():].strip() or name
    m = _COUNTED.match(name)
    # "6 Grand Marches" says how many there are, unless that is what follows the parent's name.
    if m and not (name == tidy(title) and m.group(0) == m.group(1) + " "):
        return m.group(1), int(m.group(2)), name[m.end():].strip() or name
    return "", 0, name
