"""Train the photo PAD head on operator verdicts.

Labels, strongest first:
  * ``models/pad_labels.json`` — {"<attendance id>": 0|1} reviewed by hand;
  * operator manual verdicts on ``LessonAttendance`` (clean=0, suspicious=1), except
    Commander marks and marks flagged by capture metadata, see ``operator_labels``;
  * unreviewed auto-``suspicious`` rows with a near-certain score as low-weight positives;
  * unreviewed auto-``clean`` rows as low-weight negatives.

A new head replaces the current one only if it passes ``quality_problem``; the replaced head
is kept in ``models/pad_clip_head.prev.json`` for a manual rollback.

Photos are deleted after ~31 days, so every embedding is cached in
``models/pad_clip_embeddings.npz`` and old labels keep training the model.

``--labels-only`` (nightly) embeds only new labels and auto-``suspicious`` rows and takes weak
negatives from the cache, so a fresh verdict is saved and learned within a day
instead of waiting for the weekly full run that embeds thousands of new photos.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from django.conf import settings
from django.core.management.base import BaseCommand
from django.db.models import Q

from monitoring_app import models
from monitoring_app.photo_pad import (
    EMBED_DIM,
    MANUAL_NONE,
    PAD_MODEL_VERSION,
    embed_bgr_batch,
    head_path,
    load_head,
    verdict_from_probability,
)
from monitoring_app.tasks import CAPTURE_VERDICT_VERSION

logger = logging.getLogger(__name__)

WEAK_NEGATIVE_WEIGHT = 0.2
# 0.5 and 1.0 did worse than 0.2 on later weeks (Nov-Dec 2026): more missed spoofs, longer queue.
AUTO_SPOOF_WEIGHT = 0.2
AUTO_SPOOF_MIN_SCORE = 0.97
C_REG = 0.03
# Fixed cuts: a band sized as a share of all photos never shrinks, however sure the model is.
T_CLEAN = 0.15
# 0.95, not 0.90: at 0.90 cross-validation accused one live photo more than the previous head.
T_SUSPICIOUS = 0.95
# Limits for a new head, just above the 2026-12-31 level (2.5% missed, 0.03% accused,
# 0.2% of live photos sent to the operator).
MAX_MISSED = 0.05
MAX_ACCUSED = 0.0005
MAX_LIVE_REVIEW = 0.005


def models_dir() -> Path:
    return Path(settings.BASE_DIR) / "models"


def load_cache(path: Path) -> dict[int, np.ndarray]:
    if not path.is_file():
        return {}
    data = np.load(path)
    if data["emb"].shape[1:] != (EMBED_DIM,):
        return {}
    return {int(i): e for i, e in zip(data["ids"], data["emb"])}


def save_cache(path: Path, cache: dict[int, np.ndarray]) -> None:
    ids = np.array(sorted(cache), dtype=np.int64)
    emb = (
        np.stack([cache[i] for i in ids]).astype(np.float16)
        if len(ids)
        else np.zeros((0, EMBED_DIM), np.float16)
    )
    np.savez(path, ids=ids, emb=emb)


def fit_head(X: np.ndarray, y: np.ndarray, w: np.ndarray) -> tuple[Any, Any]:
    from sklearn.linear_model import LogisticRegression
    from sklearn.preprocessing import StandardScaler

    scaler = StandardScaler().fit(X)
    lr = LogisticRegression(C=C_REG, class_weight="balanced", max_iter=5000)
    return scaler, lr.fit(scaler.transform(X), y, sample_weight=w)


def error_shares(p: np.ndarray, y: np.ndarray, w: np.ndarray) -> tuple[float, float, float]:
    """Operator-confirmed spoofs passed as clean, live photos accused, live photos sent to review."""
    spoof, live = p[(y == 1) & (w >= 1)], p[y == 0]
    missed = float(np.mean(spoof <= T_CLEAN)) if len(spoof) else 0.0
    accused = float(np.mean(live >= T_SUSPICIOUS)) if len(live) else 0.0
    review = float(np.mean((live > T_CLEAN) & (live < T_SUSPICIOUS))) if len(live) else 0.0
    return missed, accused, review


def quality_problem(missed: float, accused: float, review: float) -> str:
    """Why the new head must not go live, or an empty string."""
    if missed > MAX_MISSED:
        return f"misses {missed:.1%} of confirmed spoofs, limit {MAX_MISSED:.1%}"
    if accused > MAX_ACCUSED:
        return f"accuses {accused:.2%} of live photos, limit {MAX_ACCUSED:.2%}"
    if review > MAX_LIVE_REVIEW:
        return f"sends {review:.2%} of live photos to review, limit {MAX_LIVE_REVIEW:.2%}"
    return ""


def operator_labels() -> dict[int, tuple[int, float]]:
    la = models.LessonAttendance
    rows = (
        la.objects.exclude(photo_manual_verdict=la.PHOTO_MANUAL_VERDICT_NONE)
        .exclude(source=la.SOURCE_COMMANDER)
        .exclude(photo_spoof_model_version=CAPTURE_VERDICT_VERSION)
        .values_list("id", "photo_manual_verdict")
    )
    return {pk: (int(v == la.PHOTO_MANUAL_VERDICT_SUSPICIOUS), 1.0) for pk, v in rows}


def auto_spoof_ids() -> list[int]:
    """Photos the current model itself is sure are spoofs and the operator has not judged."""
    la = models.LessonAttendance
    return list(
        la.objects.filter(
            photo_manual_verdict=la.PHOTO_MANUAL_VERDICT_NONE,
            photo_spoof_status=la.PHOTO_SPOOF_STATUS_SUSPICIOUS,
            photo_spoof_model_version=PAD_MODEL_VERSION,
            photo_spoof_score__gte=AUTO_SPOOF_MIN_SCORE,
        ).values_list("id", flat=True)
    )


def weak_negative_ids(
    exclude: set[int], cache: dict[int, np.ndarray], limit: int, cached_only: bool
) -> list[int]:
    """Newest unreviewed auto-``clean`` rows; ``cached_only`` skips ones that would need embedding."""
    la = models.LessonAttendance
    qs = (
        la.objects.filter(
            photo_manual_verdict=la.PHOTO_MANUAL_VERDICT_NONE,
            photo_spoof_status=la.PHOTO_SPOOF_STATUS_CLEAN,
        )
        .exclude(id__in=list(exclude))
        .order_by("-date_at", "-id")
        .values_list("id", flat=True)
    )
    if cached_only:
        return [pk for pk in qs.iterator() if pk in cache][:limit]
    return list(qs[:limit])


class Command(BaseCommand):
    help = "Train the CLIP-based photo PAD head from operator verdicts and write models/pad_clip_head.json."

    def add_arguments(self, parser):
        parser.add_argument("--weak-negatives", type=int, default=20000)
        parser.add_argument("--batch", type=int, default=32)
        parser.add_argument(
            "--labels-only",
            action="store_true",
            help="Embed only new labelled photos; weak negatives come from the cache (fast nightly refit).",
        )
        parser.add_argument(
            "--dry-run", action="store_true", help="Print metrics, do not write the head."
        )

    def handle(self, *args: Any, **opts: Any):
        from sklearn.model_selection import StratifiedGroupKFold

        la = models.LessonAttendance
        labels_path = models_dir() / "pad_labels.json"
        cache_path = models_dir() / "pad_clip_embeddings.npz"
        hand = (
            {int(k): int(v) for k, v in json.loads(labels_path.read_text()).items()}
            if labels_path.is_file()
            else {}
        )

        labels = {pk: (1, AUTO_SPOOF_WEIGHT) for pk in auto_spoof_ids()}
        labels.update(operator_labels())
        labels.update({pk: (y, 1.0) for pk, y in hand.items()})

        cache = load_cache(cache_path)
        weak = weak_negative_ids(set(hand), cache, opts["weak_negatives"], opts["labels_only"])
        for pk in weak:
            labels[pk] = (0, WEAK_NEGATIVE_WEIGHT)

        paths = dict(
            la.objects.filter(id__in=[pk for pk in labels if pk not in cache]).values_list(
                "id", "staff_image_path"
            )
        )
        todo = [(pk, p) for pk, p in paths.items() if p and os.path.isfile(p)]
        self.stdout.write(f"labels={len(labels)} cached={len(cache)} to_embed={len(todo)}")
        for i in range(0, len(todo), opts["batch"]):
            chunk = [(pk, cv2.imread(p)) for pk, p in todo[i : i + opts["batch"]]]
            chunk = [(pk, img) for pk, img in chunk if img is not None]
            if chunk:
                for (pk, _), e in zip(chunk, embed_bgr_batch([img for _, img in chunk])):
                    cache[pk] = e
            if i and i % (opts["batch"] * 20) == 0:
                save_cache(cache_path, cache)
                self.stdout.write(f"  embedded {i}/{len(todo)}")
        save_cache(cache_path, cache)

        ids = [pk for pk in labels if pk in cache]
        X = np.stack([cache[pk] for pk in ids]).astype(np.float32)
        y = np.array([labels[pk][0] for pk in ids])
        w = np.array([labels[pk][1] for pk in ids])
        n_pos = int(y.sum())
        self.stdout.write(f"train rows={len(ids)} spoof={n_pos} live={len(ids) - n_pos}")

        # One person's photos stay in one fold: near-identical repeats would inflate the metrics.
        staff = dict(la.objects.filter(id__in=ids).values_list("id", "staff_id"))
        groups = np.array([staff.get(pk, -pk) for pk in ids])
        folds = StratifiedGroupKFold(n_splits=5, shuffle=True, random_state=0)
        p_cv = np.zeros(len(y))
        for tr, te in folds.split(X, y, groups):
            scaler, lr = fit_head(X[tr], y[tr], w[tr])
            p_cv[te] = lr.predict_proba(scaler.transform(X[te]))[:, 1]
        t_clean, t_susp = T_CLEAN, T_SUSPICIOUS

        strong = w >= 1
        for name, mask in (("all", np.ones_like(strong)), ("hand+operator", strong)):
            yy, pp = y[mask], p_cv[mask]
            self.stdout.write(
                f"[cv {name}] spoof->suspicious {np.mean(pp[yy == 1] >= t_susp):.3f}"
                f" spoof->review {np.mean((pp[yy == 1] > t_clean) & (pp[yy == 1] < t_susp)):.3f}"
                f" spoof->clean {np.mean(pp[yy == 1] <= t_clean):.3f} |"
                f" live->clean {np.mean(pp[yy == 0] <= t_clean):.3f}"
                f" live->review {np.mean((pp[yy == 0] > t_clean) & (pp[yy == 0] < t_susp)):.3f}"
                f" live->suspicious {np.mean(pp[yy == 0] >= t_susp):.3f}"
            )
        missed, accused, review = error_shares(p_cv, y, w)
        problem = quality_problem(missed, accused, review)
        self.stdout.write(
            f"t_clean={t_clean:.4f} t_suspicious={t_susp:.4f}"
            f" missed={missed:.4f} accused={accused:.5f} live_review={review:.5f} problem={problem or 'none'}"
        )
        if problem and not opts["dry_run"]:
            logger.warning("photo PAD head NOT replaced, the current one stays: %s", problem)
        if problem or opts["dry_run"]:
            return

        scaler, lr = fit_head(X, y, w)
        head = {
            "arch": "ViT-L-14/openai",
            "coef": [round(float(c), 6) for c in np.asarray(lr.coef_)[0]],
            "intercept": float(np.asarray(lr.intercept_)[0]),
            "mean": [round(float(v), 6) for v in scaler.mean_],
            "scale": [round(float(v), 6) for v in scaler.scale_],
            "t_clean": round(t_clean, 4),
            "t_suspicious": round(t_susp, 4),
            "trained_at": datetime.now().isoformat(timespec="seconds"),
            "n_spoof": n_pos,
            "n_live": len(ids) - n_pos,
        }
        if head_path().is_file():
            shutil.copy2(head_path(), head_path().with_suffix(".prev.json"))
        tmp = head_path().with_suffix(".tmp")
        tmp.write_text(json.dumps(head))
        os.replace(tmp, head_path())
        self.stdout.write(self.style.SUCCESS(f"wrote {head_path()}"))
        self.stdout.write(f"rescored {rescore_cached(cache)} auto verdicts from cached embeddings")


def rescore_cached(cache: dict[int, np.ndarray]) -> int:
    """Re-apply the fresh head to every cached photo without an operator verdict.

    Runs on cached embeddings, so it is seconds instead of hours and also covers
    rows whose photo file is already gone. Operator and capture-meta verdicts are never touched.
    """
    la = models.LessonAttendance
    head = load_head()
    judged = set(
        la.objects.filter(
            ~Q(photo_manual_verdict=MANUAL_NONE)
            | Q(photo_spoof_model_version=CAPTURE_VERDICT_VERSION)
        ).values_list("id", flat=True)
    )
    rows = [la(id=pk) for pk in sorted(cache) if pk not in judged]
    if not rows:
        return 0
    X = (np.stack([cache[r.id] for r in rows]).astype(np.float32) - head["_mean"]) / head["_scale"]
    probs = 1.0 / (1.0 + np.exp(-(X @ head["_coef"] + float(head["intercept"]))))
    for row, p in zip(rows, probs):
        for field, value in verdict_from_probability(float(p), head).to_update_kwargs().items():
            setattr(row, field, value)
    fields = list(verdict_from_probability(0.0, head).to_update_kwargs())
    la.objects.bulk_update(rows, fields, batch_size=500)
    return len(rows)
