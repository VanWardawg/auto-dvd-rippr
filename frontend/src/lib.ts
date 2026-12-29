/**
 * Pure presentation helpers.
 *
 * These format values for display and derive small pieces of view state. They
 * hold no React state and touch no Tauri commands, which makes them the part
 * of the frontend worth unit testing -- and keeps them out of a component file
 * that had grown past 2,900 lines.
 */
import type {
  EpisodeMapping,
  JobLog,
  JobSnapshot,
  JobStatus,
  JobSummary,
  MovieSlotSource,
  RipTitle,
  SeasonEpisodeOption,
  SelectedMedia,
  SelectedMovieSlot,
  SplitPlan,
  StartJobRequest,
  TitleVersion,
  TitleVersions,
  TmdbCandidate,
} from "./types";

export const TV_PIPELINE_STAGES: JobStatus[] = ["queued", "identifying", "ripping", "mapping", "splitting", "renaming", "copying", "done"];
export const MOVIE_PIPELINE_STAGES: JobStatus[] = ["queued", "ripping", "identifying", "renaming", "copying", "done"];

export type GuidedReviewRowDraft = {
  mappingId: string;
  ripTitleId: string;
  sourceFile: string;
  status: "map" | "ignore";
  // A compilation's episodes come from across the show, so the season is part
  // of the answer rather than a property of the job.
  seasonNumber: string;
  episodeStart: string;
  episodeEnd: string;
  durationMinutes: string;
  chapterCount: string;
  confidence: string;
  reason: string;
};

/**
 * One pickable episode in the guided review.
 *
 * A season-shaped disc offers one season and an episode number identifies a
 * choice on its own. A compilation offers the whole show, where "episode 2"
 * exists in every season -- so a choice carries its season, the label says
 * which one it is, and picking it answers both columns at once.
 */
export type EpisodeChoice = {
  key: string;
  season: number | null;
  episode: number;
  label: string;
};

export function buildEpisodeChoices(episodes: SeasonEpisodeOption[]): EpisodeChoice[] {
  const seasons = new Set(episodes.map((ep) => ep.season_number ?? null));
  const crossSeason = seasons.size > 1;
  return episodes
    .map((ep) => {
      const season = ep.season_number ?? null;
      const number = `E${String(ep.episode_number).padStart(2, "0")}`;
      return {
        key: `${season ?? ""}:${ep.episode_number}`,
        season,
        episode: ep.episode_number,
        label: `${crossSeason && season != null ? `S${season}` : ""}${number} • ${ep.name}`,
      };
    })
    .sort((a, b) => (a.season ?? 0) - (b.season ?? 0) || a.episode - b.episode);
}

/**
 * A mapping reason split into what a reviewer reads and what they can open.
 *
 * The mapper writes evidence paths into its reason text -- an OCR screenshot
 * and the text read off it. Six lines of C:\autorippr\... made every review
 * row two hundred pixels tall while saying nothing a person can use in place;
 * the paths become open buttons and the sentences stay.
 */
export type MappingReasonParts = {
  summary: string;
  screenshotPath: string | null;
  textPath: string | null;
};

const REASON_TRANSLATIONS: Record<string, string> = {
  manual_override_cli: "Assigned by hand",
  manual_ignore_cli: "Ignored by hand",
  manual_source_override_cli: "Source file chosen by hand",
};

export function splitMappingReason(reason: string | null | undefined): MappingReasonParts {
  const raw = (reason ?? "").trim();
  if (!raw) return { summary: "", screenshotPath: null, textPath: null };
  if (REASON_TRANSLATIONS[raw]) {
    return { summary: REASON_TRANSLATIONS[raw], screenshotPath: null, textPath: null };
  }
  // Paths may contain spaces, so they are bounded by their extensions.
  const screenshot = raw.match(/OCR screenshot:\s*(.+?\.png)/i);
  const text = raw.match(/OCR text:\s*(.+?\.txt)/i);
  const summary = raw
    .replace(/OCR screenshot:\s*.+?\.png/i, "")
    .replace(/OCR text:\s*.+?\.txt/i, "")
    .replace(/\s+/g, " ")
    .trim();
  return {
    summary,
    screenshotPath: screenshot ? screenshot[1] : null,
    textPath: text ? text[1] : null,
  };
}

/**
 * Rip files whose episode assignments collide.
 *
 * Two files claiming S3E12 is always a mistake -- they would race for one
 * filename on the NAS -- but the review table happily saved it and nothing
 * said so until the copy. Returns the ripTitleIds of every row whose season
 * and episode span overlaps another mapped row's.
 */
