"""Unit tests for the ytlms pipeline (no network, no real credentials)."""
from __future__ import annotations

import re
import threading
import time
import unittest
from pathlib import Path

from ytlms import google
from ytlms.classify import (
    ACTION_RADIO,
    ACTION_SCROBBLE,
    ACTION_SKIP,
    resolve_borderline,
    score_event,
)
from ytlms.config import Config
from ytlms.extract import (
    DEFAULT_MODEL_SPEC,
    HybridExtractor,
    ModelExtractor,
    RuleExtractor,
    _prompt,
    get_extractor,
    resolve_model,
)
from ytlms.oembed import extract_video_id
from ytlms.parse import (
    CONFIDENCE_HIGH,
    CONFIDENCE_LOW,
    CONFIDENCE_MEDIUM,
    clean_title,
    parse_title,
)
from ytlms.pipeline import ScrobbleEvent, Service
from ytlms.store import Store


class FakeLastFM:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []
        self.now_playing: list[tuple[str, str, dict]] = []
        self.now_playing_cleared = 0

    def scrobble(self, artist: str, track: str, **kwargs) -> dict:
        self.calls.append((artist, track, kwargs))
        return {"scrobbles": 1}

    def update_now_playing(self, artist: str, track: str, **kwargs) -> dict:
        self.now_playing.append((artist, track, kwargs))
        return {"nowplaying": 1}

    def remove_now_playing(self) -> dict:
        self.now_playing_cleared += 1
        return {"ok": 1}


def make_service(**config_kwargs) -> tuple[Service, FakeLastFM, Store]:
    cfg = Config(**config_kwargs) if config_kwargs else Config()
    store = Store(":memory:")
    client = FakeLastFM()
    service = Service(cfg, store, client, enable_google=False)
    return service, client, store


# -- parsing ------------------------------------------------------------------


class ParseTest(unittest.TestCase):
    def test_split_with_channel_match_is_high(self) -> None:
        parsed = parse_title("Daft Punk - Get Lucky (Official Video)", "Daft Punk")
        self.assertEqual(parsed.artist, "Daft Punk")
        self.assertEqual(parsed.track, "Get Lucky")
        self.assertEqual(parsed.confidence, CONFIDENCE_HIGH)

    def test_split_without_channel_is_medium(self) -> None:
        parsed = parse_title("Artist Name - Song Title")
        self.assertEqual(parsed.artist, "Artist Name")
        self.assertEqual(parsed.track, "Song Title")
        self.assertEqual(parsed.confidence, CONFIDENCE_MEDIUM)

    def test_en_dash_split(self) -> None:
        parsed = parse_title("Artist – Title")
        self.assertEqual((parsed.artist, parsed.track), ("Artist", "Title"))
        self.assertEqual(parsed.confidence, CONFIDENCE_MEDIUM)

    def test_channel_fallback(self) -> None:
        parsed = parse_title("Midnight City", "M83")
        self.assertEqual(parsed.artist, "M83")
        self.assertEqual(parsed.track, "Midnight City")
        self.assertEqual(parsed.confidence, CONFIDENCE_MEDIUM)

    def test_title_only_is_low_and_artistless(self) -> None:
        parsed = parse_title("Some Random Words")
        self.assertEqual(parsed.confidence, CONFIDENCE_LOW)
        self.assertEqual(parsed.artist, "")

    def test_clean_strips_official_video_tag(self) -> None:
        self.assertEqual(clean_title("Song Title (Official Music Video)"), "Song Title")

    def test_clean_strips_pipe_suffix(self) -> None:
        self.assertEqual(clean_title("Song Title | Official Audio"), "Song Title")

    def test_clean_strips_compound_tags(self) -> None:
        self.assertEqual(
            clean_title("Never Gonna Give You Up (Official Video) (4K Remaster)"),
            "Never Gonna Give You Up",
        )
        self.assertEqual(clean_title("Song (HD)"), "Song")

    def test_clean_strips_lyric_video_tag(self) -> None:
        self.assertEqual(
            clean_title("Belle, Belle! (Official Lyric Video)"), "Belle, Belle!"
        )
        self.assertEqual(clean_title("Song (Lyrics)"), "Song")

    def test_clean_strips_official_family_tags(self) -> None:
        # The Official-* family is a production tag, not part of the name.
        self.assertEqual(
            clean_title("BARELY, BARELY (Official Visualizer)"), "BARELY, BARELY"
        )
        self.assertEqual(clean_title("Song (Official Live)"), "Song")
        self.assertEqual(clean_title("Song (official hd)"), "Song")
        self.assertEqual(clean_title("Song [Official Video]"), "Song")
        self.assertEqual(clean_title("Song (Official 4K Remastered)"), "Song")
        self.assertEqual(clean_title("Song (Official)"), "Song")

    def test_clean_keeps_version_qualifiers(self) -> None:
        # These are part of the track's identity on Last.fm -- keep them.
        self.assertEqual(clean_title("ECLESIA [Explicit]"), "ECLESIA [Explicit]")
        self.assertEqual(
            clean_title("1+1 (Acoustic Performance)"), "1+1 (Acoustic Performance)"
        )
        self.assertEqual(
            clean_title("Folded (90's R&B Remix)"), "Folded (90's R&B Remix)"
        )


# -- extraction (rules / model / hybrid) ---------------------------------------


