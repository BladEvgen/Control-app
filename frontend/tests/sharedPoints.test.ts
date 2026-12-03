import test from "node:test";
import assert from "node:assert/strict";
import {
  formatGap,
  formatSpan,
  periodRange,
  plural,
} from "../src/utils/sharedPoints.ts";

const thursday = new Date("2026-12-03T10:00:00+05:00");

test("period presets follow how attendance is reviewed", () => {
  assert.deepEqual(periodRange("since_prev_monday", thursday), {
    dateFrom: "2026-11-23",
    dateTo: "2026-12-03",
  });
  assert.deepEqual(periodRange("last_week", thursday), {
    dateFrom: "2026-11-23",
    dateTo: "2026-11-29",
  });
  assert.deepEqual(periodRange("this_week", thursday), {
    dateFrom: "2026-11-30",
    dateTo: "2026-12-03",
  });
  assert.equal(periodRange("last_30", thursday).dateFrom, "2026-11-04");
});

test("gaps, spans and plurals read naturally", () => {
  assert.deepEqual(
    [formatGap(null), formatGap(40), formatGap(240), formatGap(3900)],
    [null, "+40 с", "+4 мин", "+1 ч 5 мин"],
  );
  assert.deepEqual(
    [formatSpan(20), formatSpan(3600), formatSpan(5400)],
    ["1 мин", "1 ч", "1 ч 30 мин"],
  );
  assert.deepEqual(
    [1, 3, 5, 11, 22].map((n) => plural(n, "день", "дня", "дней")),
    ["день", "дня", "дней", "дней", "дня"],
  );
});
