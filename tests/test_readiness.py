"""Readiness rechecks over a venue/firmware window, including counting policy edges."""
from service.domain import decisions, readiness
from service.errors import ServiceError
from tests.test_cycle import EvidenceCase


VENUE = "dawn-studio"
SHELF = "reading-room"
ACTOR = "lead-reader"
CHANNEL = "audience-help"
STEPS = decisions.PARTS["changing-language"]


class ReadinessCase(EvidenceCase):
    def setUp(self):
        super().setUp()
        self.seed()  # shelf, published edition and an audience profile

    def guide_rows(self, screen, locale="zh-cn", track="evening-guide", phase=(20, 45),
                   missing=(), control="remote", instruction=None):
        rows = []
        for step in STEPS:
            if step in missing:
                continue
            text = instruction or f"{screen}-{locale}-{step}"
            rows.append({
                "operation": "upsert",
                "scope": "published",
                "starts": 10,
                "until": 100,
                "document": f"{screen}-{locale}-{step}-{track}",
                "record": {
                    "heading": f"{screen} {step}",
                    "quotation": text,
                    "venue": VENUE,
                    "screen": screen,
                    "control": control,
                    "stage": "changing-language",
                    "locale": locale,
                    "phase": list(phase),
                    "step": step,
                    "instruction": text,
                    "track": track,
                },
            })
        return rows

    def stage_rows(self, rows, edition):
        with self.app.storage.connection() as conn:
            generation = conn.execute(
                "SELECT generation FROM live_shelf WHERE id=?", (SHELF,)).fetchone()[0]
        staged = self.call("stage-caption-guide-layouts", {
            "shelf": SHELF, "edition": edition, "expected_generation": generation, "rows": rows})
        self.assertEqual(staged["rejected"], [], staged)
        self.assertEqual(staged["accepted"], len(rows), staged)
        self.call("publish-caption-guide-layouts",
                  {"shelf": SHELF, "edition": edition, "expected_generation": generation})

    def seed_guides(self, rows, edition="readiness-edition"):
        # A single stage accepts at most 96 rows; split larger batches.
        for offset in range(0, len(rows), 90):
            self.stage_rows(rows[offset:offset + 90], f"{edition}-{offset // 90}")

    def review(self, screens, batch="batch-1", **changes):
        body = {
            "shelf": SHELF,
            "batch": batch,
            "actor": ACTOR,
            "channel": CHANNEL,
            "venue": VENUE,
            "control": "remote",
            "stage": "changing-language",
            "locale": "zh-cn",
            "languages": ["en"],
            "window": [20, 45],
            "screens": screens,
            "words": "字幕 语言",
        } | changes
        return self.call("run-caption-readiness-review", body)

    def by_screen(self, report):
        return {row["screen"]: row for row in report["screens"]}