export function findDuplicateAssignments(rows: GuidedReviewRowDraft[]): Set<string> {
  const mapped = rows
    .filter((row) => row.status === "map")
    .map((row) => ({
      id: row.ripTitleId,
      season: row.seasonNumber === "" ? null : Number(row.seasonNumber),
      start: Number(row.episodeStart),
      end: Number(row.episodeEnd === "" ? row.episodeStart : row.episodeEnd),
    }))
    .filter((row) => row.season !== null && Number.isFinite(row.start) && row.start > 0);
  const duplicates = new Set<string>();
  for (const a of mapped) {
    for (const b of mapped) {
      if (a.id === b.id || a.season !== b.season) continue;
      if (a.start <= b.end && b.start <= a.end) {
        duplicates.add(a.id);
        duplicates.add(b.id);
      }
    }
  }
  return duplicates;
}

/** Case-insensitive match of every whitespace-separated term against the label. */
export function filterEpisodeChoices(choices: EpisodeChoice[], query: string): EpisodeChoice[] {
  const terms = query.toLowerCase().split(/\s+/).filter(Boolean);
  if (!terms.length) return choices;
  return choices.filter((choice) => {
    const label = choice.label.toLowerCase();
    return terms.every((term) => label.includes(term));
  });
}

export type GuidedSplitDraft = {
  splitPlanId: string;
  sourceFile: string;
  segmentIndex: number;
  startSeconds: string;
  endSeconds: string;
};

export function formatBytes(bytes?: number | null) {
  if (bytes === null || bytes === undefined || bytes <= 0) return null;
  const gb = bytes / 1024 ** 3;
  if (gb >= 1) return `${gb.toFixed(gb >= 10 ? 0 : 1)} GB`;
  return `${Math.max(1, Math.round(bytes / 1024 ** 2))} MB`;
}

/** "2:10:26" -- a film's length the way disc menus and boxes print it. */
export function formatRunLength(seconds: number) {
  const total = Math.max(0, Math.round(seconds));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  return `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

/**
 * How one cut of the movie is presented when a disc carries several.
 *
 * The hint is what lets someone choose without knowing playlist numbers: the
 * cut matching TMDB's runtime is the film as released, and a much longer one
 * is an extended cut or a bonus-feature mode such as Maximum Movie Mode.
 */
export function describeTitleVersion(version: TitleVersion, versions: TitleVersions) {
  const details = [
    `${version.chapter_count} chapters`,
    formatBytes(version.size_bytes),
    version.audio_languages.length ? `Audio: ${[...new Set(version.audio_languages)].join(", ")}` : null,
  ].filter(Boolean);
  let hint: string | null = null;
  if (version.title_id === versions.suggested_title_id && versions.tmdb_runtime_minutes) {
    hint = `Matches TMDB's runtime (${Math.round(versions.tmdb_runtime_minutes)} min) -- likely the film as released`;
  } else if (versions.suggested_title_id != null) {
    const suggested = versions.versions.find((v) => v.title_id === versions.suggested_title_id);
    if (suggested && version.duration_seconds > suggested.duration_seconds) {
      hint = "Longer than the film -- an extended cut or a bonus-feature mode";
    } else if (suggested) {
      hint = "Shorter than the film";
    }
  }
  return { length: formatRunLength(version.duration_seconds), details: details.join(" · "), hint };
}

/** The cut selected when the picker opens: TMDB's match, else the first listed. */
export function defaultTitleVersion(versions: TitleVersions): number | null {
  if (versions.chosen_title_id != null) return versions.chosen_title_id;
  if (versions.suggested_title_id != null) return versions.suggested_title_id;
  return versions.versions[0]?.title_id ?? null;
}

export function parseTitles(value?: string) {
  if (!value) return [];
  try {
    const parsed = JSON.parse(value);
    return Array.isArray(parsed) ? parsed.map(String) : [];
  } catch {
    return [value];
  }
}

export function episodeLabel(mapping: EpisodeMapping) {
  if (mapping.episode_start == null) return "Excluded";
  if (mapping.episode_end == null || mapping.episode_end === mapping.episode_start) {
    return `E${String(mapping.episode_start).padStart(2, "0")}`;
  }
  return `E${String(mapping.episode_start).padStart(2, "0")}-${String(mapping.episode_end).padStart(2, "0")}`;
}

export function fileNameFromPath(path?: string | null) {
  return path ? path.split(/[\\/]/).pop() ?? path : "—";
}

