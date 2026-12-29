"""Local speech-to-text and urgency triage for Vani (Nepali, romanised Nepali, English).

Everything runs on this machine; no audio or text leaves it. The only network use is an
optional one-time download of the speech model, done on a background thread and never
while a call is waiting (VANI_STT_DOWNLOAD=0 turns it off).

Safety rules this module keeps:

* It never invents caller speech. If audio cannot be transcribed the transcripts are empty,
  the category is UNKNOWN and the call is placed near the top of the queue for a person.
* It never raises for bad audio, a missing model or a crashed engine; it returns a result.
* It never emits LOW. A keyword list cannot prove that a call is unimportant, so negated or
  unrecognised speech is MEDIUM at least. merge_triage() only ever raises a priority.

Recommended use from a request handler, so that no caller waits for speech recognition:

    note = db.add_triage_note(..., **pending_triage())         # visible at once
    worker.submit(wav_path, language=lang, context=note["id"], on_result=save_result)
"""

from __future__ import annotations

import importlib.util
import logging
import math
import os
import queue
import re
import struct
import sys
import threading
import time
import unicodedata
from array import array
from typing import Any, Callable, NamedTuple

log = logging.getLogger("vani.transcriber")

# --------------------------------------------------------------------------- urgency rules
#
# Keyword syntax (one string is a sequence of consecutive words inside one clause):
#   word    whole word; Nepali words may also carry postpositions (आगोले, aagoma)
#   word*   any word with this beginning
#   word$   exactly this word, no postpositions
#   ~       up to three other words may stand here
#   !...    a following/preceding negation does NOT cancel it ("no ambulance came", "सास छैन")


class Rule(NamedTuple):
    category: str
    score: int
    ne: str  # Devanagari
    rom: str  # romanised Nepali
    en: str  # English


