import type { Member, Thread } from "@/types";
import fs from "fs";
import path from "path";
import { COMMITTEE_SUFFIX_RE, TREND_ALIASES, TREND_STOPWORDS } from "@/lib/utils";
import { getMemberMinistry } from "@/lib/ministry.mjs";
import { currentSession, jstDate } from "@/lib/session.mjs";
import { isThreadFile } from "@/lib/thread-files.mjs";

const THREADS_DIR = path.join(process.cwd(), "data", "threads");
const MEMBERS_PATH = path.join(process.cwd(), "data", "members.json");

// Module-level caches — safe because data files are read-only during a
// build and the Node.js process is reused across static generation calls
// within the same worker. Without this cache, every getThread/getMembers
// call re-reads all JSON files from disk, which becomes catastrophic when
// generating 2,400+ OGP images on a single Vercel worker.
let _threadsCache: Thread[] | null = null;
let _membersCache: Record<string, Member> | null = null;

// Parsing a data file must fail with the file's NAME (#57). A corrupt
// `data/threads/{date}.json` used to reach the Vercel build as a bare
// "Unexpected token ... in JSON", with nothing to say which of ~150 files it
// came from — a build failure nobody can act on in one step.
//
// Deliberately still fatal. The publish chain (validate-data / generate-feeds /
// generate-sitemap) names and SKIPS a broken file so the run can continue, and
// that is right for those; silently skipping here would drop a whole date from
// the site instead, which is a data loss that looks like a successful build.
// Since #57 the pipeline writes these files atomically, so one that is corrupt
// arrived by another route (a hand edit, a bad merge) and wants a person.
function parseJsonFile(filePath: string): unknown {
  const raw = fs.readFileSync(filePath, "utf-8");
  try {
    return JSON.parse(raw);
  } catch (e) {
    const detail = e instanceof Error ? e.message : String(e);
    throw new Error(`Corrupt JSON data file: ${filePath} — ${detail}`);
  }
}

function loadThreads(): Thread[] {
  if (_threadsCache) return _threadsCache;
  if (!fs.existsSync(THREADS_DIR)) return [];

  const files = fs
    .readdirSync(THREADS_DIR)
    .filter(isThreadFile)
    .sort();

  const threads: Thread[] = [];
  for (const file of files) {
    const data = parseJsonFile(path.join(THREADS_DIR, file));
    if (Array.isArray(data)) {
      threads.push(...data);
    }
  }
  _threadsCache = threads;
  return threads;
}

function loadMembers(): Record<string, Member> {
  if (_membersCache) return _membersCache;
  if (!fs.existsSync(MEMBERS_PATH)) return {};

  const data = parseJsonFile(MEMBERS_PATH);
  if (data && typeof data === "object" && !Array.isArray(data)) {
    _membersCache = data as Record<string, Member>;
    return _membersCache;
  }
  return {};
}

export function getThreads(): Thread[] {
  return loadThreads().sort((a, b) => b.date.localeCompare(a.date));
}

// Existing ministries and institutions that are "actors" rather than
// trending topics. Proposed/debated bodies (e.g. 防災庁) are intentionally
// NOT listed — they can legitimately be the subject of debate.
const TREND_MINISTRY_BLOCKLIST: ReadonlySet<string> = new Set([
  // Cabinet and ministries
  "内閣府", "内閣官房", "総務省", "法務省", "外務省", "財務省",
  "文部科学省", "厚生労働省", "農林水産省", "経済産業省",
  "国土交通省", "環境省", "防衛省", "国交省",
  // Agencies
  "復興庁", "デジタル庁", "こども家庭庁", "消費者庁", "金融庁",
  "警察庁", "文化庁", "スポーツ庁", "観光庁", "気象庁",
  "会計検査院", "人事院",
  // Other institutional actors
  "国立国会図書館", "関係省庁", "事務局",
]);

let _trendBlocklistCache: Set<string> | null = null;

/** Blocklist of keywords that should never appear in trend aggregation. */
function getTrendBlocklist(): Set<string> {
  if (_trendBlocklistCache) return _trendBlocklistCache;
  const blocklist = new Set<string>(TREND_MINISTRY_BLOCKLIST);
  // Politicians are handled by dedicated profile pages — they should not
  // surface as trend keywords even when an AI extractor names them.
  for (const m of Object.values(loadMembers())) {
    if (m.name) blocklist.add(m.name);
  }
  _trendBlocklistCache = blocklist;
  return blocklist;
}

