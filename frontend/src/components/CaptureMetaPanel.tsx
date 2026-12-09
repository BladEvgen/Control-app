import React, { useCallback, useEffect, useState } from "react";
import apiClient from "../api";

export type CaptureMeta = {
  signals: string[];
  clockSkewSeconds: number | null;
  sendIp: string | null;
  locationIp: string | null;
  receivedAt: string | null;
  locationLoggedAt: string | null;
  positionTime: string | null;
  deviceTime: string | null;
  geoAccuracyM: number | null;
  cameraGeoSamples: number | null;
  cameraGeoSpreadM: number | null;
  timezone: string | null;
  cameraLabel: string | null;
  cameraSize: string | null;
  frameRate: number | null;
  deviceModel: string | null;
  modelHint: string | null;
  platform: string | null;
  platformVersion: string | null;
  browser: string | null;
  gpu: string | null;
  screen: string | null;
  connection: string | null;
  userAgent: string | null;
  touchPoints: number | null;
  deviceId: string | null;
  photoSha256: string | null;
  photoSize: string | null;
  liveFrames: string | null;
  stillStatus: string | null;
  exifCamera: string | null;
  exifTakenAt: string | null;
  exifSettings: string | null;
  exifSoftware: string | null;
};

type SignalLevel = "high" | "medium" | "info";

type CaptureMetaResponse = {
  meta: CaptureMeta | null;
  signalLegend: Record<string, string>;
  signalLevels: Record<string, SignalLevel>;
};

const LEVEL_CLASS: Record<SignalLevel, string> = {
  high: "bg-rose-50 text-rose-800 dark:bg-rose-500/15 dark:text-rose-100",
  medium: "bg-amber-50 text-amber-900 dark:bg-amber-500/15 dark:text-amber-100",
  info: "bg-slate-100 text-slate-700 dark:bg-slate-700/40 dark:text-slate-200",
};

const NO_DATA = "нет данных";

type LoadState =
  | { kind: "idle" }
  | { kind: "loading" }
  | { kind: "error" }
  | { kind: "ready"; data: CaptureMetaResponse };

