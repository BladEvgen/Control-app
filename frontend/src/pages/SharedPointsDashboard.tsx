import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { AnimatePresence, motion, useReducedMotion } from "framer-motion";
import { useSearchParams } from "react-router-dom";
import {
  FiBookOpen,
  FiMapPin,
  FiMaximize,
  FiMinimize,
  FiPause,
  FiPlay,
  FiUsers,
  FiX,
} from "react-icons/fi";
import { apiUrl } from "../../apiConfig";
import { proactiveRefreshIfNeeded } from "../api";
import useWebSocket from "../hooks/useWebSocket";
import { useMapDisplay } from "../hooks/useMapDisplay";
import { useAppSelector } from "../store/hooks";
import type { RootState } from "../store";
import { formatCalendarDate, localDate } from "../utils/reportDates";
import {
  PERIOD_LABELS,
  formatGap,
  formatSpan,
  periodRange,
  plural,
  type PeriodPreset,
  type SharedPointChain,
  type SharedPointMember,
  type SharedPointPerson,
  type SharedPointsSnapshot,
} from "../utils/sharedPoints";

type Layout = { columns: number; columnWidth: number; height: number };

const PANEL =
  "rounded-2xl border border-[var(--ws-line)] bg-[var(--ws-surface)]";
const MUTED = "text-[var(--ws-muted)]";
const CONTROL =
  "min-h-11 rounded-[9px] border border-[var(--ws-line)] bg-[var(--ws-surface)] px-3 text-sm";
const PRESETS = Object.keys(PERIOD_LABELS) as PeriodPreset[];
const ROTATE_MS = 15000;
const RETRY_MS = 60000;
const GAP = 16;
const CARD_MIN_WIDTH = 520;
const DESKTOP = "(min-width: 1024px)";
const EASE = [0.22, 1, 0.36, 1] as const;

function readPreset(value: string | null): PeriodPreset {
  return PRESETS.find((item) => item === value) ?? "since_prev_monday";
}

function formatClock(iso: string): string {
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return iso;
  return parsed.toLocaleTimeString("ru-RU", {
    hour: "2-digit",
    minute: "2-digit",
    timeZone: "Asia/Almaty",
  });
}

function formatDay(date: string, weekday: boolean): string {
  return formatCalendarDate(date, {
    ...(weekday ? { weekday: "short" } : {}),
    day: "numeric",
    month: "long",
  });
}

function shortName(fio: string): string {
  const [surname, ...rest] = fio.trim().split(/\s+/);
  const initials = rest.map((part) => `${part[0]}.`).join(" ");
  return initials ? `${surname} ${initials}` : surname;
}

function useToday(): string {
  const [today, setToday] = useState(() => localDate());
  useEffect(() => {
    const timer = window.setInterval(() => setToday(localDate()), 60000);
    return () => window.clearInterval(timer);
  }, []);
  return today;
}

// Everything the page renders under the board (paddings, shell footer), so the board ends at the viewport bottom and nothing scrolls.
function spaceBelow(node: HTMLElement): number {
  let total = 0;
  for (
    let child: HTMLElement = node;
    child.parentElement && child !== document.body;
    child = child.parentElement
  ) {
    const parent = child.parentElement;
    const rect = child.getBoundingClientRect();
    let below = parseFloat(getComputedStyle(child).marginBottom) || 0;
    for (
      let next = child.nextElementSibling;
      next;
      next = next.nextElementSibling
    ) {
      const style = getComputedStyle(next);
      if (style.position === "fixed" || style.position === "absolute") continue;
      const box = next.getBoundingClientRect();
      if (box.height && box.top >= rect.bottom - 1) {
        below = Math.max(
          below,
          box.bottom + (parseFloat(style.marginBottom) || 0) - rect.bottom,
        );
      }
    }
    const parentStyle = getComputedStyle(parent);
    total +=
      below +
      (parseFloat(parentStyle.paddingBottom) || 0) +
      (parseFloat(parentStyle.borderBottomWidth) || 0);
  }
  return total;
}