/**
 * Count, for each keyword in a thread, how many distinct speeches mention it.
 * Returns the top-N most-mentioned keywords as a map.
 *
 * Pipeline per keyword:
 *   1. Alias normalization (variant → canonical form) — merges variant counts
 *      BEFORE any filtering, so "令和8年度予算成立" joins "令和8年度予算".
 *   2. Drop politician names and institutional actors (member + ministry list).
 *   3. Drop procedural stopwords and bare committee names.
 *   4. Dedupe within each speech so one repeated keyword counts once.
 *   5. Take the top-N by speech frequency.
 *
 * Filters are applied BEFORE the top-N cap so noise can't evict legitimate
 * topics.
 */
function threadKeywordCounts(thread: Thread, n: number): Record<string, number> {
  const blocklist = getTrendBlocklist();
  const counts: Record<string, number> = {};
  for (const s of thread.speeches) {
    const seenInSpeech = new Set<string>();
    for (const raw of s.keywords) {
      const k = TREND_ALIASES[raw] ?? raw;
      if (seenInSpeech.has(k)) continue;
      seenInSpeech.add(k);
      if (blocklist.has(k)) continue;
      if (TREND_STOPWORDS.has(k)) continue;
      if (COMMITTEE_SUFFIX_RE.test(k)) continue;
      counts[k] = (counts[k] || 0) + 1;
    }
  }
  const top = Object.entries(counts)
    .sort((a, b) => b[1] - a[1])
    .slice(0, n);
  return Object.fromEntries(top);
}

/** Lightweight thread summaries for feed and sidebar (no raw speeches). */
export type ThreadSummary = Pick<
  Thread,
  | "id" | "date" | "committee" | "house" | "topic" | "topicTag" | "topicColor"
  | "source" | "sourceLabel" | "procedural" | "summary" | "impact" | "debate" | "outcome"
> & {
  speechCount: number;
  memberIds: string[];
  /**
   * Top keywords for trend aggregation: keyword → number of distinct speeches
   * in this thread that mention it. Capped at top-10 unique keywords.
   */
  keywordCounts: Record<string, number>;
  /** First news article with an image, for link-card preview. */
  newsPreview?: { title: string; url: string; image: string };
};

export function getThreadsSummary(): ThreadSummary[] {
  return loadThreads()
    .sort((a, b) => b.date.localeCompare(a.date))
    .map((t) => {
      const newsWithImage = t.context?.news?.find((n) => n.image);
      return {
        id: t.id,
        date: t.date,
        committee: t.committee,
        house: t.house,
        topic: t.topic,
        topicTag: t.topicTag,
        topicColor: t.topicColor,
        source: t.source,
        sourceLabel: t.sourceLabel,
        procedural: t.procedural,
        summary: t.summary,
        impact: t.impact,
        debate: t.debate,
        outcome: t.outcome,
        speechCount: t.speeches.length,
        memberIds: [...new Set(t.speeches.map((s) => s.memberId))],
        keywordCounts: threadKeywordCounts(t, 10),
        newsPreview: newsWithImage
          ? { title: newsWithImage.title, url: newsWithImage.url, image: newsWithImage.image! }
          : undefined,
      };
    });
}

export function getThread(id: string): Thread | undefined {
  return loadThreads().find((t) => t.id === id);
}

export function getMembers(): Record<string, Member> {
  return loadMembers();
}

// The `members` map handed to page components exists so a component can
// look up a *speaker's* display data (name, party, role, rank, avatar) by
// id — it is never the source of the `links` chips, which render only for
// the one focused member on /m/{memberId} via that page's separate
// `member` prop (see getMember). This is a static-export site, so a page's
// props are serialized into every generated HTML file; the roster is ~1,300
// members shared across ~8,400 pages, so anything added to every member's
// entry is multiplied that many times over. `links` alone roughly doubled
// members.json's size and tipped a Vercel build into ENOSPC — see #98 for
// the underlying problem (page weight scaling with roster size), which this
// does not fix, only mitigates for this one field.
//
// Never mutate the cached map returned by loadMembers() — it's memoised,
// and mutating an entry in place would also strip links from the profile
// page's own focused `member`, which is the same object when the two are
// requested in the same build worker.
let _membersForDisplayCache: Record<string, Member> | null = null;

