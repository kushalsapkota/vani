"""Tests for vani/transcriber.py. Whisper itself is replaced by stubs: no model or audio engine runs here."""

from __future__ import annotations

import inspect
import logging
import os
import struct
import sys
import tempfile
import threading
import time
import types
import unittest
import wave
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from vani import transcriber as T  # noqa: E402
from vani.db import Database  # noqa: E402

C, H, M, CH = ("CRITICAL",), ("HIGH",), ("MEDIUM",), ("CRITICAL", "HIGH")

# (what the caller says, acceptable levels, category or "" when it does not matter)
PHRASES = [
    ("भान्सामा आगो सल्कियो", C, "FIRE"),
    ("छिमेकीको घरबाट धुवाँ आइरहेको छ", C, "FIRE"),
    ("जंगलमा डढेलो लागेको छ", C, "FIRE"),
    ("ग्यास चुहिएको गन्ध आयो", C, "FIRE"),
    ("पसलमा आगोले सबै जलायो", C, "FIRE"),
    ("बुबालाई हार्ट अट्याक भयो", C, "MEDICAL"),
    ("हजुरआमाले सास फेर्न सक्नुभएको छैन", C, "MEDICAL"),
    ("दाइको टाउकोबाट रगत बगिरहेको छ", C, "MEDICAL"),
    ("बहिनी होसमा छैन", C, "MEDICAL"),
    ("केटो नदीमा डुबेको छ", C, "MEDICAL"),
    ("साथीले विष पियो", C, "MEDICAL"),
    ("बिजुलीको करेन्ट लागेर ढल्यो", C, "MEDICAL"),
    ("श्रीमतीलाई सुत्केरी व्यथा लागेको छ", C, "MEDICAL"),
    ("एम्बुलेन्स पठाइदिनुस्", C, "MEDICAL"),
    ("छाती एकदम दुखिरहेको छ", C, "MEDICAL"),
    ("सर्पले मेरो छोरालाई टोक्यो", C, "MEDICAL"),
    ("उसले मलाई खुकुरी देखायो", C, "VIOLENCE"),
    ("बाहिर गोली चलेको आवाज आयो", C, "VIOLENCE"),
    ("केटीलाई अपहरण गरेर लगे", C, "VIOLENCE"),
    ("मलाई मारिदिन्छु भन्दैछ", C, "VIOLENCE"),
    ("श्रीमानले मलाई कुटिरहेको छ", C, "VIOLENCE"),
    ("दुईवटा मोटरसाइकल ठोक्किए", CH, "ACCIDENT"),
    ("कोटेश्वरमा गाडी दुर्घटना भयो", CH, "ACCIDENT"),
    ("पहिरोमा मान्छे पुरिएका छन्", CH, "ACCIDENT"),
    ("बसले बाटो काट्दै गरेको मान्छेलाई हान्यो", CH, ""),
    ("माइक्रोबस पल्टियो", CH, "ACCIDENT"),
    ("मेरो छोरी हराएकी छे", CH, ""),
    ("पसलमा चोर पस्यो", CH, "THEFT"),
    ("मोटरसाइकल चोरी भयो", CH, "THEFT"),
    ("टोलमा झगडा भइरहेको छ", CH, "VIOLENCE"),
    ("कृपया मद्दत गर्नुहोस्", CH, ""),
    ("यस विषयमा जानकारी चाहियो", M, ""),
    ("विशेष कार्यक्रम कहिले हो", M, ""),
    ("मेरो मोबाइल हरायो", M, "GENERAL"),
    ("कलंकीमा गाडी जाम छ", M, "GENERAL"),
    ("रगत जाँच कहाँ हुन्छ", M, ""),
    ("टाउको दुख्ने गोली कहाँ पाइन्छ", M, ""),
    ("कोही घाइते छैन", M, ""),
    ("आगो लागेको होइन", M, ""),
    ("यहाँ चोरी भएको छैन", M, ""),
    ("छिमेकीले ठूलो आवाजमा गीत बजायो", M, ""),
    ("hamro ghar ma aago lageko cha", C, "FIRE"),
    ("cylinder padkiyo", C, "FIRE"),
    ("damkal pathaidinus", C, "FIRE"),
    ("baini behosh bhai", C, "MEDICAL"),
    ("hajurbuwa ko saas rokiyo", C, "MEDICAL"),
    ("chhati dherai dukhyo", C, "MEDICAL"),
    ("tauko bata ragat aayo", C, "MEDICAL"),
    ("sathi le bikh khayo", C, "MEDICAL"),
    ("ambulance chahiyo", C, "MEDICAL"),
    ("usle malai khukuri le hanyo", C, "VIOLENCE"),
    ("goli chalyo bahira", C, "VIOLENCE"),
    ("shrimanle malai kutdai cha", C, "VIOLENCE"),
    ("bike accident bhayo chabahil ma", CH, "ACCIDENT"),
    ("pahiro gayo manche puriyo", CH, "ACCIDENT"),
    ("gadi le manche lai thakkar diyo", CH, "ACCIDENT"),
    ("mero chhora harayo", CH, ""),
    ("ghar ma chor pasyo", CH, "THEFT"),
    ("chito aaunus", CH, ""),
    ("malai bachaunus", CH, ""),
    ("aago lageko chhaina", M, ""),
    ("kohi ghaite chaina", M, ""),
    ("mero wallet harayo", M, "GENERAL"),
    ("bato ma jam cha", M, "GENERAL"),
    ("chura khayo ani sutyo", M, ""),
    ("license ko lagi kaha jane", M, ""),
    ("my kitchen is on fire", C, "FIRE"),
    ("I can smell gas and there is smoke", C, "FIRE"),
    ("my dad isn't breathing", C, "MEDICAL"),
    ("she can’t even breathe properly", C, "MEDICAL"),
    ("he passed out and won't wake up", C, "MEDICAL"),
    ("there is blood everywhere", C, "MEDICAL"),
    ("he swallowed poison", C, "MEDICAL"),
    ("I want to kill myself", C, "MEDICAL"),
    ("baby fell in the well and is drowning", C, "MEDICAL"),
    ("no ambulance has come yet", C, "MEDICAL"),
    ("he pulled a knife on me", C, "VIOLENCE"),
    ("someone was shot outside the bank", C, "VIOLENCE"),
    ("they took my sister hostage", C, "VIOLENCE"),
    ("a man is trying to break into my house", C, "VIOLENCE"),
    ("a truck hit a pedestrian", CH, "ACCIDENT"),
    ("two cars crashed near the bridge", CH, "ACCIDENT"),
    ("people are trapped under the wall", CH, "ACCIDENT"),
    ("my daughter has been missing since morning", CH, ""),
    ("my bag was snatched", CH, "THEFT"),
    ("please send someone quickly", CH, ""),
    ("help help", CH, ""),
    ("my phone was stolen two days ago", H, "THEFT"),
    ("there is no fire here", M, ""),
    ("nobody was injured", M, ""),
    ("it was not an accident", M, ""),
    ("where can I get a blood test", M, ""),
    ("I have begun the paperwork", M, ""),
    ("the stable is near the established market", M, ""),
    ("loud noise from the party next door", M, "GENERAL"),
    ("I want to file a complaint about parking", M, "GENERAL"),
    ("I was fired from my job last month", M, ""),
    ("the skilled worker left a screenshot", M, ""),
    ("आगो निभेको छैन अझै", C, "FIRE"),
    ("रगत रोकिएको छैन", C, "MEDICAL"),
    ("आगो लागेको हो कि होइन थाहा छैन तर धुवाँ छ", C, "FIRE"),
    ("दमकल अहिलेसम्म आएको छैन", C, "FIRE"),
    ("बच्चाले औषधि धेरै खायो र ब्युँझिएन", C, "MEDICAL"),
    ("बाबुको मुखबाट फिँज आइरहेको छ", CH, "MEDICAL"),
    ("मान्छे भुइँमा लडेको छ, हलचल छैन", CH, ""),
    ("कसैले ढोका फोर्दैछ", CH, ""),
    ("चार जना केटाले एउटालाई पिटिरहेका छन्", C, "VIOLENCE"),
    ("पुलबाट हाम फाल्न खोज्दैछ", CH, ""),
    ("छतबाट मान्छे खस्यो", CH, "ACCIDENT"),
    ("घरमा पानी पस्यो बाढीले", CH, "ACCIDENT"),
    ("उनको मृत्यु दर्ता गर्न के चाहिन्छ", M, ""),
    ("बीस जना पाहुना आउँदैछन्", M, ""),
    ("सासू आमासँग कुरा गर्नु थियो", M, ""),
    ("पानी आएन तीन दिन भयो", M, ""),
    ("ghar bhitra manche faseko cha aago le", C, "FIRE"),
    ("buwa ko mutu dukhyo", C, "MEDICAL"),
    ("bachha pani ma dubdai cha", C, "MEDICAL"),
    ("aafno chhati samatera ladyo", CH, ""),
    ("ma marna lageko chu", C, ""),
    ("truck paltiyo naubise ma", CH, "ACCIDENT"),
    ("didi lai bhinaju le kutyo", CH, "VIOLENCE"),
    ("bijuli ko bill tirna kaha jane", M, ""),
    ("gadi chori bhako chaina", M, ""),
    ("not a fire, just steam", M, ""),
    ("the fire is not under control", C, "FIRE"),
    ("no no fire fire", C, "FIRE"),
    ("he has no gun but he has a knife", C, "VIOLENCE"),
    ("she is breathing but unconscious", C, "MEDICAL"),
    ("he is turning blue", C, "MEDICAL"),
    ("my friend took too many sleeping pills", C, "MEDICAL"),
    ("she cut her wrists", C, "MEDICAL"),
    ("someone is in my house", CH, ""),
    ("he is pointing a pistol at us", C, "VIOLENCE"),
    ("a wall fell on two workers", CH, "ACCIDENT"),
    ("bus went off the road into the river", CH, "ACCIDENT"),
    ("nobody is hurt but the car crashed", CH, "ACCIDENT"),
]


