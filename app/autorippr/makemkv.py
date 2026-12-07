"""
Parsing and title selection for MakeMKV's robot (`-r`) interface.

Kept separate from rip.py so the decision logic -- which titles are worth
ripping, and what MakeMKV is telling us about progress -- can be unit-tested
without a disc in the drive.

MakeMKV robot output is CSV after a `PREFIX:` marker, with quoted strings:

    TINFO:0,9,0,"1:23:45"          per-title attribute
    PRGV:12345,30000,65536         progress: current, total, max
    PRGC:5057,0,"Analyzing seamless segments"   current operation
    PRGT:5018,0,"Saving all titles to MKV"     total operation
"""

import csv
import re
from dataclasses import dataclass, field
from io import StringIO
from typing import Any, Iterable


# TINFO attribute codes we care about, from MakeMKV's apdefs.h.
ATTR_NAME = 2
ATTR_CHAPTER_COUNT = 8
ATTR_DURATION = 9
ATTR_DISK_SIZE = 10
ATTR_DISK_SIZE_BYTES = 11
ATTR_SOURCE_FILE_NAME = 16
ATTR_SEGMENT_COUNT = 25
ATTR_SEGMENT_MAP = 26
ATTR_OUTPUT_FILE_NAME = 27

# The progress scale MakeMKV reports against. It sends this as the third PRGV
# field, but defaults are useful when a line arrives malformed.
PROGRESS_MAX = 65536


@dataclass(frozen=True)
class TitleCandidate:
    """One title MakeMKV found on the disc, before we decide whether to rip it."""

    title_id: int
    duration_seconds: float
    size_bytes: int
    chapter_count: int
    segment_count: int
    name: str
    # The video's display shape as MakeMKV reports it ("4:3", "16:9"), or ""
    # when the scan did not say.
    aspect_ratio: str = ""

    @property
    def duration_minutes(self) -> float:
        return self.duration_seconds / 60.0

    @property
    def is_full_screen(self) -> bool:
        return self.aspect_ratio == "4:3"


def _copy_preference(candidate: "TitleCandidate") -> tuple[bool, int, int]:
    """
    Sort key for copies of one feature: the copy to rip comes first.

    A DVD often carries the film twice, widescreen and reframed to 4:3 "full
    screen", a second or two apart in length. Size alone picked the full-screen
    A Bug's Life (4.1 GB) over the widescreen one (3.5 GB): a 4:3 frame has
    more picture to encode than a letterbox-shaped one. Between copies of
    known shape, the one that is not 4:3 wins; size only breaks the tie.
    """
    return (candidate.is_full_screen, -candidate.size_bytes, candidate.title_id)


def parse_duration(value: str) -> float:
    """Parse MakeMKV's "h:mm:ss" or "mm:ss" duration into seconds."""
    parts = [p.strip() for p in str(value).split(":") if p.strip() != ""]
    if not parts:
        return 0.0
    try:
        numbers = [float(p) for p in parts]
    except ValueError:
        return 0.0
    seconds = 0.0
    for number in numbers:
        seconds = seconds * 60.0 + number
    return seconds


def _parse_size_bytes(fields: dict[str, str]) -> int:
    raw = fields.get(str(ATTR_DISK_SIZE_BYTES)) or ""
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return 0


def _parse_int(fields: dict[str, str], code: int) -> int:
    raw = fields.get(str(code)) or ""
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return 0


def build_title_candidates(per_title: dict[int, dict[str, Any]]) -> list[TitleCandidate]:
    """Turn the raw TINFO field map from a disc scan into typed candidates."""
    candidates: list[TitleCandidate] = []
    for title_id, entry in sorted(per_title.items()):
        fields = entry.get("fields", {}) or {}
        candidates.append(
            TitleCandidate(
                title_id=int(title_id),
                duration_seconds=parse_duration(fields.get(str(ATTR_DURATION)) or ""),
                size_bytes=_parse_size_bytes(fields),
                chapter_count=_parse_int(fields, ATTR_CHAPTER_COUNT),
                segment_count=_parse_int(fields, ATTR_SEGMENT_COUNT),
                aspect_ratio=str(entry.get("aspect_ratio") or "").strip(),
                name=str(
                    entry.get("display_name")
                    or fields.get(str(ATTR_NAME))
                    or fields.get(str(ATTR_SOURCE_FILE_NAME))
                    or f"Title {title_id}"
                ),
            )
        )
    return candidates