export function getMembersForDisplay(): Record<string, Member> {
  if (_membersForDisplayCache) return _membersForDisplayCache;
  const stripped: Record<string, Member> = {};
  for (const [id, m] of Object.entries(loadMembers())) {
    if (!m.links) {
      stripped[id] = m;
      continue;
    }
    const copy = { ...m };
    delete copy.links;
    stripped[id] = copy;
  }
  _membersForDisplayCache = stripped;
  return stripped;
}

// The display map narrowed to the given member ids. Pages that only render
// the speakers of their own threads pass this instead of the whole roster, so
// their serialized props stay proportional to what they show rather than to
// the roster size (#98). Ids missing from the roster are left out, which reads
// the same as indexing the full map: `members[id]` is undefined either way.
export function getMembersForDisplayByIds(ids: Iterable<string>): Record<string, Member> {
  const all = getMembersForDisplay();
  const picked: Record<string, Member> = {};
  for (const id of ids) {
    if (id in all) picked[id] = all[id];
  }
  return picked;
}

export function getMember(id: string): Member | undefined {
  return loadMembers()[id];
}

export function getAllThreadIds(): string[] {
  return loadThreads().map((t) => t.id);
}

// --- Council data for /council pages ---

export type CouncilMeeting = {
  date: string;
  threadCount: number;
  speechCount: number;
  topics: string[];
};

export type CouncilInfo = {
  slug: string;
  name: string;
  meetings: CouncilMeeting[];
  totalThreads: number;
  totalSpeeches: number;
};

function councilSlug(name: string): string {
  // Stable slug from Japanese council name
  const map: Record<string, string> = {
    "規制改革推進会議": "kisei",
    "移住・二地域居住等促進専門委員会": "nichiiki",
    "関係人口懇談会": "kankeijinkou",
    "国土審議会推進部会": "suishin",
    "地域生活圏専門委員会": "chiikiseikatsu",
    "地方創生2.0有識者会議": "chihousousei",
    "デジタル田園都市構想": "digital-denen",
    "居住支援検討会": "kyojushien",
    "審議会": "council-general",
  };
  return map[name] || name.replace(/[・\s]/g, "-");
}

export function getCouncils(): CouncilInfo[] {
  const threads = loadThreads();
  const byLabel: Record<string, Thread[]> = {};

  for (const t of threads) {
    if (t.source !== "council") continue;
    const label = t.sourceLabel || t.committee;
    if (!byLabel[label]) byLabel[label] = [];
    byLabel[label].push(t);
  }

  return Object.entries(byLabel).map(([name, ts]) => {
    const byDate: Record<string, Thread[]> = {};
    for (const t of ts) {
      if (!byDate[t.date]) byDate[t.date] = [];
      byDate[t.date].push(t);
    }

    const meetings = Object.entries(byDate)
      .sort(([a], [b]) => a.localeCompare(b))
      .map(([date, dts]) => ({
        date,
        threadCount: dts.length,
        speechCount: dts.reduce((s, t) => s + t.speeches.length, 0),
        topics: dts.map((t) => t.topic),
      }));

    return {
      slug: councilSlug(name),
      name,
      meetings,
      totalThreads: ts.length,
      totalSpeeches: ts.reduce((s, t) => s + t.speeches.length, 0),
    };
  }).sort((a, b) => b.totalThreads - a.totalThreads);
}

export function getCouncilSlugs(): string[] {
  return getCouncils().map((c) => c.slug);
}

export function getAllMemberIds(): string[] {
  return Object.keys(loadMembers());
}

// --- Per-member speech statistics (shared by /gov pages and /m metadata) ---

export type MemberStats = {
  speechCount: number;
  /** Same "YYYY.MM.DD" format as Thread.date. */
  latestDate: string;
  latestCommittee: string;
  /** True when every thread is a Diet record (source "ndl", or legacy threads with no source). */
  dietOnly: boolean;
  /**
   * Up to TOP_TOPICS_PER_MEMBER thread topics, most speeches first. Ties go to
   * the more recent topic, then to plain string order, so the pick is the same
   * on every build.
   */
  topTopics: string[];
};

const TOP_TOPICS_PER_MEMBER = 3;

let _memberStatsCache: Map<string, MemberStats> | null = null;

