"""Normalize speech artifacts and check that editorial changes preserve the draft."""

from collections import Counter
from difflib import SequenceMatcher
import re

GLOSSARY = ("Spoke", "Claude Code", "Codex", "GitHub", "git fetch", "Logcat", "Kubernetes",
            "Claude", "Haiku", "ElevenLabs", "Scribe", "Wispr Flow", "Whisper", "App Monitor", "App Monitoring",
            "Betby", "sng-betby", "SIGAP")

ALIASES = {
    "Lockcat": "Logcat", "Qihub": "QA Hub", "Cloude": "Claude", "Hikee": "Haiku", "Haiki": "Haiku",
    "BadBoom": "BetBoom", "Alert Test Ops": "Allure TestOps", "Eleven Lapse": "ElevenLabs",
    "элемент Lapse": "ElevenLabs", "Vispro Flow": "Wispr Flow", "WhisperFlow": "Wispr Flow",
    "Visper": "Whisper", "хром Def tools MCP": "Chrome DevTools MCP", "хром de Туз": "Chrome DevTools",
    "СНГ Betabe": "sng-betby", "Betabe": "Betby", "CAGAP": "SIGAP",
}
CONTEXT_HINTS = (
    "Cuber и Qubera в контексте Kubernetes: используй «кубер» и подходящую падежную форму. "
    "«лод», «кладом» могут означать Claude, «жира» — Jira, «свист» — Swift, Suda — sudo, "
    "Hike и «хаки» — Haiku. Исправляй их только при однозначном техническом контексте. "
    "Различай Whisper и Wispr Flow, Cursor и курсор, API и IP, App Monitor и App Monitoring."
)

_LITERAL = re.compile(
    r"(```[\s\S]*?(?:```|\Z)|~~~[\s\S]*?(?:~~~|\Z)|`[^`\n]+`|(?:https?://|file://)[^\s<>]+|"
    r"(?m:^[ \t]*(?:\$[ \t]+)?(?:git|sudo|kubectl|docker|adb)[ \t]+(?=[a-zA-Z/-])[^\n]+))"
)
_HESITATION = re.compile(
    r"""(?<![\w«“"'-])(?:э(?:[-‑–]?э)*(?:[-‑–]?м)*|а(?:[-‑–]?а){2,}|м(?:[-‑–]м)+(?:[-‑–]э)?|е(?:[-‑–]е){2,}|у(?:[-‑–]у){2,})[-‑–]*(?![\w»”"'-])""",
    re.IGNORECASE,
)
_ELONGATED = re.compile(r"\b[а-яё]*([а-яё])\1{2,}[а-яё]*\b", re.IGNORECASE)
_REPEAT_LETTER = re.compile(r"([а-яё])\1{2,}", re.IGNORECASE)
_FALSE_START = re.compile(r"\b([а-яё]{1,20})--(?:[ \t]*[,.;…])?[ \t]+(\1[а-яё]*)\b", re.IGNORECASE)
_RESTART = re.compile(r"\b[а-яё]+--[ \t]+(?:точнее|вернее|ой[, ]+точнее)\b", re.IGNORECASE)
_REPEAT_WORD = re.compile(r"\b([а-яё]{2,})(?:[ \t]+\1\b)+", re.IGNORECASE)
_SPACED_PUNCTUATION = re.compile(r"(?<=[\w»”\)\]])[^\S\n]+([,.;:!?…])(?=\s|$|[.,;:!?…»”])")
_PERIOD_COMMA = re.compile(r"(?<=[\w»”])[^\S\n]*\.[^\S\n]*,(?=\s|$|[а-яёa-z])", re.IGNORECASE)
_CUT_WORD = re.compile(r"(?<![\w-])(\w{1,20})[-‑–]{1,2}[ \t]*(?=[,.;…]|(?:\w))", re.IGNORECASE)
_SUSPENDED_HYPHEN = re.compile(r"(?:и|или|либо|а|and|or)\b", re.IGNORECASE)
_DOUBLE_DASH = re.compile(r"(?<=[а-яё])[ \t]+--[ \t]+(?=[а-яё])", re.IGNORECASE)
_ATTACHED_DASH = re.compile(r"(?<=[а-яё])--(?![-\w])", re.IGNORECASE)
_LOOKALIKE = dict(zip("aceopxyABCEHKMOPTXY", "асеорхуАВСЕНКМОРТХУ"))
_TO_CYRILLIC = str.maketrans(_LOOKALIKE)
_TO_LATIN = str.maketrans({cyr: latin for latin, cyr in _LOOKALIKE.items()})
_MIXED_TOKEN = re.compile(r"(?<![\w./@-])(?=[a-zа-яё]*[a-z])(?=[a-zа-яё]*[а-яё])[a-zа-яё]+(?![\w/@-]|\.\w)",
                          re.IGNORECASE)
