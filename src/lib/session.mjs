/**
 * Diet session dates: which session is current, and whether it has closed.
 *
 * Plain ESM (types in session.d.mts), like ministry.mjs, so that node --test
 * and the E2E specs can import the same rules the pages use. Dates are
 * "YYYY-MM-DD" strings, which compare correctly as text.
 */

/** Calendar date in Japan, whatever time zone the build machine is in. */
export function jstDate(now = new Date()) {
  return new Date(now.getTime() + 9 * 60 * 60 * 1000).toISOString().slice(0, 10);
}

/** The last day of a session is still in session: closed starts the day after. */
export function isSessionClosed(session, today) {
  return today > session.endDate;
}

/**
 * The session that started last. One added to the data before its first day is
 * ignored until that day, so the closed session stays up until it is replaced.
 */
export function currentSession(sessions, today) {
  const started = sessions.filter((s) => s.startDate <= today);
  if (started.length === 0) {
    return sessions.reduce((a, b) => (b.startDate < a.startDate ? b : a));
  }
  return started.reduce((a, b) => (b.startDate > a.startDate ? b : a));
}