export function mappingDisplay(mapping: EpisodeMapping) {
  const titles = parseTitles(mapping.episode_titles_json).join(" / ") || "No titles";
  return `${mapping.id} • ${fileNameFromPath(mapping.source_file)} • ${episodeLabel(mapping)} • ${titles}`;
}

export function ripTitleDisplay(ripTitle: RipTitle) {
  const mins = ripTitle.duration_seconds ? `${(ripTitle.duration_seconds / 60).toFixed(1)}m` : "?m";
  return `${ripTitle.id} • ${fileNameFromPath(ripTitle.source_file)} • ${mins}`;
}

export function buildGuidedReviewRows(ripTitles: RipTitle[], mappings: EpisodeMapping[]): GuidedReviewRowDraft[] {
  return ripTitles.map((ripTitle) => {
    const mapping = mappings.find((candidate) => candidate.rip_title_id === ripTitle.id) ?? null;
    return {
      mappingId: mapping ? String(mapping.id) : "",
      ripTitleId: String(ripTitle.id),
      sourceFile: ripTitle.source_file,
      status: mapping?.episode_start == null ? "ignore" : "map",
      seasonNumber: mapping?.season_number != null ? String(mapping.season_number) : "",
      episodeStart: mapping?.episode_start != null ? String(mapping.episode_start) : "",
      episodeEnd: mapping?.episode_end != null ? String(mapping.episode_end) : "",
      durationMinutes: ripTitle.duration_seconds ? (ripTitle.duration_seconds / 60).toFixed(1) : "—",
      chapterCount: ripTitle.chapter_count != null ? String(ripTitle.chapter_count) : "—",
      confidence: mapping?.confidence != null ? mapping.confidence.toFixed(2) : "—",
      reason: mapping?.reason ?? "",
    };
  });
}

/**
 * What to show when a button's action fails.
 *
 * Tauri rejects with the backend's stderr as a bare string, a thrown Error
 * stringifies as "Error: ...", and either can carry a trailing newline. Naming
 * the action matters too: the guided review runs several commands, and a bare
 * message did not say which step had failed.
 */
export function describeActionError(action: string, err: unknown): string {
  const raw = err instanceof Error ? err.message : String(err ?? "");
  const message = raw.replace(/^Error:\s*/, "").trim() || "Unknown error.";
  return `${action} failed: ${message}`;
}

/**
 * Point the review's rows at the job's current mappings before saving.
 *
 * The rows are built once, when the review opens, but mapping can still be
 * running then -- OCR took five minutes on a Parenthood disc -- and every
 * re-run deletes the mapping rows and inserts new ones. A review opened
 * mid-mapping held no mapping ids, so Save skipped every row, saved nothing,
 * and resumed the pipeline, which threw the job back into another full
 * mapping run. Rows are matched to mappings by rip title, which does not
 * change; the person's episode choices are kept.
 */
export function reconcileGuidedReviewRows(
  rows: GuidedReviewRowDraft[],
  mappings: EpisodeMapping[],
  job: Pick<JobSummary, "status" | "awaiting_review">,
): { rows: GuidedReviewRowDraft[]; problem: string | null } {
  if (job.status === "mapping" && !job.awaiting_review) {
    return {
      rows,
      problem: "Episode mapping is still running for this disc. Wait for it to finish, then open the review again.",
    };
  }
  if (mappings.length === 0) {
    return {
      rows,
      problem: "This job has no episode mappings to save. Re-run mapping, then open the review again.",
    };
  }
  const reconciled = rows.map((row) => {
    const current = mappings.find((mapping) => String(mapping.rip_title_id) === row.ripTitleId);
    return { ...row, mappingId: current ? String(current.id) : "" };
  });
  const orphan = reconciled.find((row) => row.status === "map" && !row.mappingId);
  if (orphan) {
    return {
      rows: reconciled,
      problem: `${fileNameFromPath(orphan.sourceFile)} has no episode mapping, so it can't be assigned here. Set it to ignore, or re-run mapping.`,
    };
  }
  return { rows: reconciled, problem: null };
}

export function buildGuidedSplitDrafts(plans: SplitPlan[]): GuidedSplitDraft[] {
  return plans.map((plan) => ({
    splitPlanId: String(plan.id),
    sourceFile: plan.source_file ?? "",
    segmentIndex: plan.segment_index,
    startSeconds: plan.start_seconds != null ? String(plan.start_seconds) : "",
    endSeconds: plan.end_seconds != null ? String(plan.end_seconds) : "",
  }));
}

export function parseScoreBreakdown(value?: string) {
  if (!value) return null;
  try {
    const parsed = JSON.parse(value) as Record<string, unknown>;
    return parsed;
  } catch {
    return null;
  }
}