class ResolveModelTest(unittest.TestCase):
    def test_owner_repo_defaults_to_q4_k_m(self) -> None:
        repo, filename = resolve_model("unsloth/Qwen3-0.6B-GGUF")
        self.assertEqual(repo, "unsloth/Qwen3-0.6B-GGUF")
        self.assertEqual(filename, "Qwen3-0.6B-Q4_K_M.gguf")

    def test_quant_override(self) -> None:
        repo, filename = resolve_model("unsloth/Qwen3-0.6B-GGUF:Q8_0")
        self.assertEqual(repo, "unsloth/Qwen3-0.6B-GGUF")
        self.assertEqual(filename, "Qwen3-0.6B-Q8_0.gguf")

    def test_local_path(self) -> None:
        repo, filename = resolve_model("/local/models/x.gguf")
        self.assertEqual(repo, "")
        self.assertEqual(filename, "/local/models/x.gguf")

    def test_nonsense_spec_rejected(self) -> None:
        with self.assertRaises(ValueError):
            resolve_model("nonsense")

    def test_default_spec_is_qwen3(self) -> None:
        self.assertEqual(
            resolve_model(""), resolve_model(DEFAULT_MODEL_SPEC)
        )
        self.assertIn("Qwen3-0.6B", DEFAULT_MODEL_SPEC)
        self.assertIn("Q4_K_M", DEFAULT_MODEL_SPEC)


class ModelExtractorTest(unittest.TestCase):
    def test_prompt_renders_title_and_channel(self) -> None:
        # Regression: the template is full of literal JSON braces, which
        # str.format() mis-parses; token replacement must not choke on it.
        prompt = _prompt("Folded - Kehlani (90's R&B Remix)", "Ho11is")
        self.assertIn("Folded - Kehlani (90's R&B Remix)", prompt)
        self.assertIn("Ho11is", prompt)
        self.assertNotIn("__TITLE__", prompt)
        self.assertNotIn("__CHANNEL__", prompt)

    def test_valid_json_gives_medium(self) -> None:
        def engine(prompt: str) -> str:
            return '{"artist":"Kehlani","track":"Folded (90\'s R&B Remix)"}'

        ext = ModelExtractor(model_spec="x/y:Q4_K_M", engine=engine)
        parsed = ext.extract("Folded - Kehlani (90's R&B Remix)", "Ho11is")
        self.assertEqual(parsed.artist, "Kehlani")
        self.assertEqual(parsed.track, "Folded (90's R&B Remix)")
        self.assertEqual(parsed.confidence, CONFIDENCE_MEDIUM)
        self.assertIn("model", parsed.method)

    def test_empty_artist_gives_low(self) -> None:
        def engine(prompt: str) -> str:
            return '{"artist":"","track":"my vlog about my cat"}'

        ext = ModelExtractor(model_spec="x/y:Q4_K_M", engine=engine)
        parsed = ext.extract("my vlog about my cat", "some channel")
        self.assertEqual(parsed.confidence, CONFIDENCE_LOW)
        self.assertEqual(parsed.artist, "")

    def test_model_leftover_official_tag_is_stripped(self) -> None:
        # Regression: the model sometimes keeps a production tag in the
        # track; the deterministic stripper must remove it afterwards.
        def engine(prompt: str) -> str:
            return '{"artist":"Naïka","track":"BARELY, BARELY (Official Visualizer)"}'

        ext = ModelExtractor(model_spec="x/y:Q4_K_M", engine=engine)
        parsed = ext.extract(
            "Naïka - BARELY, BARELY (Official Visualizer)", "Naïka"
        )
        self.assertEqual(parsed.track, "BARELY, BARELY")

    def test_model_keeps_version_qualifier(self) -> None:
        def engine(prompt: str) -> str:
            return '{"artist":"Kehlani","track":"Folded (90\'s R&B Remix)"}'

        ext = ModelExtractor(model_spec="x/y:Q4_K_M", engine=engine)
        parsed = ext.extract("Folded - Kehlani (90's R&B Remix)", "Ho11is")
        self.assertEqual(parsed.track, "Folded (90's R&B Remix)")

    def test_bad_json_degrades_to_low_with_error(self) -> None:
        def engine(prompt: str) -> str:
            return "not json at all"

        ext = ModelExtractor(model_spec="x/y:Q4_K_M", engine=engine)
        parsed = ext.extract("Artist - Song", "")
        self.assertEqual(parsed.confidence, CONFIDENCE_LOW)
        self.assertIn("model-error", parsed.method)

    def test_missing_track_falls_back_to_title(self) -> None:
        def engine(prompt: str) -> str:
            return '{"artist":"Someone","track":""}'

        ext = ModelExtractor(model_spec="x/y:Q4_K_M", engine=engine)
        parsed = ext.extract("Someone's Song", "")
        self.assertEqual(parsed.artist, "Someone")
        self.assertEqual(parsed.track, "Someone's Song")


    def test_concurrent_extractions_are_serialized(self) -> None:
        # Regression: the intake server handles each beat on its own thread,
        # and a shared llama.cpp context is NOT thread-safe -- concurrent
        # sampling can abort the whole server process (observed:
        # GGML_ASSERT(logits != nullptr) in llama_sampler_sample). Inference
        # must be serialized per model instance.
        active = 0
        peak = 0
        counter = threading.Lock()

        def engine(prompt: str) -> str:
            nonlocal active, peak
            with counter:
                active += 1
                peak = max(peak, active)
            time.sleep(0.02)  # widen the race window
            with counter:
                active -= 1
            return '{"artist":"A","track":"T"}'

        ext = ModelExtractor(engine=engine)
        results: list = []
        results_lock = threading.Lock()

        def worker() -> None:
            parsed = ext.extract("x - y", "chan")
            with results_lock:
                results.append(parsed)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(peak, 1, "two inferences ran concurrently")
        self.assertEqual(len(results), 8)


