from __future__ import annotations

import json
import asyncio
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("CHATGPT2API_AUTH_KEY", "test-image-mode-key")

from services.config import ConfigStore


class ImageTransportConfigTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "config.json"
        self.path.write_text(json.dumps({"image_poll_timeout_secs": 120}))
        self.store = ConfigStore(self.path)

    def test_missing_mode_preserves_existing_environment_default(self):
        for value, expected in (("voice", "voice"), ("conversation", "conversation"), ("", "conversation")):
            with self.subTest(value=value), patch.dict(os.environ, {"CHATGPT2API_IMAGE_TRANSPORT": value}):
                self.assertEqual(expected, self.store.image_transport)
                self.assertEqual(expected, self.store.get()["image_transport"])

    def test_saved_mode_overrides_environment_and_survives_reload(self):
        with patch.dict(os.environ, {"CHATGPT2API_IMAGE_TRANSPORT": "voice"}):
            self.assertEqual("conversation", self.store.update({"image_transport": "conversation"})["image_transport"])
            self.assertEqual("conversation", ConfigStore(self.path).image_transport)
            self.assertEqual(120, self.store.get()["image_poll_timeout_secs"])
            self.assertEqual("voice", self.store.update({"image_transport": "voice"})["image_transport"])

    def test_invalid_values_never_modify_memory_or_file(self):
        original = self.path.read_bytes()
        for value in (None, True, 1, "", "auto", "VOICE", [], {}, "x" * 10000):
            with self.subTest(type=type(value).__name__):
                with self.assertRaises(ValueError):
                    self.store.update({"image_transport": value})
                self.assertNotIn("image_transport", self.store.data)
                self.assertEqual(original, self.path.read_bytes())

    def test_failed_write_cannot_switch_active_mode(self):
        self.store.update({"image_transport": "voice"})
        original = self.path.read_bytes()
        with patch.object(self.store, "_save", side_effect=OSError("synthetic write failure")):
            with self.assertRaises(OSError):
                self.store.update({"image_transport": "conversation"})
        self.assertEqual("voice", self.store.image_transport)
        self.assertEqual(original, self.path.read_bytes())

    def test_unrelated_settings_save_keeps_selected_mode(self):
        self.store.update({"image_transport": "conversation"})
        self.store.update({"image_poll_timeout_secs": 90})
        self.assertEqual("conversation", self.store.image_transport)
        self.assertEqual(90, ConfigStore(self.path).image_poll_timeout_secs)


class ImageTransportSettingsApiTests(unittest.TestCase):
    def test_admin_settings_validate_mode_and_read_it_back(self):
        from fastapi import HTTPException
        from api import system
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text("{}")
            store = ConfigStore(path)
            router = system.create_router("test")
            read = next(r.endpoint for r in router.routes if r.path == "/api/settings" and "GET" in r.methods)
            save = next(r.endpoint for r in router.routes if r.path == "/api/settings" and "POST" in r.methods)
            with patch.object(system, "config", store), patch.object(system, "require_admin") as admin:
                saved = asyncio.run(save(system.SettingsUpdateRequest(image_transport="conversation"), "Bearer test"))
                self.assertEqual("conversation", saved["config"]["image_transport"])
                self.assertEqual("conversation", asyncio.run(read("Bearer test"))["config"]["image_transport"])
                with self.assertRaises(HTTPException) as error:
                    asyncio.run(save(system.SettingsUpdateRequest(image_transport="invalid"), "Bearer test"))
                self.assertEqual(400, error.exception.status_code)
                self.assertEqual("conversation", store.image_transport)
                self.assertGreaterEqual(admin.call_count, 3)