const TMDB_POSTER_BASE = "https://image.tmdb.org/t/p/w154";

/**
 * The candidate's poster, or null when TMDB has none or the job was
 * identified before posters were kept. The path comes back from a web
 * service, so only the shape TMDB uses is turned into a URL.
 */
export function tmdbPosterUrl(candidate: TmdbCandidate): string | null {
  const path = parseScoreBreakdown(candidate.score_breakdown_json)?.poster_path;
  if (typeof path !== "string" || !/^\/[A-Za-z0-9_-]+\.(jpg|png)$/.test(path)) return null;
  return TMDB_POSTER_BASE + path;
}

/** A sentence or two about the candidate, when TMDB has one. */
export function tmdbOverview(candidate: TmdbCandidate): string | null {
  const overview = parseScoreBreakdown(candidate.score_breakdown_json)?.overview;
  return typeof overview === "string" && overview.trim() ? overview.trim() : null;
}

export function tmdbCandidateDisplay(candidate: TmdbCandidate) {
  const year = candidate.year ?? "—";
  return `${candidate.title} (${year}) • ${candidate.media_type.toUpperCase()} • ${(candidate.score * 100).toFixed(1)}%`;
}

export function movieSlotCount(movieMode?: "single" | "double_feature" | "trilogy" | null) {
  if (movieMode === "double_feature") return 2;
  if (movieMode === "trilogy") return 3;
  return 1;
}

/** "C1_t02.mkv • 75.2 min • 11 chapters" -- enough to tell two features apart. */
export function movieSourceLabel(ripTitle: RipTitle) {
  const parts = [fileNameFromPath(ripTitle.source_file)];
  if (ripTitle.duration_seconds) parts.push(`${(ripTitle.duration_seconds / 60).toFixed(1)} min`);
  if (ripTitle.chapter_count != null) parts.push(`${ripTitle.chapter_count} chapters`);
  return parts.join(" • ");
}

/** The rip title a movie slot will be named from, or null when none can be. */
export function movieSlotSourceId(sources: MovieSlotSource[] | undefined, slotIndex: number): number | null {
  return sources?.find((source) => source.slot_index === slotIndex)?.rip_title_id ?? null;
}

/**
 * For the rip-titles table: which movie each file will become. Files are
 * listed in rip order, which is not slot order, so without this the table
 * invited reading the first row as slot 1 -- and a double feature reached the
 * NAS with the two movies under each other's names.
 */
export function movieForRipTitle(
  ripTitleId: number,
  sources: MovieSlotSource[] | undefined,
  selected: SelectedMovieSlot[],
): string | null {
  const source = sources?.find((entry) => entry.rip_title_id === ripTitleId);
  if (!source) return null;
  const movie = selected.find((slot) => slot.slot_index === source.slot_index);
  if (!movie) return `Slot ${source.slot_index}`;
  return `Slot ${source.slot_index}: ${movie.title}${movie.year ? ` (${movie.year})` : ""}`;
}

export function formatRelativeTime(value?: string | null) {
  if (!value) return "—";
  const parsed = Date.parse(value);
  if (Number.isNaN(parsed)) return value;
  const deltaSeconds = Math.max(0, Math.floor((Date.now() - parsed) / 1000));
  if (deltaSeconds < 10) return "just now";
  if (deltaSeconds < 60) return `${deltaSeconds}s ago`;
  const minutes = Math.floor(deltaSeconds / 60);
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.floor(hours / 24);
  return `${days}d ago`;
}

export function formatEta(seconds?: number | null) {
  if (seconds == null || !Number.isFinite(seconds)) return null;
  const total = Math.max(0, Math.round(seconds));
  const mins = Math.floor(total / 60);
  const secs = total % 60;
  if (mins <= 0) return `${secs}s left`;
  if (mins < 60) return `${mins}m ${secs}s left`;
  const hours = Math.floor(mins / 60);
  return `${hours}h ${mins % 60}m left`;
}

export function formatDurationSince(value?: string | null) {
  if (!value) return null;
  const parsed = Date.parse(value);
  if (Number.isNaN(parsed)) return null;
  const deltaSeconds = Math.max(0, Math.floor((Date.now() - parsed) / 1000));
  const mins = Math.floor(deltaSeconds / 60);
  const secs = deltaSeconds % 60;
  if (mins <= 0) return `${secs}s in stage`;
  if (mins < 60) return `${mins}m ${secs}s in stage`;
  const hours = Math.floor(mins / 60);
  return `${hours}h ${mins % 60}m in stage`;
}