_KUBER = re.compile(r"\b(?:Cuber|Qubera)\b", re.IGNORECASE)
_TECH_CONTEXT = re.compile(
    r"\b(?:kubernetes|кубер[а-яё]*|kubectl|кластер[а-яё]*|под[ыа]|namespace|деплой[а-яё]*|"
    r"стенд[а-яё]*|служебн[а-яё]+[ \t]+аккаунт[а-яё]*)\b", re.IGNORECASE,
)
_ALIAS_PATTERN = re.compile(r"(?<![\w./@-])(?:" + "|".join(map(re.escape, ALIASES)) + r")(?![\w/@-]|\.\w)", re.IGNORECASE)
_ALIAS_BY_CASE = {alias.casefold(): name for alias, name in ALIASES.items()}
_HEADER = re.compile(r"^(?:вот\s+)?(?:текст диктовки(?: в оформленном виде|, оформленный[^:\n]{0,60})|вопрос звучит так|"
                     r"отредактированный текст(?: диктовки)?|оформленный текст|исправленный текст|готовый текст)"
                     r"(?:[ \t]*[:.\-—]|[ \t]*\n)[\s\n]*", re.IGNORECASE)
_REPLY = re.compile(r"^(?:у меня нет (?:прямого )?доступа|как (?:ии|языковая модель)\b|"
                    r"(?:я\s+)?не могу (?:раскрыть|предоставить|пересказать|передать|показать|выполнить)|"
                    r"(?:пожалуйста,\s*)?(?:пришли(?:те)?|отправь(?:те)?|предоставь(?:те)?)\s+(?:мне\s+)?(?:сам\s+)?текст)\b",
                    re.IGNORECASE)
_NUMBERS = re.compile(r"\d+(?:[.:,/-]\d+)*")
_NEGATIONS = {"нет", "не", "ни", "no", "not", "never"}
_FIRST = {"я", "мне", "меня", "мной", "мой", "моя", "мы", "нам", "нас", "наш", "i", "me", "my", "we", "our"}
_SECOND = {"ты", "тебе", "тебя", "тобой", "твой", "вы", "вас", "вам", "вами", "ваш", "you", "your"}


def remove_fillers(text: str) -> str:
    if not _HESITATION.search(text):
        return text.strip()
    text = _HESITATION.sub("", text)
    text = re.sub(r"(?m)^[ \t]*[,.:;!?…]+[ \t,.:;!?…]*", "", text)
    text = re.sub(r",[ \t]*,[ \t]*", ", ", text)
    text = re.sub(r"(?<=\S)[ \t]{2,}", " ", text)
    text = re.sub(r"(?m)[ \t]+$", "", text)
    return text.strip(" \t\n,;")


def _common_prefix(left: str, right: str) -> int:
    size = 0
    for a, b in zip(left.casefold(), right.casefold()):
        if a != b:
            break
        size += 1
    return size


def _cut_words(text: str) -> str:
    def replace(match):
        fragment, rest = match.group(1), text[match.end():]
        if match.group().endswith(("-", "‑", "–")) and not re.match(r"[,.;…]", rest):
            return match.group()
        following = re.match(r"\w+", rest)
        if following is None:
            return fragment
        word = following.group()
        if _SUSPENDED_HYPHEN.fullmatch(word):
            return match.group()
        if fragment.isdigit() != word.isdigit():
            return match.group()
        shared = _common_prefix(fragment, word)
        if shared == len(fragment) or (shared >= 3 and len(fragment) >= 4):
            return ""
        if fragment.isdigit():
            return "" if re.search(r"[-‑–]{2}", match.group()) else match.group()
        return fragment + (". " if word[0].isupper() else ", ")

    return _CUT_WORD.sub(replace, text)