RULES: list[Rule] = [
    Rule(
        "VIOLENCE", 95,
        "हत्या, गोली ~ चल*, गोली ~ चलाउ*, गोली ~ हान*, गोली ~ लाग*, गोली ~ प्रहार, बन्दुक, पेस्तोल, पिस्तोल, हतियार,"
        "चक्कु, छुरा, छुरी, खुकुरी, बम$, बम पड्क*, बम विस्फोट, बम राख*, अपहरण, बलात्कार, जबरजस्ती करणी,"
        "मार्न, मार्छु, मार्ने, मारिदि*, मार्दिन्छु, काट्न लाग*, काटिदि*, आक्रमण, घाँटी थिच*, बन्धक, एसिड,"
        "मर्डर, किडन्याप, रेप",
        "hatya, goli ~ chal*, goli ~ han*, goli ~ lag*, banduk, pistol, hatiyar, chakku, chakkule, chhura, churi prahar,"
        "khukuri, bam padk*, bam bisfot, bam rakh*, apaharan, balatkar, marna, marchu, marchhu, maridin*, mardinchu,"
        "mardinchhu, katna lag*, akraman, aakraman, bandhak, ghati thich*",
        "murder*, gun, guns, gunman, gunshot*, gunfire, shot, shoot, shoots, shooting, fired at, stab, stabs, stabbed,"
        "stabbing, knife, knives, bomb, bombs, bombing, grenade, kidnap*, abduct*, hostage*, weapon*, pistol, rifle,"
        "machete, rape, raped, raping, strangl*, acid attack, threw acid, attacking, attacked, kill me, kill him,"
        "kill her, kill us, kill them, killing, killed, killer, going to kill",
    ),
    Rule(
        "MEDICAL", 93,
        "रगत, बेहोस*, अचेत, !होस छैन, !होसमा छैन, !होस गुम*, !होस हर*, हृदयघात, हृदयाघात, हर्ट अट्याक, हार्ट अट्याक,"
        "मुटु, !सास, निसास्सि*, निसासि*, डुब्*, डुबे*, डुबि*, विष$, विषले, विषादी, विष खा*, विष पि*, बिष खा*, बिष पि*, बिषादी,"
        "सर्प, करेन्ट ~ लाग*, करेन्टले, करेण्ट ~ लाग*, आत्महत्या, झुन्डि*, झुण्डि*, सुत्केरी, प्रसव, मिर्गी, छारे रोग,"
        "मृत्यु, !मरेको, !मरे, !मर्यो, !मर्न लाग*, !मर्दै, पक्षघात, प्यारालाइसिस, छाती ~ दुख*,"
        "!एम्बुलेन्स, !एम्बुलेंस, !मान्छे चल्दैन, !मान्छे बोल्दैन, !बच्चा बोल्दैन, !बच्चा चल्दैन, !केही बोल्दैन,"
        "!नाडी छैन, !नाडी चलेको छैन, स्ट्रोक, सुसाइड, ब्लिडिङ,"
        "फिँज, !ब्युँझिएन, !ब्युँझिन*, औषधि ~ धेरै खा*, धेरै औषधि खा*, हाम फाल*, हामफाल*",
        "ragat, behos*, !hos chaina, !hos chhaina, !hosma chaina, !hosma chhaina, mutu, !sas ~ fern*, !saas ~ fern*,"
        "!sas ~ pher*, !saas ~ pher*, !sas chaina, !sas chhaina, !saas chaina, !saas chhaina, !sas ~ aayena,"
        "!saas ~ aayena, !sas rok*, !saas rok*, nisas*, dubyo, dubeko, dubecha, dubechha, dubdai, bish$, bishle,"
        "bikh, bikhle, bis khayo, sarpa, sarpale, sarpile, karent ~ lag*, karenta ~ lag*, current lag*, aatmahatya,"
        "atmahatya, jhundi*, sutkeri, prasab, mirgi, mrityu, !mareko, !maryo, !marna lag*, !mardai, chhati ~ dukh*,"
        "chati ~ dukh*, !manche chaldaina, !manchhe chaldaina, !manche boldaina, !manchhe boldaina, !bacha boldaina,"
        "!bachha boldaina, !bachcha boldaina, hridayaghat, ham fal*, ham phal*",
        "bleed, bleeds, bleeding, blood, unconscious, !not conscious, !isnt conscious, !lost consciousness,"
        "!losing consciousness, !not ~ breathing, !isnt breathing, !no breathing, !not breathe, !stopped breathing,"
        "!cant ~ breathe, !cannot ~ breathe, !can not ~ breathe, !unable to breathe, !couldnt breathe, !wont breathe,"
        "!trouble breathing, !difficulty breathing, !hard to breathe, !breathing problem*, !breathless, !not moving,"
        "!isnt moving, !cant move, !not waking, !wont wake, !cant wake, !not responding, !isnt responding, unresponsive,"
        "choke, choked, choking, drown*, poison*, overdose*, suicid*, kill myself, killing himself, killing herself,"
        "kill himself, kill herself, hanged himself, hanged herself, hanging himself, hanging herself, end my life,"
        "heart attack*, cardiac, stroke, seizure*, convuls*, !no pulse, collapsed, snakebite*, snake ~ bite, snake ~ bit,"
        "snake ~ bitten, electrocut*, electric shock, !dying, !dead, !died, in labour, in labor, labour pain*,"
        "labor pain*, giving birth, water broke, fainted, fainting, chest pain*, chest ~ hurt*,"
        "turning blue, turned blue, foaming, too many ~ pills, swallowed pills, cut her wrist*, cut his wrist*, cut my wrist*,"
        "slit her wrist*, slit his wrist*, jump off, going to jump, critical, !ambulance*, severe burn*, anaphyla*",
    ),
    Rule(
        "FIRE", 92,
        "आगो, आगलागी, आगजनी, जल्दै, जल्यो, जलेको, जलिरहेको, डढेलो, धुवाँ, धुँवा, !दमकल, पड्कियो, पड्केको, पड्किएको,"
        "पड्क्यो, विस्फोट, ग्यास ~ चुह*, ग्यास ~ लिक, फायर",
        "aago, aagole, aag lag*, ago lag*, aaglagi, aagalagi, aglagi, jaldai, jaldaicha, jaldaichha, jalyo, jaleko, jaliraheko,"
        "dadhelo, dhuwa, dhuwaa, dhuwan, !damkal, padkiyo, padkyo, padkeko, padkiyeko, bisfot, bisphot, gas ~ chuh*",
        "fire, fires, burning, burnt, burned, burns, smoke, flames, explosion*, explode*, exploding, blast, blasts,"
        "gas leak*, leaking gas, smell gas, smell of gas, !fire brigade, !fire truck*, !fire engine*, !fire service,"
        "!fire department",
    ),
    Rule(
        "VIOLENCE", 90,
        "मलाई ~ कुट्*, मलाई ~ कुटि*, मलाई ~ पिट्*, मलाई ~ पिटि*, श्रीमानले ~ कुट्*, श्रीमानले ~ पिट्*, कुट्दै, पिट्दै, कुटिरहे*, पिटिरहे*, ढोका ~ फोर्*, ढोका ~ फोड्*, ढोका ~ तोड्*",
        "malai ~ kut*, malai ~ pit*, shrimanle ~ kut*, srimanle ~ kut*, sriman le ~ kut*, budale ~ kut*, kutdai, kutdaicha,"
        "kutdaichha, pitdai, pitdaicha, pitdaichha, kutiraheko, dhoka ~ for*, dhoka ~ phor*, dhoka ~ tod*",
        "beating me, beating my, beating her, beating him, beating us, beating them, beats me, hitting me, hitting my,"
        "hitting her, domestic violence, someone is in my, somebody is in my, broke into, breaking in, breaking into, break into, intruder*",
    ),
    Rule(
        "ACCIDENT", 85,
        "दुर्घटना*, एक्सिडेन्ट, एक्सिडेन्ड, एक्सिडेण्ट, एक्सिरेंट, ठक्कर, ठोक्कि*, ठोकियो, पल्टि*, पल्ट्यो, खस्यो, खसेको, खसे, लड्यो, लडेर, लडेको,"
        "पहिरो, बाढी, भूकम्प, भुइँचालो, भत्कि*, भत्क्यो, पुरिए*, पुरियो, फसेको, फसेका, फस्यो, फसे, फसियो, थिचि*, थिच्यो, चट्याङ,"
        "गाडीले ~ हान*, बसले ~ हान*, बाइकले ~ हान*, ट्रकले ~ हान*, बगायो, बगाए*, हिमपहिरो",
        "durghatana, thakkar, thokkiyo, thokkiye, palti*, paltyo, khasyo, khaseko, ladyo, ladera, pahiro, badhi, baadhi, bhukampa, bhukamp,"
        "bhuichalo, bhatkiyo, bhatkyo, puriyo, purieko, fasyo, faseko, phasyo, phaseko, thichiyo, chatyang, gadile ~ han*,"
        "gaadile ~ han*, busle ~ han*, truckle ~ han*, bikele ~ han*, bagayo",
        "accident*, crash*, collision*, collided, landslide*, avalanche*, flood*, earthquake*, collapse, collapsing, trapped,"
        "buried, hit by, car hit, bus hit, truck hit, bike hit, ran over, run over, fell from, fell off, fell into, fell down,"
        "overturned, swept away, wall fell, tree fell, roof fell, fell on, off the road, into the river, into the ditch, lightning, hit and run",
    ),
    Rule(
        "GENERAL", 80,  # a missing child or vulnerable person cannot wait like lost property
        "बच्चा ~ हर*, बच्ची ~ हर*, छोरा ~ हर*, छोरी ~ हर*, नानी ~ हर*, बालक ~ हर*, बालिका ~ हर*",
        "bacha ~ harayo, bachha ~ harayo, bachcha ~ harayo, bachha ~ harayeko, chora ~ harayo, chhora ~ harayo,"
        "chhori ~ harayo, chori ~ harayo, chhora ~ harayeko, chhori ~ harayeko, nani ~ harayo",
        "missing child, missing children, missing girl, missing boy, child ~ missing, son ~ missing, daughter ~ missing,"
        "baby ~ missing, lost child, lost my child, lost my son, lost my daughter, cant find my child, cant find my son,"
        "cant find my daughter",
    ),
    Rule(
        "VIOLENCE", 80,
        "झगडा, कुटपिट, कुटाकुट, कुट्यो, कुटेको, कुटे, पिट्यो, पिटेको, पिटे, हातपात, धम्की, पिछा, दुर्व्यवहार",
        "jhagada, jhagda, kutpit, kutakut, kutyo, kuteko, pityo, piteko, hatpat, dhamki, pichha gar*, picha gar*",
        "fight, fights, fighting, assault*, threat, threats, threaten*, harass*, molest*, stalk*, following me, riot*",
    ),
    Rule(
        "MEDICAL", 78,
        "हान्यो, हानेर, हानेको, घाइते, घाउ, चोट, बिरामी, अस्पताल, हस्पताल, चल्दैन, बोल्दैन, उठ्दैन, उठेन, भाँचि*, भाँच्यो, ज्वरो, बान्ता, छटपटा*, गर्भवती",
        "hanyo, hanera, haneko, ghaite, ghau, chot, birami, bimar, aspatal, haspatal, boldaina, uthdaina, uthena, bhachiyo, bhanchiyo, jworo,"
        "banta, chhatpata*, garbhawati, garbhabati",
        "injured, injury, injuries, wounded, hurt, hospital, broken leg, broken arm, broken bone*, fracture*, allergic,"
        "vomit*, pregnant, high fever, very sick",
    ),
    Rule(
        "THEFT", 75,
        "लुट$, लुटपाट, लुटि*, लुट्*, लुटे*, चोर, चोरी, चोरि*, चोर्*, डकैती, डाँका, खोसे*, खोस्यो",
        "lut$, lutpat, lootpat, lutyo, lutiyo, luteko, chor, chorle, chori bha*, chori gar*, chori hun*, chorera, choreko,"
        "choryo, dakaiti, daka, khosyo, khosera",
        "robbery, robber*, robbed, robbing, theft, thief, thieves, stolen, stole, stealing, burglar*, snatched, snatching,"
        "looted, looting, break in",
    ),
    Rule(
        "GENERAL", 75,
        "खतरा, तुरुन्त, तुरुन्तै, छिटो, चाँडो",
        "khatara, turunta, turuntai, chito, chhito, chado, chando",
        "urgent, urgently, danger, dangerous, hurry, immediately, quickly, come fast, come quick, send someone",
    ),
    Rule(
        "GENERAL", 55,
        "हराएको, हरायो, हल्ला, होहल्ला, शंकास्पद, शङ्कास्पद, जाम, विवाद, प्रहरी, पुलिस",
        "harayeko, harayo, halla, shankaspad, sankaspad, jam, bibad, prahari, pulis",
        "missing, suspicious, noise, noisy, traffic, dispute, complaint, police",
    ),
]

