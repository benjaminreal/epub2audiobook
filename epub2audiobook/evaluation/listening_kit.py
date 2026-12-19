"""Blind listening kit: build a rating page from matched clips, then score the ratings.

Each passage has one clip per condition (for example a human narration, the
engine and a deliberately weak engine). ``build`` trims and loudness-matches
the clips, gives them random file names and labels, inserts hidden repeat
panels, and writes a local HTML rating page. The key that maps labels to
conditions is written to a separate file the listener should not open until
the ratings are downloaded. ``score`` joins the ratings with the key.

The kit stays on this computer: the page plays local files and saves the
ratings by downloading a JSON file. Do not upload the clips.

Usage:
    python -m epub2audiobook.evaluation.listening_kit build MANIFEST.json
        --out KIT_DIR --key KEY.json
    python -m epub2audiobook.evaluation.listening_kit score RATINGS.json
        --key KEY.json [--json RESULTS.json] [--allow-incomplete]

MANIFEST.json:
    {"title": "...", "reference": "human", "engine": "kokoro",
     "codec_roundtrip": ["kokoro", "piper"],
     "passages": [{"id": "P01", "clips": {"human": "...wav", "kokoro": "...wav",
                                          "piper": "...wav"}}]}
"""

from __future__ import annotations

import argparse
import json
import math
import random
import secrets
import statistics
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path

from epub2audiobook.evaluation.hard_checks import CheckError, loudness

TARGET_LUFS = -20.0
MATCH_TOLERANCE_LU = 0.5
MAX_PEAK_DBTP = -1.0
PAD_S = 0.3
# A hidden repeat panel follows the 4th and 8th passages (counted without repeats).
REPEAT_AFTER = (4, 8)
# Provisional targets (owner decision, 2026-11-08): within 10 points of the
# blind professional reference, and "keep listening" on 9 of 10 passages.
TARGET_GAP = 10.0
TARGET_CONTINUE = 0.9
# Outcome rules (owner decision, 2026-12-19, fixed before any round-1b ratings
# existed and before the key was opened; see
# private-artifacts/listening/round1b_outcome_rules.md in the project folder).
# Clear pass: mean engine-minus-reference gap no worse than PASS_MIN_MEAN_GAP
# and "continue" on every distinct passage (9 of 9 in round 1b).
# Clear fail: mean gap worse than FAIL_MEAN_GAP_BELOW, or FAIL_MIN_STOPS or
# more "stop" on the engine. Anything else is inconclusive.
PASS_MIN_MEAN_GAP = -3.0
FAIL_MEAN_GAP_BELOW = -18.0
FAIL_MIN_STOPS = 3
CONFIDENCE = 0.95
DIMENSIONS = (
    "pronunciation",
    "pacing and pauses",
    "prosody and emphasis",
    "dialogue clarity",
    "emotional fit",
    "consistency",
    "listening effort",
)
PAGE = Path(__file__).with_name("listening_kit.html")


# Drop every source tag and the encoder tag so no file reveals its condition.
STRIP_METADATA = (
    "-map_metadata",
    "-1",
    "-fflags",
    "+bitexact",
    "-flags:a",
    "+bitexact",
)


def _ffmpeg(*args: str) -> None:
    """Run FFmpeg; the last argument is the output, written without metadata."""
    try:
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", *args[:-1], *STRIP_METADATA, args[-1]],
            check=True,
            capture_output=True,
        )
    except FileNotFoundError as exc:
        raise CheckError(
            "ffmpeg not found; install it with: brew install ffmpeg"
        ) from exc
    except subprocess.CalledProcessError as exc:
        raise CheckError(
            f"ffmpeg failed: {exc.stderr.decode(errors='replace')}"
        ) from exc


def prepare_clip(source: Path, stem: str, roundtrip: bool, work: Path) -> dict:
    """Trim edge silence, pad, and optionally pass through AAC 64k.

    The AAC round trip gives engine clips the same codec as the engine's M4B
    output. Returns the intermediate file with its loudness and true peak.
    """
    trimmed = work / f"{stem}_trim.wav"
    edge = "silenceremove=start_periods=1:start_threshold=-50dB:start_silence=0.05"
    pad = f"adelay={int(PAD_S * 1000)},apad=pad_dur={PAD_S}"
    _ffmpeg(
        "-i", str(source), "-ac", "1", "-ar", "44100",
        "-af", f"{edge},areverse,{edge},areverse,{pad}",
        str(trimmed),
    )  # fmt: skip
    if roundtrip:
        aac = work / f"{stem}.m4a"
        _ffmpeg("-i", str(trimmed), "-c:a", "aac", "-b:a", "64k", str(aac))
        decoded = work / f"{stem}_aac.wav"
        _ffmpeg("-i", str(aac), "-ac", "1", "-ar", "44100", str(decoded))
        trimmed = decoded
    lufs, peak = loudness(trimmed)
    return {"path": trimmed, "lufs": lufs, "true_peak": peak}