/** Aggregate speech count / latest appearance / main topics per memberId over all threads. */
export function getMemberStats(): Map<string, MemberStats> {
  if (_memberStatsCache) return _memberStatsCache;
  const stats = new Map<string, MemberStats>();
  const topics = new Map<string, Map<string, { count: number; latestDate: string }>>();
  for (const t of loadThreads()) {
    const perThread = new Map<string, number>();
    for (const s of t.speeches) {
      if (!s.memberId) continue;
      perThread.set(s.memberId, (perThread.get(s.memberId) || 0) + 1);
    }
    const isDiet = !t.source || t.source === "ndl";
    for (const [id, count] of perThread) {
      const prev = stats.get(id);
      if (!prev) {
        stats.set(id, {
          speechCount: count,
          latestDate: t.date,
          latestCommittee: t.committee,
          dietOnly: isDiet,
          topTopics: [],
        });
      } else {
        prev.speechCount += count;
        prev.dietOnly &&= isDiet;
        if (t.date.localeCompare(prev.latestDate) > 0) {
          prev.latestDate = t.date;
          prev.latestCommittee = t.committee;
        }
      }
      // Procedural threads (chair elections, committee setup) say nothing
      // about what a member works on, same as the digest's highlights.
      if (!t.topic || t.procedural) continue;
      let byTopic = topics.get(id);
      if (!byTopic) topics.set(id, (byTopic = new Map()));
      const tp = byTopic.get(t.topic);
      if (!tp) byTopic.set(t.topic, { count, latestDate: t.date });
      else {
        tp.count += count;
        if (t.date.localeCompare(tp.latestDate) > 0) tp.latestDate = t.date;
      }
    }
  }
  for (const [id, byTopic] of topics) {
    stats.get(id)!.topTopics = [...byTopic]
      .sort(
        ([a, x], [b, y]) =>
          y.count - x.count ||
          y.latestDate.localeCompare(x.latestDate) ||
          // Code-unit order, not localeCompare: the last tie-break must not
          // depend on the build machine's ICU data, or two builds of the same
          // data could pick different topics.
          (a < b ? -1 : a > b ? 1 : 0),
      )
      .slice(0, TOP_TOPICS_PER_MEMBER)
      .map(([topic]) => topic);
  }
  _memberStatsCache = stats;
  return stats;
}

// --- Ministry rosters for /gov pages ---

export type MinistryRosterEntry = {
  member: Member;
  speechCount: number;
  latestDate: string;
  latestCommittee: string;
};

export type MinistryRoster = {
  slug: string;
  name: string;
  entries: MinistryRosterEntry[];
  totalSpeeches: number;
};

let _ministryRostersCache: MinistryRoster[] | null = null;

/**
 * Group government witnesses by ministry. Only members with at least one
 * recorded speech are listed (members.json contains a few entries never
 * referenced by threads). Entries are sorted by speech count.
 */
export function getMinistryRosters(): MinistryRoster[] {
  if (_ministryRostersCache) return _ministryRostersCache;
  const stats = getMemberStats();
  const bySlug = new Map<string, MinistryRoster>();
  for (const member of Object.values(loadMembers())) {
    const ministry = getMemberMinistry(member);
    if (!ministry) continue;
    const s = stats.get(member.id);
    if (!s) continue;
    let roster = bySlug.get(ministry.slug);
    if (!roster) {
      roster = {
        slug: ministry.slug,
        name: ministry.name,
        entries: [],
        totalSpeeches: 0,
      };
      bySlug.set(ministry.slug, roster);
    }
    roster.entries.push({
      member,
      speechCount: s.speechCount,
      latestDate: s.latestDate,
      latestCommittee: s.latestCommittee,
    });
    roster.totalSpeeches += s.speechCount;
  }
  for (const r of bySlug.values()) {
    r.entries.sort((a, b) => b.speechCount - a.speechCount);
  }
  _ministryRostersCache = [...bySlug.values()].sort(
    (a, b) => b.entries.length - a.entries.length,
  );
  return _ministryRostersCache;
}

export function getMinistrySlugs(): string[] {
  return getMinistryRosters().map((r) => r.slug);
}

// --- Weekly digest data for /digest pages ---

export type WeeklyDigest = {
  weekId: string; // "2026-W12"
  startDate: string; // "2026.03.16"
  endDate: string; // "2026.03.22"
  threadCount: number;
  speechCount: number;
  committees: { name: string; threads: number }[];
  topKeywords: [string, number][];
  highlights: {
    id: string;
    topic: string;
    committee: string;
    summary: string;
    date: string;
  }[];
  sources: { source: string; count: number }[];
};