function formatClock(value: string | null): string {
  if (!value) return NO_DATA;
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return value;
  return parsed.toLocaleString("ru-RU", {
    day: "2-digit",
    month: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

function formatSkew(seconds: number | null): string {
  if (seconds === null) return NO_DATA;
  if (Math.abs(seconds) < 60) return `${seconds} с`;
  const minutes = Math.round(seconds / 60);
  return `${minutes > 0 ? "+" : ""}${minutes} мин`;
}

function describeExifCamera(meta: CaptureMeta): string {
  if (meta.exifCamera)
    return [meta.exifCamera, meta.exifSoftware].filter(Boolean).join(", ");
  return meta.stillStatus ? `нет EXIF: ${meta.stillStatus}` : NO_DATA;
}

function Fact({ label, value }: { label: string; value: string }) {
  return (
    <div className="min-w-0">
      <dt className="text-[11px] text-slate-500 dark:text-slate-400">
        {label}
      </dt>
      <dd className="text-xs font-medium text-slate-800 [overflow-wrap:anywhere] dark:text-slate-100">
        {value}
      </dd>
    </div>
  );
}

function MetaBody({ data }: { data: CaptureMetaResponse }) {
  const meta = data.meta;
  if (!meta) {
    return (
      <p className="text-xs text-slate-500 dark:text-slate-400">
        Метаданных нет: отметка сделана до их сбора или не через журнал dot
      </p>
    );
  }
  return (
    <>
      {meta.signals.length ? (
        <ul className="space-y-1">
          {meta.signals.map((code) => (
            <li
              key={code}
              className={`rounded-lg px-2 py-1 text-xs font-medium ${LEVEL_CLASS[data.signalLevels[code] ?? "info"]}`}
            >
              {data.signalLegend[code] ?? code}
            </li>
          ))}
        </ul>
      ) : (
        <p className="text-xs font-medium text-emerald-700 dark:text-emerald-300">
          Расхождений в метаданных нет
        </p>
      )}
      <dl className="mt-2 grid grid-cols-2 gap-x-3 gap-y-1.5">
        <Fact label="Время сервера" value={formatClock(meta.receivedAt)} />
        <Fact label="Время устройства" value={formatClock(meta.deviceTime)} />
        <Fact
          label="Часы устройства"
          value={formatSkew(meta.clockSkewSeconds)}
        />
        <Fact label="Часовой пояс" value={meta.timezone ?? NO_DATA} />
        <Fact
          label="Выбор локации"
          value={formatClock(meta.locationLoggedAt)}
        />
        <Fact label="Время геопозиции" value={formatClock(meta.positionTime)} />
        <Fact
          label="IP при выборе локации"
          value={meta.locationIp ?? NO_DATA}
        />
        <Fact label="IP при отправке" value={meta.sendIp ?? NO_DATA} />
        <Fact
          label="Точность GPS"
          value={
            meta.geoAccuracyM === null
              ? NO_DATA
              : `${Math.round(meta.geoAccuracyM)} м`
          }
        />
        <Fact
          label="GPS на странице камеры"
          value={
            meta.cameraGeoSamples === null
              ? NO_DATA
              : `${meta.cameraGeoSamples} замеров, разброс ${Math.round(meta.cameraGeoSpreadM ?? 0)} м`
          }
        />
        <Fact
          label={
            meta.deviceModel || !meta.modelHint
              ? "Модель"
              : "Модель по размеру экрана"
          }
          value={meta.deviceModel ?? meta.modelHint ?? NO_DATA}
        />
        <Fact
          label="Система"
          value={
            [meta.platform, meta.platformVersion].filter(Boolean).join(" ") ||
            NO_DATA
          }
        />
        <Fact label="Браузер" value={meta.browser ?? NO_DATA} />
        <Fact
          label="Экран"
          value={
            [
              meta.screen,
              meta.touchPoints === null
                ? null
                : meta.touchPoints > 0
                  ? "сенсорный"
                  : "без сенсора",
            ]
              .filter(Boolean)
              .join(", ") || NO_DATA
          }
        />
        <Fact label="Камера" value={meta.cameraLabel ?? NO_DATA} />
        <Fact
          label="Режим камеры"
          value={
            [
              meta.cameraSize,
              meta.frameRate === null
                ? null
                : `${Math.round(meta.frameRate)} к/с`,
            ]
              .filter(Boolean)
              .join(", ") || NO_DATA
          }
        />
        <Fact label="Видеокарта" value={meta.gpu ?? NO_DATA} />
        <Fact label="Сеть" value={meta.connection ?? NO_DATA} />
        <Fact
          label="ID камеры"
          value={meta.deviceId ? meta.deviceId.slice(0, 16) : NO_DATA}
        />
        <Fact label="Фото на сервере" value={meta.photoSize ?? NO_DATA} />
        <Fact
          label="Живые кадры в момент снимка"
          value={meta.liveFrames ?? NO_DATA}
        />
        <Fact label="Камера по EXIF" value={describeExifCamera(meta)} />
        <Fact label="Снято по EXIF" value={meta.exifTakenAt ?? NO_DATA} />
        <Fact label="Параметры снимка" value={meta.exifSettings ?? NO_DATA} />
      </dl>
      {meta.userAgent ? (
        <p className="mt-2 text-[11px] leading-snug text-slate-500 [overflow-wrap:anywhere] dark:text-slate-400">
          {meta.userAgent}
        </p>
      ) : null}
    </>
  );
}

export const CaptureMetaPanel: React.FC<{
  attendanceId: number;
  className?: string;
}> = ({ attendanceId, className = "" }) => {
  const [open, setOpen] = useState(true);
  const [state, setState] = useState<LoadState>({ kind: "idle" });

  const load = useCallback(async () => {
    setState({ kind: "loading" });
    try {
      const response = await apiClient.get<CaptureMetaResponse>(
        `/lesson_attendance/${attendanceId}/capture_meta/`,
      );
      setState({ kind: "ready", data: response.data });
    } catch {
      setState({ kind: "error" });
    }
  }, [attendanceId]);

  useEffect(() => {
    void load();
  }, [load]);

  const toggle = () => {
    const next = !open;
    setOpen(next);
    if (next && state.kind === "error") void load();
  };

  return (
    <section className={className} aria-label="Метаданные отметки">
      <button
        type="button"
        onClick={toggle}
        aria-expanded={open}
        className="min-h-9 w-full rounded-lg border border-slate-200 px-3 text-left text-xs font-semibold text-slate-700 hover:bg-slate-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-sky-500 dark:border-slate-700 dark:text-slate-200 dark:hover:bg-slate-800"
      >
        {open ? "Скрыть метаданные" : "Метаданные отметки"}
      </button>
      {open ? (
        <div className="mt-2 rounded-xl border border-slate-200 px-3 py-2.5 dark:border-slate-700">
          {state.kind === "ready" ? <MetaBody data={state.data} /> : null}
          {state.kind === "loading" ? (
            <p className="text-xs text-slate-500 dark:text-slate-400">
              Загрузка…
            </p>
          ) : null}
          {state.kind === "error" ? (
            <p className="text-xs text-rose-700 dark:text-rose-300">
              Не удалось загрузить метаданные
            </p>
          ) : null}
        </div>
      ) : null}
    </section>
  );
};

export default CaptureMetaPanel;