class ReadinessReviewTests(ReadinessCase):
    def seed_mixed_venue(self):
        rows = []
        # Two fully ready preferred-locale screens.
        rows += self.guide_rows("screen-1")
        rows += self.guide_rows("screen-2")
        # Preferred locale missing confirm, but English has a complete guide.
        rows += self.guide_rows("screen-3", locale="zh-cn", missing=("confirm",))
        rows += self.guide_rows("screen-3", locale="en", track="english-guide")
        # No evidence at all for screen-4.
        # Two same-weight confirm instructions conflict in the preferred locale,
        # while English remains complete, so the screen is switchable only.
        rows += self.guide_rows("screen-5")
        rows += self.guide_rows("screen-5", locale="en", track="english-guide")
        conflicting = self.guide_rows("screen-5")[2]
        conflicting = conflicting | {"document": "screen-5-zh-cn-confirm-extra"}
        conflicting["record"] = conflicting["record"] | {"instruction": "用屏幕侧键确认。"}
        rows.append(conflicting)
        # A different track cannot patch the missing preferred-locale step.
        rows += self.guide_rows("screen-6", locale="zh-cn", missing=("confirm",))
        rows += self.guide_rows("screen-6", locale="zh-cn", track="other-track",
                                missing=("open", "select"))
        self.seed_guides(rows)

    def test_report_counts_only_complete_preferred_locale_screens(self):
        self.seed_mixed_venue()
        report = self.review([f"screen-{n}" for n in range(1, 7)])
        screens = self.by_screen(report)
        self.assertEqual(screens["screen-1"]["status"], "ready")
        self.assertEqual(screens["screen-2"]["status"], "ready")
        self.assertEqual(screens["screen-3"]["status"], "switchable")
        self.assertTrue(screens["screen-3"]["switchable"])
        self.assertEqual(screens["screen-3"]["switch_locale"], "en")
        self.assertEqual(screens["screen-3"]["missing"], ["confirm"])
        self.assertEqual(screens["screen-4"]["status"], "unavailable")
        self.assertEqual(screens["screen-4"]["missing"], list(STEPS))
        self.assertEqual(screens["screen-5"]["status"], "switchable")
        self.assertEqual(screens["screen-5"]["conflicts"], ["confirm"])
        self.assertEqual(screens["screen-5"]["switch_locale"], "en")
        self.assertEqual(screens["screen-6"]["status"], "incomplete")
        self.assertEqual(screens["screen-6"]["missing"], ["confirm"])
        self.assertFalse(screens["screen-6"]["switchable"])
        self.assertEqual(report["readable_screens"], 2)
        self.assertEqual(report["switchable_screens"], 2)
        self.assertEqual(report["screen_total"], 6)
        self.assertEqual(report["readable_ratio"], round(2 / 6, 4))
        self.assertEqual(report["readable_percent"], round(200 / 6, 2))

    def test_gap_and_conflict_steps_list_affected_screens(self):
        self.seed_mixed_venue()
        report = self.review([f"screen-{n}" for n in range(1, 7)])
        gaps = {row["step"]: row for row in report["gap_steps"]}
        self.assertEqual(gaps["confirm"]["screens"],
                         ["screen-3", "screen-4", "screen-6"])
        self.assertEqual(gaps["confirm"]["screen_count"], 3)
        conflicts = {row["step"]: row for row in report["conflict_steps"]}
        self.assertEqual(conflicts["confirm"]["screens"], ["screen-5"])

    def test_policy_block_names_the_chosen_policy_and_alternative_cost(self):
        self.seed_mixed_venue()
        report = self.review(["screen-1", "screen-3"])
        self.assertEqual(report["policy"]["counting"], "preferred_locale_only")
        self.assertEqual(report["policy"]["alternative"], "alternative_language_complete")
        self.assertIn("preferred_locale_only", report["policy"]["cost_note"])
        self.assertIn("alternative_language_complete", report["policy"]["cost_note"])
        # The switchable screen is reported separately, never folded into readable.
        self.assertEqual(report["readable_screens"], 1)
        self.assertEqual(report["switchable_screens"], 1)

    def test_rerun_same_batch_returns_stored_report_without_new_row(self):
        self.seed_mixed_venue()
        screens = ["screen-1", "screen-3"]
        first = self.review(screens, batch="held-batch")
        self.assertFalse(first["replayed"])
        with self.app.storage.connection() as conn:
            stored_before = conn.execute(
                "SELECT count(*) FROM readiness_reviews WHERE shelf=? AND batch=?",
                (SHELF, "held-batch")).fetchone()[0]
        second = self.review(screens, batch="held-batch")
        self.assertTrue(second["replayed"])
        self.assertEqual({key: second[key] for key in first if key != "replayed"},
                         {key: first[key] for key in first if key != "replayed"})
        with self.app.storage.connection() as conn:
            stored_after = conn.execute(
                "SELECT count(*) FROM readiness_reviews WHERE shelf=? AND batch=?",
                (SHELF, "held-batch")).fetchone()[0]
        self.assertEqual((stored_before, stored_after), (1, 1))

    def test_same_batch_with_different_input_conflicts_and_keeps_old_report(self):
        self.seed_mixed_venue()
        first = self.review(["screen-1"], batch="locked-batch")
        self.expect_error(
            "run-caption-readiness-review",
            {**self.review_body(["screen-2"]), "batch": "locked-batch"},
            409, "review_batch_conflict")
        retained = self.call("read-caption-readiness-review",
                             {"shelf": SHELF, "batch": "locked-batch"})
        self.assertEqual([row["screen"] for row in retained["screens"]], ["screen-1"])
        self.assertEqual(retained["readable_screens"], first["readable_screens"])
        self.assertNotIn("replayed", retained)

    def review_body(self, screens):
        return {
            "shelf": SHELF, "actor": ACTOR, "channel": CHANNEL, "venue": VENUE,
            "control": "remote", "stage": "changing-language", "locale": "zh-cn",
            "languages": ["en"], "window": [20, 45], "screens": screens,
            "words": "字幕 语言",
        }

    def test_boundary_firmware_gives_one_screen_one_result(self):
        rows = self.guide_rows("edge-screen", phase=(45, 60))
        self.seed_guides(rows, edition="edge-edition")
        inside = self.review(["edge-screen"], batch="inside", window=[45, 60])
        self.assertEqual(self.by_screen(inside)["edge-screen"]["status"], "ready")
        outside = self.review(["edge-screen"], batch="outside", window=[20, 45])
        self.assertEqual(self.by_screen(outside)["edge-screen"]["status"], "unavailable")
        # A screen never appears twice in one batch.
        self.assertEqual(len(outside["screens"]), 1)

    def test_complete_guide_is_counted_once_without_cross_source_patching(self):
        # Two tracks each carry part of the preferred-locale guide.
        rows = self.guide_rows("split-screen", track="track-a", missing=("confirm",))
        rows += self.guide_rows("split-screen", track="track-b", missing=("open", "select"))
        self.seed_guides(rows, edition="split-edition")
        report = self.review(["split-screen"], batch="split-batch")
        screen = self.by_screen(report)["split-screen"]
        self.assertEqual(screen["status"], "incomplete")
        self.assertEqual(screen["missing"], ["confirm"])
        self.assertEqual(report["readable_screens"], 0)

    def test_reader_without_channel_or_profile_is_rejected(self):
        self.seed_mixed_venue()
        body = self.review_body(["screen-1"]) | {"batch": "denied-batch", "actor": "stranger"}
        self.expect_error("run-caption-readiness-review", body, 403, "profile_unavailable")
        self.call("revoke-audience",
                  {"shelf": SHELF, "actor": ACTOR, "expected_epoch": 1})
        self.expect_error("run-caption-readiness-review",
                          self.review_body(["screen-1"]) | {"batch": "denied-batch-2"},
                          403, "profile_unavailable")

    def test_unknown_batch_and_unknown_shelf_are_reported(self):
        self.expect_error("read-caption-readiness-review",
                          {"shelf": SHELF, "batch": "never-run"}, 404, "review_unknown")
        self.expect_error("read-caption-readiness-review",
                          {"shelf": "no-shelf", "batch": "never-run"}, 404, "shelf_unknown")

    def test_validation_rejects_bad_windows_and_oversized_batches(self):
        for bad_window in ([20], [45, 20], [20, 20], [-1, 45]):
            with self.subTest(window=bad_window):
                with self.assertRaises(ServiceError) as caught:
                    self.review(["screen-1"], batch=f"bad-{len(str(bad_window))}", window=bad_window)
                self.assertEqual(caught.exception.status, 422)
        with self.assertRaises(ServiceError) as caught:
            self.review([f"screen-{n}" for n in range(49)], batch="too-many")
        self.assertEqual(caught.exception.status, 422)

    def test_locale_cannot_be_its_own_alternative(self):
        body = self.review_body(["screen-1"]) | {"batch": "same-locale",
                                                 "languages": ["zh-cn"]}
        self.expect_error("run-caption-readiness-review", body, 422, "invalid_action_input")

    def test_ratio_over_48_screens_matches_manual_screen_count(self):
        rows = []
        ready_names = [f"seat-{n:02d}" for n in range(26)]
        gap_names = [f"seat-{n:02d}" for n in range(26, 48)]
        for name in ready_names:
            rows += self.guide_rows(name)
        self.seed_guides(rows, edition="full-venue")
        report = self.review([*ready_names, *gap_names], batch="full-batch")
        self.assertEqual(report["screen_total"], 48)
        self.assertEqual(report["readable_screens"], 26)
        self.assertEqual(report["readable_ratio"], round(26 / 48, 4))
        self.assertEqual(report["readable_percent"], round(2600 / 48, 2))
        self.assertEqual(report["deadline_seconds"], readiness.DEADLINE_SECONDS)

    def test_report_runs_within_the_five_second_deadline(self):
        import time
        rows = []
        for n in range(12):
            rows += self.guide_rows(f"perf-{n:02d}")
        self.seed_guides(rows, edition="perf-edition")
        started = time.perf_counter()
        report = self.review([f"perf-{n:02d}" for n in range(12)], batch="perf-batch")
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, readiness.DEADLINE_SECONDS)
        self.assertEqual(report["readable_screens"], 12)

    def test_worst_case_48_screens_with_alternate_probes_stay_under_deadline(self):
        import time
        rows = []
        names = [f"probe-{n:02d}" for n in range(48)]
        for name in names:
            # Preferred locale always lacks confirm; English is complete, so every
            # screen probes the alternative path before being classified.
            rows += self.guide_rows(name, locale="zh-cn", missing=("confirm",))
            rows += self.guide_rows(name, locale="en", track="english-guide")
        self.seed_guides(rows, edition="probe-edition")
        body = self.review_body(names) | {"batch": "probe-batch"}
        started = time.perf_counter()
        report = self.call("run-caption-readiness-review", body)
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, readiness.DEADLINE_SECONDS)
        self.assertEqual(report["screen_total"], 48)
        self.assertEqual(report["readable_screens"], 0)
        self.assertEqual(report["switchable_screens"], 48)
