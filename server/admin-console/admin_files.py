#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""公寓管家 · 管理后台 —— 服务器文件管理（只读）

只暴露白名单根目录，禁止 ..、绝对路径和符号链接逃逸；
含密钥/隐私的文件只展示元信息，不预览、不下载。
"""
from __future__ import annotations

import hashlib
import io
import mimetypes
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

ROOT_NAMES = ("media_v2", "backups", "backups_v2", "logs", "data", "public")
DIR_COMMENTS = {
    "media_v2": "房源图片、视频等媒体文件总目录",
    "houses": "房源实拍图片与视频",
    "backups": "旧版数据库与配置备份",
    "backups_v2": "新版完整数据备份",
    "logs": "服务运行、轮询和错误日志",
    "data": "电表、推送、邀请码等业务数据",
    "public": "公开分享页与可直接访问的静态资源",
    "delete-backups": "删除操作前留下的历史备份",
    "thumbs": "图片和视频缩略图缓存",
}
TEXT_EXT = {".txt", ".log", ".json", ".md", ".csv", ".yml", ".yaml", ".ini", ".conf"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".bmp"}
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".webm", ".avi", ".mkv"}
LOCKED_NAMES = {"notify.json", "robot_bindings.json", "public_read_tokens.json",
                "admin.json", "read_tokens.json", "service.json", "tenants.json",
                ".env"}
MAX_PREVIEW = 20 * 1024 * 1024
THUMB_CACHE = Path(tempfile.gettempdir()) / "gygj-admin-thumbs"


def _human(n: int) -> str:
    size = float(max(0, int(n)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.2f} {unit}"
        size /= 1024
    return f"{size:.2f} TB"


def _dir_comment(rel: str, name: str, is_dir: bool) -> str:
    if not is_dir:
        return ""
    parts = [x for x in str(rel or "").replace("\\", "/").split("/") if x]
    if name in DIR_COMMENTS:
        return DIR_COMMENTS[name]
    if len(parts) >= 2 and parts[0] == "media_v2" and parts[1] == "houses":
        return "房源房号媒体目录"
    if parts and parts[0] == "houses":
        return "房源房号媒体目录"
    if parts and parts[0] in ("backups", "backups_v2"):
        return "备份内容目录"
    if parts and parts[0] == "logs":
        return "日志文件目录"
    if parts and parts[0] == "data":
        return "业务数据目录"
    if parts and parts[0] == "public":
        return "公开资源目录"
    return "子目录"


class FileConsole:
    def __init__(self, home: str | Path) -> None:
        self.home = Path(home).expanduser().resolve()
        self.roots = {name: (self.home / name).resolve() for name in ROOT_NAMES}

    def _resolve(self, rel: str) -> tuple[Path | None, str, str]:
        rel = str(rel or "").strip()
        if not rel or rel in ("/", "."):
            rel = ROOT_NAMES[0]
        rel = rel.replace("\\", "/").lstrip("/")
        if ".." in Path(rel).parts:
            return None, "", "bad_path"
        parts = list(Path(rel).parts)
        root = parts[0] if parts else ""
        if root not in self.roots:
            return None, "", "root_not_allowed"
        base = self.roots[root]
        target = base.joinpath(*parts[1:]).resolve()
        try:
            target.relative_to(base)
        except ValueError:
            return None, "", "outside_root"
        return target, root, ""

    def _allowed_dir(self, p: Path) -> bool:
        return p.is_dir() and not p.is_symlink()

    def list_dir(self, rel: str) -> dict[str, Any]:
        target, root, err = self._resolve(rel)
        if err:
            return {"ok": False, "error": err}
        if not exists_ok(target):
            return {"ok": False, "error": "not_found"}
        if not target.is_dir() or target.is_symlink():
            return {"ok": False, "error": "not_a_directory"}
        entries = []
        total_size = 0
        for child in sorted(target.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
            if child.is_symlink():
                continue
            try:
                st = child.stat()
            except OSError:
                continue
            is_dir = child.is_dir()
            size = 0 if is_dir else int(st.st_size)
            total_size += size
            lock = child.name in LOCKED_NAMES
            ext = child.suffix.lower()
            kind = "dir" if is_dir else (
                "image" if ext in IMAGE_EXT else "video" if ext in VIDEO_EXT
                else "text" if ext in TEXT_EXT else "file")
            rel_child = str(Path(rel).joinpath(child.name).as_posix())
            entries.append({
                "name": child.name,
                "path": rel_child,
                "comment": _dir_comment(rel_child, child.name, is_dir),
                "type": kind,
                "size": size,
                "sizeText": _human(size),
                "mtime": int(st.st_mtime),
                "locked": lock,
                "previewable": (not lock and (kind in ("image", "video", "text") or ext in TEXT_EXT)),
                "downloadable": not lock,
                "thumbUrl": ("/admin/api/files/thumb?path=" + urllib_quote(rel_child)
                             if (not lock and kind in ("image", "video")) else ""),
            })
        disk = None
        try:
            du = shutil.disk_usage(str(target))
            disk = {"total": du.total, "used": du.used, "free": du.free,
                    "percent": round(du.used / du.total * 100, 1) if du.total else 0,
                    "totalText": _human(du.total), "freeText": _human(du.free)}
        except OSError:
            pass
        return {"ok": True, "root": root, "path": str(Path(rel).as_posix()),
                "name": target.name, "isRoot": target == self.roots[root],
                "entries": entries, "count": len(entries),
                "dirSize": total_size, "dirSizeText": _human(total_size),
                "disk": disk, "roots": [r for r in ROOT_NAMES if self.roots[r].exists()],
                "lockedNames": sorted(LOCKED_NAMES)}

    def thumb_file(self, rel: str, max_side: int = 180) -> dict[str, Any]:
        """图片/视频缩略图；缓存到 /tmp，按原文件路径+mtime 失效。"""
        target, root, err = self._resolve(rel)
        if err:
            return {"ok": False, "error": err}
        if not exists_ok(target) or not target.is_file() or target.is_symlink():
            return {"ok": False, "error": "not_found"}
        if target.name in LOCKED_NAMES:
            return {"ok": False, "error": "locked"}
        ext = target.suffix.lower()
        kind = "image" if ext in IMAGE_EXT else "video" if ext in VIDEO_EXT else "file"
        if kind not in ("image", "video"):
            return {"ok": False, "error": "not_previewable"}
        try:
            st = target.stat()
        except OSError:
            return {"ok": False, "error": "not_found"}
        key = hashlib.sha1(f"{target}:{st.st_mtime_ns}:{max_side}".encode()).hexdigest()[:24]
        THUMB_CACHE.mkdir(parents=True, exist_ok=True)
        cache = THUMB_CACHE / (key + ".jpg")
        if cache.exists():
            return {"ok": True, "path": cache, "mime": "image/jpeg"}
        if kind == "image":
            try:
                from PIL import Image
                with Image.open(target) as im:
                    im.thumbnail((max_side, max_side))
                    if im.mode not in ("RGB", "L"):
                        im = im.convert("RGB")
                    im.save(cache, "JPEG", quality=78, optimize=True)
            except Exception as exc:
                return {"ok": False, "error": "thumb_failed", "detail": str(exc)[:120]}
        else:
            try:
                tmp = cache.with_suffix(".tmp.jpg")
                subprocess.run([
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-ss", "1", "-i", str(target), "-frames:v", "1",
                    "-vf", f"scale='min({max_side},iw)':-2", str(tmp),
                ], check=True, timeout=20)
                tmp.replace(cache)
            except Exception as exc:
                return {"ok": False, "error": "thumb_failed", "detail": str(exc)[:120]}
        if not cache.exists():
            return {"ok": False, "error": "thumb_failed"}
        return {"ok": True, "path": cache, "mime": "image/jpeg"}

    def search(self, query: str, limit: int = 100) -> dict[str, Any]:
        """按文件名/路径搜索白名单根目录，房号目录与媒体文件名都能命中。"""
        q = str(query or "").strip().lower()
        if not q:
            return {"ok": False, "error": "query_required"}
        try:
            limit = max(1, min(int(limit), 200))
        except (TypeError, ValueError):
            limit = 100
        rows: list[dict[str, Any]] = []
        for name, base in self.roots.items():
            if not base.exists():
                continue
            for dirpath, dirnames, filenames in os.walk(base):
                dirnames[:] = [d for d in dirnames if not os.path.islink(os.path.join(dirpath, d))][:80]
                for fn in filenames:
                    full = Path(dirpath) / fn
                    if full.is_symlink():
                        continue
                    rel = full.relative_to(self.home).as_posix()
                    if q not in rel.lower():
                        continue
                    try:
                        st = full.stat()
                    except OSError:
                        continue
                    ext = full.suffix.lower()
                    kind = "image" if ext in IMAGE_EXT else "video" if ext in VIDEO_EXT else (
                        "text" if ext in TEXT_EXT else "file")
                    lock = fn in LOCKED_NAMES
                    rows.append({
                        "name": fn, "path": rel, "type": kind,
                        "size": int(st.st_size), "sizeText": _human(int(st.st_size)),
                        "mtime": int(st.st_mtime), "locked": lock,
                        "previewable": (not lock and kind in ("image", "video", "text")),
                        "downloadable": not lock,
                        "thumbUrl": ("/admin/api/files/thumb?path=" + urllib_quote(rel)
                                     if (not lock and kind in ("image", "video")) else ""),
                    })
                    if len(rows) >= limit:
                        break
                if len(rows) >= limit:
                    break
            if len(rows) >= limit:
                break
        return {"ok": True, "query": q, "entries": rows, "count": len(rows),
                "roots": [r for r in ROOT_NAMES if self.roots[r].exists()],
                "limit": limit}

    def read_file(self, rel: str, inline: bool = False) -> dict[str, Any]:
        """返回文件字节、MIME、下载名；locked 文件拒绝。"""
        target, _root, err = self._resolve(rel)
        if err:
            return {"ok": False, "error": err}
        if not exists_ok(target) or not target.is_file() or target.is_symlink():
            return {"ok": False, "error": "not_found"}
        if target.name in LOCKED_NAMES:
            return {"ok": False, "error": "locked"}
        size = target.stat().st_size
        mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        ext = target.suffix.lower()
        kind = "image" if ext in IMAGE_EXT else "video" if ext in VIDEO_EXT else (
            "text" if ext in TEXT_EXT else "file")
        # 文本预览一次性读入，仍限制大小；图片/视频/下载交给 HTTP Range 流式响应，
        # 不能因视频超过 20MB 就同时阻断预览和下载。
        if inline and kind == "text" and size > MAX_PREVIEW:
            return {"ok": False, "error": "too_large", "size": size}
        return {"ok": True, "path": target, "name": target.name,
                "mime": mime, "size": size, "inline": bool(inline), "kind": kind}


def exists_ok(p: Path) -> bool:
    try:
        return p.exists()
    except OSError:
        return False


def urllib_quote(value: str) -> str:
    import urllib.parse
    return urllib.parse.quote(str(value), safe="")
