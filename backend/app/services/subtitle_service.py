"""Bounded transcript-to-subtitle conversion and ASS rendering helpers."""

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
import math
import re
from typing import Any, Literal


MAX_SUBTITLE_SEGMENTS = 10_000
MAX_SUBTITLE_WORDS = 50_000
MAX_SUBTITLE_TEXT_CHARS = 2_000_000
MAX_SUBTITLE_OUTPUT_BYTES = 4 * 1024 * 1024
MAX_SUBTITLE_SEGMENT_CHARS = 4_000
MAX_SUBTITLE_WORD_CHARS = 500
MAX_CAPTION_CHARS = 42
MAX_CAPTION_SECONDS = 4.5
MAX_WORD_GAP_SECONDS = 0.8

SubtitleTemplateId = Literal["clean", "bold", "highlight"]
TEMPLATE_NAMES = {
    "clean": "Clean",
    "bold": "Bold",
    "highlight": "Highlight",
}
_HEX_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")
_SEGMENT_TOKEN = re.compile(r"\S+")


class SubtitleValidationError(ValueError):
    """The transcript, clip interval, subtitle configuration, or output is invalid."""


def _finite(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except (OverflowError, ValueError):
        return False


@dataclass(frozen=True)
class SubtitleTemplateSettings:
    font_size: int = 48
    margin_vertical: int = 110
    margin_horizontal: int = 48
    text_color: str = "#FFFFFF"
    highlight_color: str = "#00D7FF"
    outline_width: int = 3
    background: bool = False
    background_color: str = "#101010"
    background_opacity: int = 65
    alignment: int = 2

    def __post_init__(self) -> None:
        if isinstance(self.font_size, bool) or not isinstance(self.font_size, int) or not 24 <= self.font_size <= 80:
            raise SubtitleValidationError("Subtitle font size must be between 24 and 80.")
        if isinstance(self.margin_vertical, bool) or not isinstance(self.margin_vertical, int) or not 40 <= self.margin_vertical <= 320:
            raise SubtitleValidationError("Subtitle vertical margin must be between 40 and 320.")
        if isinstance(self.margin_horizontal, bool) or not isinstance(self.margin_horizontal, int) or not 20 <= self.margin_horizontal <= 120:
            raise SubtitleValidationError("Subtitle horizontal margin must be between 20 and 120.")
        if isinstance(self.outline_width, bool) or not isinstance(self.outline_width, int) or not 0 <= self.outline_width <= 6:
            raise SubtitleValidationError("Subtitle outline width must be between zero and six.")
        if not isinstance(self.background, bool):
            raise SubtitleValidationError("Subtitle background setting must be a boolean.")
        if isinstance(self.background_opacity, bool) or not isinstance(self.background_opacity, int) or not 0 <= self.background_opacity <= 100:
            raise SubtitleValidationError("Subtitle background opacity must be between zero and 100.")
        if (
            isinstance(self.alignment, bool)
            or not isinstance(self.alignment, int)
            or self.alignment not in {2, 5, 8}
        ):
            raise SubtitleValidationError("Subtitle alignment must be bottom, middle, or top center.")
        if (
            not isinstance(self.text_color, str)
            or not isinstance(self.highlight_color, str)
            or not isinstance(self.background_color, str)
            or not _HEX_COLOR.fullmatch(self.text_color)
            or not _HEX_COLOR.fullmatch(self.highlight_color)
            or not _HEX_COLOR.fullmatch(self.background_color)
        ):
            raise SubtitleValidationError("Subtitle colors must use #RRGGBB notation.")


@dataclass(frozen=True)
class _Word:
    start: float
    end: float
    text: str
    char_start: int
    char_end: int


@dataclass
class _Cue:
    start: float
    end: float
    text: str
    words: list[_Word]


@dataclass
class SubtitleDocument:
    source_duration: float
    clip_start: float
    clip_end: float
    cues: list[_Cue]
    warnings: Counter[str]

    @property
    def mode(self) -> str:
        has_words = any(cue.words for cue in self.cues)
        has_segments = any(not cue.words for cue in self.cues)
        if has_words and has_segments:
            return "mixed"
        return "word" if has_words else "segment"

    def to_dict(
        self,
        template_id: str = "clean",
        settings: SubtitleTemplateSettings | None = None,
    ) -> dict[str, Any]:
        cues = []
        for cue in self.cues:
            cues.append({
                "start": cue.start,
                "end": cue.end,
                "text": cue.text,
                "words": [
                    {"start": word.start, "end": word.end, "text": word.text}
                    for word in cue.words
                ],
            })
        srt = _to_srt(self.cues)
        return {
            "format": "srt",
            "mode": self.mode,
            "template": {
                "id": template_id,
                "name": TEMPLATE_NAMES[template_id],
                "settings": {
                    "font_size": settings.font_size,
                    "margin_vertical": settings.margin_vertical,
                    "margin_horizontal": settings.margin_horizontal,
                    "text_color": settings.text_color,
                    "highlight_color": settings.highlight_color,
                    "outline_width": settings.outline_width,
                    "background": settings.background,
                    "background_color": settings.background_color,
                    "background_opacity": settings.background_opacity,
                    "alignment": settings.alignment,
                } if settings is not None else None,
            },
            "clip_duration": self.clip_end - self.clip_start,
            "cue_count": len(self.cues),
            "warnings": [
                {"code": code, "count": count}
                for code, count in sorted(self.warnings.items())
            ],
            "cues": cues,
            "srt": srt,
        }


def prepare_subtitles(
    transcript: Mapping[str, Any],
    *,
    clip_start: float = 0.0,
    clip_end: float | None = None,
) -> SubtitleDocument:
    """Validate and prepare word-timed caption cues, falling back to segments."""
    if not isinstance(transcript, Mapping):
        raise SubtitleValidationError("Transcription must be an object.")
    duration = transcript.get("duration")
    if not _finite(duration) or duration <= 0:
        raise SubtitleValidationError("Transcription duration must be finite and positive.")
    duration = float(duration)
    if clip_end is None:
        clip_end = duration
    if not _finite(clip_start) or not _finite(clip_end):
        raise SubtitleValidationError("Clip boundaries must be finite numbers.")
    clip_start, clip_end = float(clip_start), float(clip_end)
    if clip_start < 0 or clip_start >= duration or clip_end <= clip_start:
        raise SubtitleValidationError("Clip boundaries are invalid.")

    raw_segments = transcript.get("segments")
    if not isinstance(raw_segments, list):
        raise SubtitleValidationError("Transcription segments must be a list.")
    if len(raw_segments) > MAX_SUBTITLE_SEGMENTS:
        raise SubtitleValidationError("Transcription contains too many segments.")
    total_chars = sum(
        len(item.get("text", ""))
        for item in raw_segments
        if isinstance(item, Mapping) and isinstance(item.get("text", ""), str)
    )
    if total_chars > MAX_SUBTITLE_TEXT_CHARS:
        raise SubtitleValidationError("Transcript text exceeds the subtitle size limit.")

    warnings: Counter[str] = Counter()
    segments: list[tuple[float, float, str, Any]] = []
    seen: set[tuple[float, float, str]] = set()
    word_count = 0
    total_word_chars = 0
    for raw in raw_segments:
        if not isinstance(raw, Mapping):
            warnings["invalid_segment"] += 1
            continue
        start, end, text = raw.get("start"), raw.get("end"), raw.get("text")
        if not _finite(start) or not _finite(end) or not isinstance(text, str):
            warnings["invalid_segment"] += 1
            continue
        if len(text) > MAX_SUBTITLE_SEGMENT_CHARS:
            warnings["segment_text_too_long"] += 1
            continue
        if not text.strip():
            warnings["empty_segment"] += 1
            continue
        try:
            text.encode("utf-8")
        except UnicodeEncodeError:
            warnings["invalid_segment"] += 1
            continue
        if start < 0 or end <= start or start >= duration:
            warnings["invalid_segment_time"] += 1
            continue
        end = min(float(end), duration)
        if end <= start:
            warnings["invalid_segment_time"] += 1
            continue
        if end < raw.get("end"):
            warnings["segment_clipped_to_duration"] += 1
        identity = (float(start), end, text)
        if identity in seen:
            warnings["duplicate_segment"] += 1
            continue
        seen.add(identity)
        words = raw.get("words")
        if words is not None and not isinstance(words, list):
            warnings["invalid_word_list"] += 1
        if isinstance(words, list):
            word_count += len(words)
            if word_count > MAX_SUBTITLE_WORDS:
                raise SubtitleValidationError("Transcription contains too many words.")
            total_word_chars += sum(
                len(word.get("word", ""))
                for word in words
                if isinstance(word, Mapping) and isinstance(word.get("word", ""), str)
            )
            if total_word_chars > MAX_SUBTITLE_TEXT_CHARS:
                raise SubtitleValidationError("Transcription word text exceeds the subtitle size limit.")
        segments.append((float(start), end, text, words))

    segments.sort(key=lambda item: (item[0], item[1], item[2].casefold()))
    latest_segment_end = -math.inf
    for start, end, _, _ in segments:
        if start < latest_segment_end:
            warnings["overlapping_segments"] += 1
        latest_segment_end = max(latest_segment_end, end)
    cues: list[_Cue] = []
    for start, end, text, raw_words in segments:
        visible_start = max(start, clip_start)
        visible_end = min(end, clip_end)
        if visible_end <= visible_start:
            continue
        words = _normalize_words(raw_words, text, start, end, duration, clip_start, clip_end, warnings)
        if words:
            cues.extend(_group_words(text, words))
        else:
            if isinstance(raw_words, list) and raw_words:
                warnings["word_timestamps_unusable"] += 1
            chunks = _split_caption_text(text)
            if len(chunks) > 1:
                warnings["long_segment_split_for_layout"] += 1
            total_chars = sum(len(chunk) for chunk in chunks)
            elapsed_chars = 0
            visible_duration = visible_end - visible_start
            for chunk in chunks:
                chunk_start = visible_start + visible_duration * elapsed_chars / total_chars
                elapsed_chars += len(chunk)
                chunk_end = visible_start + visible_duration * elapsed_chars / total_chars
                cues.append(_Cue(chunk_start - clip_start, chunk_end - clip_start, chunk, []))

    cues.sort(key=lambda cue: (cue.start, cue.end, cue.text))
    for index in range(len(cues) - 1):
        cue, following = cues[index], cues[index + 1]
        if cue.end > following.start:
            cue.end = following.start
            cue.words = [word for word in cue.words if word.start < cue.end]
            if cue.words and cue.words[-1].end > cue.end:
                last = cue.words[-1]
                cue.words[-1] = _Word(last.start, cue.end, last.text, last.char_start, last.char_end)
            warnings["overlapping_cues_trimmed"] += 1
    cues = [cue for cue in cues if cue.end > cue.start]
    representable_cues = []
    for cue in cues:
        if round(cue.end * 1000) <= round(cue.start * 1000):
            warnings["cue_below_srt_precision"] += 1
            continue
        representable_cues.append(cue)
    cues = representable_cues
    if len(cues) > MAX_SUBTITLE_WORDS:
        raise SubtitleValidationError("Subtitle output contains too many cues.")

    document = SubtitleDocument(duration, clip_start, clip_end, cues, warnings)
    _check_output_size(_to_srt(cues))
    return document


def generate_subtitles(
    transcript: Mapping[str, Any],
    *,
    clip_start: float = 0.0,
    clip_end: float | None = None,
    template_id: str = "clean",
    settings: SubtitleTemplateSettings | None = None,
) -> dict[str, Any]:
    _validate_template_id(template_id)
    return prepare_subtitles(
        transcript, clip_start=clip_start, clip_end=clip_end
    ).to_dict(template_id, settings)


def render_ass(
    document: SubtitleDocument,
    template_id: str,
    settings: SubtitleTemplateSettings | None = None,
) -> str:
    """Build an ASS subtitle script with timestamped active-word events."""
    _validate_template_id(template_id)
    style = settings or SubtitleTemplateSettings()
    primary = _ass_color(style.text_color)
    active = _ass_color(style.highlight_color)
    bold = template_id in {"bold", "highlight"}
    outline = style.outline_width
    border_style = 3 if style.background else 1
    background = _ass_color(style.background_color, round((100 - style.background_opacity) * 255 / 100))
    style_line = (
        f"Style: Default,Arial,{style.font_size},{primary},&H000000FF,&H00101010,{background},"
        f"{int(bold)},0,0,0,100,100,0,0,{border_style},{outline},1,{style.alignment},"
        f"{style.margin_horizontal},{style.margin_horizontal},{style.margin_vertical},1"
    )
    lines = [
        # Smart wrapping keeps cues within the renderer's configured safe margins.
        "[Script Info]", "ScriptType: v4.00+", "PlayResX: 720", "PlayResY: 1280", "WrapStyle: 0", "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        style_line, "", "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    output_bytes = sum(len((line + "\n").encode("utf-8")) for line in lines)

    def append(line: str) -> None:
        nonlocal output_bytes
        output_bytes += len((line + "\n").encode("utf-8"))
        if output_bytes > MAX_SUBTITLE_OUTPUT_BYTES:
            raise SubtitleValidationError("Subtitle output exceeds the size limit.")
        lines.append(line)

    for cue in document.cues:
        caption_size = _fit_ass_caption_size(cue.text, style)
        line_capacity = _ass_line_capacity(style, caption_size)
        font_override = f"{{\\fs{caption_size}}}" if caption_size != style.font_size else ""
        if template_id == "highlight" and cue.words:
            for index, word in enumerate(cue.words):
                end = word.end
                if index + 1 < len(cue.words):
                    following_start = cue.words[index + 1].start
                    if following_start - end <= 0.12:
                        end = max(end, following_start)
                    else:
                        end = min(end, following_start)
                end = min(end, cue.end)
                if end <= word.start or round(end * 100) <= round(word.start * 100):
                    continue
                text = font_override + _highlight_text(cue.text, word, primary, active, bold, line_capacity)
                append(_dialogue(word.start, end, text))
        else:
            if round(cue.end * 100) <= round(cue.start * 100):
                continue
            append(_dialogue(cue.start, cue.end, font_override + _wrap_ass_text(cue.text, line_capacity)))
    return "\n".join(lines) + "\n"


def _normalize_words(
    raw_words: Any,
    segment_text: str,
    segment_start: float,
    segment_end: float,
    duration: float,
    clip_start: float,
    clip_end: float,
    warnings: Counter[str],
) -> list[_Word]:
    if not isinstance(raw_words, list) or not raw_words:
        return []
    found: list[tuple[float, float, str]] = []
    for raw in raw_words:
        if not isinstance(raw, Mapping):
            warnings["invalid_word"] += 1
            continue
        start, end, text = raw.get("start"), raw.get("end"), raw.get("word")
        if not _finite(start) or not _finite(end) or not isinstance(text, str):
            warnings["invalid_word"] += 1
            continue
        text = text.strip()
        if not text or len(text) > MAX_SUBTITLE_WORD_CHARS:
            warnings["invalid_word"] += 1
            continue
        if start < 0 or end <= start or start >= duration:
            warnings["invalid_word_time"] += 1
            continue
        start = max(float(start), segment_start, clip_start)
        end = min(float(end), segment_end, duration, clip_end)
        if end <= start:
            warnings["invalid_word_time"] += 1
            continue
        found.append((start, end, text))
    found.sort(key=lambda item: (item[0], item[1], item[2].casefold()))

    aligned: list[_Word] = []
    cursor = 0
    for start, end, word_text in found:
        word_signature = _word_signature(word_text)
        match = next((
            token for token in _SEGMENT_TOKEN.finditer(segment_text, cursor)
            if _word_signature(token.group()) == word_signature
        ), None)
        if match is None or not word_signature:
            warnings["word_alignment_fallback"] += 1
            return []
        char_start = match.start()
        char_end = match.end()
        cursor = char_end
        visible_start = max(start, clip_start) - clip_start
        visible_end = min(end, clip_end) - clip_start
        if visible_end <= visible_start:
            continue
        aligned.append(_Word(visible_start, visible_end, word_text, char_start, char_end))

    for index in range(len(aligned) - 1):
        current, following = aligned[index], aligned[index + 1]
        if current.end > following.start:
            aligned[index] = _Word(
                current.start, following.start, current.text, current.char_start, current.char_end
            )
            warnings["overlapping_words_trimmed"] += 1
    return [word for word in aligned if word.end > word.start]


def _word_signature(value: str) -> str:
    return "".join(char for char in value.casefold() if char.isalnum() or char == "_")


def _group_words(text: str, words: list[_Word]) -> list[_Cue]:
    groups: list[list[_Word]] = []
    current: list[_Word] = []
    for word in words:
        if current:
            previous = current[-1]
            proposed_text_length = word.char_end - current[0].char_start
            gap = word.start - previous.end
            sentence_end = text[previous.char_end - 1:previous.char_end] in ".!?\u3002\uff01\uff1f"
            too_long = proposed_text_length > MAX_CAPTION_CHARS
            too_long_duration = word.end - current[0].start > MAX_CAPTION_SECONDS
            if sentence_end or too_long or too_long_duration or gap > MAX_WORD_GAP_SECONDS:
                groups.append(current)
                current = []
        current.append(word)
    if current:
        groups.append(current)
    return [
        _Cue(
            group[0].start,
            group[-1].end,
            text[group[0].char_start:group[-1].char_end],
            [
                _Word(
                    word.start, word.end, word.text,
                    word.char_start - group[0].char_start,
                    word.char_end - group[0].char_start,
                )
                for word in group
            ],
        )
        for group in groups
    ]


def _split_caption_text(text: str) -> list[str]:
    """Bound one subtitle cue while preserving every character and whitespace."""
    chunks: list[str] = []
    current = ""
    for token in re.findall(r"\s+|\S+", text):
        while len(token) > MAX_CAPTION_CHARS:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(token[:MAX_CAPTION_CHARS])
            token = token[MAX_CAPTION_CHARS:]
        if current and len(current) + len(token) > MAX_CAPTION_CHARS:
            chunks.append(current)
            current = ""
        current += token
    if current:
        chunks.append(current)
    return chunks or [text]


def _to_srt(cues: list[_Cue]) -> str:
    blocks = []
    for index, cue in enumerate(cues, start=1):
        blocks.append(
            f"{index}\n{_srt_time(cue.start)} --> {_srt_time(cue.end)}\n{cue.text}\n"
        )
    value = "\n".join(blocks)
    _check_output_size(value)
    return value


def _check_output_size(value: str) -> None:
    if len(value.encode("utf-8")) > MAX_SUBTITLE_OUTPUT_BYTES:
        raise SubtitleValidationError("Subtitle output exceeds the size limit.")


def _srt_time(value: float) -> str:
    millis = max(0, round(value * 1000))
    hours, millis = divmod(millis, 3_600_000)
    minutes, millis = divmod(millis, 60_000)
    seconds, millis = divmod(millis, 1_000)
    return f"{hours:02}:{minutes:02}:{seconds:02},{millis:03}"


def _ass_time(value: float) -> str:
    centiseconds = max(0, round(value * 100))
    hours, centiseconds = divmod(centiseconds, 360_000)
    minutes, centiseconds = divmod(centiseconds, 6_000)
    seconds, centiseconds = divmod(centiseconds, 100)
    return f"{hours}:{minutes:02}:{seconds:02}.{centiseconds:02}"


def _dialogue(start: float, end: float, text: str) -> str:
    return f"Dialogue: 0,{_ass_time(start)},{_ass_time(end)},Default,,0,0,0,,{text}"


def _highlight_text(
    text: str, word: _Word, base_color: str, active_color: str, bold: bool,
    max_line_units: float = MAX_CAPTION_CHARS,
) -> str:
    base_bold = 1 if bold else 0
    output: list[str] = []
    line_width = 0.0
    active = False
    for index, character in enumerate(text):
        if index == word.char_start:
            output.append(f"{{\\c{active_color}&\\b1}}")
            active = True
        if index == word.char_end and active:
            output.append(f"{{\\c{base_color}&\\b{base_bold}}}")
            active = False
        if character in "\r\n":
            output.append(r"\N")
            line_width = 0.0
            continue
        character_width = _ass_char_width(character)
        if line_width and line_width + character_width > max_line_units:
            output.append(r"\N")
            line_width = 0.0
            if character.isspace():
                continue
        output.append(_escape_ass_text(character))
        line_width += character_width
    if active:
        output.append(f"{{\\c{base_color}&\\b{base_bold}}}")
    return "".join(output)


def _escape_ass_text(text: str) -> str:
    text = text.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")
    return text.replace("\r\n", "\\N").replace("\n", "\\N").replace("\r", "\\N")


def _ass_char_width(character: str) -> float:
    if character.isspace():
        return 0.32
    if re.match(r"[\u2e80-\u9fff\uf900-\ufaff]", character):
        return 1.0
    return 0.56


def _ass_line_capacity(settings: SubtitleTemplateSettings, font_size: int | None = None) -> float:
    available_pixels = 720 - 2 * settings.margin_horizontal - 2 * settings.outline_width
    return max(4.0, available_pixels / (font_size or settings.font_size))


def _fit_ass_caption_size(text: str, settings: SubtitleTemplateSettings) -> int:
    available_height = 1280 - 2 * settings.margin_vertical - 2 * settings.outline_width - 24
    for size in range(settings.font_size, 15, -1):
        capacity = _ass_line_capacity(settings, size)
        line_count = _wrap_ass_text(text, capacity).count(r"\N") + 1
        if line_count * size * 1.2 <= available_height:
            return size
    return 16


def _wrap_ass_text(text: str, max_line_units: float = MAX_CAPTION_CHARS) -> str:
    """Hard-wrap proportional Latin/CJK text within the configured ASS safe width."""
    lines: list[str] = []
    line: list[str] = []
    width = 0.0
    for character in text:
        if character in "\r\n":
            lines.append("".join(line))
            line, width = [], 0.0
            continue
        character_width = _ass_char_width(character)
        if line and width + character_width > max_line_units:
            lines.append("".join(line).rstrip())
            line, width = [], 0.0
            if character.isspace():
                continue
        line.append(character)
        width += character_width
    if line or not lines:
        lines.append("".join(line))
    return _escape_ass_text("\n".join(lines))


def _ass_color(color: str, alpha: int = 0) -> str:
    red, green, blue = color[1:3], color[3:5], color[5:7]
    return f"&H{alpha:02X}{blue}{green}{red}"


def _validate_template_id(template_id: str) -> None:
    if not isinstance(template_id, str) or template_id not in TEMPLATE_NAMES:
        raise SubtitleValidationError("Unknown subtitle template.")
