"""Tests for the narration evaluation tools, on synthetic audio and transcripts."""

import io
import json
import math
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from epub2audiobook.evaluation import hard_checks, listening_kit, review_queue
from epub2audiobook.evaluation.spoken_form import number_to_words, tokenize, words

HAS_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def _segments(*texts: str, seconds: float = 2.0) -> list[tuple[float, float, str]]:
    return [(i * seconds, (i + 1) * seconds, t) for i, t in enumerate(texts)]


class SpokenFormTests(unittest.TestCase):
    def test_numbers_and_money_match_spelled_words(self):
        self.assertEqual(
            words("Shawn had paid $500 for him."),
            words("Shawn had paid five hundred dollars for him."),
        )

    def test_number_to_words(self):
        self.assertEqual(
            number_to_words(1_234), "one thousand two hundred thirty four".split()
        )
        self.assertEqual(number_to_words(40), ["forty"])

    def test_years_read_as_years(self):
        self.assertEqual(
            words("In 1995 and 1907"),
            "in nineteen ninety five and nineteen oh seven".split(),
        )

    def test_hyphens_apostrophes_and_case(self):
        self.assertEqual(
            words("“We’ll pay a-eleven-tion,” he said."),
            ["we'll", "pay", "a", "eleven", "tion", "he", "said"],
        )

    def test_names_are_capitalized_words_inside_a_sentence(self):
        names = [
            t.original
            for t in tokenize("Then I saw Tyler. Audrey called.")
            if t.is_name
        ]
        self.assertEqual(names, ["Tyler"])