class HybridExtractorTest(unittest.TestCase):
    def _boom(self, prompt: str) -> str:
        raise AssertionError("model must not be called for this case")

    def test_high_confidence_rules_never_calls_model(self) -> None:
        ext = HybridExtractor(engine=self._boom)  # explodes if invoked
        parsed = ext.extract("Daft Punk - Get Lucky", "Daft Punk")
        self.assertEqual(parsed.artist, "Daft Punk")
        self.assertEqual(parsed.track, "Get Lucky")
        self.assertEqual(parsed.confidence, CONFIDENCE_HIGH)

    def test_medium_rules_model_adjudicates(self) -> None:
        # Rules split this as artist="Folded" (track-first title); the model
        # knows the real artist is Kehlani.
        def engine(prompt: str) -> str:
            return '{"artist":"Kehlani","track":"Folded (90\'s R&B Remix)"}'

        ext = HybridExtractor(engine=engine)
        parsed = ext.extract("Folded - Kehlani (90's R&B Remix)", "Ho11is")
        self.assertEqual(parsed.artist, "Kehlani")
        self.assertEqual(parsed.track, "Folded (90's R&B Remix)")

    def test_model_unavailable_rules_stand(self) -> None:
        def engine(prompt: str) -> str:
            raise RuntimeError("model exploded")

        ext = HybridExtractor(engine=engine)
        parsed = ext.extract("Artist Name - Song Title", "")
        self.assertEqual(parsed.artist, "Artist Name")
        self.assertEqual(parsed.track, "Song Title")
        self.assertEqual(parsed.confidence, CONFIDENCE_MEDIUM)

    def test_model_low_confidence_rules_stand(self) -> None:
        def engine(prompt: str) -> str:
            return '{"artist":"","track":"Song Title"}'

        ext = HybridExtractor(engine=engine)
        parsed = ext.extract("Artist Name - Song Title", "")
        self.assertEqual(parsed.artist, "Artist Name")
        self.assertEqual(parsed.track, "Song Title")


class GetExtractorTest(unittest.TestCase):
    def test_factory_selects_backends(self) -> None:
        cfg = Config()
        self.assertIsInstance(get_extractor(cfg, "rules"), RuleExtractor)
        self.assertIsInstance(get_extractor(cfg, "model"), ModelExtractor)
        self.assertIsInstance(get_extractor(cfg, "hybrid"), HybridExtractor)
        with self.assertRaises(ValueError):
            get_extractor(cfg, "vibes")

    def test_defaults_from_config(self) -> None:
        cfg = Config()
        ext = get_extractor(cfg, "model")
        self.assertEqual(ext.model_spec, "unsloth/Qwen3-0.6B-GGUF:Q4_K_M")
        self.assertEqual(ext.max_tokens, 64)


# -- classification -----------------------------------------------------------


class ClassifyTest(unittest.TestCase):
    def test_ytm_source_with_duration_scrobbles(self) -> None:
        verdict = score_event(
            title="Artist - Song", source="ytm", duration_sec=200
        )
        self.assertEqual(verdict.action, ACTION_SCROBBLE)

    def test_reaction_video_skips(self) -> None:
        verdict = score_event(
            title="My Reaction to This Album", source="youtube", duration_sec=600
        )
        self.assertEqual(verdict.action, ACTION_SKIP)

    def test_long_form_is_a_single_track_by_default(self) -> None:
        # A long YouTube video is ONE track by default: no radio slicing.
        verdict = score_event(
            title="Best 2010s Hits", source="ytm", duration_sec=7200
        )
        self.assertEqual(verdict.action, ACTION_SCROBBLE)

    def test_long_form_is_radio_when_policy_opts_in(self) -> None:
        verdict = score_event(
            title="Best 2010s Hits", source="ytm", duration_sec=7200,
            radio_slice_long_form=True,
        )
        self.assertEqual(verdict.action, ACTION_RADIO)

    def test_very_short_clip_skips(self) -> None:
        verdict = score_event(title="Clip", source="youtube", duration_sec=10)
        self.assertEqual(verdict.action, ACTION_SKIP)

    def test_whitelist_beats_nonmusic_markers(self) -> None:
        verdict = score_event(
            title="reaction vlog", is_whitelisted=True, duration_sec=200
        )
        self.assertEqual(verdict.action, ACTION_SCROBBLE)

    def test_borderline_follows_policy_default(self) -> None:
        verdict = score_event(title="Song (Official Audio)", source="manual")
        self.assertIn("borderline", verdict.reason)
        self.assertEqual(
            resolve_borderline(verdict, "scrobble"), ACTION_SCROBBLE
        )
        self.assertEqual(resolve_borderline(verdict, "skip"), ACTION_SKIP)


# -- youtube duration / url helpers --------------------------------------------