/** ISO week number from a Date object. */
function isoWeek(d: Date): number {
  const copy = new Date(d.getTime());
  copy.setHours(0, 0, 0, 0);
  copy.setDate(copy.getDate() + 3 - ((copy.getDay() + 6) % 7));
  const week1 = new Date(copy.getFullYear(), 0, 4);
  return (
    1 +
    Math.round(
      ((copy.getTime() - week1.getTime()) / 86400000 -
        3 +
        ((week1.getDay() + 6) % 7)) /
        7,
    )
  );
}

/** ISO week year (may differ from calendar year at year boundaries). */
function isoWeekYear(d: Date): number {
  const copy = new Date(d.getTime());
  copy.setDate(copy.getDate() + 3 - ((copy.getDay() + 6) % 7));
  return copy.getFullYear();
}

/** Format week number as "YYYY-WNN". */
function weekId(d: Date): string {
  return `${isoWeekYear(d)}-W${String(isoWeek(d)).padStart(2, "0")}`;
}

/** Parse "YYYY.MM.DD" to Date. */
function dotToDate(dot: string): Date {
  const [y, m, d] = dot.split(".").map(Number);
  return new Date(y, m - 1, d);
}

/** Monday of the ISO week containing d. */
function weekMonday(d: Date): Date {
  const copy = new Date(d.getTime());
  copy.setHours(0, 0, 0, 0);
  const day = copy.getDay();
  const diff = (day + 6) % 7; // 0=Mon, 6=Sun
  copy.setDate(copy.getDate() - diff);
  return copy;
}

/** Format Date as "YYYY.MM.DD". */
function toDotDate(d: Date): string {
  return `${d.getFullYear()}.${String(d.getMonth() + 1).padStart(2, "0")}.${String(d.getDate()).padStart(2, "0")}`;
}

export function getWeeklyDigests(): WeeklyDigest[] {
  const threads = loadThreads();
  const byWeek: Record<string, Thread[]> = {};

  for (const t of threads) {
    const d = dotToDate(t.date);
    const wid = weekId(d);
    if (!byWeek[wid]) byWeek[wid] = [];
    byWeek[wid].push(t);
  }

  return Object.entries(byWeek)
    .map(([wid, ts]) => {
      const monday = weekMonday(dotToDate(ts[0].date));
      const sunday = new Date(monday.getTime() + 6 * 86400000);

      // Committee breakdown
      const commCounts: Record<string, number> = {};
      for (const t of ts) {
        commCounts[t.committee] = (commCounts[t.committee] || 0) + 1;
      }
      const committees = Object.entries(commCounts)
        .sort((a, b) => b[1] - a[1])
        .map(([name, count]) => ({ name, threads: count }));

      // Keyword aggregation
      const kwCounts: Record<string, number> = {};
      for (const t of ts) {
        for (const s of t.speeches) {
          for (const k of s.keywords) {
            kwCounts[k] = (kwCounts[k] || 0) + 1;
          }
        }
      }
      const topKw = Object.entries(kwCounts)
        .sort((a, b) => b[1] - a[1])
        .slice(0, 10) as [string, number][];

      // Top highlights (most speeches = most substantive)
      const sorted = [...ts].sort(
        (a, b) => b.speeches.length - a.speeches.length,
      );
      const highlights = sorted
        .filter((t) => !t.procedural)
        .slice(0, 5)
        .map((t) => ({
          id: t.id,
          topic: t.topic,
          committee: t.committee,
          summary: t.summary,
          date: t.date,
        }));

      // Source breakdown
      const srcCounts: Record<string, number> = {};
      for (const t of ts) {
        const src = t.sourceLabel || "国会会議録";
        srcCounts[src] = (srcCounts[src] || 0) + 1;
      }
      const sources = Object.entries(srcCounts)
        .sort((a, b) => b[1] - a[1])
        .map(([source, count]) => ({ source, count }));

      return {
        weekId: wid,
        startDate: toDotDate(monday),
        endDate: toDotDate(sunday),
        threadCount: ts.length,
        speechCount: ts.reduce((s, t) => s + t.speeches.length, 0),
        committees,
        topKeywords: topKw,
        highlights,
        sources,
      };
    })
    .sort((a, b) => b.weekId.localeCompare(a.weekId));
}

