"""按公开前端 v1 delta 语义验证语音消息合并，不依赖网络或账号。"""
from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from delta_decoder import DeltaDecoder


class DeltaDecoderTests(unittest.TestCase):
    def test_channels_are_independent_and_omitted_fields_inherit_previous_delta(self):
        decoder = DeltaDecoder()
        decoder.apply({"c": 0, "p": "", "o": "add", "v": {"message": {"text": "猫"}}})
        decoder.apply({"c": 1, "p": "", "o": "add", "v": {"message": {"text": "狗"}}})
        decoder.apply({"p": "/message/text", "o": "append", "v": "一"})
        result = decoder.apply({"v": "二"})
        self.assertEqual(result, {"message": {"text": "狗一二"}})
        self.assertEqual(decoder.values[0], {"message": {"text": "猫"}})
        # 通道切换也沿用最近一次路径和操作，不能错误地恢复该通道的旧操作。
        result = decoder.apply({"c": 0, "v": "三"})
        self.assertEqual(result, {"message": {"text": "猫三"}})

    def test_nested_patch_merges_message_and_finishes_image_reference(self):
        decoder = DeltaDecoder()
        decoder.apply({"v": {"message": {"id": "m1", "content": {"parts": ["sediment://file_"]},
                                         "status": "in_progress"}}})
        result = decoder.apply({"p": "/message", "o": "patch", "v": [
            {"p": "/content", "o": "patch", "v": [
                {"path": "/parts/0", "op": "append", "value": "image123"},
                {"p": "/content_type", "o": "add", "v": "multimodal_text"},
            ]},
            {"p": "/status", "o": "replace", "v": "finished_successfully"},
            {"p": "/end_turn", "o": "add", "v": True},
        ]})
        self.assertEqual(result["message"], {"id": "m1", "content": {
            "parts": ["sediment://file_image123"], "content_type": "multimodal_text"},
            "status": "finished_successfully", "end_turn": True})

    def test_array_insert_append_truncate_and_remove_use_correct_indexes(self):
        decoder = DeltaDecoder()
        decoder.apply({"v": {"parts": ["a", "c"], "temporary": True}})
        decoder.apply({"p": "/parts/1", "o": "add", "v": "b"})
        decoder.apply({"p": "/parts", "o": "append", "v": ["d", "e"]})
        decoder.apply({"o": "append", "v": "f"})
        decoder.apply({"o": "truncate", "v": 4})
        decoder.apply({"p": "/parts/1", "o": "remove"})
        result = decoder.apply({"p": "/temporary"})
        self.assertEqual(result, {"parts": ["a", "c", "d"]})

    def test_object_append_escaped_keys_and_string_truncate(self):
        decoder = DeltaDecoder()
        decoder.apply({"v": {"metadata": {"kept": 1}, "a/b": {"~name": "abcdef"}}})
        decoder.apply({"p": "/metadata", "o": "append", "v": {"added": 2}})
        result = decoder.apply({"p": "/a~1b/~0name", "o": "truncate", "v": 3})
        self.assertEqual(result, {"metadata": {"kept": 1, "added": 2}, "a/b": {"~name": "abc"}})

    def test_missing_containers_are_created_for_nested_array_paths(self):
        decoder = DeltaDecoder()
        result = decoder.apply({"p": "/message/content/parts/0", "o": "add", "v": "text"})
        self.assertEqual(result, {"message": {"content": {"parts": ["text"]}}})

    def test_failed_patch_does_not_partially_commit_state_or_inheritance(self):
        decoder = DeltaDecoder()
        decoder.apply({"v": {"message": {"text": "original"}}})
        before = copy.deepcopy(decoder.values)
        previous = dict(decoder.previous)
        with self.assertRaises(ValueError):
            decoder.apply({"o": "patch", "v": [
                {"p": "/message/text", "o": "replace", "v": "partial"},
                {"p": "/message/__proto__", "o": "add", "v": {}},
            ]})
        self.assertEqual(decoder.values, before)
        self.assertEqual(decoder.previous, previous)

    def test_untrusted_channels_paths_and_resource_limits_are_rejected(self):
        bad_deltas = [
            None, [], {"c": True}, {"c": -1}, {"c": 32},
            {"p": "/__proto__/x", "v": 1}, {"p": "/constructor/x", "v": 1},
            {"p": "/prototype", "v": 1}, {"p": "/items/4097/x", "v": 1},
            {"p": "/" + "a" * 2048, "v": 1}, {"p": "/" + "/".join(["a"] * 65), "v": 1},
            {"o": "patch", "v": [{}] * 257}, {"o": "patch", "v": [None]},
            {"o": "truncate", "v": -1}, {"o": "truncate", "v": True},
            {"o": "execute", "v": "ignored"}, {"v": "x" * (2 * 1024 * 1024)},
        ]
        nested = {"p": "", "o": "add", "v": 1}
        for _ in range(18):
            nested = {"p": "", "o": "patch", "v": [nested]}
        bad_deltas.append(nested)
        for index, delta in enumerate(bad_deltas):
            with self.subTest(case=index):
                decoder = DeltaDecoder()
                with self.assertRaises(ValueError):
                    decoder.apply(delta)
                self.assertEqual(decoder.values, {})


if __name__ == "__main__":
    unittest.main()