def common_target(clips: list[dict]) -> float:
    """The loudest level, at most TARGET_LUFS, that keeps every peak in limit.

    Every clip is matched to the same level, so the clip with the highest
    peak-to-loudness ratio sets it.
    """
    headroom = min(MAX_PEAK_DBTP - (c["true_peak"] - c["lufs"]) for c in clips)
    return min(TARGET_LUFS, math.floor(headroom * 2) / 2)


def match_loudness(prepared: dict, out: Path, target: float) -> dict:
    """Apply one gain change; no limiter, EQ or time stretch."""
    trimmed, gain = prepared["path"], target - prepared["lufs"]
    _ffmpeg(
        "-i", str(trimmed), "-af", f"volume={gain:.2f}dB",
        "-c:a", "pcm_s16le", str(out),
    )  # fmt: skip
    after, peak = loudness(out)
    if abs(after - target) > MATCH_TOLERANCE_LU:
        raise CheckError(f"{out.name}: loudness {after} LUFS after matching")
    if peak > MAX_PEAK_DBTP + 0.2:  # re-measurement after rounding the gain
        raise CheckError(f"{out.name}: true peak {peak} dBTP after matching")
    return {"lufs": after, "true_peak": peak, "gain_db": round(gain, 2)}


def plan_panels(passage_ids: list[str], rng: random.Random) -> list[dict]:
    """Shuffle passages and insert hidden repeats of earlier panels."""
    order = passage_ids[:]
    rng.shuffle(order)
    panels: list[dict] = []
    for i, pid in enumerate(order, 1):
        panels.append({"passage": pid, "repeat_of": None})
        if i in REPEAT_AFTER and i < len(order):
            shown = [p for p in panels if p["repeat_of"] is None]
            source = rng.choice(shown)
            panels.append({"passage": source["passage"], "repeat_of": source})
    for n, p in enumerate(panels, 1):
        p["panel"] = n
    for p in panels:
        if p["repeat_of"] is not None:
            p["repeat_of"] = p["repeat_of"]["panel"]
    return panels