@dataclass(frozen=True)
class TitleSelection:
    """Which titles to rip, and why -- the reason is surfaced in the job log."""

    title_ids: list[int]
    reason: str
    skipped: list[str]
    # Selected title -> the same-length titles collapsed into it, best first.
    # A disc often carries two copies of the feature on different sectors, so
    # when the chosen one hits unreadable media the twin is worth a try.
    alternates: dict[int, list[int]] = field(default_factory=dict)

    @property
    def is_everything(self) -> bool:
        return not self.skipped


def typical_episode_runtime_minutes(runtimes: list[float]) -> float | None:
    """
    The runtime a show's episodes actually have, from TMDB's per-episode data.

    Median rather than mean, because a season's list often carries one
    double-length opener or a zero for an episode nobody filled in.
    Returns None when there is nothing usable to say.
    """
    usable = sorted(r for r in runtimes if r and r > 0)
    if not usable:
        return None
    mid = len(usable) // 2
    if len(usable) % 2:
        return float(usable[mid])
    return (usable[mid - 1] + usable[mid]) / 2.0


def adaptive_episode_window(
    typical_runtime_minutes: float | None,
    config_min_minutes: float,
    config_max_minutes: float,
) -> tuple[float, float]:
    """
    Fit the episode-length window to the show being ripped.

    The configured window assumes broadcast-length episodes. Bluey's run 7
    minutes, so a 10-minute floor skipped all 26 episodes on a season disc and
    kept only the play-all -- the selection did exactly what it was told and
    ripped nothing usable. When the show was identified before the rip (the
    TV path always is), TMDB knows the real runtime; a floor at 60% of it
    keeps every episode while still dropping logos and trailers, which run a
    minute or two.

    The floor only ever moves DOWN: a show with long episodes never tightens
    the window past what the user configured, and 2 minutes is the hard
    bottom so junk stays excluded even for the shortest shows.

    When the floor does move, the ceiling moves with it: against 7-minute
    episodes, a configured 90-minute ceiling would admit a 56-minute play-all
    as an "episode", hiding it from play-all detection entirely. Three
    episode-lengths keeps genuine double and triple titles in the window (the
    splitter handles those) while anything larger faces the play-all
    arithmetic. A show whose floor did not move keeps the user's ceiling.
    """
    if not typical_runtime_minutes or typical_runtime_minutes <= 0:
        return config_min_minutes, config_max_minutes
    floor = max(2.0, typical_runtime_minutes * 0.6)
    if floor >= config_min_minutes:
        return config_min_minutes, config_max_minutes
    ceiling = min(config_max_minutes, max(typical_runtime_minutes * 3.0, floor * 4.0))
    return floor, ceiling


def select_titles(
    candidates: list[TitleCandidate],
    *,
    media_type: str,
    movie_mode: str = "single",
    min_episode_minutes: float = 10.0,
    max_episode_minutes: float = 90.0,
) -> TitleSelection:
    """
    Decide which titles are worth ripping.

    Ripping every title MakeMKV reports means ripping studio logos, trailers,
    language variants, and "play all" tracks that duplicate content already
    captured episode by episode -- often more data than the content itself.

    Returns every candidate when the disc gives no reason to exclude anything,
    so the caller can take the faster single-pass `all` path.
    """
    if not candidates:
        return TitleSelection(title_ids=[], reason="No titles reported by MakeMKV.", skipped=[])

    if media_type == "movie":
        return _select_movie_titles(candidates, movie_mode=movie_mode)
    return _select_tv_titles(
        candidates,
        min_episode_minutes=min_episode_minutes,
        max_episode_minutes=max_episode_minutes,
    )


def _required_movie_slots(movie_mode: str) -> int:
    return {"single": 1, "double_feature": 2, "trilogy": 3}.get(movie_mode, 1)


