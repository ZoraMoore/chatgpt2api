"""复现主媒体独占 ICE 候选的 BUNDLE answer，验证 aiortc 兼容补齐边界。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from aiortc.sdp import SessionDescription
from voice_client import normalize_bundle_candidates


CANDIDATE = "a=candidate:1 1 udp 2130706431 192.0.2.10 50000 typ host"
SECOND_CANDIDATE = "a=candidate:2 1 udp 2130706430 192.0.2.11 50001 typ host"
DATA_CANDIDATE = "a=candidate:3 1 udp 2130706429 192.0.2.12 50002 typ host"
ICE_UFRAG = "dummyUfrag"
ICE_PASSWORD = "dummyPasswordUsedOnlyInUnitTests"


def answer_sdp(*, bundle="audio data", data_ufrag=ICE_UFRAG, data_password=ICE_PASSWORD,
               audio_candidates=(CANDIDATE,), data_candidates=(), audio_first=True):
    session = ["v=0", "o=- 1 1 IN IP4 127.0.0.1", "s=-", "t=0 0",
               "a=x-vendor-session:keep-this-unknown-attribute"]
    if bundle is not None:
        session.append("a=group:BUNDLE " + bundle)
    audio = ["m=audio 9 UDP/TLS/RTP/SAVPF 111", "c=IN IP4 0.0.0.0", "a=mid:audio",
             "a=sendrecv", "a=rtcp-mux", "a=rtpmap:111 opus/48000/2",
             "a=ice-ufrag:" + ICE_UFRAG, "a=ice-pwd:" + ICE_PASSWORD,
             "a=setup:active", "a=x-vendor-audio:exact=opaque;payload=1", *audio_candidates]
    data = ["m=application 9 UDP/DTLS/SCTP webrtc-datachannel", "c=IN IP4 0.0.0.0", "a=mid:data",
            "a=ice-ufrag:" + data_ufrag, "a=ice-pwd:" + data_password,
            "a=setup:active", "a=sctp-port:5000", "a=max-message-size:65536",
            "a=x-vendor-application:opaque:value,with;punctuation", *data_candidates]
    media = audio + data if audio_first else data + audio
    return "\r\n".join(session + media) + "\r\n"


class BundleCandidateCompatibilityTests(unittest.TestCase):
    def test_missing_data_candidates_are_copied_without_reserializing_other_attributes(self):
        original = answer_sdp(audio_candidates=(CANDIDATE, SECOND_CANDIDATE))
        normalized, before, changed = normalize_bundle_candidates(original)
        # 数据段是最后一段；唯一允许的差异是在该段末尾追加原始候选行。
        self.assertEqual(normalized, original + CANDIDATE + "\r\n" + SECOND_CANDIDATE + "\r\n")
        self.assertEqual(changed, 1)
        self.assertEqual([(m["mid"], m["candidates"]) for m in before], [("audio", 2), ("data", 0)])
        description = SessionDescription.parse(normalized)
        self.assertEqual([len(m.ice_candidates) for m in description.media], [2, 2])
        for media in description.media:
            self.assertEqual(media.ice.usernameFragment, ICE_UFRAG)
            self.assertEqual(media.ice.password, ICE_PASSWORD)
        self.assertEqual(normalized.count("a=x-vendor-"), 3)

    def test_repeated_normalization_is_idempotent(self):
        first, _, changed = normalize_bundle_candidates(answer_sdp())
        self.assertEqual(changed, 1)
        second, _, changed_again = normalize_bundle_candidates(first)
        self.assertEqual(second, first)
        self.assertEqual(changed_again, 0)

    def test_bundle_primary_is_selected_by_mid_instead_of_media_order(self):
        original = answer_sdp(audio_first=False)
        normalized, _, changed = normalize_bundle_candidates(original)
        self.assertEqual(changed, 1)
        self.assertEqual(normalized, original.replace("m=audio", CANDIDATE + "\r\nm=audio", 1))
        by_mid = {m.rtp.muxId: m for m in SessionDescription.parse(normalized).media}
        self.assertEqual(len(by_mid["data"].ice_candidates), 1)

    def test_no_bundle_preserves_original_text_exactly(self):
        original = answer_sdp(bundle=None).replace("\r\n", "\n").rstrip("\n")
        normalized, _, changed = normalize_bundle_candidates(original)
        self.assertEqual(normalized, original)
        self.assertEqual(changed, 0)

    def test_different_ice_credentials_are_never_combined(self):
        for changes in ({"data_ufrag": "otherUfrag"}, {"data_password": "differentDummyPassword"}):
            with self.subTest(**changes):
                original = answer_sdp(**changes)
                normalized, _, changed = normalize_bundle_candidates(original)
                self.assertEqual(normalized, original)
                self.assertEqual(changed, 0)

    def test_existing_data_candidates_are_preserved_without_extra_candidates(self):
        original = answer_sdp(data_candidates=(DATA_CANDIDATE,))
        normalized, _, changed = normalize_bundle_candidates(original)
        self.assertEqual(normalized, original)
        self.assertEqual(changed, 0)
        data = SessionDescription.parse(normalized).media[1]
        self.assertEqual(len(data.ice_candidates), 1)
        self.assertEqual(data.ice_candidates[0].ip, "192.0.2.12")

    def test_media_outside_bundle_is_not_filled(self):
        original = answer_sdp(bundle="audio")
        normalized, _, changed = normalize_bundle_candidates(original)
        self.assertEqual(normalized, original)
        self.assertEqual(changed, 0)

    def test_missing_primary_or_primary_candidates_does_not_invent_candidates(self):
        for changes in ({"bundle": "absent data"}, {"audio_candidates": ()}):
            with self.subTest(**changes):
                original = answer_sdp(**changes)
                normalized, _, changed = normalize_bundle_candidates(original)
                self.assertEqual(normalized, original)
                self.assertEqual(changed, 0)


if __name__ == "__main__":
    unittest.main()