class HelpersTest(unittest.TestCase):
    def test_iso8601_durations(self) -> None:
        self.assertEqual(google.parse_iso8601_duration("PT4M3S"), 243)
        self.assertEqual(google.parse_iso8601_duration("PT1H2M30S"), 3750)
        self.assertEqual(google.parse_iso8601_duration("P1DT2H"), 93600)
        self.assertEqual(google.parse_iso8601_duration(""), 0)

    def test_video_id_extraction(self) -> None:
        cases = {
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ": "dQw4w9WgXcQ",
            "https://youtu.be/dQw4w9WgXcQ?t=10": "dQw4w9WgXcQ",
            "https://music.youtube.com/watch?v=dQw4w9WgXcQ": "dQw4w9WgXcQ",
            "dQw4w9WgXcQ": "dQw4w9WgXcQ",
            "https://www.youtube.com/shorts/abcdefgh123": "abcdefgh123",
            "not a url with spaces": None,
            "https://example.com/watch?v=abcdefgh123": None,
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(extract_video_id(raw), expected)


# -- store --------------------------------------------------------------------


class StoreTest(unittest.TestCase):
    NOW = 1_000_000.0

    def test_radio_slicing(self) -> None:
        store = Store(":memory:")
        due, start, dur = store.radio_due("vid", 300, self.NOW)
        self.assertTrue(due)
        self.assertEqual(start, self.NOW)

        due, _, _ = store.radio_due("vid", 300, self.NOW + 30)
        self.assertFalse(due)

        due, start, dur = store.radio_due("vid", 300, self.NOW + 300)
        self.assertTrue(due)
        self.assertEqual(start, self.NOW)
        self.assertEqual(dur, 300)

    def test_dedupe_window(self) -> None:
        store = Store(":memory:")
        store.record_scrobble("Artist", "Track", ts=self.NOW)
        self.assertTrue(store.recent_scrobble("Artist", "Track", 90, self.NOW + 50))
        self.assertFalse(store.recent_scrobble("Artist", "Track", 90, self.NOW + 100))

    def test_thread_safe_access(self) -> None:
        # The intake server uses one thread per request; the store must work
        # from any thread (this used to raise sqlite3.ProgrammingError).
        import threading

        store = Store(":memory:")
        errors: list[BaseException] = []

        def worker(n: int) -> None:
            try:
                store.record_scrobble("A", f"T{n}", ts=self.NOW + n)
                store.recent_scrobble("A", f"T{n}", 90, self.NOW + n)
                store.radio_due(f"mix{n}", 300, self.NOW + n)
                store.put_video_meta(
                    {"video_id": f"v{n}", "title": "t", "channel": "c"}, now=self.NOW
                )
                store.get_video_meta(f"v{n}", 3600, self.NOW)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])

    def test_find_video_exact_and_tolerant(self) -> None:
        store = Store(":memory:")
        store.record_scrobble(
            "Folded", "Kehlani (90's R&B Remix)",
            ts=self.NOW, video_id="bKmpSL0i-Oo",
        )
        store.record_scrobble(
            "Kehlani", "Folded (90's R&B Remix)",
            ts=self.NOW + 5, video_id="OTHER123456",
        )
        # exact match wins
        rows = store.find_video("Folded", "Kehlani (90's R&B Remix)")
        self.assertEqual(rows[0]["video_id"], "bKmpSL0i-Oo")
        # tolerant: case / whitespace differences
        rows = store.find_video("folded ", "kehLANI (90'S R&B remix)")
        self.assertTrue(rows)
        # tolerant: one side matched exactly, the other is a substring
        rows = store.find_video("Kehlani", "Folded")
        self.assertTrue(any(r["video_id"] == "OTHER123456" for r in rows))
        # unknown track → empty
        self.assertEqual(store.find_video("Nobody", "Nowhere"), [])

    def test_meta_cache_ttl(self) -> None:
        store = Store(":memory:")
        meta = {
            "video_id": "vid",
            "title": "T",
            "channel": "C",
            "duration_sec": 123,
            "category_id": "10",
        }
        store.put_video_meta(meta, now=self.NOW)
        self.assertIsNotNone(store.get_video_meta("vid", 3600, self.NOW + 10))
        self.assertIsNone(store.get_video_meta("vid", 1, self.NOW + 10))


# -- end-to-end pipeline -------------------------------------------------------