# A plea with no detail: the caller may be unable to explain. Never below HIGH.
_PLEA = Rule(
    "GENERAL", 80,
    "बचाउ*, बचाऊ*, बचाइ*, गुहार, हारगुहार, मद्दत, सहयोग, हेल्प, इमर्जेन्सी",
    "bachau*, bachaideu, bachaidinu*, guhar, maddat, madat, sahayog",
    "help, save me, save us, save my, save him, save her, sos, emergency",
)

# Harmless compounds containing an emergency word. Only the covered words are ignored.
_BENIGN = Rule(
    "", 0,
    "रगत जाँच, रगत परीक्षण, रगतको जाँच, रगतको रिपोर्ट, रगत समूह, मृत्यु दर्ता",
    "ragat jach, ragat janch, ragatko report, mrityu darta",
    "blood test*, blood bank, blood group, blood report, blood donation*, blood donor*, flu shot*, fire safety,"
    "fire drill*, fire licen*, fire insurance, accident insurance, traffic light*, death certificate",
)

_NE_SUFFIXES = (
    "हरुले हरुलाई हरुको हरुमा हरु ले लाई को का की मा माथि बाट देखि सँग संग सित सम्म तिर नै पनि मै भित्र"
).split()
_ROM_SUFFIXES = "haru harule harulai haruko le lai ko ka ki ma bata dekhi sanga samma tira nai pani mai".split()

# Negation after the keyword (Nepali word order): आगो [त] [लागेको] छैन
_NEG_AFTER_SRC = "छैन छैनन् छैनौं भएन भएनन् होइन chaina chhaina chaena chhaena xaina chainan chhainan bhayena bhaena hoina hoena"
_NEG_FILLER_SRC = (
    "लागेको लागेका भएको भएका परेको त नै पनि केही कोही अहिले "
    "lageko laageko bhayeko bhaeko pareko ta nai pani kehi kohi ahile"
)
# Negation directly before the keyword (English word order). Apostrophes are already removed.
_NEG_BEFORE = [
    p.split()
    for p in (
        "no|not|without|never|nobody|noone|no one|isnt|wasnt|arent|werent|not a|not any|not an|isnt a|isnt any|"
        "wasnt a|wasnt any|no more|no any|nobody is|nobody was|nobody got|noone is|noone was|no one is|no one was|"
        "no one got|no one has|nobody has|no one has been|nobody has been|didnt|not been|hasnt been"
    ).split("|")
]

_FOLD = str.maketrans(
    {"ँ": "ं", "ी": "ि", "ू": "ु", "ई": "इ", "ऊ": "उ", "श": "स", "ष": "स", "ङ": "ं",
     "’": None, "‘": None, "'": None, "`": None, "\u200b": None, "\u200c": None, "\u200d": None, "\ufeff": None}
)
_CLAUSE_SPLIT = re.compile(r"[,.!?;:।॥\n\r…]+")
_TOKEN_SPLIT = re.compile(r"[^\w\u0900-\u0963\u0970-\u097f]+")
_MAX_SCORED_CHARS = 20_000
_MAX_GAP = 3

UNKNOWN_SCORE = 86  # just under CRITICAL (88): nobody knows yet what this caller needs
_UNCLASSIFIED_AUDIO_SCORE = 70
_LOW_CONFIDENCE_SCORE = 80
# Text that earlier versions of this program stored in place of a transcript.
_PLACEHOLDER_PREFIXES = ("[local audio recorded", "voice message recorded (no speech")


def _fold(text: str) -> str:
    """Remove spelling differences that speech-to-text and typists mix freely."""
    text = unicodedata.normalize("NFC", text).casefold()
    text = text.replace("अा", "आ").replace("अो", "ओ").replace("अौ", "औ")
    return text.translate(_FOLD)


def _tokens(folded: str) -> list[str]:
    return [t for t in _TOKEN_SPLIT.split(folded) if t]


class _Pattern(NamedTuple):
    label: str
    parts: tuple[tuple[str, frozenset[str] | None], ...]  # (prefix, None) or ("", allowed words)
    gaps: tuple[bool, ...]
    negatable: bool


