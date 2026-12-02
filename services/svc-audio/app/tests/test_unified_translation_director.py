"""Offline Director-snapshot verification tests for the unified engine."""
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from app.api.routes.dev101_unified_translation import _director_origin
from app.services.unified_translation_director import parse_director_snapshot
from app.services.unified_translation_engine import TranslationRejected


class DirectorSnapshotTests(unittest.TestCase):
    thread = "9d08e3a8-6930-44bb-a679-23e8a953f5c0"

    def payload(self):
        return {
            "thread_id": self.thread,
            "state": "awaiting_review",
            "interrupt": {
                "source_fingerprint": "a" * 64,
                "source_locale": "en-US",
                "target_locale": "hi-IN",
                "plan": {
                    "summary": "Two people discussing what holds us back",
                    "scenes": [{
                        "sequence": 1,
                        "dialogue": [
                            {
                                "sequence": 1, "kind": "speech",
                                "speaker_ref": "Asha", "text": "Are we afraid?"
                            },
                            {
                                "sequence": 2, "kind": "speech",
                                "speaker_ref": "Arjun", "text": "Yes, sometimes."
                            }
                        ]
                    }],
                },
            },
        }

    def parse(self, payload=None, genders=None):
        return parse_director_snapshot(
            requested_thread_id=self.thread,
            payload=payload if payload is not None else self.payload(),
            speaker_genders=genders if genders is not None
                else {"Asha": "female", "Arjun": "male"},
        )

    def test_human_review_checkpoint_is_authoritative(self):
        snap = self.parse()
        self.assertEqual(snap.fingerprint, "a" * 64)
        self.assertEqual([x.turn_id for x in snap.turns], ["1:1", "1:2"])
        self.assertEqual([x.speaker for x in snap.turns], ["Asha", "Arjun"])
        self.assertEqual(snap.source_locale, "en-US")
        self.assertEqual(snap.target_locale, "hi-IN")

    def test_not_awaiting_review_fails_closed(self):
        p = self.payload()
        p["state"] = "ready"
        with self.assertRaisesRegex(TranslationRejected, "not_awaiting_review"):
            self.parse(p)

    def test_source_fingerprint_missing_fails_closed(self):
        p = self.payload()
        p["interrupt"]["source_fingerprint"] = ""
        with self.assertRaisesRegex(TranslationRejected, "fingerprint_missing"):
            self.parse(p)

    def test_no_unexpected_speaker_and_no_invented_gender(self):
        with self.assertRaisesRegex(TranslationRejected, "speaker_genders_unexpected"):
            self.parse(genders={
                "Asha": "female", "Arjun": "male", "Extra": "female"
            })
        with self.assertRaisesRegex(TranslationRejected, "speaker_gender_missing"):
            self.parse(genders={"Asha": "female"})

    def test_cannot_replace_director_source_with_browser_material(self):
        p = self.payload()
        p["interrupt"]["plan"]["scenes"][0]["dialogue"][0]["speaker_ref"] = ""
        with self.assertRaisesRegex(TranslationRejected, "dialogue_invalid"):
            self.parse(p)
        p = self.payload()
        p["thread_id"] = "other"
        with self.assertRaisesRegex(TranslationRejected, "thread_mismatch"):
            self.parse(p)

    def test_director_forwarding_url_cannot_be_attacker_controlled(self):
        for base in ("https://evil.example", "http://localhost:8000",
                     "http://df-svc-director:8005/redirect",
                     "http://someone@df-svc-director:8005", ""):
            with patch.dict("os.environ", {
                "DF_UNIFIED_TRANSLATION_DIRECTOR_BASE": base
            }):
                with self.assertRaises(HTTPException):
                    _director_origin()
        with patch.dict("os.environ", {
            "DF_UNIFIED_TRANSLATION_DIRECTOR_BASE": "http://df-svc-director:8005"
        }):
            self.assertEqual(
                _director_origin(), "http://df-svc-director:8005"
            )


if __name__ == "__main__":
    unittest.main()
