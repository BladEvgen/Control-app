(function () {
  "use strict";

  const make = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text) node.textContent = text;
    return node;
  };
  const makeButton = (text, onClick) => {
    const node = make("button", "settings-button", text);
    node.type = "button";
    node.addEventListener("click", onClick);
    return node;
  };

  const field = (name) => document.getElementById(`id_${name}`);
  const num = (name) => Number(String(field(name)?.value ?? "").replace(",", "."));
  const on = (name) => Boolean(field(name)?.checked);
  const round = (value) => Math.round(value * 1000) / 1000;
  const clock = (minutes) => {
    const total = Math.round(minutes) % 1440;
    return `${String(Math.floor(total / 60)).padStart(2, "0")}:${String(total % 60).padStart(2, "0")}`;
  };
  const span = (minutes) => {
    const total = Math.round(minutes);
    const parts = [];
    if (total >= 60) parts.push(`${Math.floor(total / 60)} ч`);
    if (total % 60 || !total) parts.push(`${total % 60} мин`);
    return parts.join(" ");
  };

  const credited = (gap) => {
    const full = num("lesson_bridge_full_minutes");
    const used = Math.max(0, Math.min(gap, num("lesson_bridge_limit_minutes")));
    return Math.min(used, full) + Math.max(0, used - full) * num("lesson_bridge_decay");
  };
  const travel = (km) =>
    km * 1000 > num("lesson_bridge_radius_m")
      ? Math.min(
          num("lesson_travel_base_minutes") + num("lesson_travel_min_per_km") * km,
          num("lesson_travel_max_minutes"),
        )
      : 0;
  const closeAfter = (hour) => {
    const evening = num("lesson_attendance_auto_close_evening_start_hour");
    if (hour >= Math.max(evening, num("lesson_attendance_auto_close_late_start_hour")))
      return num("lesson_attendance_auto_close_late_minutes");
    if (hour >= evening) return num("lesson_attendance_auto_close_evening_minutes");
    return num("lesson_attendance_auto_close_default_minutes");
  };

  const EXAMPLES = {
    skud: () => {
      const grace = num("attendance_ambiguous_exit_grace_minutes");
      return [
        on("turnstile_only")
          ? "Прошёл только через лифт: считается отсутствующим."
          : "Прошёл только через лифт: приход засчитан.",
        `Вышел через ЦОС в 13:00 и вернулся до ${clock(780 + grace)}: это переход. Позже: уход в 13:00.`,
      ];
    },
    close: () =>
      [10, 18, 21].map(
        (hour) => `Занятие начато в ${hour}:00, закроется в ${clock(hour * 60 + closeAfter(hour))}.`,
      ),
    bridge: () => [
      ...[120, 240, 480].map(
        (gap) => `Перерыв ${span(gap)} в одном корпусе: засчитается ${span(credited(gap))}.`,
      ),
      `Перерыв 2 ч и переезд за 5 км: дорога ${span(travel(5))}, засчитается ${span(credited(120 - travel(5)))}.`,
    ],
    face: () => {
      const threshold = num("face_verify_threshold");
      const gap = num("face_verify_impostor_gap_min");
      const score = Math.min(1, threshold + 0.1);
      const lines = [
        `Сходство ${round(Math.max(0, threshold - 0.03))}: отказ, нужно от ${threshold}.`,
        `Сходство ${round(score)}: лицо подходит.`,
      ];
      if (on("face_verify_impostor_gap_enable") && gap > 0)
        lines.push(
          `Но если на другого сотрудника похоже на ${round(score - gap / 2)}, будет отказ: отрыв меньше ${gap}.`,
        );
      return lines;
    },
    pad: () => [
      `Если накопилось 1000 фото, почасовая проверка разберёт их за ${Math.ceil(1000 / num("photo_pad_hourly_max_records"))} ч.`,
      on("photo_pad_ws_scan_enabled")
        ? `Новое фото проверится через ${num("photo_pad_ws_scan_flush_delay")} с, если открыта страница с фото.`
        : "Новое фото будет ждать почасовой проверки.",
    ],
    session: () => [
      `Вошёл на сайт в 09:00: новый вход понадобится через ${num("jwt_session_max_hours")} ч.`,
      `Сотрудник отошёл на ${span(num("staff_jwt_refresh_minutes"))}: нужно войти заново.`,
    ],
  };

  const isDefault = (input) =>
    input.type === "checkbox"
      ? String(input.checked) === input.dataset.default
      : input.type === "number"
        ? Number(input.value) === Number(input.dataset.default) && input.value !== ""
        : input.value === input.dataset.default;

  const restore = (input) => {
    if (input.type === "checkbox") input.checked = input.dataset.default === "true";
    else input.value = input.dataset.default;
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.dispatchEvent(new Event("change", { bubbles: true }));
  };

  const addVoicePreview = (select, actions) => {
    const lang = select.name.split("_").pop();
    const status = make("span", "settings-status");
    status.setAttribute("role", "status");
    const audio = new Audio();
    const play = makeButton("Прослушать", async () => {
      play.disabled = true;
      status.textContent = "";
      const query = new URLSearchParams({ lang, voice: select.value });
      audio.src = new URL(`../../voice-preview/?${query}`, window.location.href).href;
      try {
        await audio.play();
      } catch {
        status.textContent = "Голос не ответил. Попробуйте ещё раз или выберите другой.";
      }
      play.disabled = false;
    });
    actions.append(play, status);
  };

  const initSettingsForm = () => {
    const inputs = Array.from(document.querySelectorAll("[data-default]"));
    const form = inputs[0]?.form;
    if (!form) return;

    const resets = new Map();
    inputs.forEach((input) => {
      const actions = make("div", "settings-actions");
      const reset = makeButton(`Вернуть: ${input.dataset.defaultLabel}`, () => {
        restore(input);
        input.focus();
      });
      const label = form.querySelector(`label[for="${input.id}"]`)?.textContent.replace("*", "").trim();
      if (label) reset.setAttribute("aria-label", `Вернуть исходное значение: ${label}`);
      if (input.name.startsWith("face_lab_edge_tts_voice_")) addVoicePreview(input, actions);
      actions.append(reset);
      resets.set(input, reset);
      if (input.type === "number") input.after(actions);
      else (input.tagName === "SELECT" ? input.parentElement : input.closest("div")).after(actions);
    });

    const panel = make("div", "settings-reset-all");
    const text = make("span");
    text.setAttribute("role", "status");
    const resetAll = makeButton("Вернуть все исходные", () => {
      inputs.filter((input) => !isDefault(input)).forEach(restore);
      text.textContent = "Исходные значения подставлены. Нажмите «Сохранить», чтобы применить.";
    });
    panel.append(text, resetAll);
    form.prepend(panel);

    const update = () => {
      const changed = inputs.filter((input) => !isDefault(input));
      resets.forEach((reset, input) => (reset.hidden = isDefault(input)));
      resetAll.hidden = !changed.length;
      text.textContent = changed.length
        ? `Отличаются от исходных: ${changed.length}`
        : "Все значения исходные";
      document.querySelectorAll("[data-example]").forEach((list) => {
        const example = EXAMPLES[list.dataset.example];
        if (!example) return;
        const lines = example();
        const valid = lines.every((line) => !/NaN|Infinity/.test(line));
        list.replaceChildren(...(valid ? lines.map((line) => make("li", "", line)) : []));
      });
    };
    form.addEventListener("input", update);
    form.addEventListener("change", update);
    update();
  };

  const initDevices = () => {
    const selects = Array.from(
      document.querySelectorAll('select[name^="form-"][name$="-role"], select[name^="form-"][name$="-manual_direction"]'),
    );
    if (!selects.length) return;
    const saved = new Map(selects.map((select) => [select, select.value]));
    const save = document.querySelector('[name="_save"]');
    const status = make("span", "skud-status");
    status.setAttribute("role", "status");
    save?.before(status);
    let submitting = false;
    const changedRows = () =>
      new Set(selects.filter((s) => s.value !== saved.get(s)).map((s) => s.closest("tr")));
    const update = () => {
      const rows = changedRows();
      selects.forEach((s) => {
        const row = s.closest("tr");
        row?.classList.toggle("skud-changed", rows.has(row));
      });
      status.textContent = rows.size ? `Не сохранено: ${rows.size}` : "";
    };
    selects.forEach((select) => select.addEventListener("change", update));
    selects[0].form?.addEventListener("submit", () => (submitting = true));
    window.addEventListener("beforeunload", (event) => {
      if (!submitting && changedRows().size) event.preventDefault();
    });
  };

  const init = () => {
    initSettingsForm();
    initDevices();
  };
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
