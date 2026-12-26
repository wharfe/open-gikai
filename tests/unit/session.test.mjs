import { test } from "node:test";
import assert from "node:assert/strict";
import { currentSession, isSessionClosed, jstDate } from "../../src/lib/session.mjs";

const s222 = { number: 222, startDate: "2026-10-05", endDate: "2026-12-23" };
const s223 = { number: 223, startDate: "2027-01-22", endDate: "2027-06-20" };

test("jstDate is the date in Japan, not in UTC", () => {
  assert.equal(jstDate(new Date("2026-12-23T14:59:59Z")), "2026-12-23");
  assert.equal(jstDate(new Date("2026-12-23T15:00:00Z")), "2026-12-24");
});

test("a session is open through its last day and closed from the next", () => {
  assert.equal(isSessionClosed(s222, "2026-12-01"), false);
  assert.equal(isSessionClosed(s222, "2026-12-23"), false);
  assert.equal(isSessionClosed(s222, "2026-12-24"), true);
});

test("a closed session stays current until the next one starts", () => {
  for (const sessions of [[s222, s223], [s223, s222]]) {
    const before = currentSession(sessions, "2027-01-21");
    assert.equal(before.number, 222);
    assert.equal(isSessionClosed(before, "2027-01-21"), true);

    const after = currentSession(sessions, "2027-01-22");
    assert.equal(after.number, 223);
    assert.equal(isSessionClosed(after, "2027-01-22"), false);
  }
});

test("with no session started yet, the earliest one is used", () => {
  assert.equal(currentSession([s223, s222], "2026-10-01").number, 222);
});
