"""关闭图库时，交付 URL 仍可用，但不能再进入永久图库或远端存储。"""
from __future__ import annotations

import base64
import io
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, PropertyMock, patch
from urllib.parse import urlparse

os.environ.setdefault("CHATGPT2API_AUTH_KEY", "isolated-image-management-test-key")

from fastapi import HTTPException
from PIL import Image

from services import image_service, image_storage_service as storage_module
from services.config import config
from services.image_storage_service import ImageStorageService
from services.protocol import conversation


class ImageManagementDisabledTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.images = self.root / "images"
        self.thumbnails = self.root / "image_thumbnails"
        self.images.mkdir()
        self.thumbnails.mkdir()
        self.store = ImageStorageService(self.root / "image_index.json")
        self.enabled = self.enterContext(patch.object(
            type(config), "image_management_enabled", new_callable=PropertyMock, return_value=False))
        self.enterContext(patch.object(type(config), "images_dir", new_callable=PropertyMock, return_value=self.images))
        self.enterContext(patch.object(type(config), "image_thumbnails_dir", new_callable=PropertyMock, return_value=self.thumbnails))
        self.enterContext(patch.object(config, "cleanup_old_images"))
        self.settings = self.enterContext(patch.object(config, "get_image_storage_settings", return_value={
            "enabled": False, "mode": "local", "public_base_url": "",
        }))
        self.enterContext(patch.object(conversation, "image_storage_service", self.store))
        self.enterContext(patch.object(image_service, "image_storage_service", self.store))
        output = io.BytesIO()
        Image.new("RGB", (8, 6), "blue").save(output, "PNG")
        self.png = output.getvalue()
        self.encoded = base64.b64encode(self.png).decode("ascii")

    def physical_path(self, stored):
        if self.store.has_local(stored.rel):
            return self.images / stored.rel
        return self.root / "image_delivery" / Path(stored.rel).name

    def test_disabled_url_delivery_does_not_write_gallery_or_index(self):
        result = conversation.format_image_result(
            [{"b64_json": self.encoded}], "synthetic prompt", "url", "https://example.test")
        self.assertTrue(result["data"][0]["url"].startswith("https://example.test/images/"))
        self.assertFalse(self.store.index_file.exists())
        self.assertEqual([], list(self.images.rglob("*.png")))
        self.assertEqual([], self.store.list_items("https://example.test"))

    def test_disabled_base64_response_does_not_store_any_image(self):
        result = conversation.format_image_result(
            [{"b64_json": self.encoded}], "synthetic prompt", "b64_json", "https://example.test")
        self.assertEqual(self.encoded, result["data"][0]["b64_json"])
        self.assertNotIn("url", result["data"][0])
        self.assertEqual([], list(self.root.rglob("*.png")))
        self.assertFalse(self.store.index_file.exists())

    def test_disabled_delivery_never_uploads_to_configured_webdav(self):
        self.settings.return_value = {"enabled": True, "mode": "both", "public_base_url": "https://cdn.example.test"}
        with patch.object(storage_module, "WebDAVClient") as remote:
            remote.return_value.put.return_value = "https://dav.example.test/image.png"
            stored = self.store.save(self.png, "https://example.test")
        remote.assert_not_called()
        self.assertTrue(stored.url.startswith("https://example.test/images/"))
        self.assertEqual(self.png, self.store.get_bytes(stored.rel))

    def test_reenabling_management_does_not_import_delivery_cache(self):
        stored = self.store.save(self.png, "https://example.test")
        self.enabled.return_value = True
        self.assertEqual([], self.store.list_items("https://example.test"))
        self.assertEqual(self.png, self.store.get_bytes(stored.rel))
        self.assertFalse(self.store.index_file.exists())

    def test_enabled_management_still_saves_normal_gallery(self):
        self.enabled.return_value = True
        stored = self.store.save(self.png, "https://example.test")
        self.assertTrue(self.store.index_file.exists())
        self.assertTrue((self.images / stored.rel).is_file())
        self.assertEqual([stored.rel], [x["rel"] for x in self.store.list_items("https://example.test")])

    def test_delivery_urls_are_random_and_downloadable_without_client_cache(self):
        with patch.object(storage_module.time, "time", return_value=1000):
            first = self.store.save(self.png, "https://example.test")
            second = self.store.save(self.png, "https://example.test")
            self.assertNotEqual(first.rel, second.rel)
            self.assertRegex(first.rel, r"^_delivery/[a-f0-9]{64}\.png$")
            response = image_service.get_image_response(urlparse(first.url).path.removeprefix("/images/"))
            self.assertEqual(200, response.status_code)
            self.assertEqual(self.png, response.body)
            self.assertIn("no-store", response.headers["cache-control"])

    def test_expired_delivery_url_returns_404_and_removes_file(self):
        stored = self.store.save(self.png, "https://example.test")
        path = self.physical_path(stored)
        expired = time.time() - 3601
        os.utime(path, (expired, expired))
        with self.assertRaises(HTTPException) as caught:
            self.store.get_bytes(stored.rel)
        self.assertEqual(404, caught.exception.status_code)
        self.assertFalse(path.exists())

    def test_delivery_url_cannot_generate_persistent_thumbnail(self):
        stored = self.store.save(self.png, "https://example.test")
        with self.assertRaises(HTTPException) as caught:
            image_service.ensure_thumbnail(stored.rel)
        self.assertEqual(404, caught.exception.status_code)
        self.assertEqual([], list(self.thumbnails.rglob("*.png")))

    def test_existing_cleanup_worker_reaps_expired_delivery_files(self):
        stored = self.store.save(self.png, "https://example.test")
        path = self.physical_path(stored)
        expired = time.time() - 3601
        os.utime(path, (expired, expired))
        stop = Mock()
        stop.wait.side_effect = [False, True]
        with patch.object(image_service.shutil, "disk_usage", return_value=Mock(free=10**12)):
            image_service._auto_cleanup_worker(stop)
        self.assertFalse(path.exists())

    def test_disabled_delivery_preserves_existing_gallery(self):
        self.enabled.return_value = True
        managed = self.store.save(self.png, "https://example.test")
        index_before = self.store.index_file.read_bytes()
        self.enabled.return_value = False
        temporary = self.store.save(self.png, "https://example.test")
        self.assertEqual(index_before, self.store.index_file.read_bytes())
        self.assertEqual([managed.rel], [x["rel"] for x in self.store.list_items("https://example.test")])
        self.assertTrue((self.images / managed.rel).is_file())
        self.assertNotEqual(managed.rel, temporary.rel)

    def test_temporary_reader_rejects_invalid_paths_and_symlinks(self):
        stored = self.store.save(self.png, "https://example.test")
        for rel in ["_delivery/../image_index.json", "_delivery/not-a-token.png", "_delivery/" + "a" * 64 + ".jpg"]:
            with self.subTest(rel=rel), self.assertRaises(HTTPException) as caught:
                self.store.get_bytes(rel)
            self.assertEqual(404, caught.exception.status_code)
        path = self.physical_path(stored)
        path.unlink()
        target = self.root / "outside.png"
        target.write_bytes(self.png)
        path.symlink_to(target)
        with self.assertRaises(HTTPException) as caught:
            self.store.get_bytes(stored.rel)
        self.assertEqual(404, caught.exception.status_code)
        self.assertEqual(self.png, target.read_bytes())

    def test_delivery_downloads_keep_no_store_and_management_can_still_use_webdav(self):
        stored = self.store.save(self.png, "https://example.test")
        response = image_service.get_image_download_response(stored.rel)
        self.assertEqual(self.png, response.body)
        self.assertIn("no-store", response.headers["cache-control"])
        self.enabled.return_value = True
        self.settings.return_value = {"enabled": True, "mode": "webdav", "public_base_url": ""}
        with patch.object(storage_module, "WebDAVClient") as remote:
            remote.return_value.put.return_value = "https://dav.example.test/image.png"
            managed = self.store.save(self.png, "https://example.test")
            remote.return_value.put.assert_called_once_with(managed.rel, self.png)
        self.assertTrue(self.store.index_file.exists())


if __name__ == "__main__":
    unittest.main()
