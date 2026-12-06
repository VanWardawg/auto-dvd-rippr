"""
Naming templates: how a finished file is laid out under its library folder.

A template is a path relative to the TV or films folder, without the file
extension, built from {tokens}. "/" or "\\" separates folders. Standard format
specs work on the numbers, so {season:02} gives "03".

The defaults reproduce the Plex layout every earlier version wrote, so a
config that does not mention templates names files exactly as before.

Token values are sanitized before they are substituted, so a title holding a
slash or a colon cannot add a folder level or break the path. The template's
own text is checked when the config loads, so a typo is reported in Settings
rather than by a failed job.
"""

import re
import string
from pathlib import Path
from typing import Any

DEFAULT_MOVIE_TEMPLATE = "{title_year}/{title_year}"
DEFAULT_TV_TEMPLATE = "{show_year}/Season {season:02}/{show_year} - {episode_code} - {episode_title}"

MOVIE_TOKENS = {
    "title": "Film title",
    "year": "Release year (empty when unknown)",
    "title_year": "Title (Year), or just the title when the year is unknown",
}
TV_TOKENS = {
    "show": "Show name",
    "year": "First-air year (empty when unknown)",
    "show_year": "Show (Year), or just the show when the year is unknown",
    "season": "Season number (0 for specials)",
    "episode": "First episode number in the file",
    "episode_end": "Last episode number in the file (same as episode for one episode)",
    "episode_code": "s01e05, or s01e05-e06 for a file holding two episodes",
    "episode_title": "Episode title; several are joined with \" & \"",
}

# A file needs something that tells it apart from its neighbours, or every
# episode of a season would land on the same name and all but one be skipped.
_REQUIRED = {
    "movie": ({"title", "title_year"}, "{title} or {title_year}"),
    "tv": ({"episode", "episode_code"}, "{episode} or {episode_code}"),
}

_SAMPLE = {
    "movie": {"title": "Film", "year": 1990, "title_year": "Film (1990)"},
    "tv": {
        "show": "Show", "year": 1975, "show_year": "Show (1975)", "season": 3,
        "episode": 5, "episode_end": 6, "episode_code": "s03e05-e06", "episode_title": "Title",
    },
}

_FORBIDDEN_LITERAL = re.compile(r'[<>:"|?*]')


class TemplateError(ValueError):
    pass


def default_template(kind: str) -> str:
    return DEFAULT_MOVIE_TEMPLATE if kind == "movie" else DEFAULT_TV_TEMPLATE


def validate_template(template: Any, kind: str) -> str:
    """Return the template to use (the default when blank), or raise TemplateError."""
    text = str(template or "").strip()
    if not text:
        return default_template(kind)
    tokens = MOVIE_TOKENS if kind == "movie" else TV_TOKENS
    label = "film" if kind == "movie" else "TV"

    try:
        parsed = list(string.Formatter().parse(text))
    except ValueError as exc:
        raise TemplateError(f"The {label} naming template has an unmatched brace: {exc}.") from exc

    used: set[str] = set()
    for literal, field, _spec, conversion in parsed:
        if _FORBIDDEN_LITERAL.search(literal):
            raise TemplateError(
                f'The {label} naming template contains a character Windows cannot use in a name: '
                f'one of < > : " | ? *.'
            )
        if field is None:
            continue
        if conversion:
            raise TemplateError(f"The {label} naming template uses !{conversion}, which is not supported.")
        if field not in tokens:
            raise TemplateError(
                f"Unknown token {{{field}}} in the {label} naming template. "
                f"Available: {', '.join('{' + t + '}' for t in tokens)}."
            )
        used.add(field)

    needed, needed_text = _REQUIRED[kind]
    if not used & needed:
        raise TemplateError(f"The {label} naming template must include {needed_text}, so files get distinct names.")

    parts = re.split(r"[\\/]+", text)
    if text.startswith(("/", "\\")) or any(part.strip() == ".." for part in parts):
        raise TemplateError(f"The {label} naming template must be a relative path without '..'.")

    try:
        render_template(text, _SAMPLE[kind])
    except (ValueError, TypeError, KeyError, IndexError) as exc:
        raise TemplateError(f"The {label} naming template could not be filled in: {exc}.") from exc
    return text


def render_template(template: str, values: dict[str, Any]) -> Path:
    """
    Fill a validated template in and return it as a relative path.

    A folder level that comes out empty -- "{year}/..." for a film with no
    known year -- is dropped rather than producing an empty folder name.
    """
    filled = template.format(**{k: ("" if v is None else v) for k, v in values.items()})
    parts = [re.sub(r"\s+", " ", part).strip() for part in re.split(r"[\\/]+", filled)]
    parts = [part for part in parts if part]
    if not parts:
        raise ValueError("the template produced an empty name")
    return Path(*parts)
