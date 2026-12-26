export function jstDate(now?: Date): string;
export function isSessionClosed(session: { endDate: string }, today: string): boolean;
export function currentSession<T extends { startDate: string }>(
  sessions: ReadonlyArray<T>,
  today: string,
): T;