export function getWeeklyDigest(wid: string): WeeklyDigest | undefined {
  return getWeeklyDigests().find((d) => d.weekId === wid);
}

export function getAllWeekIds(): string[] {
  return getWeeklyDigests().map((d) => d.weekId);
}

export type SearchEntry = {
  threadId: string;
  topic: string;
  committee: string;
  house: string;
  date: string;
  summary: string;
  topicTag: string;
  keywords: string[];
  speakers: string[];
};

export function getSearchIndex(): SearchEntry[] {
  const threads = loadThreads();
  const members = loadMembers();

  return threads.map((t) => {
    const speakerIds = [...new Set(t.speeches.map((s) => s.memberId))];
    const speakers = speakerIds.map((id) => members[id]?.name || "").filter(Boolean);
    const keywords = [...new Set(t.speeches.flatMap((s) => s.keywords))];

    return {
      threadId: t.id,
      topic: t.topic,
      committee: t.committee,
      house: t.house,
      date: t.date,
      summary: t.summary,
      topicTag: t.topicTag,
      keywords,
      speakers,
    };
  });
}

export type CalendarDay = {
  date: string; // YYYY.MM.DD
  committees: { house: string; name: string; threads: number }[];
  totalThreads: number;
};

export function getCalendarData(): CalendarDay[] {
  const threads = loadThreads();
  const byDate: Record<string, Record<string, { house: string; count: number }>> = {};

  for (const t of threads) {
    if (!byDate[t.date]) byDate[t.date] = {};
    const key = `${t.house}${t.committee}`;
    if (!byDate[t.date][key]) {
      byDate[t.date][key] = { house: t.house, count: 0 };
    }
    byDate[t.date][key].count++;
  }

  return Object.entries(byDate)
    .map(([date, comms]) => ({
      date,
      committees: Object.entries(comms).map(([key, v]) => ({
        house: v.house,
        name: key.replace(v.house, ""),
        threads: v.count,
      })),
      totalThreads: Object.values(comms).reduce((s, c) => s + c.count, 0),
    }))
    .sort((a, b) => b.date.localeCompare(a.date));
}

export function getProcessingStatus(): Record<string, unknown> | null {
  const statusPath = path.join(process.cwd(), "data", "status.json");
  if (fs.existsSync(statusPath)) {
    return parseJsonFile(statusPath) as Record<string, unknown>;
  }
  return null;
}

export type SessionInfo = {
  number: number;
  name: string;
  period: string;
  startDate: string;
  endDate: string;
};

// --- Diet sessions (data/sessions.json) ---
// The single source of session data. It keeps every session that has a
// /session/[number] page, so an indexed URL keeps resolving after the next
// session starts; the current session is the one that started last (by the build
// date in Japan), so a session can be added before its first day.

export function getSessions(): SessionInfo[] {
  const p = path.join(process.cwd(), "data", "sessions.json");
  const sessions = parseJsonFile(p);
  if (!Array.isArray(sessions) || sessions.length === 0) {
    throw new Error(`${p}: expected a non-empty array of sessions`);
  }
  return sessions as SessionInfo[];
}

export function getSessionInfo(): SessionInfo {
  return currentSession(getSessions(), jstDate());
}

export type SessionCommitteeGroup = {
  committee: string;
  house: string;
  threads: ThreadSummary[];
};

export type SessionDigest = {
  session: SessionInfo;
  threadCount: number;
  speechCount: number;
  memberCount: number;
  committees: SessionCommitteeGroup[];
};

/**
 * Diet threads held inside a session's period, grouped by committee.
 * Grouping is purely mechanical (committee name + house) so every committee
 * gets the same treatment — no editorial selection.
 */
const cmp = (a: string, b: string) => (a < b ? -1 : a > b ? 1 : 0);

/** NDL Diet records — an allow-list, so a new source adapter is not counted as the Diet by default. */
export function isDietThread(t: { source?: string }): boolean {
  return !t.source || t.source === "ndl";
}

const sessionDigestCache = new Map<number, SessionDigest | null>();

export function getSessionDigest(number: number): SessionDigest | null {
  // generateMetadata and the page both ask; build the digest once.
  if (sessionDigestCache.has(number)) return sessionDigestCache.get(number)!;
  const digest = buildSessionDigest(number);
  sessionDigestCache.set(number, digest);
  return digest;
}