export function formatCompletionSince(value?: string | null) {
  if (!value) return null;
  const parsed = Date.parse(value);
  if (Number.isNaN(parsed)) return null;
  const deltaSeconds = Math.max(0, Math.floor((Date.now() - parsed) / 1000));
  const mins = Math.floor(deltaSeconds / 60);
  const secs = deltaSeconds % 60;
  if (mins <= 0) return `Completed ${secs}s ago`;
  if (mins < 60) return `Completed ${mins}m ${secs}s ago`;
  const hours = Math.floor(mins / 60);
  return `Completed ${hours}h ${mins % 60}m ago`;
}

export function formatCalendarDate(value?: string | null) {
  if (!value) return null;
  const parsed = Date.parse(value);
  if (Number.isNaN(parsed)) return value;
  return new Date(parsed).toLocaleDateString();
}

export function getPipelineStages(mediaType?: "tv" | "movie" | null) {
  return mediaType === "movie" ? MOVIE_PIPELINE_STAGES : TV_PIPELINE_STAGES;
}

export function getProgressPercent(status: JobStatus, stages: JobStatus[]) {
  if (status === "error") return 100;
  const index = stages.indexOf(status);
  if (index < 0) return 0;
  return Math.round((index / (stages.length - 1)) * 100);
}

export function getPipelineStageIndex(status: JobStatus, stages: JobStatus[], currentStage?: string | null) {
  const current = stages.indexOf((currentStage as JobStatus) ?? status);
  if (current >= 0) return current;
  const direct = stages.indexOf(status);
  return direct >= 0 ? direct : 0;
}

export function getActivityState(status: JobStatus, reviewNeeded: boolean, lastActivityAt?: string | null) {
  if (reviewNeeded) return "Waiting for review";
  if (status === "done") return "Completed";
  if (status === "error") return "Needs attention";
  const parsed = lastActivityAt ? Date.parse(lastActivityAt) : Number.NaN;
  if (Number.isNaN(parsed)) return "Monitoring";
  const ageSeconds = Math.max(0, Math.floor((Date.now() - parsed) / 1000));
  if (ageSeconds <= 20) return "Active now";
  if (ageSeconds <= 120) return "Working";
  return `Quiet for ${formatRelativeTime(lastActivityAt)}`;
}

export function isLogWarning(log: JobLog) {
  return log.level === "WARNING" || log.level === "ERROR";
}

export function getHeroSubtitle(
  snapshot: JobSnapshot,
  isMultiMovie: boolean,
  selectedMovies: SelectedMovieSlot[],
): string | null {
  if (isMultiMovie) {
    if (selectedMovies.length > 0) {
      return selectedMovies.map((slot) => `${slot.slot_index}. ${slot.title}`).join(" • ");
    }
    return ["queued", "ripping"].includes(snapshot.job.status) ? null : "No selected movie slots yet";
  }
  if (snapshot.selected_media?.title) {
    return snapshot.selected_media.title;
  }
  return ["queued", "ripping"].includes(snapshot.job.status) ? null : "No selected TMDB media yet";
}

/**
 * Why a card cannot start yet, or null when it can. A single-episode disc
 * without its show or episode would be mapped as a full season instead --
 * the per-disc review this scope exists to avoid -- so it waits for both.
 */
export function startBlockedReason(form: StartJobRequest): string | null {
  if (form.mediaType !== "tv" || form.discScope !== "single_episode") return null;
  if (form.tmdbShowId == null) return "Look up and choose the show first.";
  if (form.seasonNumber == null) return "Choose the season first.";
  if (form.episodeRangeStart == null) return "Choose which episode is on this disc.";
  return null;
}

/**
 * The job that stops continuous mode from starting this disc again: the
 * newest job for the disc in this drive, when that job failed.
 *
 * A drive that cannot open a disc reports it as gone and back again, which
 * looks exactly like a person swapping discs. Without this, a disc that
 * failed was started again the moment it reappeared -- a new job every eight
 * minutes, all night, on a disc the drive could not read (Newsies,
 * 2026-12-23). A failed disc waits for a person: Resume, or Start by hand.
 * A disc whose newest job finished is still started again when re-inserted.
 */
export function failedJobForDisc(jobs: JobSummary[], drive: string, label: string): JobSummary | null {
  let newest: JobSummary | null = null;
  for (const job of jobs) {
    if (job.disc_label !== label) continue;
    if ((job.optical_drive ?? "").toUpperCase() !== drive.toUpperCase()) continue;
    if (newest === null || job.updated_at > newest.updated_at) newest = job;
  }
  return newest !== null && newest.status === "error" ? newest : null;
}

