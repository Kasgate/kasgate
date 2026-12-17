/**
 * Paging for the client-side CSV / JSON export. Pure helpers (the fetchers are injected) so the early stop and the
 * truncation flag can be unit tested. Lists arrive newest-first.
 */
import type { DateRange } from "./range";

export const EXPORT_PAGE_SIZE = 200;
export const EXPORT_MAX_PAGES = 50;
export const EXPORT_ROW_LIMIT = EXPORT_PAGE_SIZE * EXPORT_MAX_PAGES;

export const EXPORT_TRUNCATED_MESSAGE =
  "Export reached the " + EXPORT_ROW_LIMIT.toLocaleString("en-US") + "-row limit; narrow the date range to export all rows.";

export interface PagedExport<T> {
  rows: T[];
  /** True when the page cap was reached while more rows inside the range could still exist. */
  truncated: boolean;
}

export interface PageStop {
  /** True when this page reached rows older than the range start, so no later page can match. */
  stop: boolean;
  /** True when this page was full and did not reach the range start (more matching rows may exist). */
  mayHaveMore: boolean;
}

/**
 * Decides whether to stop after a newest-first page. `keyOf` returns the timestamp the list is ordered by (created_at);
 * `latestOf` returns the latest timestamp a row can match the range on (e.g. settled_at, which is never before
 * created_at). Once every row on a page was created before range.from AND none of them can still match, every later
 * (older) row was created even earlier and cannot match either.
 */
export function pageStop<T>(
  batch: readonly T[],
  pageSize: number,
  range: DateRange,
  keyOf: (row: T) => string | null | undefined,
  latestOf: (row: T) => string | null | undefined = keyOf,
): PageStop {
  const full = batch.length >= pageSize;
  if (!full) return { stop: true, mayHaveMore: false };
  const older = batch.every((row) => {
    const key = keyOf(row);
    const latest = latestOf(row) ?? key;
    return typeof key === "string" && key.slice(0, 10) < range.from && (typeof latest !== "string" || latest.slice(0, 10) < range.from);
  });
  return { stop: older, mayHaveMore: !older };
}

/** Walks newest-first pages until a short page, the early stop, or the page cap. */
export async function collectPages<T>(
  fetchPage: (limit: number, offset: number) => Promise<readonly T[] | null>,
  range: DateRange,
  keyOf: (row: T) => string | null | undefined,
  latestOf?: (row: T) => string | null | undefined,
  pageSize: number = EXPORT_PAGE_SIZE,
  maxPages: number = EXPORT_MAX_PAGES,
): Promise<PagedExport<T>> {
  const rows: T[] = [];
  for (let page = 0; page < maxPages; page++) {
    const batch = await fetchPage(pageSize, page * pageSize);
    if (batch === null) return { rows, truncated: false };
    rows.push(...batch);
    const { stop, mayHaveMore } = pageStop(batch, pageSize, range, keyOf, latestOf);
    if (stop) return { rows, truncated: false };
    if (page === maxPages - 1) return { rows, truncated: mayHaveMore };
  }
  return { rows, truncated: false };
}
