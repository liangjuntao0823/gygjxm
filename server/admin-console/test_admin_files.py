#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""admin_files 单元测试：白名单、穿越、锁定文件。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import admin_files as af  # noqa: E402


class FileConsoleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        (self.home / "media_v2" / "house").mkdir(parents=True)
        try:
            from PIL import Image
            Image.new("RGB", (320, 240), (38, 99, 235)).save(self.home / "media_v2" / "house" / "a.jpg")
        except Exception:
            (self.home / "media_v2" / "house" / "a.jpg").write_bytes(b"jpg")
        (self.home / "backups_v2").mkdir()
        (self.home / "backups_v2" / "b.db").write_bytes(b"db")
        (self.home / "data").mkdir()
        (self.home / "data" / "notify.json").write_text("{}")
        self.fc = af.FileConsole(self.home)

    def tearDown(self):
        self.tmp.cleanup()

    def test_list_whitelist_and_stats(self):
        out = self.fc.list_dir("media_v2/house")
        self.assertTrue(out["ok"])
        self.assertEqual(out["count"], 1)
        self.assertEqual(out["entries"][0]["type"], "image")
        self.assertGreater(out["dirSize"], 0)

    def test_traversal_and_unknown_root_rejected(self):
        self.assertFalse(self.fc.list_dir("../").get("ok"))
        self.assertEqual(self.fc.list_dir("../")["error"], "bad_path")
        self.assertFalse(self.fc.list_dir("etc").get("ok"))

    def test_locked_file_not_downloadable(self):
        res = self.fc.read_file("data/notify.json")
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "locked")
        out = self.fc.list_dir("")
        # 空路径默认进第一个白名单根目录，绝不暴露服务器根目录
        self.assertTrue(out["ok"])
        self.assertEqual(out["root"], "media_v2")

    def test_thumb_and_house_search(self):
        out = self.fc.thumb_file("media_v2/house/a.jpg")
        self.assertTrue(out.get("ok"), out)
        self.assertTrue(Path(out["path"]).exists())
        hit = self.fc.search("house")
        self.assertTrue(hit["ok"])
        self.assertGreaterEqual(hit["count"], 1)
        self.assertTrue(any("a.jpg" in r["path"] for r in hit["entries"]))

    def test_normal_file_readable(self):
        res = self.fc.read_file("media_v2/house/a.jpg")
        self.assertTrue(res["ok"])
        self.assertEqual(res["mime"], "image/jpeg")


if __name__ == "__main__":
    unittest.main()