def _compile(source: str, suffixes: list[str]) -> list[_Pattern]:
    out: list[_Pattern] = []
    folded_suffixes = [_fold(s) for s in suffixes]
    for raw in source.split(","):
        raw = raw.strip()
        if not raw:
            continue
        body = raw.lstrip("!")
        parts: list[tuple[str, frozenset[str] | None]] = []
        gaps: list[bool] = []
        gap = False
        for word in body.split():
            if word == "~":
                gap = True
                continue
            stem = _fold(word.rstrip("*$"))
            if word.endswith("*"):
                parts.append((stem, None))
            elif word.endswith("$"):
                parts.append(("", frozenset((stem,))))
            else:
                parts.append(("", frozenset([stem, *(stem + s for s in folded_suffixes)])))
            gaps.append(gap)
            gap = False
        label = " ".join(re.sub(r"[*$~]", "", body).split())
        out.append(_Pattern(label, tuple(parts), tuple(gaps), not raw.startswith("!")))
    return out


def _compile_rule(rule: Rule) -> list[_Pattern]:
    return _compile(rule.ne, _NE_SUFFIXES) + _compile(rule.rom, _ROM_SUFFIXES) + _compile(rule.en, [])


_COMPILED = [(r.category, r.score, _compile_rule(r)) for r in RULES]
_PLEA_PATTERNS = _compile_rule(_PLEA)
_BENIGN_PATTERNS = _compile_rule(_BENIGN)
_NEG_AFTER = frozenset(_fold(_NEG_AFTER_SRC).split())
_NEG_FILLER = frozenset(_fold(_NEG_FILLER_SRC).split())


def _word_matches(token: str, part: tuple[str, frozenset[str] | None]) -> bool:
    prefix, words = part
    return token.startswith(prefix) if words is None else token in words


def _find(toks: list[str], pat: _Pattern) -> list[tuple[int, int]]:
    """All (start, end) spans where the pattern occurs."""
    spans = []
    for start, token in enumerate(toks):
        if not _word_matches(token, pat.parts[0]):
            continue
        pos = start + 1
        for part, gap in zip(pat.parts[1:], pat.gaps[1:]):
            limit = min(len(toks), pos + (_MAX_GAP if gap else 0) + 1)
            hit = next((k for k in range(pos, limit) if _word_matches(toks[k], part)), None)
            if hit is None:
                break
            pos = hit + 1
        else:
            spans.append((start, pos))
    return spans


def _is_negated(toks: list[str], start: int, end: int) -> bool:
    k = end
    while k < len(toks) and k - end < 3 and toks[k] in _NEG_FILLER:
        k += 1
    if k < len(toks) and toks[k] in _NEG_AFTER:
        return True
    for words in _NEG_BEFORE:
        i = start - len(words)
        if i >= 0 and toks[i:start] == words:
            # "no no fire" is a frightened caller, not a denial
            return not (words == ["no"] and i > 0 and toks[i - 1] == "no")
    return False


def _level(score: int) -> str:
    return "CRITICAL" if score >= 88 else "HIGH" if score >= 70 else "MEDIUM" if score >= 45 else "LOW"


def _shorten(text: str) -> str:
    clean = " ".join(text.split())
    return clean[:140] + ("..." if len(clean) > 140 else "")


def _spoken(text: Any) -> str:
    """The text, or "" if it is empty or a placeholder rather than something a caller said."""
    text = str(text or "").strip()
    return "" if text.casefold().startswith(_PLACEHOLDER_PREFIXES) else text


def analyze_emergency_text(text: str) -> dict[str, Any]:
    """Suggest a category and urgency (0-100) for Nepali, romanised Nepali or English text.

    Besides the long-standing keys the result has `needs_review` (the suggestion rests on
    nothing recognisable, or only on negated words) and `negated_keywords`.
    """
    spoken = _spoken(text)
    clauses = [c for c in map(_tokens, _CLAUSE_SPLIT.split(_fold(spoken[:_MAX_SCORED_CHARS]))) if c]

    live: list[tuple[int, str, str]] = []
    negated: list[tuple[int, str, str]] = []
    plea: list[str] = []
    for toks in clauses:
        benign = [s for p in _BENIGN_PATTERNS for s in _find(toks, p)]
        for category, base, patterns in _COMPILED:
            for pat in patterns:
                for start, end in _find(toks, pat):
                    if any(b0 <= start and end <= b1 for b0, b1 in benign):
                        continue
                    cancelled = pat.negatable and _is_negated(toks, start, end)
                    (negated if cancelled else live).append((base, category, pat.label))
        plea.extend(p.label for p in _PLEA_PATTERNS if _find(toks, p))

    needs_review = False
    if live:
        base, category, _ = max(live, key=lambda h: h[0])
        score = min(100, base + min(5, 2 * (len({c for _, c, _ in live}) - 1)))
    elif negated:
        score, category, needs_review = 50, max(negated, key=lambda h: h[0])[1], True
    elif clauses:
        score, category, needs_review = 50, "GENERAL", True
    else:
        score, category, needs_review = UNKNOWN_SCORE, "UNKNOWN", True
    if plea:
        score = max(score, _PLEA.score)

    ranked = [label for _, _, label in sorted(live, key=lambda h: -h[0])]
    return {
        "category": category,
        "urgency_score": score,
        "urgency_level": _level(score),
        "matched_keywords": list(dict.fromkeys(ranked + plea))[:8],
        "summary": _shorten(spoken) or "No speech text. Listen to the recording or call back.",
        "needs_review": needs_review,
        "negated_keywords": list(dict.fromkeys(label for _, _, label in negated))[:8],
    }


# --------------------------------------------------------------------------- WAV validation

_PCM, _EXTENSIBLE = 1, 0xFFFE
_SILENCE_PEAK = 33  # of 32768, about -60 dBFS: a dead line, not a whisper


class _WavInfo(NamedTuple):
    channels: int
    rate: int
    width: int
    data_offset: int
    data_bytes: int
    truncated: bool

    @property
    def duration(self) -> float:
        return self.data_bytes / float(self.rate * self.channels * self.width)


class BadAudio(ValueError):
    """The file is not audio that can be transcribed. The message is readable by operators."""