def build(manifest_path: Path, out_dir: Path, key_path: Path) -> dict:
    """Build the kit folder and the separate key file."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if out_dir.exists() or key_path.exists():
        raise CheckError("the kit folder or key file already exists; choose new paths")
    rng = random.Random(secrets.randbits(64))
    passages = {p["id"]: p for p in manifest["passages"]}
    conditions = sorted({c for p in passages.values() for c in p["clips"]})
    roundtrip = set(manifest.get("codec_roundtrip", []))
    (out_dir / "audio").mkdir(parents=True)
    kit_id = secrets.token_hex(4)
    files: dict[tuple[str, str], dict] = {}
    with tempfile.TemporaryDirectory() as tmp:
        prepared = {
            (pid, condition): prepare_clip(
                Path(src), f"{pid}_{condition}", condition in roundtrip, Path(tmp)
            )
            for pid, p in passages.items()
            for condition, src in p["clips"].items()
        }
        target = common_target(list(prepared.values()))
        for (pid, condition), prep in prepared.items():
            name = secrets.token_hex(6) + ".wav"
            stats = match_loudness(prep, out_dir / "audio" / name, target)
            files[(pid, condition)] = {"file": f"audio/{name}", **stats}
    panels = plan_panels(list(passages), rng)
    page_panels, key_panels = [], []
    for p in panels:
        labels = "ABCDEFGH"[: len(passages[p["passage"]]["clips"])]
        conds = list(passages[p["passage"]]["clips"])
        rng.shuffle(conds)
        clips = []
        for label, condition in zip(labels, conds):
            src = files[(p["passage"], condition)]
            if p["repeat_of"] is not None:  # a repeat gets its own file name
                name = secrets.token_hex(6) + ".wav"
                (out_dir / "audio" / name).write_bytes(
                    (out_dir / src["file"]).read_bytes()
                )
                src = {**src, "file": f"audio/{name}"}
            clips.append({"label": label, "file": src["file"]})
            files[(f"panel{p['panel']}", label)] = {"condition": condition, **src}
        page_panels.append({"panel": p["panel"], "clips": clips})
        key_panels.append(
            {
                "panel": p["panel"],
                "passage": p["passage"],
                "repeat_of": p["repeat_of"],
                "clips": {c["label"]: cond for c, cond in zip(clips, conds)},
            }
        )
    meta = {
        "kit_id": kit_id,
        "title": manifest.get("title", "Blind listening round"),
        "dimensions": list(DIMENSIONS),
    }
    page = PAGE.read_text(encoding="utf-8").replace(
        "__KIT__", json.dumps({**meta, "panels": page_panels})
    )
    (out_dir / "index.html").write_text(page, encoding="utf-8")
    key = {
        **meta,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "reference": manifest.get("reference"),
        "engine": manifest.get("engine"),
        "conditions": conditions,
        "codec_roundtrip": sorted(roundtrip),
        "target_lufs": target,
        "panels": key_panels,
        "clips": {
            f"{pid}/{cond}": v
            for (pid, cond), v in files.items()
            if not pid.startswith("panel")
        },
    }
    key_path.write_text(json.dumps(key, indent=1) + "\n", encoding="utf-8")
    return key


def _betainc(a: float, b: float, x: float) -> float:
    """Regularized incomplete beta function I_x(a, b) (continued fraction)."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    if x > (a + 1.0) / (a + b + 2.0):  # converges faster on the other side
        return 1.0 - _betainc(b, a, 1.0 - x)
    front = math.exp(
        math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
        + a * math.log(x) + b * math.log1p(-x)
    ) / a  # fmt: skip
    tiny = 1e-300
    c, d = 1.0, 1.0 - (a + b) * x / (a + 1.0)
    d = 1.0 / (d if abs(d) > tiny else tiny)
    f = d
    for m in range(1, 500):
        for numerator in (
            m * (b - m) * x / ((a + 2 * m - 1) * (a + 2 * m)),
            -(a + m) * (a + b + m) * x / ((a + 2 * m) * (a + 2 * m + 1)),
        ):
            d = 1.0 + numerator * d
            d = 1.0 / (d if abs(d) > tiny else tiny)
            c = 1.0 + numerator / c
            c = c if abs(c) > tiny else tiny
            f *= c * d
        if abs(c * d - 1.0) < 1e-15:
            break
    return front * f


def t_cdf(t: float, df: int) -> float:
    """Cumulative probability of Student's t distribution.

    Args:
        t: The value to evaluate.
        df: Degrees of freedom, at least 1.

    Returns:
        P(T <= t).
    """
    tail = 0.5 * _betainc(df / 2.0, 0.5, df / (df + t * t))
    return 1.0 - tail if t >= 0 else tail


def t_quantile(p: float, df: int) -> float:
    """Inverse of ``t_cdf`` for the upper half, by bisection.

    Args:
        p: Cumulative probability, 0.5 <= p < 1.
        df: Degrees of freedom, at least 1.

    Returns:
        The non-negative t with ``t_cdf(t, df) == p``.

    Raises:
        ValueError: If ``p`` or ``df`` is outside the supported range.
    """
    if not 0.5 <= p < 1.0 or df < 1:
        raise ValueError("need 0.5 <= p < 1 and df >= 1")
    lo, hi = 0.0, 1.0
    while t_cdf(hi, df) < p:  # the quantile has no fixed ceiling
        lo, hi = hi, hi * 2
    for _ in range(200):
        mid = (lo + hi) / 2
        if t_cdf(mid, df) < p:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def binomial_lower_bound(
    successes: int, n: int, confidence: float = CONFIDENCE
) -> float:
    """Exact (Clopper-Pearson) one-sided lower confidence bound of a rate.

    The bound is the rate p at which seeing ``successes`` or more out of ``n``
    has probability 1 - confidence. For n of n it is (1 - confidence)**(1/n).

    Args:
        successes: Number of successes observed.
        n: Number of trials, at least 1.
        confidence: One-sided confidence level.

    Returns:
        The lower bound of the success rate, between 0 and 1.

    Raises:
        ValueError: If the counts are inconsistent.
    """
    if not 0 <= successes <= n or n == 0:
        raise ValueError("need 0 <= successes <= n and n > 0")
    if successes == 0:
        return 0.0
    alpha = 1.0 - confidence

    def at_least(p: float) -> float:
        return sum(
            math.comb(n, k) * p**k * (1 - p) ** (n - k) for k in range(successes, n + 1)
        )

    lo, hi = 0.0, 1.0
    for _ in range(200):
        mid = (lo + hi) / 2
        if at_least(mid) < alpha:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def gap_statistics(gaps: list[float], confidence: float = CONFIDENCE) -> dict:
    """Mean, sample standard deviation and two-sided t margin on the mean.

    Args:
        gaps: Engine-minus-reference gaps, one per distinct passage.
        confidence: Two-sided confidence level of the margin.

    Returns:
        A dict with ``n``, ``mean``, ``sd``, ``margin`` and ``interval``;
        values that need more data than given are None.
    """
    n = len(gaps)
    if not n:
        return {"n": 0, "mean": None, "sd": None, "margin": None, "interval": None}
    mean = math.fsum(gaps) / n
    if n < 2:
        return {"n": 1, "mean": mean, "sd": None, "margin": None, "interval": None}
    sd = statistics.stdev(gaps)
    margin = t_quantile(1 - (1 - confidence) / 2, n - 1) * sd / math.sqrt(n)
    return {
        "n": n,
        "mean": mean,
        "sd": sd,
        "margin": margin,
        "interval": [mean - margin, mean + margin],
    }