function buildSessionDigest(number: number): SessionDigest | null {
  const session = getSessions().find((s) => s.number === number);
  if (!session) return null;
  // Thread dates are "YYYY.MM.DD"; session dates are "YYYY-MM-DD".
  const start = session.startDate.replace(/-/g, ".");
  const end = session.endDate.replace(/-/g, ".");
  const threads = getThreadsSummary().filter(
    (t) =>
      isDietThread(t) &&
      !t.procedural && // same default as the feed and theme panel
      t.date >= start &&
      t.date <= end,
  );

  const groups = new Map<string, SessionCommitteeGroup>();
  for (const t of threads) {
    const key = `${t.house}\u0000${t.committee}`;
    let g = groups.get(key);
    if (!g) {
      g = { committee: t.committee, house: t.house, threads: [] };
      groups.set(key, g);
    }
    g.threads.push(t);
  }
  const committees = [...groups.values()].sort(
    (a, b) =>
      b.threads.length - a.threads.length ||
      // Code-unit order, not localeCompare: must not depend on the build
      // machine's ICU data (same reasoning as the member topTopics sort).
      cmp(a.house, b.house) ||
      cmp(a.committee, b.committee),
  );

  return {
    session,
    threadCount: threads.length,
    speechCount: threads.reduce((s, t) => s + t.speechCount, 0),
    memberCount: new Set(threads.flatMap((t) => t.memberIds)).size,
    committees,
  };
}

// --- Enacted laws (data/enacted-laws.json) ---
// The list of laws is transcribed from the House of Representatives bill
// information pages; the threads are NOT. Each law is linked to every thread
// of the session digest whose topic, summary or raw transcript names the bill
// (formal name + 案, see mentionsBill), so no thread is hand-picked and every
// law gets the same rule. A malformed enacted-laws.json fails the build with
// the file's name — the same stance as the thread files: skipping would drop
// the section under a green build. PRs run the build in CI, so a bad hand edit
// is caught there.

export type EnactedLaw = {
  session: number;
  name: string;
  billKind: string;
  billSession: number;
  billNumber: number;
  enactedDate: string;
  promulgatedDate?: string;
  lawNumber?: string;
  sourceUrl: string;
};

export type LexDiffLink = { label: string; url: string };

export type EnactedLawEntry = EnactedLaw & {
  threads: ThreadSummary[];
  lexdiff: LexDiffLink[];
};

const ENACTED_LAWS_PATH = path.join(process.cwd(), "data", "enacted-laws.json");
const LEXDIFF_PATH = path.join(process.cwd(), "data", "lexdiff-mapping.json");

const ISO_DATE_RE = /^\d{4}-\d{2}-\d{2}$/;

function loadEnactedLaws(): EnactedLaw[] {
  const doc = parseJsonFile(ENACTED_LAWS_PATH) as { laws?: unknown } | null;
  const laws = doc?.laws;
  if (!Array.isArray(laws)) {
    throw new Error(`${ENACTED_LAWS_PATH}: expected an object with a "laws" array`);
  }
  const seen = new Set<string>();
  for (const l of laws as EnactedLaw[]) {
    const bad = (why: string) =>
      new Error(`${ENACTED_LAWS_PATH}: ${why} in law entry ${JSON.stringify(l)}`);
    if (typeof l !== "object" || l === null) throw bad("not an object");
    for (const k of ["session", "billSession", "billNumber"] as const) {
      if (!Number.isInteger(l[k])) throw bad(`"${k}" must be an integer`);
    }
    for (const k of ["name", "billKind", "sourceUrl"] as const) {
      if (typeof l[k] !== "string" || l[k] === "") throw bad(`"${k}" must be a non-empty string`);
    }
    if (typeof l.enactedDate !== "string" || !ISO_DATE_RE.test(l.enactedDate)) {
      throw bad('"enactedDate" must be YYYY-MM-DD');
    }
    if (
      l.promulgatedDate !== undefined &&
      (typeof l.promulgatedDate !== "string" || !ISO_DATE_RE.test(l.promulgatedDate))
    ) {
      throw bad('"promulgatedDate" must be YYYY-MM-DD');
    }
    if (l.lawNumber !== undefined && (typeof l.lawNumber !== "string" || l.lawNumber === "")) {
      throw bad('"lawNumber" must be a non-empty string');
    }
    // A bill is identified by kind + submitting session + number; a duplicate
    // row would list one law twice (and collide as a React key).
    const id = `${l.billKind}-${l.billSession}-${l.billNumber}`;
    if (seen.has(id)) throw bad(`duplicate bill ${id}`);
    seen.add(id);
  }
  return laws as EnactedLaw[];
}