/**
 * The card after a single-episode job starts: the episode is cleared so the
 * next disc cannot silently reuse it -- with ~80 one-story discs, a stale pick
 * would name every following disc after the same story.
 */
export function clearPickedEpisode(form: StartJobRequest): StartJobRequest {
  if (form.discScope !== "single_episode") return form;
  return { ...form, episodeRangeStart: null, episodeRangeEnd: null };
}

export function normalizeStartRequest(form: StartJobRequest): StartJobRequest {
  if (form.mediaType === "movie") {
    return {
      discLabel: form.discLabel.trim(),
      opticalDrive: form.opticalDrive ?? null,
      mediaType: form.mediaType,
      movieMode: form.movieMode,
    };
  }
  if (form.discScope === "compilation") {
    // A compilation holds episodes from across the show, so there is no season
    // and no range to send -- only whether the specials are in scope.
    return {
      discLabel: form.discLabel.trim(),
      opticalDrive: form.opticalDrive ?? null,
      mediaType: form.mediaType,
      discScope: form.discScope,
      includeSpecials: form.includeSpecials ?? false,
      tmdbShowId: form.tmdbShowId ?? null,
    };
  }
  if (form.discScope === "partial_season") {
    return {
      discLabel: form.discLabel.trim(),
      opticalDrive: form.opticalDrive ?? null,
      mediaType: form.mediaType,
      discScope: form.discScope,
      seasonNumber: form.seasonNumber ?? null,
      episodeRangeStart: form.episodeRangeStart ?? null,
      episodeRangeEnd: form.episodeRangeEnd ?? null,
      tmdbShowId: form.tmdbShowId ?? null,
    };
  }
  if (form.discScope === "single_episode") {
    // The picked episode travels as a one-episode range; start is the pick.
    return {
      discLabel: form.discLabel.trim(),
      opticalDrive: form.opticalDrive ?? null,
      mediaType: form.mediaType,
      discScope: form.discScope,
      seasonNumber: form.seasonNumber ?? null,
      episodeRangeStart: form.episodeRangeStart ?? null,
      episodeRangeEnd: form.episodeRangeStart ?? null,
      tmdbShowId: form.tmdbShowId ?? null,
    };
  }
  return {
    discLabel: form.discLabel.trim(),
    opticalDrive: form.opticalDrive ?? null,
    mediaType: form.mediaType,
    discScope: form.discScope,
    tmdbShowId: form.tmdbShowId ?? null,
    seasonNumber: form.seasonNumber ?? null,
    episodeRangeStart: null,
    episodeRangeEnd: null,
  };
}

export function buildConfigDraft(config?: Record<string, unknown> | null) {
  const source = config ?? {};
  return {
    tmdb_api_key: String(source.tmdb_api_key ?? ""),
    makemkv_path: String(source.makemkv_path ?? ""),
    ffmpeg_path: String(source.ffmpeg_path ?? ""),
    ffprobe_path: String(source.ffprobe_path ?? ""),
    staging_root: String(source.staging_root ?? ""),
    nas_root: String(source.nas_root ?? ""),
    default_order_mode: String(source.default_order_mode ?? "aired"),
    collision_policy: String(source.collision_policy ?? "skip"),
    rip_title_selection: String(source.rip_title_selection ?? "auto"),
    eject_after_rip: String(source.eject_after_rip ?? false),
    verify_transfers: String(source.verify_transfers ?? false),
    clear_local_after_transfer: String(source.clear_local_after_transfer ?? false),
    notify_webhook_url: String(source.notify_webhook_url ?? ""),
    rip_drive_retries: String(source.rip_drive_retries ?? 8),
    rip_drive_retry_minutes: String(source.rip_drive_retry_minutes ?? 2),
    rip_auto_retries: String(source.rip_auto_retries ?? 1),
    rescue_mode: String(source.rescue_mode ?? "off"),
    rescue_retry_passes: String(source.rescue_retry_passes ?? 2),
    rescue_settle_minutes: String(source.rescue_settle_minutes ?? 30),
    rip_stall_timeout_minutes: String(Math.round(Number(source.rip_stall_timeout_seconds ?? 900) / 60)),
    disc_scan_timeout_minutes: String(Math.round(Number(source.disc_scan_timeout_seconds ?? 600) / 60)),
  };
}

/**
 * Config keys the backend expects as real booleans.
 *
 * The settings form keeps every field as a string, so these must be converted
 * back before saving -- otherwise the JSON stores "false", which is truthy on
 * the Python side.
 */
export const BOOLEAN_CONFIG_KEYS = ["eject_after_rip", "verify_transfers", "clear_local_after_transfer"];