def outcome(mean_gap: float | Fraction, engine_continue: int, passages: int) -> str:
    """Classify a complete round by the owner's outcome rules (2026-12-19).

    Args:
        mean_gap: Unrounded mean engine-minus-reference gap. ``score`` passes
            an exact fraction, so a mean that sits on a threshold is judged
            as typed and not by binary rounding.
        engine_continue: Distinct passages with "continue" on the engine.
        passages: Distinct passages rated.

    Returns:
        "clear_pass", "clear_fail" or "inconclusive".
    """
    stops = passages - engine_continue
    if mean_gap < FAIL_MEAN_GAP_BELOW or stops >= FAIL_MIN_STOPS:
        return "clear_fail"
    if mean_gap >= PASS_MIN_MEAN_GAP and engine_continue == passages:
        return "clear_pass"
    return "inconclusive"


def _exact(x: float) -> Fraction:
    """The decimal number as it was typed: 63.9 is 639/10, not its binary float."""
    return Fraction(str(x))


def _clean_clip(clip: object) -> dict:
    """A clip's ratings with unusable values replaced by None.

    Only a finite number from 0 to 100 is a score, and only true or false is
    a continue-or-stop choice. Anything else (an empty string, a number as
    text, a score out of range) must count as unrated, not as an answer.
    """
    out = dict(clip) if isinstance(clip, dict) else {}
    value = out.get("score")
    # the range test alone rejects NaN and infinity, and unlike math.isfinite
    # it cannot overflow on an integer too large for a float
    usable = (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and 0 <= value <= 100
    )
    out["score"] = value if usable else None
    if not isinstance(out.get("continue"), bool):
        out["continue"] = None
    return out


def missing_ratings(ratings: dict, key: dict) -> dict:
    """List clips without a usable score or continue-or-stop choice.

    Every clip of every panel counts, hidden repeat panels included.

    Args:
        ratings: The downloaded ratings.
        key: The kit key.

    Returns:
        A dict with ``clips`` (panel, label and which fields are missing),
        and the affected ``passages`` and ``repeat_panels``. Only ``clips``
        is safe to show a listener who has not finished: the other two
        reveal which panels are repeats and which passage a panel holds.
    """
    rated = {r["panel"]: r for r in ratings.get("panels") or []}
    clips, passages, repeats = [], set(), set()
    for kp in key["panels"]:
        r = rated.get(kp["panel"]) or {}
        for label in kp["clips"]:
            c = _clean_clip((r.get("clips") or {}).get(label))
            fields = [f for f in ("score", "continue") if c[f] is None]
            if fields:
                clips.append({"panel": kp["panel"], "label": label, "missing": fields})
                if kp["repeat_of"] is None:
                    passages.add(kp["passage"])
                else:
                    repeats.add(kp["panel"])
    return {
        "clips": clips,
        "passages": sorted(passages),
        "repeat_panels": sorted(repeats),
    }


def _round(x: float | None, digits: int = 2) -> float | None:
    return None if x is None else round(x, digits)