def write_wav(path: str, seconds: float = 1.0, rate: int = 8000, amplitude: int = 8000, channels: int = 1) -> str:
    sample = struct.pack("<h", amplitude) + struct.pack("<h", -amplitude)
    frames = int(seconds * rate) * channels
    with wave.open(path, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes((sample * (frames // 2 + 1))[: frames * 2])
    return path


def seg(text: str, logprob: float = -0.2, no_speech: float = 0.05, ratio: float = 1.2) -> types.SimpleNamespace:
    return types.SimpleNamespace(text=text, avg_logprob=logprob, no_speech_prob=no_speech, compression_ratio=ratio)


class FakeModel:
    def __init__(self, segments, language="ne", error=None):
        self.segments, self.language, self.error, self.kwargs = segments, language, error, {}

    def transcribe(self, audio, **kwargs):
        self.kwargs = kwargs
        if self.error:
            raise self.error
        return iter(self.segments), types.SimpleNamespace(language=self.language)


class ScorerTests(unittest.TestCase):
    def test_phrases(self) -> None:
        self.assertGreaterEqual(len(PHRASES), 80)
        for text, levels, category in PHRASES:
            with self.subTest(text=text):
                r = T.analyze_emergency_text(text)
                self.assertIn(r["urgency_level"], levels, r)
                if category:
                    self.assertEqual(r["category"], category, r)

    def test_no_speech_text_is_unknown_and_high(self) -> None:
        for text in ("", "   ", "...", None, "[Local audio recorded (3s) — install faster-whisper for Nepali STT]"):
            with self.subTest(text=text):
                r = T.analyze_emergency_text(text)  # type: ignore[arg-type]
                self.assertEqual((r["category"], r["urgency_level"], r["needs_review"]), ("UNKNOWN", "HIGH", True))

    def test_unrecognised_or_negated_text_is_never_low_and_asks_for_review(self) -> None:
        for text in ("hello hello", "नमस्ते", "there is no fire", "आगो लागेको छैन"):
            with self.subTest(text=text):
                r = T.analyze_emergency_text(text)
                self.assertEqual((r["urgency_level"], r["needs_review"]), ("MEDIUM", True))

    def test_negation_stays_inside_its_clause(self) -> None:
        self.assertEqual(T.analyze_emergency_text("No, fire!")["urgency_level"], "CRITICAL")
        self.assertEqual(T.analyze_emergency_text("no one came. he is bleeding")["urgency_level"], "CRITICAL")
        self.assertEqual(T.analyze_emergency_text("आगो छैन। रगत बग्यो")["category"], "MEDICAL")

    def test_spelling_variants(self) -> None:
        for text in ("अागो लाग्यो", "बेहोश", "बेहोस", "SHE CAN\u2019T BREATHE"):
            with self.subTest(text=text):
                self.assertEqual(T.analyze_emergency_text(text)["urgency_level"], "CRITICAL")

    def test_long_input_is_bounded(self) -> None:
        start = time.monotonic()
        self.assertEqual(T.analyze_emergency_text("fire " + "word " * 200_000)["urgency_level"], "CRITICAL")
        self.assertLess(time.monotonic() - start, 5)


class TempDirCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.wav = write_wav(self.path("ok.wav"))
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)

    def path(self, name: str) -> str:
        return os.path.join(self.dir, name)

    def put(self, name: str, data: bytes) -> str:
        with open(self.path(name), "wb") as f:
            f.write(data)
        return self.path(name)


class WavTests(TempDirCase):
    def test_valid(self) -> None:
        v = T.validate_wav(write_wav(self.path("s.wav16"), 2.0, 16000, channels=2))
        self.assertTrue(v["ok"])
        self.assertEqual((v["duration_sec"], v["channels"], v["sample_rate"]), (2.0, 2, 16000))
        self.assertFalse(v["truncated"] or v["silent"])
        self.assertEqual(
            T.inspect_wav(self.wav), {"exists": True, "channels": 1, "sample_rate": 8000, "duration_sec": 1.0}
        )

    def test_rejected_files(self) -> None:
        with open(self.wav, "rb") as f:
            good = f.read()
        bad = {
            "empty": b"", "junk": b"not audio at all", "header": good[:20], "nodata": good[:44],
            "ulaw": good[:20] + b"\x07\x00" + good[22:], "zerorate": good[:24] + b"\0\0\0\0" + good[28:],
        }
        for name, data in bad.items():
            with self.subTest(name=name):
                path = self.put(name, data)
                v = T.validate_wav(path)
                self.assertFalse(v["ok"])
                self.assertTrue(v["reason"])
                self.assertEqual(T.inspect_wav(path), {"exists": True, "duration_sec": 0.0})
        self.assertFalse(T.validate_wav(self.path("missing"))["ok"])
        self.assertEqual(T.inspect_wav(""), {"exists": False, "duration_sec": 0.0})

    def test_cut_off_and_unfinished_recordings_are_still_used(self) -> None:
        with open(self.wav, "rb") as f:
            good = f.read()
        v = T.validate_wav(self.put("cut", good[: 44 + 8000]))
        self.assertEqual((v["ok"], v["truncated"], v["duration_sec"]), (True, True, 0.5))
        v = T.validate_wav(self.put("unfinished", good[:40] + b"\0\0\0\0" + good[44:]))
        self.assertEqual((v["ok"], v["truncated"], v["duration_sec"]), (True, True, 1.0))

    def test_silence(self) -> None:
        self.assertTrue(T.validate_wav(write_wav(self.path("q.wav"), amplitude=3))["silent"])
        self.assertFalse(T.validate_wav(write_wav(self.path("w.wav"), amplitude=100))["silent"])


class TranscribeTests(TempDirCase):
    def setUp(self) -> None:
        super().setUp()
        for name, value in (
            ("_CACHED_MODEL", None), ("_CACHED_MODEL_NAME", ""), ("_FORCE_CPU", False), ("_LAST_ERROR", ""),
            ("_DEVICE_CACHE", {}), ("_DOWNLOAD_THREAD", None), ("_DOWNLOAD_RETRY_AT", 0.0),
        ):
            p = mock.patch.object(T, name, value)
            p.start()
            self.addCleanup(p.stop)
        p2 = mock.patch.dict(os.environ, {"VANI_WHISPER_DEVICE": "cpu", "VANI_MODEL_DIR": self.dir, "VANI_STT_DOWNLOAD": "0"})
        p2.start()
        self.addCleanup(p2.stop)
        p3 = mock.patch.object(T, "_load_wav_16k_float32", lambda path: path)  # numpy is not needed for stubs
        p3.start()
        self.addCleanup(p3.stop)

    def run_with(self, model: FakeModel, **kwargs):
        with mock.patch.object(T, "_get_whisper_model", return_value=(model, "stub")):
            return T.transcribe_detailed(audio_path=self.wav, **kwargs)

    def assertReview(self, r: dict, backend: str) -> None:
        self.assertEqual((r["transcript_ne"], r["transcript_en"]), ("", ""))
        self.assertEqual((r["category"], r["urgency_level"], r["stt_backend"]), ("UNKNOWN", "HIGH", backend))
        self.assertTrue(T.needs_human_review(r))
        self.assertIn("Listen to the recording", r["summary"])

    def test_result_fits_the_database(self) -> None:
        allowed = set(inspect.signature(Database.add_triage_note).parameters)
        r = T.transcribe_and_triage(text_override="fire")
        self.assertLessEqual(set(r) - {"matched_keywords"}, allowed)
        self.assertLessEqual(set(T.pending_triage()), allowed)

    def test_normal_transcription(self) -> None:
        model = FakeModel([seg("घरमा आगो लाग्यो")])
        r = self.run_with(model, language="nepali")
        self.assertEqual((r["transcript_ne"], r["category"], r["needs_review"]), ("घरमा आगो लाग्यो", "FIRE", False))
        self.assertEqual(model.kwargs["language"], "ne")
        self.assertNotIn("initial_prompt", model.kwargs)
        self.assertTrue(model.kwargs["vad_filter"])

    def test_english_and_unknown_language(self) -> None:
        self.assertEqual(self.run_with(FakeModel([seg("help")], "en"), language="en-US")["transcript_en"], "help")
        model = FakeModel([seg("x")])
        self.run_with(model, language="../../etc")
        self.assertEqual(model.kwargs["language"], "ne")

    def test_nothing_heard(self) -> None:
        self.assertReview(self.run_with(FakeModel([])), "stt-no-speech")
        self.assertReview(self.run_with(FakeModel([seg("आगो", -1.5, 0.9)])), "stt-no-speech")
        self.assertReview(self.run_with(FakeModel([seg("Thanks for watching!")])), "stt-no-speech")
        self.assertReview(self.run_with(FakeModel([seg(" ... ")])), "stt-no-speech")

    def test_silent_line_never_reaches_the_model(self) -> None:
        with mock.patch.object(T, "_transcribe_via_faster_whisper") as stt:
            r = T.transcribe_detailed(audio_path=write_wav(self.path("q.wav"), amplitude=0))
        stt.assert_not_called()
        self.assertReview(r, "stt-no-speech")

    def test_unclear_speech_is_kept_but_flagged(self) -> None:
        r = self.run_with(FakeModel([seg("केही भन्यो", -1.4)]))
        self.assertEqual((r["transcript_ne"], r["urgency_level"], r["needs_review"]), ("केही भन्यो", "HIGH", True))
        self.assertIn("low confidence", r["stt_backend"])

    def test_unrecognised_speech_from_audio_is_high(self) -> None:
        r = self.run_with(FakeModel([seg("नमस्ते हजुर")]))
        self.assertEqual((r["urgency_level"], r["needs_review"]), ("HIGH", True))

    def test_engine_failures_never_raise(self) -> None:
        self.assertReview(self.run_with(FakeModel([], error=RuntimeError("boom"))), "stt-failed")

        def broken():
            yield seg("आगो लाग्यो")
            raise RuntimeError("boom")

        r = self.run_with(FakeModel(broken()))
        self.assertEqual((r["urgency_level"], r["needs_review"]), ("CRITICAL", True))

    def test_not_installed_bad_or_missing_audio(self) -> None:
        with mock.patch.object(T, "_module_available", return_value=False):
            self.assertReview(T.transcribe_detailed(audio_path=self.wav), "stt-unavailable")
        self.assertReview(T.transcribe_detailed(audio_path=self.put("e.wav", b"")), "stt-bad-audio")
        self.assertReview(T.transcribe_detailed(audio_path=self.path("none.wav")), "stt-bad-audio")
        self.assertReview(T.transcribe_detailed(), "stt-no-audio")

    def fake_engine(self, whisper_model, download=lambda *a, **k: None):
        module = types.ModuleType("faster_whisper")
        module.WhisperModel, module.download_model = whisper_model, download
        return mock.patch.dict(sys.modules, {"faster_whisper": module})

    def test_missing_model_downloads_in_the_background_only(self) -> None:
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        calls = []

        def whisper_model(*a, **k):
            calls.append(k)
            raise OSError("not cached")

        def download(*a, **k):
            started.set()
            release.wait(10)

        with self.fake_engine(whisper_model, download), mock.patch.dict(os.environ, {"VANI_STT_DOWNLOAD": "1"}):
            begin = time.monotonic()
            self.assertReview(T.transcribe_detailed(audio_path=self.wav), "stt-unavailable")
            self.assertLess(time.monotonic() - begin, 5)
            self.assertTrue(started.wait(5))
            self.assertEqual(T.get_stt_status()["state"], "downloading_model")
            release.set()
            T._DOWNLOAD_THREAD.join(5)
        self.assertTrue(all(k["local_files_only"] for k in calls))

    def test_gpu_failure_falls_back_to_cpu(self) -> None:
        devices = []

        def whisper_model(name, device, **k):
            devices.append(device)
            return FakeModel([seg("आगो लाग्यो")], error=RuntimeError("libcublas") if device == "cuda" else None)

        with self.fake_engine(whisper_model), mock.patch.dict(os.environ, {"VANI_WHISPER_DEVICE": "cuda"}):
            r = T.transcribe_detailed(audio_path=self.wav)
            self.assertEqual(T.get_stt_status()["device"], "cpu")
        self.assertEqual((devices, r["category"]), (["cuda", "cpu"], "FIRE"))

    def test_merge_never_lowers_priority(self) -> None:
        pending = T.pending_triage()
        self.assertEqual(pending["urgency_level"], "HIGH")
        calm = T.merge_triage(pending, T.transcribe_and_triage(text_override="noise"))
        self.assertEqual((calm["urgency_score"], calm["category"]), (T.UNKNOWN_SCORE, "GENERAL"))
        fire = T.merge_triage(pending, T.transcribe_and_triage(text_override="fire"))
        self.assertEqual(fire["urgency_level"], "CRITICAL")


class WorkerTests(TempDirCase):
    def make(self, transcribe, **kwargs) -> T.TranscriptionWorker:
        w = T.TranscriptionWorker(transcribe=transcribe, **kwargs)
        self.addCleanup(w.stop, 2)
        return w

    def test_submit_never_blocks_and_queue_is_bounded(self) -> None:
        release, running = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        done = []

        def slow(**k):
            running.set()
            release.wait(10)
            return T.transcribe_detailed(text_override="fire")

        w = self.make(slow, max_queue=2, on_result=lambda job, r: done.append((job.context, r["category"])))
        first = w.submit("a", context=1)
        self.assertTrue(running.wait(5))
        begin = time.monotonic()
        jobs = [w.submit("b", context=n) for n in (2, 3, 4)]
        self.assertLess(time.monotonic() - begin, 1)
        self.assertEqual([j.accepted for j in jobs], [True, True, False])
        self.assertEqual((jobs[2].result["category"], jobs[2].result["urgency_level"]), ("UNKNOWN", "HIGH"))
        self.assertIsNone(first.wait(0))
        release.set()
        self.assertIsNotNone(jobs[1].wait(5))
        self.assertEqual(done, [(1, "FIRE"), (2, "FIRE"), (3, "FIRE")])
        self.assertEqual((w.stats()["completed"], w.stats()["rejected"]), (3, 1))

    def test_worker_survives_engine_and_callback_errors(self) -> None:
        def crash(**k):
            raise RuntimeError("boom")

        def bad_callback(job, result):
            raise RuntimeError("db is locked")

        w = self.make(crash)
        r = w.submit("a", on_result=bad_callback).wait(5)
        self.assertEqual(r["stt_backend"], "stt-failed")
        self.assertIsNotNone(w.submit("b").wait(5))
        self.assertEqual(w.stats()["callback_errors"], 1)

    def test_stop_cancels_queued_jobs(self) -> None:
        release, running = threading.Event(), threading.Event()

        def slow(**k):
            running.set()
            release.wait(10)
            return T.transcribe_detailed()

        w = self.make(slow)
        w.submit("a")
        self.assertTrue(running.wait(5))
        queued = w.submit("b")
        self.assertFalse(w.stop(0.05))
        self.assertEqual((queued.status, queued.result["urgency_level"]), ("cancelled", "HIGH"))
        self.assertFalse(w.submit("c").accepted)
        release.set()
        self.assertTrue(w.stop(5))


if __name__ == "__main__":
    unittest.main()
