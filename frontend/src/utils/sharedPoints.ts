import { localDate, parseDate, shiftDate } from "./reportDates.ts";

export type SharedPointMember = {
  pin: string;
  fio: string;
  group: string | null;
  attendanceId: number;
  firstIn: string;
  order: number;
  gapSeconds: number | null;
  simultaneous: boolean;
};

export type SharedPointChain = {
  id: number;
  date: string;
  lat: number;
  lon: number;
  peopleCount: number;
  marksCount: number;
  spanSeconds: number;
  minGapSeconds: number | null;
  sequential: boolean;
  severity: "high" | "critical";
  subject: string;
  tutor: string;
  locationName: string | null;
  insideKnownLocation: boolean;
  members: SharedPointMember[];
};

export type SharedPointPerson = {
  pin: string;
  fio: string;
  group: string | null;
  chainDays: number;
  chains: number;
  critical: number;
  lastDate: string;
  partners: Array<{ pin: string; fio: string; chains: number }>;
};

export type SharedPointsSnapshot = {
  type: "snapshot";
  filters: {
    dateFrom: string;
    dateTo: string;
    sequentialOnly: boolean;
    minPeople: number;
  };
  summary: {
    chains: number;
    shown: number;
    critical: number;
    people: number;
    days: number;
  };
  chains: SharedPointChain[];
  people: SharedPointPerson[];
  generatedAt: string;
};

export type PeriodPreset =
  "since_prev_monday" | "this_week" | "last_week" | "last_30";

export const PERIOD_LABELS: Record<PeriodPreset, string> = {
  since_prev_monday: "С прошлого пн",
  this_week: "Эта неделя",
  last_week: "Прошлая неделя",
  last_30: "30 дней",
};

export function periodRange(
  preset: PeriodPreset,
  now: Date = new Date(),
): { dateFrom: string; dateTo: string } {
  const today = localDate(now);
  const weekday = (parseDate(today)!.getUTCDay() + 6) % 7;
  const monday = shiftDate(today, -weekday);
  if (preset === "this_week") return { dateFrom: monday, dateTo: today };
  if (preset === "last_week") {
    return { dateFrom: shiftDate(monday, -7), dateTo: shiftDate(monday, -1) };
  }
  if (preset === "last_30")
    return { dateFrom: shiftDate(today, -29), dateTo: today };
  return { dateFrom: shiftDate(monday, -7), dateTo: today };
}

export function formatGap(seconds: number | null): string | null {
  if (seconds === null) return null;
  if (seconds < 60) return `+${seconds} с`;
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `+${minutes} мин`;
  return `+${Math.floor(minutes / 60)} ч ${minutes % 60} мин`;
}

export function formatSpan(seconds: number): string {
  const minutes = Math.max(1, Math.round(seconds / 60));
  if (minutes < 60) return `${minutes} мин`;
  const rest = minutes % 60;
  return rest
    ? `${Math.floor(minutes / 60)} ч ${rest} мин`
    : `${minutes / 60} ч`;
}

export function plural(
  value: number,
  one: string,
  few: string,
  many: string,
): string {
  const mod10 = Math.abs(value) % 10;
  const mod100 = Math.abs(value) % 100;
  if (mod10 === 1 && mod100 !== 11) return one;
  if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) return few;
  return many;
}