def score(ratings: dict, key: dict) -> dict:
    """Join ratings with the key and summarize gaps, continuation and drift.

    A round is complete only when every clip in every panel, the hidden
    repeat panels included, has a score and a continue-or-stop choice. An
    incomplete round is still summarized, but has no outcome and its
    provisional targets are undetermined.
    """
    if ratings.get("kit_id") != key["kit_id"]:
        raise ValueError("these ratings belong to a different kit")
    reference, engine = key.get("reference"), key.get("engine")
    by_panel = {p["panel"]: p for p in key["panels"]}
    rated = {r["panel"]: r for r in ratings.get("panels") or []}

    def clips_of(panel_ratings: dict, panel_key: dict) -> dict:
        # a null or absent clip entry, or an unusable value in one, counts
        # as unrated, not as a crash or an answer
        given = panel_ratings.get("clips") or {}
        return {
            cond: _clean_clip(given.get(label))
            for label, cond in panel_key["clips"].items()
        }

    per_passage: dict[str, dict] = {}
    exact_gaps: list[Fraction] = []
    drift = []
    dims: dict[str, dict[str, list[int]]] = {}
    for n, kp in by_panel.items():
        r = rated.get(n)
        if r is None:
            continue
        by_condition = clips_of(r, kp)
        if kp["repeat_of"] is not None:
            first = rated.get(kp["repeat_of"])
            if first:
                first_by = clips_of(first, by_panel[kp["repeat_of"]])
                for cond, c in by_condition.items():
                    a, b = first_by.get(cond, {}).get("score"), c.get("score")
                    if a is not None and b is not None:
                        drift.append(
                            {
                                "condition": cond,
                                "first": a,
                                "repeat": b,
                                "abs_diff": abs(b - a),
                                "passage": kp["passage"],
                                "panel": n,
                                "repeat_of": kp["repeat_of"],
                            }
                        )
            continue
        entry = {cond: c.get("score") for cond, c in by_condition.items()}
        entry["continue"] = {
            cond: c.get("continue") for cond, c in by_condition.items()
        }
        entry["reasons"] = {
            cond: c.get("reason") for cond, c in by_condition.items() if c.get("reason")
        }
        if entry.get(reference) is not None and entry.get(engine) is not None:
            # subtract the typed decimals: as floats 63.9 - 81.9 is not -18
            gap = _exact(entry[engine]) - _exact(entry[reference])
            exact_gaps.append(gap)
            whole = isinstance(entry[engine], int) and isinstance(entry[reference], int)
            entry["gap"] = int(gap) if whole else float(gap)
        per_passage[kp["passage"]] = entry
        for cond, c in by_condition.items():
            for d, v in (c.get("dims") or {}).items():
                dims.setdefault(cond, {}).setdefault(d, []).append(v)

    def mean(xs):
        xs = [x for x in xs if x is not None]
        return round(statistics.fmean(xs), 1) if xs else None

    gaps = [e["gap"] for e in per_passage.values() if "gap" in e]
    cont = [e["continue"].get(engine) for e in per_passage.values()]
    cont = [c for c in cont if c is not None]
    expected = {p["passage"] for p in key["panels"] if p["repeat_of"] is None}
    absent = missing_ratings(ratings, key)
    missing = sorted(
        set(absent["passages"])
        | {
            pid
            for pid in expected
            if pid not in per_passage
            or "gap" not in per_passage[pid]
            or per_passage[pid]["continue"].get(engine) is None
        }
    )
    complete = not missing and not absent["repeat_panels"]
    stats = gap_statistics(gaps)
    exact_mean = sum(exact_gaps, Fraction(0)) / len(exact_gaps) if exact_gaps else None
    n_cont = sum(1 for c in cont if c)
    repeats_by_condition: dict[str, list[dict]] = {}
    for d in drift:
        repeats_by_condition.setdefault(d["condition"], []).append(
            {k: v for k, v in d.items() if k != "condition"}
        )
    summary = {
        "kit_id": key["kit_id"],
        "passages_rated": len(per_passage),
        "complete": complete,
        "missing": missing,
        "missing_repeat_panels": absent["repeat_panels"],
        "missing_clips": absent["clips"],
        "outcome": outcome(exact_mean, n_cont, len(cont))
        if complete and exact_mean is not None and cont
        else None,
        # The outcome is decided on the exact mean of the typed scores (shown
        # here as the nearest float); the rounded means further down are for
        # reading and can sit on a threshold.
        "outcome_basis": {
            "mean_gap_exact": None if exact_mean is None else float(exact_mean),
            "engine_stops": len(cont) - n_cont,
            "passages": len(cont),
        },
        "outcome_rules": {
            "decided": "owner decision 2026-12-19, before any ratings or key",
            "clear_pass": f"mean gap >= {PASS_MIN_MEAN_GAP:g} and continue on every "
            "distinct passage",
            "clear_fail": f"mean gap < {FAIL_MEAN_GAP_BELOW:g} or at least "
            f"{FAIL_MIN_STOPS} stops on the engine",
            "inconclusive": "anything else",
        },
        "gap_statistics": {
            "per_passage": {
                pid: e["gap"] for pid, e in sorted(per_passage.items()) if "gap" in e
            },
            "n": stats["n"],
            "mean": _round(stats["mean"]),
            "sd": _round(stats["sd"]),
            "margin_95": _round(stats["margin"]),
            "interval_95": [_round(x) for x in stats["interval"]]
            if stats["interval"]
            else None,
            "method": "Student t, n-1 degrees of freedom, distinct passages only",
        },
        "engine_continuation": {
            "continue": n_cont,
            "n": len(cont),
            "rate": _round(n_cont / len(cont), 3) if cont else None,
            "lower_bound_95": _round(binomial_lower_bound(n_cont, len(cont)), 3)
            if cont
            else None,
            "method": "exact (Clopper-Pearson) one-sided 95% lower bound",
        },
        "repeat_check": {
            "by_condition": repeats_by_condition,
            "note": (
                "Two hidden repeat panels check for gross inconsistency only; "
                "they cannot measure this listener's spread."
            ),
        },
        "mean_score": {
            c: mean(e.get(c) for e in per_passage.values()) for c in key["conditions"]
        },
        "mean_gap": mean(gaps),
        "worst_gap": min(gaps) if gaps else None,
        "engine_continue": f"{sum(cont)}/{len(cont)}" if cont else None,
        "repeat_drift": [abs(d["repeat"] - d["first"]) for d in drift],
        "provisional_targets": {
            "gap_within_points": TARGET_GAP,
            # None: the round is incomplete, so the targets are undetermined
            "gap_met": mean(gaps) >= -TARGET_GAP if complete else None,
            "continue_rate": TARGET_CONTINUE,
            "continue_met": sum(cont) / len(cont) >= TARGET_CONTINUE
            if complete
            else None,
        },
        "note": (
            "One listener, one round: this describes this listener's ratings of "
            "these passages, not a general quality level."
        ),
    }
    return {
        "summary": summary,
        "passages": per_passage,
        "repeats": drift,
        "dimensions": {
            c: {d: mean(v) for d, v in ds.items()} for c, ds in dims.items()
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build")
    b.add_argument("manifest", type=Path)
    b.add_argument("--out", type=Path, required=True)
    b.add_argument("--key", type=Path, required=True)
    s = sub.add_parser("score")
    s.add_argument("ratings", type=Path)
    s.add_argument("--key", type=Path, required=True)
    s.add_argument("--json", type=Path)
    s.add_argument(
        "--allow-incomplete",
        action="store_true",
        help="summarize a ratings file with missing clips; no outcome is given and "
        "results are revealed, so use it only when the listener will not rate again",
    )
    args = parser.parse_args(argv)
    try:
        if args.command == "build":
            key = build(args.manifest, args.out, args.key)
            print(f"kit {key['kit_id']}: {len(key['panels'])} panels")
            print(f"open {args.out / 'index.html'}; do not open {args.key}")
            return 0
        result = score(
            json.loads(args.ratings.read_text(encoding="utf-8")),
            json.loads(args.key.read_text(encoding="utf-8")),
        )
    except (CheckError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    summary = result["summary"]
    # Refuse only when clips are unrated. A kit without a reference-engine
    # pair is never "complete" but has nothing left to rate. The message names
    # panel numbers and clip labels only, as the listener sees them: passage
    # ids and the word "repeat" would unblind a round that is not finished.
    if summary["missing_clips"] and not args.allow_incomplete:
        names = {"score": "score", "continue": "Continue or Stop"}
        clips = "; ".join(
            f"panel {c['panel']} clip {c['label']} "
            f"({' and '.join(names[f] for f in c['missing'])})"
            for c in summary["missing_clips"]
        )
        print(
            f"error: incomplete ratings: missing or unusable {clips}. "
            "Every clip needs a score from 0 to 100 and Continue or Stop. "
            "--allow-incomplete summarizes anyway, without an outcome, and "
            "reveals results: use it only when the listener will not rate again.",
            file=sys.stderr,
        )
        return 2
    print(json.dumps(summary, indent=1))
    if args.json:
        args.json.write_text(json.dumps(result, indent=1) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