/** Whole-number settings; a blank or mistyped field falls back to its default. */
export const NUMERIC_CONFIG_DEFAULTS: Record<string, number> = {
  rip_drive_retries: 8,
  rip_drive_retry_minutes: 2,
  rip_auto_retries: 1,
  rescue_retry_passes: 2,
  rescue_settle_minutes: 30,
};

export function coerceConfigDraft(draft: Record<string, string>): Record<string, unknown> {
  const coerced: Record<string, unknown> = { ...draft };
  for (const [key, fallback] of Object.entries(NUMERIC_CONFIG_DEFAULTS)) {
    if (key in coerced) {
      const parsed = Number.parseInt(String(coerced[key]), 10);
      coerced[key] = Number.isFinite(parsed) && parsed >= 0 ? parsed : fallback;
    }
  }
  // Shown in minutes because nobody thinks in 900 seconds; stored in seconds.
  if ("rip_stall_timeout_minutes" in coerced) {
    const minutes = Number.parseInt(String(coerced.rip_stall_timeout_minutes), 10);
    coerced.rip_stall_timeout_seconds = Number.isFinite(minutes) && minutes >= 0 ? minutes * 60 : 900;
    delete coerced.rip_stall_timeout_minutes;
  }
  // Same for the disc scan, except 0 is not "no limit": a scan with no time
  // at all would always fail, so a blank, zero or mistyped value keeps the default.
  if ("disc_scan_timeout_minutes" in coerced) {
    const minutes = Number.parseInt(String(coerced.disc_scan_timeout_minutes), 10);
    coerced.disc_scan_timeout_seconds = Number.isFinite(minutes) && minutes > 0 ? minutes * 60 : 600;
    delete coerced.disc_scan_timeout_minutes;
  }
  for (const key of BOOLEAN_CONFIG_KEYS) {
    if (key in coerced) {
      coerced[key] = String(coerced[key]) === "true";
    }
  }
  return coerced;
}

export type DriveCardState = {
  id: string;
  form: StartJobRequest;
  continuousMode: boolean;
  continuousStatus: string | null;
};

export const DRIVE_CARDS_STORAGE_KEY = "autorippr-drive-cards";