class PipelineTest(unittest.TestCase):
    NOW = 2_000_000.0

    def test_scrobble_path(self) -> None:
        service, client, _ = make_service()
        event = ScrobbleEvent(
            title="Daft Punk - Get Lucky",
            channel="Daft Punk",
            source="ytm",
            duration_sec=243,
        )
        result = service.handle_event(event, now=self.NOW)
        self.assertEqual(result.action, "scrobbled")
        self.assertEqual(result.artist, "Daft Punk")
        self.assertEqual(result.track, "Get Lucky")
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(client.calls[0][2]["timestamp"], int(self.NOW))

    def test_duplicate_within_window_skips(self) -> None:
        service, client, _ = make_service()
        event = ScrobbleEvent(
            title="A - B", channel="A", source="ytm", duration_sec=200
        )
        first = service.handle_event(event, now=self.NOW)
        second = service.handle_event(event, now=self.NOW + 20)
        self.assertEqual(first.action, "scrobbled")
        self.assertEqual(second.action, "skipped")
        self.assertIn("duplicate", second.reason)
        self.assertEqual(len(client.calls), 1)

    def test_low_confidence_parse_skips_by_default(self) -> None:
        service, client, _ = make_service()
        event = ScrobbleEvent(title="some random words", source="youtube")
        result = service.handle_event(event, now=self.NOW)
        self.assertEqual(result.action, "skipped")
        self.assertTrue(
            "low-confidence" in result.reason or "no artist resolvable" in result.reason
        )
        self.assertEqual(client.calls, [])

    def test_low_confidence_allowed_when_configured(self) -> None:
        service, client, _ = make_service(require_confident_parse=False)
        event = ScrobbleEvent(
            title="some random words", channel="Someone", source="ytm",
            duration_sec=200,
        )
        result = service.handle_event(event, now=self.NOW)
        self.assertEqual(result.action, "scrobbled")
        self.assertEqual(result.artist, "Someone")

    def test_blacklisted_channel_skips(self) -> None:
        service, client, _ = make_service(
            blacklist_channels=frozenset({"badchannel"}),
        )
        event = ScrobbleEvent(
            title="Bad Channel - Song", channel="Bad Channel",
            source="ytm", duration_sec=200,
        )
        result = service.handle_event(event, now=self.NOW)
        self.assertEqual(result.action, "skipped")
        self.assertIn("blacklisted channel", result.reason)
        self.assertEqual(client.calls, [])

    def test_blacklisted_title_regex(self) -> None:
        service, client, _ = make_service(
            blacklist_title_patterns=(re.compile(r"reaction", re.I),),
        )
        event = ScrobbleEvent(
            title="A - B (reaction)", channel="A", source="ytm", duration_sec=200
        )
        result = service.handle_event(event, now=self.NOW)
        self.assertEqual(result.action, "skipped")
        self.assertIn("blacklisted title", result.reason)

    def test_long_form_video_scrobbles_once_by_default(self) -> None:
        # Regression: a long mix must not flood the library. One video is
        # one track — a single scrobble under the default policy.
        service, client, _ = make_service()
        event = ScrobbleEvent(
            title="Best 2010s Hits Mix", channel="Mixes", source="ytm",
            duration_sec=7200,  # no video_id: fully hermetic, no enrichment
        )
        r1 = service.handle_event(event, now=self.NOW)
        self.assertEqual(r1.action, "scrobbled")
        # A repeat beat within the dedupe window is rejected…
        r2 = service.handle_event(event, now=self.NOW + 30)
        self.assertEqual(r2.action, "skipped")
        self.assertIn("duplicate", r2.reason)
        # …and exactly one scrobble reached Last.fm.
        self.assertEqual(len(client.calls), 1)

    def test_radio_flow_slices_over_time(self) -> None:
        # Opt-in radio semantics: only when the policy says so.
        service, client, _ = make_service(radio_slice_long_form=True)
        event = ScrobbleEvent(
            title="Best 2010s Hits Mix", channel="Mixes", source="ytm",
            duration_sec=7200,  # no video_id: fully hermetic, no enrichment
        )
        r1 = service.handle_event(event, now=self.NOW)
        r2 = service.handle_event(event, now=self.NOW + 60)
        r3 = service.handle_event(event, now=self.NOW + 360)
        self.assertEqual(r1.action, "radio-scrobble")
        self.assertEqual(r2.action, "pending-radio")
        self.assertEqual(r3.action, "radio-scrobble")
        self.assertEqual(len(client.calls), 2)
        self.assertEqual(
            client.calls[1][2]["streamid"], "track:Mixes|Best 2010s Hits Mix"
        )
        self.assertEqual(client.calls[1][2]["timestamp"], int(self.NOW))

    def test_concurrent_beats_single_scrobble(self) -> None:
        # Regression: ThreadingHTTPServer handles each beat in its own thread.
        # With a slow Last.fm call between check and insert, concurrent beats
        # used to all pass the dedupe check and scrobble N times.
        import ytlms.pipeline as pipeline_mod  # noqa: F401 - clarity

        service, client, _ = make_service()
        orig = client.scrobble

        def slow(*args, **kwargs):
            time.sleep(0.05)
            return orig(*args, **kwargs)

        client.scrobble = slow
        try:
            results: list[str] = []
            lock = threading.Lock()

            def worker() -> None:
                r = service.handle_event(
                    ScrobbleEvent(
                        title="A - B", channel="A", source="ytm",
                        duration_sec=200,
                    ),
                    now=self.NOW,
                )
                with lock:
                    results.append(r.action)

            threads = [threading.Thread(target=worker) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self.assertEqual(results.count("scrobbled"), 1)
            self.assertEqual(results.count("skipped"), 7)
            self.assertEqual(len(client.calls), 1)
        finally:
            client.scrobble = orig

    def test_dry_run_makes_no_calls(self) -> None:
        service, client, _ = make_service()
        event = ScrobbleEvent(
            title="A - B", channel="A", source="ytm", duration_sec=200
        )
        result = service.handle_event(event, dry_run=True, now=self.NOW)
        self.assertEqual(result.action, "would-scrobble")
        self.assertEqual(client.calls, [])

    def test_google_enrichment_and_cache(self) -> None:
        service, client, store = make_service()
        service.enable_google = True
        calls: list[str] = []
        real = google.fetch_video_meta

        def fake(video_id: str, credentials_json: str | None = None) -> dict:
            calls.append(video_id)
            return {
                "video_id": video_id,
                "title": "Artist - Track",
                "channel": "Artist",
                "duration_sec": 200,
                "category_id": "10",
                "category": "Music",
            }

        google.fetch_video_meta = fake
        try:
            event = ScrobbleEvent(video_id="vid1", source="ytm")
            result = service.handle_event(event, now=self.NOW)
            self.assertEqual(result.action, "scrobbled")
            self.assertEqual(result.artist, "Artist")
            self.assertEqual(result.meta["meta_source"], "google")
            # second event for the same video must come from cache
            service.handle_event(ScrobbleEvent(video_id="vid1", source="ytm"),
                                now=self.NOW + 100)
            self.assertEqual(calls, ["vid1"])
            self.assertIsNotNone(store.get_video_meta("vid1", 3600, self.NOW + 5))
        finally:
            google.fetch_video_meta = real

    def test_config_file_loading(self) -> None:
        import tempfile
        import tomllib

        with tempfile.NamedTemporaryFile(
            "w", suffix=".toml", delete=False
        ) as fh:
            fh.write(
                """
[policy]
default = "skip"
require_confident_parse = false
[blacklist]
channels = ["Bad Channel"]
title_regex = ["^.*vlog.*"]
[whitelist]
channels = ["Good Channel"]
"""
            )
            path = fh.name
        try:
            cfg = Config.load(path)
            self.assertEqual(cfg.default, "skip")
            self.assertFalse(cfg.require_confident_parse)
            self.assertTrue(cfg.is_blacklisted_channel("bad channel "))
            self.assertTrue(cfg.title_is_blacklisted("my vlog about life"))
            self.assertTrue(cfg.is_whitelisted_channel("Good Channel"))
            self.assertFalse(cfg.is_whitelisted_channel("Other"))
        finally:
            Path(path).unlink(missing_ok=True)


class NowPlayingBadgeTest(unittest.TestCase):
    NOW = 2_000_000.0

    # Keep these hermetic: a video_id triggers metadata enrichment, which would
    # otherwise hit the network via oEmbed. Patch it to a hard no-op.
    def _no_network(self, *args, **kwargs):
        raise RuntimeError("hermetic")

    def setUp(self) -> None:
        import ytlms.oembed as oembed_mod

        self._oembed = oembed_mod
        self._orig_fetch = oembed_mod.fetch_oembed
        oembed_mod.fetch_oembed = self._no_network

    def tearDown(self) -> None:
        self._oembed.fetch_oembed = self._orig_fetch

    def test_scrobble_reasserts_now_playing_for_current_track(self) -> None:
        # The badge is a first-come marker set ONLY by the now_playing beat;
        # a scrobble normally never touches it, so a dropped start-beat leaves
        # it stale. Backstop: a successful scrobble re-asserts the badge for
        # the track being heard.
        service, client, _ = make_service()
        event = ScrobbleEvent(
            title="Naika - H2O", channel="Naika", source="ytm",
            video_id="Z3ik2cMhPzs", duration_sec=216, played_sec=60,
        )
        result = service.handle_event(event, now=self.NOW)
        self.assertEqual(result.action, "scrobbled")
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(
            [(a, t) for (a, t, _k) in client.now_playing],
            [("Naika", "H2O")],
        )

    def test_stale_scrobble_does_not_overwrite_newer_track(self) -> None:
        # Concurrency guard: a slow, in-flight scrobble for track N must not
        # overwrite the badge once track N+1 has started. Made deterministic
        # with an Event that holds thread A (N) inside its scrobble call while
        # the main thread lands N+1's now_playing beat.
        service, client, _ = make_service()
        at_gate = threading.Event()
        gate = threading.Event()
        orig = client.scrobble

        def hold_then_scrobble(artist, track, **kwargs):
            at_gate.set()
            gate.wait(timeout=5)
            return orig(artist, track, **kwargs)

        client.scrobble = hold_then_scrobble
        try:
            def scrobble_n() -> None:
                service.handle_event(
                    ScrobbleEvent(
                        title="Naika - Back To Me", channel="Naika",
                        source="ytm", video_id="lUDiHV5Nekw",
                        duration_sec=186, played_sec=60,
                    ),
                    now=self.NOW,
                )

            t = threading.Thread(target=scrobble_n)
            t.start()
            self.assertTrue(at_gate.wait(timeout=5), "N scrobble never started")

            # N+1 starts while N's scrobble is still in flight.
            service.handle_event(
                ScrobbleEvent(
                    title="Burna Boy - Be Honest", channel="Burna Boy",
                    source="ytm", video_id="newvid123", duration_sec=210,
                    event="now_playing",
                ),
                now=self.NOW + 5,
            )

            # Release N's scrobble; it must NOT overwrite the newer badge.
            gate.set()
            t.join(timeout=5)
        finally:
            client.scrobble = orig

        badge = [(a, t) for (a, t, _k) in client.now_playing]
        self.assertEqual(badge[-1], ("Burna Boy", "Be Honest"))
        self.assertNotIn(("Naika", "Back To Me"), badge)
        # N still scrobbled (the scrobble itself is unaffected).
        self.assertEqual(len(client.calls), 1)


# -- live scrobbling ----------------------------------------------------------


class LiveThresholdTest(unittest.TestCase):
    def test_threshold_fractions(self) -> None:
        from ytlms.pipeline import scrobble_threshold

        cfg = Config()  # defaults: clamp(0.25 * duration, 30, 240)
        self.assertEqual(scrobble_threshold(cfg, 180), 45)
        self.assertEqual(scrobble_threshold(cfg, 300), 75)
        self.assertEqual(scrobble_threshold(cfg, 1200), 240)  # capped
        self.assertEqual(scrobble_threshold(cfg, 25), 30)  # floored
        self.assertEqual(scrobble_threshold(cfg, None), 30)  # unknown duration

    def test_configurable_threshold(self) -> None:
        from ytlms.pipeline import scrobble_threshold

        cfg = Config(
            live_fraction=0.5, live_min_played_sec=60, live_max_wait_sec=120
        )
        self.assertEqual(scrobble_threshold(cfg, 100), 60)  # floored
        self.assertEqual(scrobble_threshold(cfg, 200), 100)  # fraction
        self.assertEqual(scrobble_threshold(cfg, 400), 120)  # capped


class LiveGateTest(unittest.TestCase):
    NOW = 3_000_000.0

    def test_early_beat_is_held(self) -> None:
        service, client, _ = make_service()
        event = ScrobbleEvent(
            title="A - B", channel="A", source="yt_ext",
            duration_sec=200, played_sec=20,  # threshold = 50
        )
        result = service.handle_event(event, now=self.NOW)
        self.assertEqual(result.action, "skipped")
        self.assertIn("live threshold", result.reason)
        self.assertEqual(client.calls, [])

    def test_beat_at_threshold_scrobbles(self) -> None:
        service, client, _ = make_service()
        event = ScrobbleEvent(
            title="A - B", channel="A", source="yt_ext",
            duration_sec=200, played_sec=50,  # threshold = 50
        )
        result = service.handle_event(event, now=self.NOW)
        self.assertEqual(result.action, "scrobbled")
        self.assertEqual(len(client.calls), 1)

    def test_manual_beat_without_played_sec_is_ungated(self) -> None:
        service, client, _ = make_service()
        event = ScrobbleEvent(
            title="A - B", channel="A", source="manual", duration_sec=200,
        )
        result = service.handle_event(event, now=self.NOW)
        self.assertEqual(result.action, "scrobbled")
        self.assertEqual(len(client.calls), 1)


class IntakeLiveTest(unittest.TestCase):
    """End-to-end over loopback: the real HTTP handler + real policy gate."""

    def test_policy_endpoint_and_played_sec_gate(self) -> None:
        import json
        import threading
        import urllib.request
        from http.server import ThreadingHTTPServer
        from ytlms.intake import make_handler

        cfg = Config()
        store = Store(":memory:")
        service = Service(cfg, store, FakeLastFM(), enable_google=False)
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service))
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            # GET / exposes the live policy for clients to fetch.
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/") as r:
                index = json.loads(r.read())
            self.assertIn("policy", index)
            self.assertEqual(index["policy"]["live_fraction"], 0.25)
            self.assertEqual(index["policy"]["live_min_played_sec"], 30)

            # A beat below the live threshold is held (not scrobbled).
            body = json.dumps({
                "title": "A - B", "channel": "A", "source": "yt_ext",
                "duration_sec": 200, "played_sec": 20,
            }).encode()
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/intake", data=body,
                headers={"content-type": "application/json"}, method="POST",
            )
            with urllib.request.urlopen(req) as r:
                out = json.loads(r.read())
            self.assertEqual(out["action"], "skipped")
            self.assertIn("live threshold", out["reason"])

            # The same beat at the threshold scrobbles exactly once.
            body = json.dumps({
                "title": "A - B", "channel": "A", "source": "yt_ext",
                "duration_sec": 200, "played_sec": 50,
            }).encode()
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/intake", data=body,
                headers={"content-type": "application/json"}, method="POST",
            )
            with urllib.request.urlopen(req) as r:
                out = json.loads(r.read())
            self.assertEqual(out["action"], "scrobbled")
        finally:
            server.shutdown()
            server.server_close()

    def test_link_endpoint_returns_scrobbled_video(self) -> None:
        # The last.fm companion script asks the server which YouTube video was
        # scrobbled for a track, then links it on the page. Hermetic: seed the
        # scrobble -> video map directly (no enrichment / network).
        import json
        import threading
        import urllib.request
        from http.server import ThreadingHTTPServer
        from ytlms.intake import make_handler

        cfg = Config()
        store = Store(":memory:")
        service = Service(cfg, store, FakeLastFM(), enable_google=False)
        store.record_scrobble(
            "Naïka", "LMALY", ts=1000.0, video_id="crOC-gBGdpE", source="yt_ext"
        )
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service))
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/link?artist=Na%C3%AFka&track=LMALY"
            ) as r:
                out = json.loads(r.read())
            self.assertEqual(out["yt_url"], "https://youtu.be/crOC-gBGdpE")
            self.assertEqual(out["video_id"], "crOC-gBGdpE")

            # Unknown track -> empty body (nothing to link).
            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/link?artist=Nope&track=Nowhere"
            ) as r:
                self.assertEqual(json.loads(r.read()), {})
        finally:
            server.shutdown()
            server.server_close()