def _select_movie_titles(candidates: list[TitleCandidate], *, movie_mode: str) -> TitleSelection:
    wanted = _required_movie_slots(movie_mode)
    longest = max(c.duration_seconds for c in candidates)
    if longest <= 0:
        return TitleSelection(
            title_ids=[c.title_id for c in candidates],
            reason="Durations unavailable; ripping all titles.",
            skipped=[],
        )

    # A feature is within striking distance of the longest title. Extras and
    # trailers fall far below it. 60% keeps a double feature's shorter half
    # while dropping a 4-minute gag reel.
    threshold = longest * 0.60
    features = [c for c in candidates if c.duration_seconds >= threshold]

    # Blu-ray playlist obfuscation produces many near-identical long titles.
    # Collapse titles of the same duration to the largest one, which is the
    # complete version rather than a partial angle.
    #
    # Size is only a tiebreak between equals, though -- it says nothing about
    # which copy is physically readable. A worn DVD carrying the feature twice
    # can have the larger copy land on scratched sectors, so the runners-up are
    # kept as fallbacks rather than thrown away.
    by_duration: dict[int, list[TitleCandidate]] = {}
    for candidate in sorted(features, key=_copy_preference):
        # Round to 5s so trivially different variants of one feature collapse.
        key = int(round(candidate.duration_seconds / 5.0))
        by_duration.setdefault(key, []).append(candidate)

    deduped = sorted(
        (group[0] for group in by_duration.values()),
        key=lambda c: (-c.duration_seconds, c.title_id),
    )
    selected = sorted(deduped[:wanted], key=lambda c: c.title_id)
    selected_ids = {c.title_id for c in selected}

    alternates = {
        group[0].title_id: [c.title_id for c in group[1:]]
        for group in by_duration.values()
        if group[0].title_id in selected_ids and len(group) > 1
    }

    skipped = [
        f"title {c.title_id} ({c.duration_minutes:.0f} min, {c.name})"
        for c in candidates
        if c.title_id not in selected_ids
    ]
    if not skipped:
        return TitleSelection(
            title_ids=[c.title_id for c in candidates],
            reason=f"All {len(candidates)} title(s) look like feature content.",
            skipped=[],
        )
    # Say so when shape, not size, decided which copy to rip.
    widescreen_picks = [
        group[0].title_id
        for group in by_duration.values()
        if group[0].title_id in selected_ids
        and not group[0].is_full_screen
        and any(c.is_full_screen and c.size_bytes > group[0].size_bytes for c in group[1:])
    ]
    shape_note = (
        " Title " + ", ".join(str(t) for t in sorted(widescreen_picks))
        + " is the widescreen copy, chosen over a larger full-screen (4:3) copy of the same length."
        if widescreen_picks
        else ""
    )
    return TitleSelection(
        title_ids=[c.title_id for c in selected],
        alternates=alternates,
        reason=(
            f"Selected {len(selected)} feature title(s) of {len(candidates)}; "
            f"longest is {longest / 60:.0f} min.{shape_note}"
        ),
        skipped=skipped,
    )


# Two full-length titles closer than this are the same cut with different
# credits or a logo; further apart, they are different versions of the movie.
DISTINCT_VERSION_SECONDS = 120.0


def feature_versions(
    candidates: list[TitleCandidate],
    *,
    min_minutes: float | None = None,
) -> list[TitleCandidate]:
    """
    The distinct full-length versions of a movie on the disc, longest first.

    One entry per cut: same-length copies collapse to the largest, as in
    _select_movie_titles. More than one entry means the disc holds several
    cuts -- theatrical and extended, or a "Maximum Movie Mode" playlist that
    splices featurettes into the film -- and only a person can say which one
    belongs in the library. Longest-wins picked the 167-minute Maximum Movie
    Mode cut of Deathly Hallows Part 2 over the 130-minute film.

    min_minutes lowers the 45-minute floor, for a disc whose film is a short.
    """
    timed = [c for c in candidates if c.duration_seconds > 0]
    if not timed:
        return []
    longest = max(c.duration_seconds for c in timed)
    shortest_feature = MIN_FEATURE_VERSION_MINUTES if min_minutes is None else min_minutes
    floor = max(longest * 0.60, shortest_feature * 60.0)
    features = sorted(
        (c for c in timed if c.duration_seconds >= floor),
        key=lambda c: (-c.duration_seconds, -c.size_bytes, c.title_id),
    )
    versions: list[TitleCandidate] = []
    for candidate in features:
        twin = next(
            (v for v in versions if abs(v.duration_seconds - candidate.duration_seconds) < DISTINCT_VERSION_SECONDS),
            None,
        )
        if twin is None:
            versions.append(candidate)
        elif (
            _copy_preference(candidate) < _copy_preference(twin)
            and abs(candidate.duration_seconds - twin.duration_seconds) <= 5
        ):
            versions[versions.index(twin)] = candidate
    return versions