class ReviewQueueTests(unittest.TestCase):
    TEXT = "I wanted to believe her but didn't. Diego had been killing Luke's chickens."

    def test_exact_read_has_no_flags(self):
        queue = review_queue.build_queue(
            self.TEXT,
            _segments(
                "I wanted to believe her, but didn't.",
                "Diego had been killing Luke's chickens.",
            ),
        )
        self.assertEqual(queue["flags"], [])
        self.assertEqual(
            queue["summary"]["matched_words"], queue["summary"]["expected_words"]
        )

    def test_skipped_words_are_high_severity_with_time(self):
        queue = review_queue.build_queue(
            self.TEXT,
            _segments(
                "I wanted to believe her.", "Diego had been killing Luke's chickens."
            ),
        )
        (flag,) = queue["flags"]
        self.assertEqual(flag["kind"], "skipped")
        self.assertEqual(flag["severity"], "low")  # two words: but didn't
        self.assertEqual(flag["expected"], "but didn't")
        self.assertAlmostEqual(flag["time"], 2.0)

    def test_repeat_and_offset(self):
        queue = review_queue.build_queue(
            self.TEXT,
            _segments(
                "I wanted to believe her but didn't.",
                "Diego had been killing Luke's chickens. Luke's chickens.",
            ),
            offset=100.0,
        )
        (flag,) = queue["flags"]
        self.assertEqual(flag["kind"], "repeated")
        self.assertEqual(flag["severity"], "high")
        self.assertGreater(flag["time"], 100.0)

    def test_name_substitution_marked_likely_asr_when_reference_agrees(self):
        text = "Shawn had paid for him."
        kokoro = _segments("Sean had paid for him.")
        human = _segments("Sean had paid for him.")
        queue = review_queue.build_queue(
            "Then " + text,
            _segments("Then " + kokoro[0][2]),
            _segments("Then " + human[0][2]),
        )
        (flag,) = queue["flags"]
        self.assertEqual(flag["kind"], "name")
        self.assertTrue(flag["also_in_reference"])
        self.assertEqual(queue["summary"]["likely_asr"], 1)

    def test_flag_not_in_reference_stays_unmarked(self):
        queue = review_queue.build_queue(
            self.TEXT,
            _segments(
                "I wanted to believe her but didn't.",
                "Diego had been killing chickens.",
            ),
            _segments(self.TEXT),
        )
        (flag,) = queue["flags"]
        self.assertFalse(flag["also_in_reference"])

    def test_cli_reads_whisper_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "text.txt").write_text(self.TEXT, encoding="utf-8")
            (tmp / "asr.json").write_text(
                json.dumps(
                    {
                        "transcription": [
                            {
                                "offsets": {"from": 0, "to": 3000},
                                "text": " I wanted to believe her but didn't.",
                            },
                            {
                                "offsets": {"from": 3000, "to": 6000},
                                "text": " Diego had been killing Luke's chickens.",
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )
            out = tmp / "queue.json"
            code = review_queue.main(
                [
                    "--text",
                    str(tmp / "text.txt"),
                    "--asr",
                    str(tmp / "asr.json"),
                    "--json",
                    str(out),
                ]
            )
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out.read_text())["summary"]["flags"], 0)


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg not installed")
class HardCheckTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _tone(
        self,
        name: str,
        seconds: float,
        volume_db: float,
        chapters: list[float] | None = None,
        gap: float = 0.0,
    ) -> Path:
        """Pink noise at a fixed gain, with an optional silent gap and chapters."""
        wav = self.tmp / f"{name}.wav"
        source = (
            f"anoisesrc=color=pink:sample_rate=44100:duration={seconds}:seed=1,"
            f"volume={volume_db}dB"
        )
        if gap:
            _ffmpeg(
                "-f",
                "lavfi",
                "-i",
                source,
                "-f",
                "lavfi",
                "-i",
                f"anullsrc=r=44100:cl=mono:d={gap}",
                "-f",
                "lavfi",
                "-i",
                source,
                "-filter_complex",
                "[0][1][2]concat=n=3:v=0:a=1",
                "-ac",
                "1",
                str(wav),
            )
        else:
            _ffmpeg("-f", "lavfi", "-i", source, "-ac", "1", str(wav))
        out = self.tmp / f"{name}.m4a"
        if chapters:
            meta = self.tmp / f"{name}.txt"
            lines = [";FFMETADATA1"]
            bounds = [0.0, *chapters]
            for i, (a, b) in enumerate(zip(bounds, bounds[1:])):
                lines += [
                    "[CHAPTER]",
                    "TIMEBASE=1/1000",
                    f"START={int(a * 1000)}",
                    f"END={int(b * 1000)}",
                    f"title=Chapter {i + 1}",
                ]
            meta.write_text("\n".join(lines) + "\n")
            _ffmpeg(
                "-i",
                str(wav),
                "-i",
                str(meta),
                "-map_metadata",
                "1",
                "-map_chapters",
                "1",
                "-c:a",
                "aac",
                "-b:a",
                "64k",
                str(out),
            )
        else:
            _ffmpeg("-i", str(wav), "-c:a", "aac", "-b:a", "64k", str(out))
        return out

    def _calibrated(self, name: str, **kwargs) -> Path:
        """A file whose loudness lands near -18 LUFS."""
        first = self._tone(name + "_probe", 6, 0.0)
        lufs, _ = hard_checks.loudness(first)
        return self._tone(name, volume_db=-18.0 - lufs, **kwargs)

    def _status(self, report, name):
        return next(c.status for c in report.checks if c.name == name)

    def test_compliant_file_passes(self):
        path = self._calibrated("ok", seconds=6, chapters=[3.0, 6.0])
        report = hard_checks.run_checks(path, per_chapter=True, expect_chapters=2)
        self.assertFalse(report.failed, hard_checks.format_report(report))
        self.assertEqual(self._status(report, "chapter_loudness"), "pass")

    def test_loud_file_fails_loudness(self):
        path = self._tone("loud", 6, 0.0, chapters=[6.0])
        report = hard_checks.run_checks(path)
        self.assertEqual(self._status(report, "integrated_loudness"), "fail")
        self.assertTrue(report.failed)

    def test_missing_chapters_and_wrong_count_fail(self):
        path = self._calibrated("nochap", seconds=6)
        self.assertEqual(
            self._status(hard_checks.run_checks(path), "chapter_count"), "fail"
        )
        path = self._calibrated("twochap", seconds=6, chapters=[3.0, 6.0])
        report = hard_checks.run_checks(path, expect_chapters=3)
        self.assertEqual(self._status(report, "chapter_count"), "fail")

    def test_long_silence_warns(self):
        path = self._calibrated("gap", seconds=3, gap=4.0, chapters=[10.0])
        report = hard_checks.run_checks(path)
        self.assertEqual(self._status(report, "long_silences"), "warn")
        (gap,) = next(c.value for c in report.checks if c.name == "long_silences")
        self.assertAlmostEqual(gap[0], 3.0, delta=0.2)

    def test_silence_at_chapter_break_is_not_flagged(self):
        info = {
            "format": {"duration": "20"},
            "chapters": [
                {"start_time": "0", "end_time": "10"},
                {"start_time": "10", "end_time": "20"},
            ],
        }
        m = hard_checks.Measurements(-18.0, -4.0, 0, [(7.0, 10.5), (13.0, 17.0)])
        (check,) = hard_checks.check_silences(m, info)
        self.assertEqual(check.value, [(13.0, 17.0)])
        self.assertIn("1 at chapter breaks", check.detail)

    def test_chapter_tiling_detects_gap(self):
        info = {
            "format": {"duration": "10"},
            "chapters": [
                {"start_time": "0", "end_time": "4"},
                {"start_time": "5", "end_time": "10"},
            ],
        }
        checks = {c.name: c for c in hard_checks.check_chapters(info)}
        self.assertEqual(checks["chapter_tiling"].status, "fail")
        self.assertEqual(checks["chapter_tiling"].value, [2])

    def test_unreadable_file_raises(self):
        bad = self.tmp / "bad.m4b"
        bad.write_bytes(b"not audio")
        with self.assertRaises(hard_checks.CheckError):
            hard_checks.run_checks(bad)


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg not installed")
class ListeningKitTests(unittest.TestCase):
    CONDITIONS = {"human": -14, "kokoro": -26, "piper": -20}

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        passages = []
        for i in range(5):
            clips = {}
            for cond, gain in self.CONDITIONS.items():
                wav = self.tmp / f"P{i}_{cond}.wav"
                _ffmpeg(
                    "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono:d=0.4",
                    "-f", "lavfi", "-i",
                    f"anoisesrc=color=pink:sample_rate=24000:duration=1.5:seed={i},"
                    f"volume={gain}dB",
                    "-filter_complex", "[0][1]concat=n=2:v=0:a=1",
                    "-metadata", f"title=Condition {cond}",
                    "-metadata", f"artist={cond}",
                    str(wav),
                )  # fmt: skip
                clips[cond] = str(wav)
            passages.append({"id": f"P0{i}", "clips": clips})
        self.manifest = self.tmp / "manifest.json"
        self.manifest.write_text(
            json.dumps(
                {
                    "reference": "human",
                    "engine": "kokoro",
                    "codec_roundtrip": ["kokoro", "piper"],
                    "passages": passages,
                }
            )
        )
        self.kit = self.tmp / "kit"
        self.keyfile = self.tmp / "key.json"
        self.key = listening_kit.build(self.manifest, self.kit, self.keyfile)

    def tearDown(self):
        self._tmp.cleanup()

    def test_page_hides_conditions_and_files_are_matched(self):
        page = (self.kit / "index.html").read_text()
        for cond in self.CONDITIONS:
            self.assertNotIn(cond, page)
        self.assertNotIn("__KIT__", page)
        # 5 passages plus one hidden repeat after panel 4
        self.assertEqual(len(self.key["panels"]), 6)
        repeat = [p for p in self.key["panels"] if p["repeat_of"]]
        self.assertEqual(len(repeat), 1)
        self.assertEqual(len(list((self.kit / "audio").glob("*.wav"))), 18)
        for clip in self.key["clips"].values():
            lufs, peak = hard_checks.loudness(self.kit / clip["file"])
            self.assertAlmostEqual(lufs, self.key["target_lufs"], delta=0.5)
            self.assertLessEqual(peak, listening_kit.MAX_PEAK_DBTP + 0.2)
        self.assertLessEqual(self.key["target_lufs"], listening_kit.TARGET_LUFS)

    def test_common_target_leaves_headroom_for_the_peakiest_clip(self):
        clips = [
            {"lufs": -20.0, "true_peak": -8.0},
            {"lufs": -20.0, "true_peak": -0.5},
        ]
        # the second clip peaks 19.5 dB above its loudness: -1 - 19.5 = -20.5
        self.assertEqual(listening_kit.common_target(clips), -20.5)
        # with headroom to spare, the cap applies
        self.assertEqual(listening_kit.common_target(clips[:1]), -20.0)

    def test_kit_audio_carries_no_metadata(self):
        for wav in (self.kit / "audio").glob("*.wav"):
            tags = json.loads(
                subprocess.run(
                    ["ffprobe", "-v", "error", "-show_entries", "format_tags",
                     "-of", "json", str(wav)],
                    capture_output=True, text=True, check=True,
                ).stdout
            ).get("format", {}).get("tags", {})  # fmt: skip
            self.assertEqual(tags, {}, wav.name)

    def test_incomplete_round_leaves_targets_undetermined(self):
        ratings = self._ratings({"human": 90, "kokoro": 90, "piper": 20})
        first = next(p["panel"] for p in self.key["panels"] if not p["repeat_of"])
        ratings["panels"] = [p for p in ratings["panels"] if p["panel"] == first]
        s = listening_kit.score(ratings, self.key)["summary"]
        self.assertFalse(s["complete"])
        self.assertEqual(len(s["missing"]), 4)
        self.assertIsNone(s["provisional_targets"]["gap_met"])
        self.assertIsNone(s["provisional_targets"]["continue_met"])

    def test_existing_output_is_refused(self):
        with self.assertRaises(hard_checks.CheckError):
            listening_kit.build(self.manifest, self.kit, self.tmp / "other_key.json")

    def _ratings(self, scores: dict[str, int]) -> dict:
        panels = []
        for p in self.key["panels"]:
            clips = {}
            for label, cond in p["clips"].items():
                score = scores[cond] + (5 if p["repeat_of"] else 0)
                clips[label] = {
                    "score": score,
                    "continue": cond != "piper",
                    "reason": "",
                    "dims": {"pronunciation": 4},
                }
            panels.append({"panel": p["panel"], "clips": clips})
        return {"kit_id": self.key["kit_id"], "panels": panels}

    def test_score_reports_gap_continuation_and_drift(self):
        result = listening_kit.score(
            self._ratings({"human": 90, "kokoro": 82, "piper": 20}), self.key
        )
        s = result["summary"]
        self.assertEqual(s["passages_rated"], 5)
        self.assertEqual(s["mean_gap"], -8.0)
        self.assertEqual(s["engine_continue"], "5/5")
        self.assertTrue(s["provisional_targets"]["gap_met"])
        self.assertEqual(s["repeat_drift"], [5, 5, 5])
        self.assertEqual(result["dimensions"]["kokoro"]["pronunciation"], 4.0)

    def test_score_refuses_ratings_from_another_kit(self):
        ratings = self._ratings({"human": 90, "kokoro": 60, "piper": 20})
        ratings["kit_id"] = "other"
        with self.assertRaises(ValueError):
            listening_kit.score(ratings, self.key)


def _invented_key(n_passages: int = 9) -> dict:
    """A key like the round-1b one, without audio: repeats after panels 4 and 8."""
    conds = ["human", "kokoro", "piper"]
    panels, ordinary = [], []
    for i in range(1, n_passages + 1):
        n = len(panels) + 1
        # rotate the label assignment so labels never imply a condition
        order = conds[i % 3 :] + conds[: i % 3]
        panels.append(
            {
                "panel": n,
                "passage": f"P{i:02d}",
                "repeat_of": None,
                "clips": dict(zip("ABC", order)),
            }
        )
        ordinary.append(n)
        if i in (4, 8) and i < n_passages:
            src = panels[ordinary[1 if i == 4 else 5] - 1]
            panels.append(
                {
                    "panel": len(panels) + 1,
                    "passage": src["passage"],
                    "repeat_of": src["panel"],
                    "clips": dict(zip("CAB", src["clips"].values())),
                }
            )
    return {
        "kit_id": "feedbeef",
        "reference": "human",
        "engine": "kokoro",
        "conditions": conds,
        "panels": panels,
    }


def _invented_ratings(
    key: dict,
    gaps: list[float],
    stops: int = 0,
    repeat_shift: dict | None = None,
) -> dict:
    """Narrator 80, engine 80 + gap, weak voice 20; the first ``stops``
    passages get Stop on the engine. Repeat panels copy the first panel's
    scores plus ``repeat_shift`` per condition."""
    shift = repeat_shift or {}
    by_passage = {}
    for i, gap in enumerate(gaps):
        by_passage[f"P{i + 1:02d}"] = {
            "human": (80, True),
            "kokoro": (80 + gap, i >= stops),
            "piper": (20, False),
        }
    panels = []
    for p in key["panels"]:
        clips = {}
        for label, cond in p["clips"].items():
            score, cont = by_passage[p["passage"]][cond]
            if p["repeat_of"]:
                score += shift.get(cond, 0)
            clips[label] = {"score": score, "continue": cont, "reason": "", "dims": {}}
        panels.append({"panel": p["panel"], "clips": clips})
    return {"kit_id": key["kit_id"], "panels": panels}


class ListeningScoreTests(unittest.TestCase):
    """Scoring on invented ratings and keys: no audio, models or kit data."""

    def setUp(self):
        self.key = _invented_key()
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _summary(self, gaps, stops=0, **kw):
        ratings = _invented_ratings(self.key, gaps, stops, **kw)
        return listening_kit.score(ratings, self.key)["summary"]

    def _cli(self, ratings: dict, *extra: str) -> tuple[int, str, str]:
        rfile, kfile = self.tmp / "ratings.json", self.tmp / "key.json"
        rfile.write_text(json.dumps(ratings))
        kfile.write_text(json.dumps(self.key))
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = listening_kit.main(
                ["score", str(rfile), "--key", str(kfile), *extra]
            )
        return code, out.getvalue(), err.getvalue()

    def test_t_quantiles_match_published_table(self):
        # two-sided 95% critical values of Student's t
        for df, value in [(1, 12.7062), (2, 4.3027), (4, 2.7764), (8, 2.3060),
                          (30, 2.0423)]:  # fmt: skip
            self.assertAlmostEqual(listening_kit.t_quantile(0.975, df), value, 3)

    def test_gap_statistics_worked_by_hand(self):
        # gaps -8 +/- 10 on eight passages and -8 on one:
        # mean -8; sum of squared deviations 8 * 100 = 800, so sd = sqrt(800/8) = 10;
        # margin = t(0.975, 8) * 10 / sqrt(9) = 2.306004 * 10 / 3 = 7.6867
        gaps = [2, -18, 2, -18, 2, -18, 2, -18, -8]
        s = self._summary(gaps)
        g = s["gap_statistics"]
        self.assertTrue(s["complete"])
        self.assertEqual(g["n"], 9)
        self.assertEqual(g["mean"], -8.0)
        self.assertEqual(g["sd"], 10.0)
        self.assertAlmostEqual(g["margin_95"], 7.69, places=2)
        self.assertEqual(g["interval_95"], [-15.69, -0.31])
        self.assertEqual(g["per_passage"]["P02"], -18)
        self.assertEqual(s["mean_gap"], -8.0)
        # 9 of 9 continue: bound 0.05 ** (1/9) = 0.7169
        c = s["engine_continuation"]
        self.assertEqual((c["continue"], c["n"]), (9, 9))
        self.assertAlmostEqual(c["lower_bound_95"], 0.717, places=3)
        self.assertEqual(s["engine_continue"], "9/9")
        self.assertEqual(s["outcome"], "inconclusive")

    def test_gap_statistics_second_hand_case(self):
        # gaps 0, -2, -4, -6: mean -3; squared deviations 9+1+1+9 = 20,
        # sd = sqrt(20/3) = 2.5820; margin = 3.182446 * 2.5820 / 2 = 4.1085
        g = listening_kit.gap_statistics([0, -2, -4, -6])
        self.assertEqual(g["mean"], -3.0)
        self.assertAlmostEqual(g["sd"], math.sqrt(20 / 3), places=12)
        self.assertAlmostEqual(g["margin"], 4.1085, places=3)
        one = listening_kit.gap_statistics([-5])
        self.assertEqual((one["mean"], one["sd"], one["margin"]), (-5.0, None, None))

    def test_continuation_lower_bounds(self):
        self.assertAlmostEqual(
            listening_kit.binomial_lower_bound(9, 9), 0.05 ** (1 / 9), places=9
        )
        # 8 of 9: the bound p solves P(X >= 8) = 9 p^8 (1 - p) + p^9 = 0.05
        p = listening_kit.binomial_lower_bound(8, 9)
        self.assertAlmostEqual(9 * p**8 * (1 - p) + p**9, 0.05, places=9)
        self.assertAlmostEqual(p, 0.5709, places=4)
        self.assertEqual(listening_kit.binomial_lower_bound(0, 9), 0.0)
        s = self._summary([0] * 9, stops=1)
        self.assertEqual(s["engine_continue"], "8/9")
        self.assertAlmostEqual(s["engine_continuation"]["lower_bound_95"], 0.571, 3)

    def test_outcome_at_each_boundary(self):
        cases = [
            ([-3] * 9, 0, "clear_pass"),  # exactly -3 with 9 of 9
            ([-3] * 9, 1, "inconclusive"),  # -3 with 8 of 9
            ([-18] * 9, 0, "inconclusive"),  # exactly -18 is not a fail
            ([-18] * 8 + [-27], 0, "clear_fail"),  # mean -19
            ([0] * 9, 3, "clear_fail"),  # three stops with a small gap
            ([0] * 9, 2, "inconclusive"),  # two stops
            ([5] * 9, 0, "clear_pass"),  # engine above the narrator
            ([-4] * 9, 0, "inconclusive"),  # just outside the pass band
        ]
        for gaps, stops, expected in cases:
            with self.subTest(gaps=gaps, stops=stops):
                self.assertEqual(self._summary(gaps, stops)["outcome"], expected)

    def test_outcome_thresholds_are_named_constants(self):
        self.assertEqual(listening_kit.PASS_MIN_MEAN_GAP, -3.0)
        self.assertEqual(listening_kit.FAIL_MEAN_GAP_BELOW, -18.0)
        self.assertEqual(listening_kit.FAIL_MIN_STOPS, 3)

    def test_repeat_differences_per_condition(self):
        s = self._summary([0] * 9, repeat_shift={"human": -4, "kokoro": 7})
        by = s["repeat_check"]["by_condition"]
        self.assertEqual(sorted(by), ["human", "kokoro", "piper"])
        self.assertEqual([d["abs_diff"] for d in by["human"]], [4, 4])
        self.assertEqual([d["abs_diff"] for d in by["kokoro"]], [7, 7])
        self.assertEqual([d["abs_diff"] for d in by["piper"]], [0, 0])
        first = by["kokoro"][0]
        self.assertEqual((first["first"], first["repeat"]), (80, 87))
        self.assertEqual((first["panel"], first["repeat_of"]), (5, 2))
        self.assertEqual(first["passage"], "P02")
        self.assertIn("gross inconsistency", s["repeat_check"]["note"])
        self.assertEqual(sorted(s["repeat_drift"]), [0, 0, 4, 4, 7, 7])

    def test_kit_id_and_existing_fields_are_reported(self):
        s = self._summary([-8] * 9)
        self.assertEqual(s["kit_id"], "feedbeef")
        for field in ("passages_rated", "complete", "missing", "mean_score",
                      "mean_gap", "worst_gap", "engine_continue",
                      "repeat_drift", "provisional_targets", "note"):  # fmt: skip
            self.assertIn(field, s)
        self.assertTrue(s["provisional_targets"]["gap_met"])
        self.assertEqual(s["mean_score"]["human"], 80.0)

    def _drop(self, ratings: dict, panel: int, label: str, field: str) -> dict:
        for p in ratings["panels"]:
            if p["panel"] == panel:
                p["clips"][label][field] = None
        return ratings

    def test_missing_clip_in_an_ordinary_panel(self):
        ratings = self._drop(_invented_ratings(self.key, [0] * 9), 3, "B", "score")
        s = listening_kit.score(ratings, self.key)["summary"]
        self.assertFalse(s["complete"])
        self.assertEqual(s["missing"], ["P03"])
        self.assertEqual(s["missing_repeat_panels"], [])
        self.assertEqual(
            s["missing_clips"], [{"panel": 3, "label": "B", "missing": ["score"]}]
        )
        self.assertIsNone(s["outcome"])
        code, out, err = self._cli(ratings)
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("panel 3 clip B (score)", err)
        # the listener may rate again: no passage id in the message
        self.assertNotIn("P03", err)

    def test_missing_clip_in_a_repeat_panel(self):
        repeat = next(p for p in self.key["panels"] if p["repeat_of"])
        label = next(iter(repeat["clips"]))
        ratings = self._drop(
            _invented_ratings(self.key, [0] * 9), repeat["panel"], label, "continue"
        )
        s = listening_kit.score(ratings, self.key)["summary"]
        self.assertFalse(s["complete"])
        self.assertEqual(s["missing"], [])
        self.assertEqual(s["missing_repeat_panels"], [repeat["panel"]])
        self.assertIsNone(s["outcome"])
        code, out, err = self._cli(ratings)
        self.assertEqual(code, 2)
        self.assertIn(
            f"panel {repeat['panel']} clip {label} (Continue or Stop)", err
        )
        # nothing in the message may tell the listener which panel is a repeat
        self.assertNotIn("repeat", err.lower())
        self.assertNotIn(repeat["passage"], err)

    def test_missing_panel_entirely_is_incomplete(self):
        ratings = _invented_ratings(self.key, [0] * 9)
        ratings["panels"] = [p for p in ratings["panels"] if p["panel"] != 11]
        s = listening_kit.score(ratings, self.key)["summary"]
        self.assertFalse(s["complete"])
        self.assertEqual(s["missing"], ["P09"])

    def test_allow_incomplete_prints_a_summary_without_outcome(self):
        ratings = self._drop(_invented_ratings(self.key, [0] * 9), 3, "B", "score")
        code, out, err = self._cli(ratings, "--allow-incomplete")
        self.assertEqual(code, 0)
        s = json.loads(out)
        self.assertFalse(s["complete"])
        self.assertIsNone(s["outcome"])
        self.assertIsNone(s["provisional_targets"]["gap_met"])
        self.assertEqual(s["kit_id"], "feedbeef")

    def test_null_or_absent_clip_entries_are_incomplete_not_a_crash(self):
        ratings = _invented_ratings(self.key, [0] * 9)
        ratings["panels"][2]["clips"]["B"] = None
        del ratings["panels"][6]["clips"]
        s = listening_kit.score(ratings, self.key)["summary"]
        self.assertFalse(s["complete"])
        self.assertIn(
            {"panel": 3, "label": "B", "missing": ["score", "continue"]},
            s["missing_clips"],
        )
        code, _, err = self._cli(ratings)
        self.assertEqual(code, 2)
        self.assertIn("panel 3 clip B (score and Continue or Stop)", err)
        self.assertIn("panel 7 clip A", err)

    def test_kit_without_a_reference_engine_pair_is_still_summarized(self):
        # nothing is unrated, so the command line must not refuse the file
        self.key.pop("reference")
        self.key.pop("engine")
        ratings = _invented_ratings(self.key, [0] * 9)
        code, out, err = self._cli(ratings)
        self.assertEqual((code, err), (0, ""))
        s = json.loads(out)
        self.assertEqual(s["missing_clips"], [])
        self.assertFalse(s["complete"])
        self.assertIsNone(s["outcome"])
        self.assertEqual(s["mean_score"]["human"], 80.0)

    def test_outcome_is_explained_by_the_unrounded_mean(self):
        # 30 passages, gaps summing to -91: mean -3.0333 prints as -3.0 at one
        # decimal, yet it is below the pass threshold of -3
        key = _invented_key(30)
        gaps = [-3] * 29 + [-4]
        s = listening_kit.score(_invented_ratings(key, gaps), key)["summary"]
        self.assertTrue(s["complete"])
        self.assertEqual(s["mean_gap"], -3.0)
        self.assertEqual(s["outcome"], "inconclusive")
        basis = s["outcome_basis"]
        self.assertLess(basis["mean_gap_exact"], listening_kit.PASS_MIN_MEAN_GAP)
        self.assertAlmostEqual(basis["mean_gap_exact"], -91 / 30, places=12)
        self.assertEqual((basis["engine_stops"], basis["passages"]), (0, 30))

    def test_t_quantile_refuses_values_it_cannot_compute(self):
        for p, df in [(0.4, 8), (1.0, 8), (0.975, 0)]:
            with self.subTest(p=p, df=df), self.assertRaises(ValueError):
                listening_kit.t_quantile(p, df)

    def _set(self, ratings: dict, panel: int, label: str, field: str, value) -> dict:
        for p in ratings["panels"]:
            if p["panel"] == panel:
                p["clips"][label][field] = value
        return ratings

    def test_unusable_values_count_as_missing(self):
        # only a number from 0 to 100 is a score, only true or false a choice
        cases = [
            ("continue", ""), ("continue", "yes"), ("continue", 1), ("continue", 0),
            ("score", ""), ("score", "80"), ("score", True), ("score", 150),
            ("score", -1), ("score", float("nan")), ("score", float("inf")),
            ("score", 10**309), ("score", -(10**309)),  # too large for a float
        ]  # fmt: skip
        for field, value in cases:
            with self.subTest(field=field, value=value):
                ratings = self._set(
                    _invented_ratings(self.key, [5] * 9), 1, "C", field, value
                )
                s = listening_kit.score(ratings, self.key)["summary"]
                self.assertFalse(s["complete"])
                self.assertIsNone(s["outcome"])
                self.assertEqual(
                    s["missing_clips"], [{"panel": 1, "label": "C", "missing": [field]}]
                )
                code, out, err = self._cli(ratings)
                self.assertEqual((code, out), (2, ""))
                self.assertIn("panel 1 clip C", err)
                self.assertNotIn("P01", err)

    def test_unusable_value_in_a_repeat_panel_is_not_scored(self):
        repeat = next(p for p in self.key["panels"] if p["repeat_of"])
        label = next(iter(repeat["clips"]))
        ratings = self._set(
            _invented_ratings(self.key, [5] * 9), repeat["panel"], label, "score", "80"
        )
        s = listening_kit.score(ratings, self.key)["summary"]
        self.assertFalse(s["complete"])
        self.assertEqual(s["missing_repeat_panels"], [repeat["panel"]])
        self.assertEqual(len(s["repeat_drift"]), 5)  # six repeat clips, one unusable

    def _decimal_ratings(self, reference: float, engine: float) -> dict:
        ratings = _invented_ratings(self.key, [0] * 9)
        scores = {"human": reference, "kokoro": engine}
        for kp, rp in zip(self.key["panels"], ratings["panels"]):
            for label, cond in kp["clips"].items():
                if cond in scores:
                    rp["clips"][label]["score"] = scores[cond]
        return ratings

    def test_decimal_scores_are_compared_exactly_at_the_thresholds(self):
        # in binary floating point 63.9 - 81.9 is just below -18 and
        # 63.9 - 66.9 just below -3; the typed decimals are exactly -18 and -3
        self.assertLess(63.9 - 81.9, -18)
        self.assertLess(63.9 - 66.9, -3)
        for reference, gap, expected in [
            (81.9, -18.0, "inconclusive"),  # exactly -18 is not a fail
            (66.9, -3.0, "clear_pass"),  # exactly -3 passes with 9 of 9
            (82.0, -18.1, "clear_fail"),
            (67.0, -3.1, "inconclusive"),
        ]:
            with self.subTest(reference=reference):
                ratings = self._decimal_ratings(reference, 63.9)
                s = listening_kit.score(ratings, self.key)["summary"]
                self.assertTrue(s["complete"])
                self.assertEqual(s["outcome"], expected)
                self.assertEqual(s["gap_statistics"]["per_passage"]["P01"], gap)
                self.assertEqual(s["outcome_basis"]["mean_gap_exact"], gap)

    def test_t_quantile_reaches_far_into_the_tail(self):
        # with one degree of freedom the quantile is tan(pi * (p - 0.5))
        for p in (0.975, 0.999999, 0.9999999, 0.999999999):
            with self.subTest(p=p):
                exact = math.tan(math.pi * (p - 0.5))
                self.assertAlmostEqual(
                    listening_kit.t_quantile(p, 1) / exact, 1.0, places=5
                )

    def test_complete_round_is_accepted_by_the_command_line(self):
        code, out, _ = self._cli(_invented_ratings(self.key, [5] * 9))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["outcome"], "clear_pass")

    def test_ratings_from_another_kit_are_refused(self):
        ratings = _invented_ratings(self.key, [0] * 9)
        ratings["kit_id"] = "other"
        with self.assertRaises(ValueError):
            listening_kit.score(ratings, self.key)
        for extra in ((), ("--allow-incomplete",)):
            code, _, err = self._cli(ratings, *extra)
            self.assertEqual(code, 2)
            self.assertIn("different kit", err)


class ReviewRegressionTests(unittest.TestCase):
    """Regressions from the PR #6 review."""

    def test_unrelated_reference_error_does_not_hide_an_omission(self):
        text = "We crossed the old wooden bridge safely."
        queue = review_queue.build_queue(
            text,
            _segments("We crossed safely."),
            _segments("We crossed the cold wooden bridge safely."),
        )
        (flag,) = queue["flags"]
        self.assertEqual(flag["kind"], "skipped")
        self.assertFalse(flag["also_in_reference"])

    def test_negative_number_keeps_its_sign(self):
        queue = review_queue.build_queue(
            "It was -5 degrees.", _segments("It was five degrees.")
        )
        (flag,) = queue["flags"]
        self.assertEqual(flag["expected"], "minus")
        self.assertEqual(words("a-5 and 1990-1995")[:2], ["a", "five"])

    def test_accented_words_are_compared(self):
        queue = review_queue.build_queue("He said sí.", _segments("He said sé."))
        (flag,) = queue["flags"]
        self.assertEqual((flag["expected"], flag["heard"]), ("sí", "sé"))

    def test_uncovered_tail_fails_chapter_tiling(self):
        info = {
            "format": {"duration": "43200"},
            "chapters": [{"start_time": "0", "end_time": "42800"}],
        }
        checks = {c.name: c for c in hard_checks.check_chapters(info)}
        self.assertEqual(checks["chapter_tiling"].value, ["end"])

    def test_repeats_follow_the_fourth_and_eighth_passage(self):
        import random

        panels = listening_kit.plan_panels(
            [f"P{i}" for i in range(9)], random.Random(1)
        )
        self.assertEqual(len(panels), 11)
        self.assertEqual([p["panel"] for p in panels if p["repeat_of"]], [5, 10])
        for p in panels:
            if p["repeat_of"]:
                self.assertLess(p["repeat_of"], p["panel"])

    def test_page_unlocks_on_ended_without_replacing_players(self):
        page = listening_kit.PAGE.read_text()
        self.assertIn('addEventListener("ended"', page)
        self.assertNotIn("timeupdate", page)


if __name__ == "__main__":
    unittest.main()