# -- now-playing --------------------------------------------------------------


class NowPlayingTest(unittest.TestCase):
    NOW = 4_000_000.0

    def test_now_playing_event_sets_indicator(self) -> None:
        service, client, _ = make_service()
        event = ScrobbleEvent(
            title="Daft Punk - Get Lucky", channel="Daft Punk",
            source="yt_ext", duration_sec=243, event="now_playing",
        )
        result = service.handle_event(event, now=self.NOW)
        self.assertEqual(result.action, "now-playing")
        self.assertEqual(result.artist, "Daft Punk")
        self.assertEqual(result.track, "Get Lucky")
        self.assertEqual(len(client.now_playing), 1)
        self.assertEqual(client.calls, [])  # no scrobble yet

    def test_now_playing_non_music_skips(self) -> None:
        service, client, _ = make_service()
        event = ScrobbleEvent(
            title="My Reaction to This Album", source="youtube",
            duration_sec=600, event="now_playing",
        )
        result = service.handle_event(event, now=self.NOW)
        self.assertEqual(result.action, "skipped")
        self.assertEqual(client.now_playing, [])
        self.assertEqual(client.calls, [])

    def test_ended_event_clears_indicator(self) -> None:
        service, client, _ = make_service()
        start = ScrobbleEvent(
            title="A - B", channel="A", source="yt_ext",
            duration_sec=200, event="now_playing",
        )
        self.assertEqual(
            service.handle_event(start, now=self.NOW).action, "now-playing"
        )
        end = ScrobbleEvent(
            title="A - B", channel="A", source="yt_ext",
            duration_sec=200, event="ended",
        )
        result = service.handle_event(end, now=self.NOW + 300)
        self.assertEqual(result.action, "now-playing-cleared")
        self.assertEqual(client.now_playing_cleared, 1)
        self.assertEqual(client.calls, [])

    def test_dry_run_now_playing_makes_no_calls(self) -> None:
        service, client, _ = make_service()
        event = ScrobbleEvent(
            title="A - B", channel="A", source="yt_ext",
            duration_sec=200, event="now_playing",
        )
        result = service.handle_event(event, dry_run=True, now=self.NOW)
        self.assertEqual(result.action, "would-now-playing")
        self.assertEqual(client.now_playing, [])
        self.assertEqual(client.now_playing_cleared, 0)

    def test_dry_run_ended_makes_no_calls(self) -> None:
        service, client, _ = make_service()
        event = ScrobbleEvent(
            title="A - B", channel="A", source="yt_ext", event="ended",
        )
        result = service.handle_event(event, dry_run=True, now=self.NOW)
        self.assertEqual(result.action, "would-clear-now-playing")
        self.assertEqual(client.now_playing_cleared, 0)

    def test_now_playing_duplicate_within_window_suppressed(self) -> None:
        # Two clients (extension + userscript in the same browser) or a
        # double-fired beat reporting the same track within
        # NOW_PLAYING_DEDUPE_SEC collapse to ONE Last.fm call — no duplicate
        # "NP" rows in the event log.
        service, client, _ = make_service()
        event = ScrobbleEvent(
            title="A - B", channel="A", source="yt_ext",
            duration_sec=200, event="now_playing",
        )
        r1 = service.handle_event(event, now=self.NOW)
        r2 = service.handle_event(event, now=self.NOW + 3)
        self.assertEqual(r1.action, "now-playing")
        self.assertEqual(r1.reason, "ok")
        self.assertEqual(r2.action, "now-playing")
        self.assertIn("duplicate suppressed", r2.reason)
        self.assertEqual(len(client.now_playing), 1)

    def test_now_playing_dedupe_window_expires(self) -> None:
        # Past the window the same track is a fresh report (e.g. replayed).
        service, client, _ = make_service()
        event = ScrobbleEvent(
            title="A - B", channel="A", source="yt_ext",
            duration_sec=200, event="now_playing",
        )
        service.handle_event(event, now=self.NOW)
        r2 = service.handle_event(event, now=self.NOW + 30)
        self.assertEqual(r2.reason, "ok")
        self.assertEqual(len(client.now_playing), 2)