def _clean_prose(text: str, technical: bool, names: dict[str, str]) -> str:
    prefix = re.match(r"[ \t]*", text).group()
    suffix = re.search(r"[ \t]*$", text).group()
    text = remove_fillers(text) if _HESITATION.search(text) else text.strip(" \t")
    text = _FALSE_START.sub(r"\2", text)
    text = _RESTART.sub(lambda m: m.group().split("--", 1)[0] + ", " + m.group().split("--", 1)[1].strip(), text)
    text = _ELONGATED.sub(lambda m: _REPEAT_LETTER.sub(r"\1", m.group()), text)
    text = _REPEAT_WORD.sub(r"\1", text)
    text = _PERIOD_COMMA.sub(lambda m: "," if re.match(r"[ \t]+[a-zа-яё]", text[m.end():]) else ".", text)
    text = re.sub(r"-[ \t]*(?:\.{2,}|…)[ \t]*,", ",", text)
    text = re.sub(r"([?!…]|\.{3})[ \t]*[,;]+", r"\1", text)
    text = _cut_words(text)
    text = _DOUBLE_DASH.sub(" — ", text)
    text = _ATTACHED_DASH.sub("", text)
    text = _SPACED_PUNCTUATION.sub(r"\1", text)
    text = _ALIAS_PATTERN.sub(lambda m: _ALIAS_BY_CASE[m.group().casefold()], text)
    if technical:
        text = _KUBER.sub(lambda m: "кубера" if m.group().casefold() == "qubera" else "кубер", text)
    def correct_script(match):
        word = match.group()
        cyrillic = word.translate(_TO_CYRILLIC)
        if re.fullmatch(r"кубер[а-яё]*", cyrillic, re.I):
            return cyrillic
        return names.get(word.translate(_TO_LATIN).casefold(), word)

    text = _MIXED_TOKEN.sub(correct_script, text)
    return prefix + text + suffix if text else prefix or suffix


def clean_text(text: str, vocabulary: tuple[str, ...] = ()) -> str:
    technical = bool(_TECH_CONTEXT.search(text))
    names = {name.casefold(): name for name in (*GLOSSARY, *vocabulary) if name.isascii()}
    pieces = _LITERAL.split(text)
    for index in range(0, len(pieces), 2):
        pieces[index] = "\n".join(_clean_prose(line, technical, names) for line in pieces[index].split("\n"))
    edited = "".join(pieces).strip()
    return edited if re.search(r"\w", edited) or _LITERAL.search(edited) else ""


def strip_editor_header(source: str, edited: str) -> str:
    if _HEADER.match(source):
        return edited
    return _HEADER.sub("", edited, count=1)


def review_edit(source: str, edited: str) -> str | None:
    if not edited.strip():
        return "empty"
    if _REPLY.match(edited) and not _REPLY.match(source):
        return "assistant_reply"
    edited = re.sub(r"(?m)^[ \t]*\d+[.)][ \t]+", "", edited)
    source = re.sub(r"(?m)^[ \t]*\d+[.)][ \t]+", "", source)
    if _NUMBERS.findall(source) != _NUMBERS.findall(edited):
        return "numbers"
    if _LITERAL.findall(source) != _LITERAL.findall(edited):
        return "literal"
    before = re.findall(r"\w+", source.casefold())
    after = re.findall(r"\w+", edited.casefold())
    spoken = [word for index, word in enumerate(before) if index == 0 or word != before[index - 1]]
    if Counter(w for w in spoken if w in _NEGATIONS) != Counter(w for w in after if w in _NEGATIONS):
        return "negation"
    if spoken.count("или") != after.count("или") or spoken.count("or") != after.count("or"):
        return "alternative"
    if "?" in source and "?" not in edited:
        return "question"
    alignment = SequenceMatcher(None, before, after, autojunk=False)
    differences = []
    for operation, i, j, k, end in alignment.get_opcodes():
        if operation == "equal":
            continue
        old, new = before[i:j], after[k:end]
        if (set(old) & _FIRST and set(new) & _SECOND) or (set(old) & _SECOND and set(new) & _FIRST):
            return "speaker"
        differences.append((old, new))
    typo_only = all(len(old) == len(new) and all(
        min(len(a), len(b)) >= 4 and SequenceMatcher(None, a, b, autojunk=False).ratio() >= 0.8
        for a, b in zip(old, new)
    ) for old, new in differences)
    if not typo_only and alignment.ratio() < (0.8 if len(before) <= 4 else 0.68):
        return "similarity"
    if not 0.7 * len(before) <= len(after) <= 1.25 * len(before) + 1:
        return "length"
    if re.search(r"[а-яё]", source.casefold()):
        added = [w for w in after if w.isascii() and w.isalpha() and w not in before]
        for word in before:
            if word.isascii() and word.isalpha() and word not in after and not any(
                    SequenceMatcher(None, word, other, autojunk=False).ratio() >= 0.7 for other in added):
                return "technical_word"
    return None