export function createCardId() {
  return globalThis.crypto?.randomUUID?.() ?? `drive-card-${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

export function buildDefaultStartJobRequest(): StartJobRequest {
  return {
    discLabel: "",
    opticalDrive: null,
    mediaType: "movie",
    movieMode: "single",
    discScope: "full_season",
    seasonNumber: 1,
    episodeRangeStart: 1,
    episodeRangeEnd: 10,
  };
}

export function buildDriveCardState(): DriveCardState {
  return {
    id: createCardId(),
    form: buildDefaultStartJobRequest(),
    continuousMode: false,
    continuousStatus: null,
  };
}

/**
 * Reduce a drive card to the part worth remembering between sessions.
 *
 * Deliberately excludes the disc label, which belongs to whatever disc is in
 * the drive right now, and continuous mode, which stays opt-in per session --
 * restoring it would mean an app launched weeks later starts ripping whatever
 * disc happens to be sitting in the tray.
 */
export function serializeDriveCards(cards: DriveCardState[]): string {
  return JSON.stringify(
    cards.map((card) => ({
      id: card.id,
      form: {
        opticalDrive: card.form.opticalDrive ?? null,
        mediaType: card.form.mediaType,
        movieMode: card.form.movieMode,
        discScope: card.form.discScope,
        seasonNumber: card.form.seasonNumber ?? null,
        episodeRangeStart: card.form.episodeRangeStart ?? null,
        episodeRangeEnd: card.form.episodeRangeEnd ?? null,
      },
    })),
  );
}

/**
 * Rebuild drive cards from storage, falling back to a single default card.
 *
 * Anything unrecognised is discarded rather than trusted: this is parsing
 * data written by an older version of the app, and a malformed entry must not
 * leave the user with a blank sidebar.
 */
export function deserializeDriveCards(raw: string | null): DriveCardState[] {
  if (!raw) return [buildDriveCardState()];
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return [buildDriveCardState()];
  }
  if (!Array.isArray(parsed) || parsed.length === 0) return [buildDriveCardState()];

  const defaults = buildDefaultStartJobRequest();
  const cards: DriveCardState[] = [];
  for (const entry of parsed) {
    if (!entry || typeof entry !== "object") continue;
    const form = (entry as { form?: Partial<StartJobRequest> }).form ?? {};
    const mediaType = form.mediaType === "tv" ? "tv" : "movie";
    cards.push({
      id: typeof (entry as { id?: unknown }).id === "string" ? (entry as { id: string }).id : createCardId(),
      form: {
        ...defaults,
        // The label always comes from the disc currently in the drive.
        discLabel: "",
        opticalDrive: typeof form.opticalDrive === "string" ? form.opticalDrive : null,
        mediaType,
        movieMode: form.movieMode ?? defaults.movieMode,
        discScope: form.discScope ?? defaults.discScope,
        seasonNumber: typeof form.seasonNumber === "number" ? form.seasonNumber : defaults.seasonNumber,
        episodeRangeStart:
          typeof form.episodeRangeStart === "number" ? form.episodeRangeStart : defaults.episodeRangeStart,
        episodeRangeEnd:
          typeof form.episodeRangeEnd === "number" ? form.episodeRangeEnd : defaults.episodeRangeEnd,
      },
      continuousMode: false,
      continuousStatus: null,
    });
  }
  return cards.length ? cards : [buildDriveCardState()];
}

/**
 * Turn a disc's volume label into something worth searching TMDB for.
 *
 * Mirrors the backend's cleaning so the lookup box is prefilled with the same
 * query the pipeline would use. A label carries the pressing's concerns --
 * aspect ratio, edition, which disc of the set -- and none of those belong in
 * a search for the show's name.
 */
export function showQueryFromLabel(label: string | null | undefined): string {
  if (!label) return "";
  return label
    .toLowerCase()
    .replace(/[_\-.]+/g, " ")
    .replace(/\b(disc|disk|dvd|vol|volume|season|ep|episode)\b/g, " ")
    .replace(/\bbo?o?k\s*\d{1,2}\b/g, " ")
    .replace(/\bvol(?:ume)?\s*\d{1,2}\b/g, " ")
    .replace(/\bs\d{1,2}\s?e\d{1,3}\b/g, " ")
    .replace(/\b[sd]\s?\d{1,2}\b/g, " ")
    .replace(/\b(4\s?x\s?3|16\s?x\s?9|ws|fs|ntsc|pal|se|ce|dts|ac3|thx)\b/g, " ")
    .replace(/\s+/g, " ")
    .trim();
}

/** Season number named by the label, if it names one. */
export function seasonFromLabel(label: string | null | undefined): number | null {
  if (!label) return null;
  const flat = label.replace(/[_\-.]+/g, " ");
  const match =
    /\bseason\s*(\d{1,2})\b/i.exec(flat) ??
    // Avatar and much anime number seasons as books: AVATAR_BK3_VOL1 is S3.
    /\bbo?o?k\s*(\d{1,2})\b/i.exec(flat) ??
    /\bs(\d{1,2})\s?e\d{1,3}\b/i.exec(flat) ??
    /\bs\s?(\d{1,2})\b/i.exec(flat);
  return match ? Number(match[1]) : null;
}

/** Which disc of a boxed set the label says this is. */
export function discNumberFromLabel(label: string | null | undefined): number | null {
  if (!label) return null;
  const flat = label.replace(/[_\-.]+/g, " ");
  const match =
    /\bdis[ck]\s*(\d{1,2})\b/i.exec(flat) ??
    // "Volume" is one disc of a set on most TV releases.
    /\bvol(?:ume)?\s*(\d{1,2})\b/i.exec(flat) ??
    /\bd\s?(\d{1,2})\b/i.exec(flat);
  return match ? Number(match[1]) : null;
}

/**
 * Which episodes disc N of a boxed set probably holds.
 *
 * Mirrors `suggest_episode_range` in tmdb.py so the card can prefill without a
 * round-trip. Studios cut a season evenly across its discs, with the remainder
 * falling to the earlier ones. Returns null rather than a guess when the
 * inputs cannot support one -- a wrong prefill is worse than an empty box.
 */
export function suggestEpisodeRange(
  episodeCount: number,
  discNumber: number | null | undefined,
  discsInSet: number | null | undefined,
): { start: number; end: number } | null {
  if (!episodeCount || !discNumber || !discsInSet) return null;
  if (discNumber < 1 || discsInSet < 1 || discNumber > discsInSet) return null;

  const perDisc = Math.floor(episodeCount / discsInSet);
  const remainder = episodeCount % discsInSet;
  if (perDisc < 1) return null;

  let start = 1;
  for (let index = 1; index < discNumber; index += 1) {
    start += perDisc + (index <= remainder ? 1 : 0);
  }
  const end = start + perDisc + (discNumber <= remainder ? 1 : 0) - 1;
  return { start, end: Math.min(end, episodeCount) };
}