# Shorter than this is a featurette or a TV special, not a cut of the film.
MIN_FEATURE_VERSION_MINUTES = 45.0


def source_name(entry: dict[str, Any]) -> str:
    """The playlist or stream file a title was built from (e.g. 00100.mpls)."""
    return str((entry.get("fields") or {}).get(str(ATTR_SOURCE_FILE_NAME)) or "")


def parse_audio_languages(info_text: str) -> dict[int, list[str]]:
    """Each title's audio track languages, in disc order, from SINFO lines."""
    kinds: dict[tuple[int, int], str] = {}
    languages: dict[tuple[int, int], str] = {}
    for raw in info_text.splitlines():
        line = raw.strip()
        if not line.startswith("SINFO:"):
            continue
        parts = line[len("SINFO:"):].split(",", 4)
        if len(parts) < 5:
            continue
        try:
            key = (int(parts[0]), int(parts[1]))
            code = int(parts[2])
        except ValueError:
            continue
        value = parts[4].strip().strip('"')
        if code == 1:
            kinds[key] = value
        elif code == 4:
            languages[key] = value
    result: dict[int, list[str]] = {}
    for key in sorted(kinds):
        if kinds[key] == "Audio":
            result.setdefault(key[0], []).append(languages.get(key) or "Unknown")
    return result


def _select_tv_titles(
    candidates: list[TitleCandidate],
    *,
    min_episode_minutes: float,
    max_episode_minutes: float,
) -> TitleSelection:
    episodes = [
        c for c in candidates
        if min_episode_minutes <= c.duration_minutes <= max_episode_minutes
    ]

    # A "play all" title runs roughly as long as the episodes combined. It
    # duplicates content we are already capturing per episode, and on a
    # 4-episode disc it doubles the rip.
    play_all_ids = _identify_play_all_titles(candidates, episodes)

    # Combined titles ("two episodes back to back") exceed the per-episode
    # window but are not play-all tracks. Keep them: the splitter handles them.
    combined = [
        c for c in candidates
        if c.duration_minutes > max_episode_minutes and c.title_id not in play_all_ids
    ]

    keep = sorted(
        {c.title_id for c in episodes} | {c.title_id for c in combined}
    )

    if not keep:
        # Nothing matched the expected shape -- an unusual disc, or bad config.
        # Rip everything rather than silently producing an empty job.
        return TitleSelection(
            title_ids=[c.title_id for c in candidates],
            reason=(
                f"No title fell in the {min_episode_minutes:.0f}-{max_episode_minutes:.0f} min "
                "episode window; ripping all titles."
            ),
            skipped=[],
        )

    keep_set = set(keep)
    skipped = [
        f"title {c.title_id} ({c.duration_minutes:.0f} min, {c.name})"
        + (" [play-all]" if c.title_id in play_all_ids else "")
        for c in candidates
        if c.title_id not in keep_set
    ]
    if not skipped:
        return TitleSelection(
            title_ids=keep,
            reason=f"All {len(candidates)} title(s) look like episode content.",
            skipped=[],
        )
    return TitleSelection(
        title_ids=keep,
        reason=f"Selected {len(keep)} episode title(s) of {len(candidates)}.",
        skipped=skipped,
    )


def matches_subset_runtime(
    target_seconds: float,
    pool_seconds: list[float],
    *,
    tolerance: float = 0.03,
    min_subset: int = 3,
) -> bool:
    """
    Whether some subset of `pool_seconds` sums to `target_seconds`.

    A play-all runs the disc's episodes back to back, so its length is the sum
    of the *episodes* -- not of everything episode-shaped on the disc. An
    Avatar disc carried a 24.7-minute featurette alongside five 24-minute
    episodes, and comparing the 120-minute play-all against the whole 144.7
    made it look like nothing; against the right subset it is a 0.1% match.

    min_subset of three keeps a genuine double-length episode, whose runtime
    equals the sum of just two others, from being written off as redundant.
    """
    if target_seconds <= 0 or len(pool_seconds) < min_subset:
        return False
    # Sums achievable from the pool, mapped to the fewest items achieving
    # them. Seconds are bucketed to keep the state space small; the tolerance
    # comparison at the end is what actually decides.
    bucket = 15.0
    achievable: dict[int, int] = {0: 0}
    for seconds in pool_seconds:
        if seconds <= 0:
            continue
        step = int(round(seconds / bucket))
        for total, count in list(achievable.items()):
            key = total + step
            if key not in achievable or achievable[key] > count + 1:
                achievable[key] = count + 1
    window = max(target_seconds * tolerance, bucket)
    return any(
        count >= min_subset and abs(total * bucket - target_seconds) <= window
        for total, count in achievable.items()
    )