def _parse_wav(audio_path: str) -> _WavInfo:
    """Read the RIFF header against the real file size.

    Unlike the stdlib `wave` module this copes with recordings whose header was never
    finalised (caller hung up, Asterisk killed) and reports uploads that were cut off.
    """
    size = os.path.getsize(audio_path)
    if size == 0:
        raise BadAudio("the recording is empty")
    with open(audio_path, "rb") as f:
        head = f.read(12)
        if len(head) < 12 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
            raise BadAudio("the file is not a WAV recording")
        fmt: tuple[int, int, int, int] | None = None
        for _ in range(64):
            chunk = f.read(8)
            if len(chunk) < 8:
                break
            cid, clen = chunk[:4], struct.unpack("<I", chunk[4:])[0]
            if cid == b"fmt ":
                body = f.read(min(clen, 64))
                if clen < 16 or len(body) < 16:
                    raise BadAudio("the WAV header is damaged")
                tag, channels, rate, _, _, bits = struct.unpack("<HHIIHH", body[:16])
                if tag == _EXTENSIBLE and len(body) >= 26:
                    tag = struct.unpack("<H", body[24:26])[0]
                fmt = (tag, channels, rate, bits)
                f.seek(clen - len(body) + (clen & 1), os.SEEK_CUR)
            elif cid == b"data":
                if fmt is None:
                    raise BadAudio("the WAV header is damaged")
                tag, channels, rate, bits = fmt
                if tag != _PCM:
                    raise BadAudio(f"the WAV encoding (type {tag}) is not supported")
                if not 1 <= channels <= 8 or not 4000 <= rate <= 192000 or bits not in (8, 16, 24, 32):
                    raise BadAudio("the WAV header has impossible values")
                offset = f.tell()
                present = size - offset
                unfinished = clen in (0, 0xFFFFFFFF) and present > 0
                usable = present if unfinished else min(clen, present)
                usable -= usable % (channels * bits // 8)
                if usable <= 0:
                    raise BadAudio("the recording contains no sound data")
                return _WavInfo(channels, rate, bits // 8, offset, usable, unfinished or clen > present)
            else:
                f.seek(clen + (clen & 1), os.SEEK_CUR)
    raise BadAudio("the recording contains no sound data")


def _read_pcm(audio_path: str, info: _WavInfo, max_sec: float) -> bytes:
    frame = info.channels * info.width
    want = min(info.data_bytes, int(max_sec * info.rate) * frame)
    with open(audio_path, "rb") as f:
        f.seek(info.data_offset)
        raw = f.read(want)
    return raw[: len(raw) - len(raw) % frame]


def _is_silent(raw: bytes, width: int) -> bool:
    if width == 1:
        return not raw or max(max(raw) - 128, 128 - min(raw)) <= 1
    if width != 2:
        return not any(raw)
    samples = array("h")
    samples.frombytes(raw)
    if sys.byteorder == "big":
        samples.byteswap()
    return not samples or max(max(samples), -min(samples)) < _SILENCE_PEAK


def validate_wav(audio_path: str) -> dict[str, Any]:
    """Check a recording: {ok, reason, duration_sec, channels, sample_rate, truncated, silent}."""
    result: dict[str, Any] = {
        "ok": False, "reason": "", "duration_sec": 0.0, "channels": 0, "sample_rate": 0,
        "truncated": False, "silent": False,
    }
    if not audio_path or not os.path.isfile(audio_path):
        return {**result, "reason": "the recording file was not found"}
    try:
        info = _parse_wav(audio_path)
        silent = _is_silent(_read_pcm(audio_path, info, _max_audio_sec()), info.width)
    except BadAudio as exc:
        return {**result, "reason": str(exc)}
    except OSError:
        return {**result, "reason": "the recording could not be read"}
    return {
        "ok": True, "reason": "", "duration_sec": round(info.duration, 2), "channels": info.channels,
        "sample_rate": info.rate, "truncated": info.truncated, "silent": silent,
    }


def inspect_wav(audio_path: str) -> dict[str, Any]:
    """Header-only metadata, cheap enough for listing many recordings."""
    if not audio_path or not os.path.isfile(audio_path):
        return {"exists": False, "duration_sec": 0.0}
    try:
        info = _parse_wav(audio_path)
    except (BadAudio, OSError):
        return {"exists": True, "duration_sec": 0.0}
    return {
        "exists": True,
        "channels": info.channels,
        "sample_rate": info.rate,
        "duration_sec": round(info.duration, 2),
    }


# --------------------------------------------------------------------------- speech model

_MODEL_LOCK = threading.Lock()  # guards loading and the variables below
_INFER_LOCK = threading.Lock()  # one transcription at a time: memory stays bounded
_CACHED_MODEL: Any = None
_CACHED_MODEL_NAME: str = ""
_FORCE_CPU = False
_LAST_ERROR = ""
_DEVICE_CACHE: dict[tuple[str, bool], str] = {}

_DOWNLOAD_LOCK = threading.Lock()
_DOWNLOAD_THREAD: threading.Thread | None = None
_DOWNLOAD_RETRY_AT = 0.0
_DOWNLOAD_RETRY_SEC = 600.0

_LANGUAGES = {
    "ne": "ne", "nepali": "ne", "nep": "ne", "np": "ne",
    "en": "en", "english": "en", "eng": "en",
    "hi": "hi", "hindi": "hi",
    "auto": "auto",
}
# Whole segments that Whisper is known to produce from noise; no caller says these.
_NOISE_PHRASES = frozenset(
    (
        "thanks for watching", "thank you for watching", "please subscribe", "subscribe to my channel",
        "please subscribe to my channel", "subtitles by the amara org community",
    )
)


class _SttUnavailable(Exception):
    """The speech engine or its model is not installed (yet)."""


class _SttBusy(Exception):
    """Another transcription held the engine for too long."""


def _env_float(name: str, default: float, low: float, high: float) -> float:
    try:
        value = float(os.environ.get(name, "") or default)
    except ValueError:
        return default
    return min(high, max(low, value)) if math.isfinite(value) else default


def _max_audio_sec() -> float:
    return _env_float("VANI_STT_MAX_AUDIO_SEC", 120.0, 5.0, 900.0)


def _module_available(name: str) -> bool:
    """Whether a package is installed, without importing it (status is polled constantly)."""
    if name in sys.modules:
        return sys.modules[name] is not None
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _detect_device() -> tuple[str, str]:
    """Select CUDA GPU (int8_float16) if available, otherwise CPU (int8)."""
    req_dev = os.environ.get("VANI_WHISPER_DEVICE", "auto").lower()
    device = _DEVICE_CACHE.get((req_dev, _FORCE_CPU))
    if device is None:
        device = "cpu"
        if req_dev == "cuda" and not _FORCE_CPU:
            device = "cuda"
        elif req_dev != "cpu" and not _FORCE_CPU:
            try:
                import ctranslate2  # type: ignore[import-not-found]

                if ctranslate2.get_cuda_device_count() > 0:
                    device = "cuda"
            except Exception:
                pass
        _DEVICE_CACHE[(req_dev, _FORCE_CPU)] = device
    if _FORCE_CPU:
        return "cpu", "int8"  # a configured GPU compute type may not exist on the CPU
    return device, os.environ.get("VANI_WHISPER_COMPUTE", "int8_float16" if device == "cuda" else "int8")


def _model_name(device: str) -> str:
    # After a GPU failure keep the GPU's model: it is the one already on disk.
    on_gpu = device == "cuda" or _FORCE_CPU
    default = "Dragneel/whisper-medium-nepali-openslr-ct2" if on_gpu else "small"
    return os.environ.get("VANI_WHISPER_MODEL", default)


def _model_dir() -> str:
    return os.environ.get("VANI_MODEL_DIR", "/data/models")


def get_stt_status() -> dict[str, Any]:
    """Report local speech-to-text availability, device, model and the last failure."""
    device, compute_type = _detect_device()
    installed = _module_available("faster_whisper")
    downloading = _DOWNLOAD_THREAD is not None and _DOWNLOAD_THREAD.is_alive()
    loaded = _CACHED_MODEL is not None
    if not installed:
        state = "not_installed"
    elif loaded:
        state = "ready"
    elif downloading:
        state = "downloading_model"
    elif _LAST_ERROR:
        state = "error"
    else:
        state = "not_loaded"
    return {
        "local_only": True,
        "faster_whisper_installed": installed,
        "device": device,
        "compute_type": compute_type,
        "model": _model_name(device),
        "loaded": loaded,
        "state": state,
        "last_error": _LAST_ERROR,
    }


def _set_error(message: str) -> None:
    global _LAST_ERROR
    _LAST_ERROR = message


def _start_model_download(model_name: str) -> None:
    """Fetch the model on its own thread. No call and no lock ever waits for this."""
    global _DOWNLOAD_THREAD, _DOWNLOAD_RETRY_AT
    if os.environ.get("VANI_STT_DOWNLOAD", "1").strip().lower() in ("0", "false", "no", "off"):
        return

    def run() -> None:
        try:
            from faster_whisper import download_model  # type: ignore[import-not-found]

            os.makedirs(_model_dir(), exist_ok=True)
            download_model(model_name, cache_dir=_model_dir())
            _set_error("")
            log.info("Speech model %s downloaded", model_name)
        except Exception as exc:
            _set_error(f"Speech model download failed ({type(exc).__name__})")
            log.warning("Speech model download failed: %s", exc)

    with _DOWNLOAD_LOCK:
        if _DOWNLOAD_THREAD is not None and _DOWNLOAD_THREAD.is_alive():
            return
        if time.monotonic() < _DOWNLOAD_RETRY_AT:
            return
        _DOWNLOAD_RETRY_AT = time.monotonic() + _DOWNLOAD_RETRY_SEC
        _DOWNLOAD_THREAD = threading.Thread(target=run, name="vani-stt-download", daemon=True)
        _DOWNLOAD_THREAD.start()


def _get_whisper_model() -> tuple[Any, str] | None:
    """Load the model from local disk and cache it. None if faster-whisper is not installed.

    Raises _SttUnavailable if the model is not on disk; a background download is then started.
    """
    global _CACHED_MODEL, _CACHED_MODEL_NAME, _FORCE_CPU
    if not _module_available("faster_whisper"):
        return None
    if not _MODEL_LOCK.acquire(timeout=30):
        raise _SttBusy("the speech model is still loading")
    try:
        device, compute_type = _detect_device()
        name = _model_name(device)
        if _CACHED_MODEL is not None and _CACHED_MODEL_NAME == name:
            return _CACHED_MODEL, name
        try:
            from faster_whisper import WhisperModel  # type: ignore[import-not-found]
        except ImportError as exc:
            _set_error(f"faster-whisper cannot be imported ({exc})")
            return None

        def load(dev: str, compute: str) -> Any:
            return WhisperModel(
                name, device=dev, compute_type=compute, download_root=_model_dir(), local_files_only=True
            )

        model = None
        try:
            model = load(device, compute_type)
        except Exception as exc:
            failure = exc
            log.warning("Speech model %s did not load on %s: %s", name, device, exc)
        if model is None and device == "cuda":
            try:
                model = load("cpu", "int8")
                _FORCE_CPU = True
            except Exception as exc:
                failure = exc
        if model is None:
            _set_error(f"Speech model {name} is not available ({type(failure).__name__})")
            _start_model_download(name)
            raise _SttUnavailable(str(failure))
        _CACHED_MODEL, _CACHED_MODEL_NAME = model, name
        _set_error("")
        return model, name
    finally:
        _MODEL_LOCK.release()


def _switch_to_cpu() -> bool:
    """Drop a model whose GPU libraries fail at run time. False if already on the CPU."""
    global _CACHED_MODEL, _FORCE_CPU
    with _MODEL_LOCK:
        if _FORCE_CPU or _detect_device()[0] != "cuda":
            return False
        _FORCE_CPU = True
        _CACHED_MODEL = None
        return True


def _load_wav_16k_float32(audio_path: str) -> Any:
    """Decode PCM WAV and resample to 16 kHz mono float32 (avoids PyAV version problems)."""
    import numpy as np  # type: ignore[import-not-found]

    info = _parse_wav(audio_path)
    raw = _read_pcm(audio_path, info, _max_audio_sec())
    if info.width == 2:
        samples = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    elif info.width == 1:
        samples = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    elif info.width == 4:
        samples = np.frombuffer(raw, dtype="<i4").astype(np.float32) / 2147483648.0
    else:
        b = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3).astype(np.int32)
        ints = b[:, 0] | (b[:, 1] << 8) | (b[:, 2] << 16)
        samples = (np.where(ints >= 1 << 23, ints - (1 << 24), ints) / 8388608.0).astype(np.float32)

    if info.channels > 1:
        samples = samples.reshape(-1, info.channels).mean(axis=1)
    if info.rate != 16000 and len(samples) > 0:
        new_len = int(round(len(samples) * 16000.0 / float(info.rate)))
        old_idx = np.linspace(0.0, 1.0, num=len(samples), endpoint=False)
        new_idx = np.linspace(0.0, 1.0, num=new_len, endpoint=False)
        samples = np.interp(new_idx, old_idx, samples).astype(np.float32)
    return samples


def _collect_segments(segments: Any, deadline: float) -> tuple[str, list[str]]:
    """Join reliable segments. Returns the text and the reasons it should not be trusted alone."""
    texts: list[str] = []
    doubts: list[str] = []

    def doubt(reason: str) -> None:
        if reason not in doubts:
            doubts.append(reason)

    try:
        for seg in segments:
            text = str(getattr(seg, "text", "") or "").strip()
            logprob = float(getattr(seg, "avg_logprob", 0.0) or 0.0)
            no_speech = float(getattr(seg, "no_speech_prob", 0.0) or 0.0)
            repetition = float(getattr(seg, "compression_ratio", 0.0) or 0.0)
            if text and no_speech > 0.6 and logprob < -1.0:
                doubt("part of the audio was noise")
            elif text and " ".join(_tokens(_fold(text))) in _NOISE_PHRASES:
                doubt("part of the audio was noise")
            elif text:
                texts.append(text)
                if logprob < -1.0 or no_speech > 0.6:
                    doubt("the speech was unclear")
                if repetition > 2.4:
                    doubt("the text repeats itself")
            if time.monotonic() > deadline:
                doubt("transcription ran out of time")
                break
    except Exception as exc:
        if not texts:
            raise
        log.warning("Transcription stopped part-way: %s", exc)  # keep what was heard
        doubt("transcription stopped part-way")
    return " ".join(texts), doubts


def _transcribe_via_faster_whisper(audio_path: str, language: str = "ne") -> dict[str, Any] | None:
    """Transcribe locally. None if faster-whisper is not installed; raises on engine failure."""
    if not os.path.isfile(audio_path):
        return None
    limit = _env_float("VANI_STT_TIMEOUT_SEC", 90.0, 5.0, 900.0)
    if not _INFER_LOCK.acquire(timeout=limit):
        raise _SttBusy("another transcription is still running")
    try:
        while True:
            loaded = _get_whisper_model()
            if loaded is None:
                return None
            model, name = loaded
            # Recordings that are not WAV (.mp3) are decoded by faster-whisper itself.
            audio: Any = audio_path if audio_path.lower().endswith(".mp3") else _load_wav_16k_float32(audio_path)
            try:
                # No initial_prompt: Whisper can echo it on a silent line, which would put
                # words such as "fire" in the mouth of a caller who said nothing.
                segments, info = model.transcribe(
                    audio,
                    language=None if language == "auto" else language,
                    beam_size=5,
                    vad_filter=True,
                    condition_on_previous_text=False,
                )
                text, doubts = _collect_segments(segments, time.monotonic() + limit)
            except Exception as exc:
                if _switch_to_cpu():
                    log.warning("GPU transcription failed, retrying on the CPU: %s", exc)
                    continue
                raise
            heard = str(getattr(info, "language", "") or language)
            return {
                "text": text,
                "language": heard,
                "doubts": doubts,
                "backend": f"local-faster-whisper-{name} ({heard})",
            }
    finally:
        _INFER_LOCK.release()


# --------------------------------------------------------------------------- triage results

# Exactly the fields the triage_notes table takes, plus matched_keywords.
_RESULT_KEYS = (
    "transcript_ne", "transcript_en", "summary", "category", "urgency_score", "urgency_level",
    "matched_keywords", "stt_backend",
)


def _review_result(backend: str, why: str) -> dict[str, Any]:
    """An honest "we do not know": no transcript, UNKNOWN, near the top of the queue."""
    return {
        "transcript_ne": "",
        "transcript_en": "",
        "summary": f"Not transcribed: {why}. Listen to the recording or call back.",
        "category": "UNKNOWN",
        "urgency_score": UNKNOWN_SCORE,
        "urgency_level": _level(UNKNOWN_SCORE),
        "matched_keywords": [],
        "stt_backend": backend,
        "needs_review": True,
        "review_reason": why,
    }


def _public(result: dict[str, Any]) -> dict[str, Any]:
    return {k: result[k] for k in _RESULT_KEYS}


def pending_triage() -> dict[str, Any]:
    """Note fields to store the moment a recording arrives, before transcription."""
    result = _review_result("stt-pending", "transcription is still running")
    return {k: v for k, v in _public(result).items() if k != "matched_keywords"}


def needs_human_review(note: dict[str, Any]) -> bool:
    """True if a stored note or result must not be relied on without hearing the caller."""
    backend = str(note.get("stt_backend") or "")
    return bool(
        note.get("needs_review")
        or note.get("category") == "UNKNOWN"
        or backend.startswith("stt-")
        or "low confidence" in backend
    )


def merge_triage(current: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    """Fields to store when a transcription finishes. The priority is raised or kept, never lowered."""
    merged = {k: v for k, v in _public(result).items() if k != "matched_keywords"}
    score = max(int(current.get("urgency_score") or 0), int(result["urgency_score"]))
    merged["urgency_score"], merged["urgency_level"] = score, _level(score)
    return merged


def transcribe_detailed(
    *,
    audio_path: str = "",
    text_override: str = "",
    nepali_override: str = "",
    language: str = "ne",
) -> dict[str, Any]:
    """transcribe_and_triage() plus `needs_review` and `review_reason`. Never raises for bad audio."""
    transcript_ne, transcript_en = _spoken(nepali_override), _spoken(text_override)
    backend = "local-text"
    doubts: list[str] = []
    from_audio = False

    if not (transcript_ne or transcript_en):
        if not audio_path:
            return _review_result("stt-no-audio", "no recording or text was received")
        is_mp3 = audio_path.lower().endswith(".mp3") and os.path.isfile(audio_path)
        if not is_mp3:
            wav = validate_wav(audio_path)
            if not wav["ok"]:
                return _review_result("stt-bad-audio", wav["reason"])
            if wav["silent"]:
                return _review_result("stt-no-speech", "the line was silent, the caller may be unable to speak")
            if wav["truncated"]:
                doubts.append("the recording was cut off")
            if wav["duration_sec"] > _max_audio_sec():
                doubts.append(f"only the first {_max_audio_sec():.0f} seconds were transcribed")
        lang = _LANGUAGES.get(re.split(r"[-_]", str(language or "ne").strip().lower())[0], "ne")
        try:
            stt = _transcribe_via_faster_whisper(audio_path, language=lang)
        except _SttUnavailable:
            return _review_result("stt-unavailable", "the speech model is not ready on this server")
        except _SttBusy:
            return _review_result("stt-busy", "the speech engine is busy")
        except Exception as exc:
            _set_error(f"Transcription failed ({type(exc).__name__})")
            log.exception("Transcription failed")
            return _review_result("stt-failed", "the speech engine failed")
        if stt is None:
            return _review_result("stt-unavailable", "speech recognition is not installed on this server")
        text = str(stt["text"]).strip()
        doubts += stt.get("doubts", [])
        if not _tokens(text):
            return _review_result("stt-no-speech", "no clear speech was heard, the caller may be unable to speak")
        from_audio, backend = True, stt["backend"]
        if stt.get("language", lang) == "en":
            transcript_en = text
        else:
            transcript_ne = text

    # A newline keeps the two texts in separate clauses, so one cannot negate the other.
    triage = analyze_emergency_text("\n".join(p for p in (transcript_ne, transcript_en) if p))
    score, summary = triage["urgency_score"], triage["summary"]
    needs_review, reason = triage["needs_review"], ""
    if needs_review:
        reason = "only negated emergency words" if triage["negated_keywords"] else "no known emergency words"
        if from_audio:  # the words may simply have been misheard
            score = max(score, _UNCLASSIFIED_AUDIO_SCORE)
    if doubts:
        needs_review, reason = True, "; ".join(doubts)
        score = max(score, _LOW_CONFIDENCE_SCORE)
        backend += " (low confidence)"
        summary = f"Check the recording ({reason}): {summary}"
    return {
        "transcript_ne": transcript_ne,
        "transcript_en": transcript_en,
        "summary": summary,
        "category": triage["category"],
        "urgency_score": score,
        "urgency_level": _level(score),
        "matched_keywords": triage["matched_keywords"],
        "stt_backend": backend,
        "needs_review": needs_review,
        "review_reason": reason,
    }


def transcribe_and_triage(
    *,
    audio_path: str = "",
    text_override: str = "",
    nepali_override: str = "",
    language: str = "ne",
) -> dict[str, Any]:
    """Transcribe caller audio locally and suggest an urgency. Blocks while transcribing.

    Request handlers should prefer TranscriptionWorker. The key set is fixed because callers
    pass it straight to Database.add_triage_note().
    """
    return _public(
        transcribe_detailed(
            audio_path=audio_path,
            text_override=text_override,
            nepali_override=nepali_override,
            language=language,
        )
    )


# --------------------------------------------------------------------------- background worker


class TranscriptionJob:
    """Handle returned by TranscriptionWorker.submit()."""

    def __init__(self, audio_path: str, language: str, context: Any, on_result: Callable[..., Any] | None) -> None:
        self.audio_path = audio_path
        self.language = language
        self.context = context
        self.on_result = on_result
        self.status = "queued"  # queued, running, done, rejected, cancelled
        self.result: dict[str, Any] | None = None
        self._finished = threading.Event()

    @property
    def accepted(self) -> bool:
        return self.status != "rejected"

    def wait(self, timeout: float | None = None) -> dict[str, Any] | None:
        """The result, or None if it is not ready in time."""
        self._finished.wait(timeout)
        return self.result

    def _finish(self, status: str, result: dict[str, Any]) -> None:
        self.result = result
        self.status = status
        self._finished.set()


class TranscriptionWorker:
    """Runs transcriptions on one background thread behind a bounded queue.

    submit() returns at once in every case. on_result(job, result) runs on the worker thread,
    exactly once per finished job; result has the transcribe_detailed() keys. A rejected
    (queue full) or cancelled (stop) job carries a needs-review result in job.result and does
    not call on_result: the note stored from pending_triage() already says the right thing.
    """

    def __init__(
        self,
        on_result: Callable[[TranscriptionJob, dict[str, Any]], Any] | None = None,
        *,
        max_queue: int = 64,
        transcribe: Callable[..., dict[str, Any]] = transcribe_detailed,
    ) -> None:
        self._on_result = on_result
        self._transcribe = transcribe
        self._queue: queue.Queue[TranscriptionJob | None] = queue.Queue(maxsize=max(1, max_queue))
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stopping = False
        self._running_since: float | None = None
        self._counts = {"completed": 0, "rejected": 0, "callback_errors": 0}

    def submit(
        self,
        audio_path: str,
        *,
        language: str = "ne",
        context: Any = None,
        on_result: Callable[[TranscriptionJob, dict[str, Any]], Any] | None = None,
    ) -> TranscriptionJob:
        job = TranscriptionJob(audio_path, language, context, on_result or self._on_result)
        with self._lock:
            if not self._stopping:
                try:
                    self._queue.put_nowait(job)
                    self._ensure_thread()
                    return job
                except queue.Full:
                    pass
            self._counts["rejected"] += 1
        log.warning("Transcription queue is full or stopping; the recording needs a person")
        job._finish("rejected", _review_result("stt-busy", "too many recordings are waiting"))
        return job

    def warm_up(self) -> None:
        """Load the model in the background so the first call does not pay for it."""

        def run() -> None:
            try:
                _get_whisper_model()
            except Exception as exc:
                log.warning("Speech model is not ready: %s", exc)

        threading.Thread(target=run, name="vani-stt-warmup", daemon=True).start()

    def stats(self) -> dict[str, Any]:
        """For health checks. `running_sec` growing without end means the engine hangs."""
        since = self._running_since
        with self._lock:
            return {
                "queued": self._queue.qsize(),
                "capacity": self._queue.maxsize,
                "running_sec": round(time.monotonic() - since, 1) if since is not None else 0.0,
                **self._counts,
            }

    def stop(self, timeout: float = 5.0) -> bool:
        """Cancel queued jobs and wait for the running one. True if the thread has ended."""
        with self._lock:
            self._stopping = True
            thread = self._thread
            while True:
                try:
                    job = self._queue.get_nowait()
                except queue.Empty:
                    break
                if job is not None:
                    job._finish("cancelled", _review_result("stt-cancelled", "the server was stopping"))
            self._queue.put_nowait(None)
        if thread is None or thread is threading.current_thread():
            return thread is None
        thread.join(timeout)
        return not thread.is_alive()

    def _ensure_thread(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run, name="vani-stt", daemon=True)
            self._thread.start()

    def _run(self) -> None:
        while True:
            job = self._queue.get()
            if job is None:
                return
            job.status = "running"
            self._running_since = time.monotonic()
            try:
                result = self._transcribe(audio_path=job.audio_path, language=job.language)
            except Exception:
                log.exception("Transcription job failed")
                result = _review_result("stt-failed", "the speech engine failed")
            self._running_since = None
            if job.on_result is not None:
                try:
                    job.on_result(job, result)
                except Exception:
                    log.exception("Could not store a transcription result")
                    with self._lock:
                        self._counts["callback_errors"] += 1
            with self._lock:
                self._counts["completed"] += 1
            job._finish("done", result)