# -- where lookup ---------------------------------------------------------------


class WhereLookupTest(unittest.TestCase):
    def test_lastfm_track_url_parts(self) -> None:
        from ytlms.cli import _lastfm_track_parts

        # the user's real example: album placeholder + +/%-encoded name
        self.assertEqual(
            _lastfm_track_parts(
                "https://www.last.fm/music/Folded/_/Kehlani+(90%27s+R&B+Remix)"
            ),
            ("Folded", "Kehlani (90's R&B Remix)"),
        )
        # album omitted; %-encoded spaces
        self.assertEqual(
            _lastfm_track_parts("https://last.fm/music/Daft%20Punk/Get%20Lucky"),
            ("Daft Punk", "Get Lucky"),
        )
        # not a track URL / wrong host
        self.assertIsNone(_lastfm_track_parts("https://last.fm/user/someone"))
        self.assertIsNone(
            _lastfm_track_parts("https://example.com/music/A/B")
        )


# -- last.fm signing ----------------------------------------------------------


class LastFMSignTest(unittest.TestCase):
    def test_signature_matches_documented_example(self) -> None:
        from ytlms.lastfm import LastFM

        sig = LastFM.sign(
            {
                "api_key": "xxxxxxxx",
                "method": "auth.getSession",
                "token": "xxxxxxx",
            },
            "mysecret",
        )
        # md5("api_keyxxxxxxxxmethodauth.getSessiontokenxxxxxxxmysecret")
        self.assertEqual(sig, "68afb32bee072407a63b6c41f3e1e2b4")

    def test_format_and_callback_excluded(self) -> None:
        from ytlms.lastfm import LastFM

        a = LastFM.sign({"a": "1", "format": "json", "callback": "x"}, "s")
        b = LastFM.sign({"a": "1"}, "s")
        self.assertEqual(a, b)


if __name__ == "__main__":
    unittest.main()
