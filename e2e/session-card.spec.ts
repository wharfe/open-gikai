import { test, expect } from "@playwright/test";
import fs from "fs";
import path from "path";
import { currentSession, isSessionClosed, jstDate } from "../src/lib/session.mjs";

// The site is built with the real date, so this checks whichever state today is
// in. tests/unit/session.test.mjs covers both sides of the closing date.
const sessions: { name: string; startDate: string; endDate: string }[] = JSON.parse(
  fs.readFileSync(path.join(__dirname, "../data/sessions.json"), "utf-8"),
);

for (const [label, viewport] of [
  ["desktop", { width: 1280, height: 900 }],
  ["mobile", { width: 390, height: 844 }],
] as const) {
  test(`session card shows 閉会 only after the session has closed (${label})`, async ({ page }) => {
    const today = jstDate();
    const session = currentSession(sessions, today);
    await page.setViewportSize(viewport);
    await page.goto("/");
    // One card per layout is in the page; only the visible one counts.
    const card = page.getByTestId("session-card").filter({ visible: true });
    await expect(card).toHaveCount(1);
    await expect(card).toContainText(session.name);
    await expect(card.getByText("閉会", { exact: true })).toHaveCount(
      isSessionClosed(session, today) ? 1 : 0,
    );
  });
}