def _identify_play_all_titles(
    candidates: list[TitleCandidate],
    episodes: list[TitleCandidate],
) -> set[int]:
    if len(episodes) < 2:
        return set()
    episode_total = sum(c.duration_seconds for c in episodes)
    if episode_total <= 0:
        return set()
    durations = [c.duration_seconds for c in episodes]
    play_all: set[int] = set()
    for candidate in candidates:
        if candidate in episodes:
            continue
        # Within 10% of the combined episode runtime, and clearly longer than
        # any single episode.
        if abs(candidate.duration_seconds - episode_total) <= episode_total * 0.10:
            play_all.add(candidate.title_id)
        # ...or matching a subset of the episodes: an episode-length extra in
        # the pool inflates the whole-disc total, but the play-all still sums
        # exactly to the episodes it actually contains.
        elif matches_subset_runtime(candidate.duration_seconds, durations):
            play_all.add(candidate.title_id)
    return play_all


@dataclass(frozen=True)
class ProgressEvent:
    """One parsed line of MakeMKV robot progress output."""

    kind: str  # "values" | "current_op" | "total_op" | "message"
    current: int = 0
    total: int = 0
    maximum: int = PROGRESS_MAX
    text: str = ""


def parse_progress_line(line: str) -> ProgressEvent | None:
    """
    Parse one robot-mode line into a progress event, or None if it is not one.

    MakeMKV already reports exact progress on stdout; the previous
    implementation ignored it and inferred progress by polling the output
    directory's size every 15 seconds against a regex-scraped size estimate.
    """
    stripped = line.strip()
    if ":" not in stripped:
        return None
    prefix, _, payload = stripped.partition(":")
    if prefix not in ("PRGV", "PRGC", "PRGT", "MSG"):
        return None

    try:
        row = next(csv.reader(StringIO(payload)))
    except (StopIteration, csv.Error):
        return None

    if prefix == "PRGV":
        if len(row) < 3:
            return None
        try:
            current, total, maximum = (int(float(row[0])), int(float(row[1])), int(float(row[2])))
        except (TypeError, ValueError):
            return None
        return ProgressEvent(
            kind="values",
            current=current,
            total=total,
            maximum=maximum if maximum > 0 else PROGRESS_MAX,
        )

    if prefix in ("PRGC", "PRGT"):
        # code, id, name
        if len(row) < 3:
            return None
        return ProgressEvent(
            kind="current_op" if prefix == "PRGC" else "total_op",
            text=str(row[2]).strip(),
        )

    # MSG:code,flags,count,message,format,params...
    if len(row) < 4:
        return None
    return ProgressEvent(kind="message", text=str(row[3]).strip())


def overall_fraction(event: ProgressEvent) -> float | None:
    """Completed fraction of the whole operation from a PRGV event."""
    if event.kind != "values" or event.maximum <= 0:
        return None
    return min(1.0, max(0.0, event.total / event.maximum))


def format_titles(candidates: Iterable[TitleCandidate]) -> str:
    return ", ".join(
        f"#{c.title_id} {c.duration_minutes:.0f}min" for c in candidates
    )


# MakeMKV names the kind of disc in its scan as a message code, which does not
# change with the language its interface is set to.
_DISC_KIND_CODES = {6206: "dvd", 6209: "bluray"}
_DISC_KIND_PATTERN = re.compile(r"^CINFO:1,(\d+),", re.MULTILINE)


def disc_kind_from_info(info_output: str) -> str | None:
    """
    "dvd" or "bluray" from a disc scan's robot output, or None if it does not
    say (a failed scan, or a kind of disc not met yet).
    """
    match = _DISC_KIND_PATTERN.search(info_output or "")
    if not match:
        return None
    return _DISC_KIND_CODES.get(int(match.group(1)))