function useBoardLayout(
  node: HTMLDivElement | null,
  kiosk: boolean,
): Layout | null {
  const [layout, setLayout] = useState<Layout | null>(null);
  useEffect(() => {
    if (!node) return;
    const media = window.matchMedia(DESKTOP);
    const measure = (): void => {
      if (!media.matches) {
        setLayout(null);
        return;
      }
      const { width, top } = node.getBoundingClientRect();
      const height = Math.max(
        320,
        Math.floor(
          window.innerHeight - (top + window.scrollY) - spaceBelow(node),
        ),
      );
      const columns = Math.max(
        1,
        Math.floor((width + GAP) / (CARD_MIN_WIDTH + GAP)),
      );
      const columnWidth = Math.floor((width - GAP * (columns - 1)) / columns);
      setLayout((current) =>
        current?.columns === columns &&
        current.columnWidth === columnWidth &&
        current.height === height
          ? current
          : { columns, columnWidth, height },
      );
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(node);
    observer.observe(document.body); // an alert above the board moves it down
    window.addEventListener("resize", measure);
    media.addEventListener("change", measure);
    return () => {
      observer.disconnect();
      window.removeEventListener("resize", measure);
      media.removeEventListener("change", measure);
    };
  }, [node, kiosk]);
  return layout;
}

function Photo({
  member,
  measure,
  selected,
}: {
  member: SharedPointMember;
  measure: boolean;
  selected: boolean;
}) {
  const [failed, setFailed] = useState(false);
  const frame = `aspect-[3/4] w-full rounded-xl bg-[var(--ws-hover)] object-cover ${
    selected
      ? "ring-2 ring-[var(--ws-ink)] ring-offset-2 ring-offset-[var(--ws-surface)]"
      : ""
  }`;
  if (measure || failed) {
    return (
      <div
        className={`${frame} grid place-items-center text-2xl font-semibold ${MUTED}`}
        aria-hidden
      >
        {measure ? null : member.fio.trim().charAt(0)}
      </div>
    );
  }
  return (
    <img
      src={`${apiUrl}/api/lesson_attendance/${member.attendanceId}/photo/`}
      alt={`Фото отметки: ${member.fio}, ${formatClock(member.firstIn)}`}
      decoding="async"
      onError={() => setFailed(true)}
      className={frame}
    />
  );
}

function MemberTile({
  member,
  measure,
  selectedPin,
  onSelect,
}: {
  member: SharedPointMember;
  measure: boolean;
  selectedPin: string | null;
  onSelect: (pin: string) => void;
}) {
  const gap = formatGap(member.gapSeconds);
  const selected = selectedPin === member.pin;
  return (
    <li
      className={`max-w-28 min-w-0 flex-1 ${member.simultaneous ? "opacity-60" : ""}`}
    >
      <button
        type="button"
        aria-pressed={selected}
        title={member.fio}
        onClick={() => onSelect(member.pin)}
        className="group flex w-full flex-col gap-0.5 rounded-xl text-left focus-visible:outline-2 focus-visible:outline-offset-4"
      >
        <span className="block pb-1.5 transition-transform group-hover:-translate-y-0.5">
          <Photo member={member} measure={measure} selected={selected} />
        </span>
        <span className="text-sm leading-tight font-semibold break-words group-hover:underline">
          {shortName(member.fio)}
        </span>
        {member.group ? (
          <span className={`text-xs leading-tight break-words ${MUTED}`}>
            {member.group}
          </span>
        ) : null}
        <span className="text-xs tabular-nums">
          {formatClock(member.firstIn)}
          {member.simultaneous ? (
            <span className={MUTED}> · одновременно</span>
          ) : gap ? (
            <span className={MUTED}> · {gap}</span>
          ) : null}
        </span>
      </button>
    </li>
  );
}

function ChainCard({
  chain,
  selectedPin = null,
  onSelect = () => undefined,
  measure = false,
}: {
  chain: SharedPointChain;
  selectedPin?: string | null;
  onSelect?: (pin: string) => void;
  measure?: boolean;
}) {
  const first = chain.members[0];
  const last = chain.members[chain.members.length - 1];
  const place = chain.locationName
    ? `${chain.insideKnownLocation ? "" : "Рядом: "}${chain.locationName}`
    : null;

  return (
    <article
      // measured copies keep their natural height; h-full in the 0-height measure box reads as 0
      className={`${PANEL} flex min-w-0 flex-col gap-3 p-4 ${measure ? "" : "h-full"}`}
    >
      <header className="flex min-w-0 flex-col gap-1">
        <div className="flex items-baseline justify-between gap-3">
          <h3 className="font-semibold tabular-nums">
            {formatDay(chain.date, true)}
            {first && last
              ? `, ${formatClock(first.firstIn)}–${formatClock(last.firstIn)}`
              : ""}
          </h3>
          <span
            className="shrink-0 rounded-full bg-[var(--ws-hover)] px-2.5 py-0.5 text-xs font-medium tabular-nums"
            title="От первой до последней отметки"
          >
            за {formatSpan(chain.spanSeconds)}
          </span>
        </div>
        {place ? (
          <p className={`flex min-w-0 items-start gap-2 text-sm ${MUTED}`}>
            <FiMapPin aria-label="Место" className="mt-0.5 shrink-0" />
            <span className="min-w-0 break-words">{place}</span>
          </p>
        ) : null}
        {chain.subject ? (
          <p className={`flex min-w-0 items-start gap-2 text-sm ${MUTED}`}>
            <FiBookOpen aria-label="Занятие" className="mt-0.5 shrink-0" />
            <span className="min-w-0 break-words">{chain.subject}</span>
          </p>
        ) : null}
      </header>
      <ol className="flex items-start gap-3" aria-label="Порядок отметок">
        {chain.members.map((member) => (
          <MemberTile
            key={member.attendanceId}
            member={member}
            measure={measure}
            selectedPin={selectedPin}
            onSelect={onSelect}
          />
        ))}
      </ol>
    </article>
  );
}

function PersonRow({
  person,
  photo,
  selected,
  onSelect,
}: {
  person: SharedPointPerson;
  photo: SharedPointMember | undefined;
  selected: boolean;
  onSelect: (pin: string) => void;
}) {
  const partners = person.partners
    .slice(0, 2)
    .map((item) => shortName(item.fio))
    .join(", ");
  return (
    <li>
      <button
        type="button"
        aria-pressed={selected}
        onClick={() => onSelect(person.pin)}
        className="flex w-full items-start gap-3 rounded-xl p-2 text-left transition-colors hover:bg-[var(--ws-hover)] aria-pressed:bg-[var(--ws-hover)] aria-pressed:ring-1 aria-pressed:ring-[var(--ws-ink)]"
      >
        <span className="w-11 shrink-0">
          {photo ? (
            <Photo member={photo} measure={false} selected={false} />
          ) : null}
        </span>
        <span className="min-w-0 flex-1">
          <span className="block leading-snug font-medium break-words">
            {person.fio}
          </span>
          {person.group ? (
            <span className={`block text-sm break-words ${MUTED}`}>
              {person.group}
            </span>
          ) : null}
          {partners ? (
            <span className={`mt-1 flex items-start gap-1.5 text-sm ${MUTED}`}>
              <FiUsers aria-label="Чаще вместе с" className="mt-0.5 shrink-0" />
              <span className="min-w-0 break-words">{partners}</span>
            </span>
          ) : null}
        </span>
        <span className="shrink-0 rounded-full border border-[var(--ws-line)] px-2.5 py-0.5 text-sm font-semibold whitespace-nowrap tabular-nums">
          {person.chainDays} {plural(person.chainDays, "день", "дня", "дней")}
        </span>
      </button>
    </li>
  );
}

function Segmented<T extends string | number>({
  label,
  value,
  options,
  onChange,
}: {
  label: string;
  value: T;
  options: Array<{ value: T; label: string }>;
  onChange: (value: T) => void;
}) {
  return (
    <div
      role="group"
      aria-label={label}
      title={label}
      className="inline-flex max-w-full shrink-0 overflow-x-auto rounded-[10px] border border-[var(--ws-line)] bg-[var(--ws-surface)] p-0.5"
    >
      {options.map((option) => (
        <button
          key={option.value}
          type="button"
          aria-pressed={option.value === value}
          onClick={() => onChange(option.value)}
          className={`min-h-10 shrink-0 rounded-lg px-3 text-sm font-medium whitespace-nowrap ${MUTED} hover:text-[var(--ws-ink)] aria-pressed:bg-[var(--ws-hover)] aria-pressed:text-[var(--ws-ink)]`}
        >
          {option.label}
        </button>
      ))}
    </div>
  );
}

export default function SharedPointsDashboard() {
  const token = useAppSelector((state: RootState) => state.auth.token);
  const { kiosk, fullscreenBusy, toggleFullscreen, displayError } =
    useMapDisplay();
  const [params, setParams] = useSearchParams();
  const preset = readPreset(params.get("period"));
  const minPeople = params.get("min") === "3" ? 3 : 2;
  const today = useToday();
  const range = useMemo(
    () => periodRange(preset, new Date(`${today}T12:00:00+05:00`)),
    [preset, today],
  );
  const [snapshot, setSnapshot] = useState<SharedPointsSnapshot | null>(null);
  const [failed, setFailed] = useState(false);
  const [page, setPage] = useState(0);
  const [gridNode, setGridNode] = useState<HTMLDivElement | null>(null);
  const layout = useBoardLayout(gridNode, kiosk);
  const measureRef = useRef<HTMLDivElement>(null);
  const [heights, setHeights] = useState<number[]>([]);
  const reduceMotion = useReducedMotion();
  const reconnectRef = useRef<() => void>(() => undefined);

  const filters = useMemo(
    () =>
      JSON.stringify({
        action: "subscribe",
        ...range,
        minPeople,
        sequentialOnly: true,
      }),
    [range, minPeople],
  );

  const wsUrl = useMemo(() => {
    if (!token) return null;
    const url = new URL(apiUrl);
    const protocol = url.protocol === "https:" ? "wss" : "ws";
    return `${protocol}://${url.host}/ws/shared-points/?token=${encodeURIComponent(token)}`;
  }, [token]);

  const onMessage = useCallback((_event: MessageEvent, data: unknown) => {
    if (!data || typeof data !== "object" || !("type" in data)) return;
    if (data.type === "snapshot") {
      setSnapshot(data as SharedPointsSnapshot);
      setFailed(false);
    } else if (data.type === "error") {
      setFailed(true);
    }
  }, []);

  const { isConnected, reconnect, sendMessage } = useWebSocket({
    url: wsUrl,
    onMessage,
    onTokenExpired: useCallback(() => {
      void proactiveRefreshIfNeeded().then(() => reconnectRef.current());
    }, []),
    reconnectInterval: 3000,
  });
  reconnectRef.current = reconnect;

  useEffect(() => {
    if (isConnected) sendMessage(filters);
  }, [filters, isConnected, sendMessage]);

  useEffect(() => {
    if (!failed || !isConnected) return;
    const timer = window.setTimeout(() => sendMessage(filters), RETRY_MS);
    return () => window.clearTimeout(timer);
  }, [failed, filters, isConnected, sendMessage]);

  const pin = params.get("pin");
  const [paused, setPaused] = useState(false);
  const allChains = useMemo(() => snapshot?.chains ?? [], [snapshot]);
  const chains = useMemo(
    () =>
      pin
        ? allChains.filter((chain) =>
            chain.members.some((member) => member.pin === pin),
          )
        : allChains,
    [allChains, pin],
  );
  const repeaters = useMemo(
    () => (snapshot?.people ?? []).filter((person) => person.chainDays >= 2),
    [snapshot],
  );
  const photos = useMemo(() => {
    const byPin = new Map<string, SharedPointMember>();
    allChains.forEach((chain) =>
      chain.members.forEach((member) => {
        if (!byPin.has(member.pin)) byPin.set(member.pin, member);
      }),
    );
    return byPin;
  }, [allChains]);
  const pinName = pin ? (photos.get(pin)?.fio ?? "Студент") : null;

  useLayoutEffect(() => {
    const node = measureRef.current;
    if (!node || !layout) return;
    const read = (): void =>
      setHeights(
        Array.from(node.children, (child) =>
          child instanceof HTMLElement ? child.offsetHeight : 0,
        ),
      );
    read();
    void document.fonts?.ready.then(read);
  }, [chains, layout]);

  // Fixed cells: every card gets the tallest card's height, so cards never change size or slot between pages.
  const grid = useMemo(() => {
    if (!layout || !chains.length || heights.length !== chains.length)
      return null;
    const tallest = Math.max(...heights);
    const rows = Math.max(
      1,
      Math.floor((layout.height + GAP) / (tallest + GAP)),
    );
    return { rows, perPage: rows * layout.columns };
  }, [chains.length, heights, layout]);
  const pageCount = grid ? Math.ceil(chains.length / grid.perPage) : 1;
  const current = Math.min(page, pageCount - 1);
  const rotating = pageCount > 1 && !paused;

  useEffect(() => {
    if (!rotating) return;
    const timer = window.setTimeout(
      () => setPage((current + 1) % pageCount),
      ROTATE_MS,
    );
    return () => window.clearTimeout(timer);
  }, [current, pageCount, rotating]);

  const setParam = (key: string, value: string | null): void => {
    const next = new URLSearchParams(params);
    if (value === null) next.delete(key);
    else next.set(key, value);
    setParams(next, { replace: true });
    setPage(0);
  };
  const selectPin = (value: string): void =>
    setParam("pin", value === pin ? null : value);

  useEffect(() => {
    if (!pin) return;
    const onKey = (event: KeyboardEvent): void => {
      if (event.key !== "Escape") return;
      const next = new URLSearchParams(params);
      next.delete("pin");
      setParams(next, { replace: true });
      setPage(0);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [pin, params, setParams]);

  return (
    <div
      className={`mx-auto flex w-full max-w-[1920px] flex-col gap-4 ${
        kiosk
          ? "h-dvh overflow-hidden p-4 lg:p-6"
          : "px-3 pt-3 pb-28 sm:px-5 sm:pt-5 lg:pb-0"
      }`}
    >
      <header className="flex flex-wrap items-end justify-between gap-x-6 gap-y-3">
        <div className="min-w-0">
          <h1 className="text-xl leading-tight font-semibold">
            Совпадения точек
          </h1>
          <p className={`mt-1 text-sm ${MUTED}`}>
            {formatDay(range.dateFrom, false)} –{" "}
            {formatDay(range.dateTo, false)}
            {snapshot ? (
              <>
                {" · "}
                <b className="text-[var(--ws-ink)] tabular-nums">
                  {snapshot.summary.chains}
                </b>{" "}
                {plural(
                  snapshot.summary.chains,
                  "цепочка",
                  "цепочки",
                  "цепочек",
                )}
                {" · "}
                <b className="text-[var(--ws-ink)] tabular-nums">
                  {snapshot.summary.people}
                </b>{" "}
                {plural(
                  snapshot.summary.people,
                  "студент",
                  "студента",
                  "студентов",
                )}
              </>
            ) : null}
          </p>
        </div>
        <div className="flex max-w-full flex-wrap items-center gap-2">
          {kiosk ? null : (
            <>
              <Segmented
                label="Период"
                value={preset}
                options={PRESETS.map((item) => ({
                  value: item,
                  label: PERIOD_LABELS[item],
                }))}
                onChange={(value) =>
                  setParam(
                    "period",
                    value === "since_prev_monday" ? null : value,
                  )
                }
              />
              <Segmented
                label="Минимум студентов в цепочке"
                value={minPeople}
                options={[
                  { value: 2, label: "2+" },
                  { value: 3, label: "3+" },
                ]}
                onChange={(value) => setParam("min", value === 3 ? "3" : null)}
              />
            </>
          )}
          <button
            type="button"
            disabled={fullscreenBusy}
            onClick={() => void toggleFullscreen()}
            className={`${CONTROL} hidden items-center gap-2 font-medium hover:bg-[var(--ws-hover)] sm:inline-flex ${kiosk ? "opacity-0 focus-visible:opacity-100 hover:opacity-100" : ""}`}
          >
            {kiosk ? <FiMinimize aria-hidden /> : <FiMaximize aria-hidden />}
            {kiosk ? "Выйти" : "На весь экран"}
          </button>
        </div>
      </header>

      {displayError || failed ? (
        <p role="alert" className="text-sm text-rose-700 dark:text-rose-300">
          {displayError ??
            "Не удалось посчитать совпадения. Повторим через минуту."}
        </p>
      ) : null}

      <div className="grid min-h-0 flex-1 items-start gap-4 lg:grid-cols-[minmax(0,1fr)_22rem] 2xl:grid-cols-[minmax(0,1fr)_26rem]">
        <section aria-label="Цепочки" className="flex min-w-0 flex-col gap-3">
          <div className="flex h-10 items-center gap-3">
            {pinName ? (
              <button
                type="button"
                onClick={() => setParam("pin", null)}
                aria-label={`Показать всех, сейчас: ${pinName}`}
                title="Показать всех (Esc)"
                className="inline-flex h-10 shrink-0 items-center gap-2 rounded-full bg-[var(--ws-ink)] px-4 text-sm font-medium text-[var(--ws-surface)] hover:opacity-90"
              >
                {pinName}
                <FiX aria-hidden />
              </button>
            ) : null}
            {pageCount > 1 ? (
              <>
                <div
                  className="flex h-full min-w-0 flex-1 items-center gap-1.5"
                  role="group"
                  aria-label="Страницы"
                >
                  {Array.from({ length: pageCount }, (_, index) => (
                    <button
                      key={index}
                      type="button"
                      aria-label={`Страница ${index + 1} из ${pageCount}`}
                      aria-current={index === current ? "page" : undefined}
                      onClick={() => setPage(index)}
                      className="group flex h-full min-w-0 flex-1 items-center"
                    >
                      <span className="block h-1 w-full overflow-hidden rounded-full bg-[var(--ws-line)] transition-[height] group-hover:h-1.5">
                        {index < current ? (
                          <span className="block h-full bg-[var(--ws-muted)]" />
                        ) : index === current && rotating ? (
                          <motion.span
                            key={current}
                            className="block h-full origin-left bg-[var(--ws-ink)]"
                            initial={{ scaleX: reduceMotion ? 1 : 0 }}
                            animate={{ scaleX: 1 }}
                            transition={{
                              duration: reduceMotion ? 0 : ROTATE_MS / 1000,
                              ease: "linear",
                            }}
                          />
                        ) : index === current ? (
                          <span className="block h-full bg-[var(--ws-ink)]" />
                        ) : null}
                      </span>
                    </button>
                  ))}
                </div>
                <span className="shrink-0 text-sm tabular-nums">
                  {current + 1} / {pageCount}
                </span>
                <button
                  type="button"
                  aria-pressed={paused}
                  aria-label={paused ? "Продолжить листание" : "Пауза"}
                  title={
                    paused
                      ? "Продолжить листание"
                      : `Пауза. Страницы сменяются каждые ${ROTATE_MS / 1000} с`
                  }
                  onClick={() => setPaused((value) => !value)}
                  className="grid size-10 shrink-0 place-items-center rounded-lg border border-[var(--ws-line)] hover:bg-[var(--ws-hover)]"
                >
                  {paused ? <FiPlay aria-hidden /> : <FiPause aria-hidden />}
                </button>
              </>
            ) : null}
          </div>

          {snapshot && !chains.length ? (
            <div
              className={`${PANEL} flex flex-col items-center gap-3 p-6 text-center ${MUTED}`}
            >
              <p>
                {pin
                  ? "У студента нет совпадений за период."
                  : "За период совпадений нет."}
              </p>
              {pin ? (
                <button
                  type="button"
                  onClick={() => setParam("pin", null)}
                  className={`${CONTROL} font-medium text-[var(--ws-ink)] hover:bg-[var(--ws-hover)]`}
                >
                  Показать всех
                </button>
              ) : null}
            </div>
          ) : null}

          <div
            ref={setGridNode}
            style={layout ? { height: layout.height } : undefined}
          >
            {layout && grid ? (
              <AnimatePresence mode="wait" initial={false}>
                <motion.div
                  key={`${pin ?? ""}-${current}`}
                  className="grid h-full gap-4"
                  style={{
                    gridTemplateColumns: `repeat(${layout.columns}, minmax(0, 1fr))`,
                    gridTemplateRows: `repeat(${grid.rows}, minmax(0, 1fr))`,
                  }}
                  exit={{ opacity: 0, transition: { duration: 0.25 } }}
                >
                  {chains
                    .slice(current * grid.perPage, (current + 1) * grid.perPage)
                    .map((chain, index) => (
                      <motion.div
                        key={chain.id}
                        className="h-full min-w-0"
                        initial={reduceMotion ? false : { opacity: 0, y: 16 }}
                        animate={{ opacity: 1, y: 0 }}
                        transition={{
                          duration: 0.5,
                          delay: index * 0.06,
                          ease: EASE,
                        }}
                      >
                        <ChainCard
                          chain={chain}
                          selectedPin={pin}
                          onSelect={selectPin}
                        />
                      </motion.div>
                    ))}
                </motion.div>
              </AnimatePresence>
            ) : (
              <div className="grid gap-4">
                {chains.map((chain) => (
                  <ChainCard
                    key={chain.id}
                    chain={chain}
                    selectedPin={pin}
                    onSelect={selectPin}
                  />
                ))}
              </div>
            )}
          </div>
          {layout ? (
            <div
              ref={measureRef}
              aria-hidden
              className="pointer-events-none invisible fixed top-0 left-0 -z-10 h-0 overflow-hidden"
              style={{ width: layout.columnWidth }}
            >
              {chains.map((chain) => (
                <ChainCard key={chain.id} chain={chain} measure />
              ))}
            </div>
          ) : null}
        </section>

        <aside
          aria-label="Повторяются"
          className={`${PANEL} flex min-h-0 flex-col overflow-hidden`}
          // 52 = board toolbar (h-10) + section gap-3: the panel ends with the cards
          style={layout ? { height: layout.height + 52 } : undefined}
        >
          <h2 className="flex items-baseline justify-between gap-3 px-4 pt-4 pb-2 font-semibold">
            Повторяются
            {repeaters.length ? (
              <span className={`text-sm font-normal tabular-nums ${MUTED}`}>
                {repeaters.length}
              </span>
            ) : null}
          </h2>
          {repeaters.length ? (
            <ol className="min-h-0 flex-1 overflow-y-auto px-2 pb-6 [mask-image:linear-gradient(to_bottom,black_calc(100%-1.5rem),transparent)]">
              {repeaters.map((person) => (
                <PersonRow
                  key={person.pin}
                  person={person}
                  photo={photos.get(person.pin)}
                  selected={person.pin === pin}
                  onSelect={selectPin}
                />
              ))}
            </ol>
          ) : (
            <p className={`px-4 pb-4 text-sm ${MUTED}`}>
              {snapshot ? "Повторов за период нет." : "Загружаем…"}
            </p>
          )}
        </aside>
      </div>
    </div>
  );
}