/**
 * The single law a law amends, read off its formal name:
 * "A法の一部を改正する法律" → "A法"; "A法等の一部を…" → "A法".
 * Deliberately no splitting on 及び: it also occurs inside a single law's
 * name (「…の処罰及び犯罪収益の規制等に関する法律」), and a fragment could
 * exactly match a DIFFERENT law's key. A multi-law amendment therefore gets no
 * lex-diff link — a missing link, never a wrong one.
 */
function amendedLawName(name: string): string | null {
  const m = name.match(/^(.+)の一部を改正する法律$/);
  return m ? m[1].replace(/等$/, "") : null;
}

// lexdiff-mapping.json is an auxiliary layer (CLAUDE.md): like summarize.py's
// _get_lexdiff_map, an unreadable or missing mapping means "no lex-diff links",
// never a failed site build.
function loadLexdiffMapping(): Record<string, unknown> {
  try {
    const m = parseJsonFile(LEXDIFF_PATH);
    if (m && typeof m === "object" && !Array.isArray(m)) return m as Record<string, unknown>;
    console.warn(`${LEXDIFF_PATH}: not a JSON object — rendering without lex-diff links`);
  } catch (e) {
    console.warn(`${LEXDIFF_PATH}: ${e instanceof Error ? e.message : String(e)} — rendering without lex-diff links`);
  }
  return {};
}

/**
 * Whether `text` names the bill `<name>案` as a bill in its own right. An
 * occurrence directly after 「…法及び」/「…法律並びに」 is the tail of a longer
 * bill title (「自衛隊法及び防衛省の職員の給与等に関する法律の一部を改正する法律案」)
 * and does not count; 「…法律案及び」 is an enumeration of separate bills and does.
 */
function mentionsBill(text: string, name: string): boolean {
  const bill = `${name}案`;
  for (let i = text.indexOf(bill); i !== -1; i = text.indexOf(bill, i + 1)) {
    if (!/(法|法律)(及び|並びに)$/.test(text.slice(Math.max(0, i - 6), i))) return true;
  }
  return false;
}

function lexdiffLinksFor(name: string, mapping: Record<string, unknown>): LexDiffLink[] {
  const law = amendedLawName(name);
  if (law === null || law === "_comment") return [];
  const entry = mapping[law] as { url?: unknown } | undefined;
  return typeof entry?.url === "string" ? [{ label: law, url: entry.url }] : [];
}

/**
 * Enacted laws of a session, each with the session's threads that name it.
 * Uses the same thread set as the session digest (Diet, non-procedural,
 * inside the session period). Ordered by enactment date, then bill kind and
 * number — mechanical, no editorial ranking.
 */
export function getEnactedLaws(number: number): EnactedLawEntry[] {
  const digest = getSessionDigest(number);
  if (!digest) return [];
  // Reuse the digest's thread set (and its summaries) so the two sections of
  // the page can never disagree about which threads belong to the session.
  const summaries = new Map(
    digest.committees.flatMap((g) => g.threads).map((t) => [t.id, t]),
  );
  const inSession = loadThreads().filter((t) => summaries.has(t.id));
  const mapping = loadLexdiffMapping();

  return loadEnactedLaws()
    .filter((l) => l.session === number)
    .sort(
      (a, b) =>
        cmp(a.enactedDate, b.enactedDate) ||
        cmp(a.billKind, b.billKind) ||
        a.billSession - b.billSession ||
        a.billNumber - b.billNumber,
    )
    .map((law) => {
      const threads = inSession
        .filter(
          (t) =>
            mentionsBill(t.topic, law.name) ||
            mentionsBill(t.summary, law.name) ||
            t.speeches.some((s) => mentionsBill(s.raw, law.name)),
        )
        .map((t) => summaries.get(t.id)!)
        .sort((a, b) => cmp(a.date, b.date) || cmp(a.id, b.id));
      return { ...law, threads, lexdiff: lexdiffLinksFor(law.name, mapping) };
    });
}
