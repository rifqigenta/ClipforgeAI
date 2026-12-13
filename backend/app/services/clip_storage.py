import json
import hashlib
import hmac
import os
import re
import secrets
import stat
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import BinaryIO, Callable, Iterator
from uuid import uuid4


CLIP_FILENAME_PATTERN = re.compile(r"^[0-9a-f]{32}\.mp4$")
RETENTION_ENVIRONMENT_VARIABLE = "CLIPFORGE_CLIP_RETENTION_DAYS"
MAX_RETENTION_DAYS = 36500
OWNERSHIP_SCHEMA_VERSION = 2
OWNERSHIP_KEY_NAME = ".clipforge-ownership.key"
OWNERSHIP_KEY_BYTES = 32
MAX_OWNERSHIP_SIDECAR_BYTES = 16 * 1024


class InvalidClipFilename(ValueError):
    pass


class ClipOutputNotFound(FileNotFoundError):
    pass


class ClipOutputBusy(RuntimeError):
    pass


class ClipStorageUnavailable(RuntimeError):
    pass


class InvalidByteRange(ValueError):
    pass


class ClipReadHandle:
    def __init__(self, store: "ClipOutputStore", filename: str, file: BinaryIO, size_bytes: int):
        self.filename = filename
        self.file = file
        self.size_bytes = size_bytes
        self._store = store
        self._closed = False

    def close(self) -> None:
        self._store._close_reader(self)


class ClipOutputStore:
    """Manage clips with persistent sidecar ownership records."""

    def __init__(self, directory: Path | Callable[[], Path]) -> None:
        self._directory = directory
        self._lock = RLock()
        self._writers: set[str] = set()
        self._readers: dict[str, int] = {}
        self._published_identities: dict[str, os.stat_result] = {}

    @staticmethod
    def is_managed_filename(filename: str) -> bool:
        return isinstance(filename, str) and bool(CLIP_FILENAME_PATTERN.fullmatch(filename))

    @staticmethod
    def ownership_filename(filename: str) -> str:
        return f".{filename}.clipforge.json"

    @contextmanager
    def writing(self, filename: str | None = None) -> Iterator[Path]:
        """Reserve a unique destination and register ownership only on clean exit."""
        with self._lock:
            root = self._get_root(create=True)
            if filename is None:
                # Retry if an output or in-process reservation already uses this UUID.
                for _ in range(10):
                    candidate = f"{uuid4().hex}.mp4"
                    if candidate in self._writers or candidate in self._readers:
                        continue
                    collision = False
                    for existing_path in (
                        root / candidate,
                        root / self.ownership_filename(candidate),
                    ):
                        try:
                            existing_path.lstat()
                            collision = True
                            break
                        except FileNotFoundError:
                            continue
                        except OSError as error:
                            raise ClipStorageUnavailable("Clip storage is unavailable.") from error
                    if not collision:
                        filename = candidate
                        break
                if filename is None:
                    raise ClipStorageUnavailable("Could not reserve a unique clip filename.")
            if not self.is_managed_filename(filename):
                raise InvalidClipFilename("Invalid generated clip filename.")
            target = root / filename
            if filename in self._writers or filename in self._readers:
                raise ClipOutputBusy("Generated clip is currently in use.")
            try:
                target.lstat()
            except FileNotFoundError:
                pass
            except OSError as error:
                raise ClipStorageUnavailable("Clip storage is unavailable.") from error
            else:
                raise ClipStorageUnavailable("Generated clip target already exists.")
            self._writers.add(filename)

        succeeded = False
        try:
            yield target
            succeeded = True
        except BaseException:
            published_info = self._take_published_identity(filename)
            if published_info is not None:
                self._remove_if_same(root, filename, published_info)
            raise
        finally:
            try:
                if succeeded:
                    published_info = self._take_published_identity(filename)
                    try:
                        self._register_ownership(root, filename, target, published_info)
                    except BaseException:
                        if published_info is not None:
                            self._remove_if_same(root, filename, published_info)
                        raise
            finally:
                with self._lock:
                    self._writers.discard(filename)

    def record_published_identity(self, filename: str, info: os.stat_result) -> None:
        """Record the inode linked to the final name by video_service.create_clip."""
        with self._lock:
            if filename not in self._writers or not stat.S_ISREG(info.st_mode):
                raise ClipStorageUnavailable("Could not record generated clip publication.")
            self._published_identities[filename] = info

    def _take_published_identity(self, filename: str) -> os.stat_result | None:
        with self._lock:
            return self._published_identities.pop(filename, None)

    def list_clips(self, limit: int = 100, offset: int = 0) -> dict:
        if limit < 1 or limit > 500 or offset < 0:
            raise ValueError("Invalid clip pagination values.")
        with self._lock:
            root = self._get_root(create=False)
            try:
                root_info = root.stat()
            except FileNotFoundError:
                return {"clips": [], "total": 0, "limit": limit, "offset": offset}
            except OSError as error:
                raise ClipStorageUnavailable("Clip storage is unavailable.") from error
            if not stat.S_ISDIR(root_info.st_mode):
                raise ClipStorageUnavailable("Clip storage is unavailable.")

            clips = []
            try:
                with os.scandir(root) as entries:
                    for entry in entries:
                        name = entry.name
                        if not self.is_managed_filename(name) or name in self._writers:
                            continue
                        try:
                            # DirEntry.stat on Windows may omit stable file IDs; use lstat.
                            info = (root / name).lstat()
                            if not stat.S_ISREG(info.st_mode) or not self._has_valid_ownership(root, name, info):
                                continue
                            created = getattr(info, "st_birthtime", info.st_ctime)
                            created_at = datetime.fromtimestamp(created, timezone.utc).isoformat()
                        except (OSError, RuntimeError, ValueError, OverflowError):
                            continue
                        clips.append({
                            "filename": name,
                            "size_bytes": info.st_size,
                            "created_at": created_at,
                            "media_type": "video/mp4",
                            "_sort_time": created,
                        })
            except OSError as error:
                raise ClipStorageUnavailable("Clip storage is unavailable.") from error

            clips.sort(key=lambda clip: (clip["_sort_time"], clip["filename"]), reverse=True)
            total = len(clips)
            page = clips[offset : offset + limit]
            for clip in page:
                clip.pop("_sort_time", None)
            return {"clips": page, "total": total, "limit": limit, "offset": offset}

    def open_for_read(self, filename: str) -> ClipReadHandle:
        if not self.is_managed_filename(filename):
            raise InvalidClipFilename("Invalid generated clip filename.")
        with self._lock:
            if filename in self._writers:
                raise ClipOutputBusy("Generated clip is currently being written.")
            root = self._get_root(create=False)
            path, info = self._resolve_owned(root, filename)
            self._readers[filename] = self._readers.get(filename, 0) + 1
            descriptor = None
            try:
                flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
                if os.open in getattr(os, "supports_dir_fd", set()):
                    with self._open_directory(root) as root_fd:
                        descriptor = os.open(filename, flags, dir_fd=root_fd)
                else:
                    descriptor = os.open(path, flags)
                opened_info = os.fstat(descriptor)
                current_info = path.lstat()
                if (
                    not stat.S_ISREG(opened_info.st_mode)
                    or not stat.S_ISREG(current_info.st_mode)
                    or not os.path.samestat(opened_info, current_info)
                    or opened_info.st_size != info.st_size
                    or opened_info.st_mtime_ns != info.st_mtime_ns
                    or opened_info.st_dev != info.st_dev
                    or opened_info.st_ino != info.st_ino
                ):
                    raise ClipOutputNotFound("Generated clip not found.")
                file = os.fdopen(descriptor, "rb")
                descriptor = None
                return ClipReadHandle(self, filename, file, opened_info.st_size)
            except FileNotFoundError as error:
                self._decrement_reader(filename)
                raise ClipOutputNotFound("Generated clip not found.") from error
            except OSError as error:
                self._decrement_reader(filename)
                if isinstance(error, PermissionError):
                    raise ClipStorageUnavailable("Generated clip is unavailable.") from error
                raise ClipOutputNotFound("Generated clip not found.") from error
            except Exception:
                self._decrement_reader(filename)
                raise
            finally:
                if descriptor is not None:
                    os.close(descriptor)

    def delete(self, filename: str) -> None:
        if not self.is_managed_filename(filename):
            raise InvalidClipFilename("Invalid generated clip filename.")
        with self._lock:
            if filename in self._writers or self._readers.get(filename, 0):
                raise ClipOutputBusy("Generated clip is currently in use.")
            root = self._get_root(create=False)
            self._resolve_owned(root, filename)
            self._unlink_owned(root, filename)

    def cleanup(self, retention_days: int | None) -> int:
        if (
            retention_days is None
            or not isinstance(retention_days, int)
            or isinstance(retention_days, bool)
            or retention_days <= 0
            or retention_days > MAX_RETENTION_DAYS
        ):
            return 0
        cutoff = time.time() - retention_days * 24 * 60 * 60
        deleted = 0
        with self._lock:
            root = self._get_root(create=False)
            try:
                root_info = root.stat()
            except FileNotFoundError:
                return 0
            except OSError as error:
                raise ClipStorageUnavailable("Clip storage is unavailable.") from error
            if not stat.S_ISDIR(root_info.st_mode):
                raise ClipStorageUnavailable("Clip storage is unavailable.")
            try:
                with os.scandir(root) as entries:
                    for entry in entries:
                        name = entry.name
                        if not self.is_managed_filename(name):
                            continue
                        if name in self._writers or self._readers.get(name, 0):
                            continue
                        try:
                            info = (root / name).lstat()
                            if (
                                not stat.S_ISREG(info.st_mode)
                                or info.st_mtime >= cutoff
                                or not self._has_valid_ownership(root, name, info)
                            ):
                                continue
                            self._unlink_owned(root, name)
                            deleted += 1
                        except (ClipOutputNotFound, FileNotFoundError, PermissionError, OSError, RuntimeError, ValueError):
                            continue
            except OSError as error:
                raise ClipStorageUnavailable("Clip storage is unavailable.") from error
        return deleted

    def contains(self, filename: str) -> bool:
        try:
            with self._lock:
                root = self._get_root(create=False)
                self._resolve_owned(root, filename)
            return True
        except (InvalidClipFilename, ClipOutputNotFound, ClipStorageUnavailable):
            return False

    @staticmethod
    def configured_retention_days() -> int | None:
        value = os.getenv(RETENTION_ENVIRONMENT_VARIABLE, "0").strip()
        try:
            days = int(value)
        except ValueError:
            return None
        return days if 0 < days <= MAX_RETENTION_DAYS else None

    def _register_ownership(
        self,
        root: Path,
        filename: str,
        target: Path,
        published_info: os.stat_result | None = None,
    ) -> None:
        try:
            info = target.lstat()
            if (
                not stat.S_ISREG(info.st_mode)
                or target.resolve(strict=True).parent != root
                or (published_info is not None and not self._same_file_snapshot(info, published_info))
            ):
                raise OSError("Published clip is not a regular file in clip storage.")
            record = {
                "schema_version": OWNERSHIP_SCHEMA_VERSION,
                "filename": filename,
                "size_bytes": info.st_size,
                "mtime_ns": info.st_mtime_ns,
                "device": info.st_dev,
                "file_id": info.st_ino,
            }
            record["signature"] = self._sign_record(root, record)
            self._publish_record(root, filename, record)
        except (OSError, RuntimeError, ValueError) as error:
            raise ClipStorageUnavailable("Could not register generated clip ownership.") from error

    @staticmethod
    def _canonical_record(record: dict) -> bytes:
        unsigned = {key: value for key, value in record.items() if key != "signature"}
        return json.dumps(
            unsigned,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        ).encode("ascii")

    def _sign_record(self, root: Path, record: dict) -> str:
        key = self._load_or_create_key(root)
        return hmac.new(key, self._canonical_record(record), hashlib.sha256).hexdigest()

    def _load_or_create_key(self, root: Path) -> bytes:
        key_path = root.parent / OWNERSHIP_KEY_NAME
        try:
            try:
                return self._read_key(key_path)
            except FileNotFoundError:
                if self._has_ownership_sidecars(root):
                    raise ClipStorageUnavailable(
                        "Clip ownership key is missing while ownership records exist."
                    )

            temp_path = None
            try:
                fd, temp_name = tempfile.mkstemp(
                    prefix=".clipforge-key-", suffix=".partial", dir=root.parent
                )
                temp_path = Path(temp_name)
                if os.name != "nt":
                    try:
                        os.fchmod(fd, 0o600)
                    except BaseException:
                        os.close(fd)
                        raise
                with os.fdopen(fd, "wb") as output:
                    output.write(secrets.token_bytes(OWNERSHIP_KEY_BYTES))
                    output.flush()
                    os.fsync(output.fileno())
                try:
                    os.link(temp_path, key_path)
                except FileExistsError:
                    # Another process initialized the key first; use that winner.
                    return self._read_key(key_path)
                return self._read_key(key_path)
            finally:
                if temp_path is not None:
                    try:
                        temp_path.unlink(missing_ok=True)
                    except OSError:
                        pass
        except ClipStorageUnavailable:
            raise
        except (OSError, RuntimeError, ValueError) as error:
            raise ClipStorageUnavailable("Clip ownership key is unavailable.") from error

    @staticmethod
    def _read_key(key_path: Path) -> bytes:
        descriptor = None
        try:
            before = key_path.lstat()
            if not stat.S_ISREG(before.st_mode):
                raise OSError("Ownership key is not a regular file.")
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
            descriptor = os.open(key_path, flags)
            opened = os.fstat(descriptor)
            if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(before, opened):
                raise OSError("Ownership key changed while opening.")
            if os.name != "nt" and stat.S_IMODE(opened.st_mode) & 0o077:
                os.fchmod(descriptor, 0o600)
                opened = os.fstat(descriptor)
                if stat.S_IMODE(opened.st_mode) & 0o077:
                    raise OSError("Ownership key permissions are too broad.")
            chunks = bytearray()
            while len(chunks) <= OWNERSHIP_KEY_BYTES:
                chunk = os.read(descriptor, OWNERSHIP_KEY_BYTES + 1 - len(chunks))
                if not chunk:
                    break
                chunks.extend(chunk)
            key = bytes(chunks)
            if len(key) != OWNERSHIP_KEY_BYTES:
                raise OSError("Ownership key has an invalid size.")
            return key
        finally:
            if descriptor is not None:
                os.close(descriptor)

    @staticmethod
    def _has_ownership_sidecars(root: Path) -> bool:
        try:
            with os.scandir(root) as entries:
                return any(entry.name.endswith(".clipforge.json") for entry in entries)
        except FileNotFoundError:
            return False

    def _publish_record(self, root: Path, filename: str, record: dict) -> None:
        sidecar = root / self.ownership_filename(filename)
        temp_path = None
        try:
            fd, temp_name = tempfile.mkstemp(prefix=".clipforge-record-", suffix=".partial", dir=root)
            temp_path = Path(temp_name)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as output:
                json.dump(record, output, sort_keys=True, separators=(",", ":"))
                output.flush()
                os.fsync(output.fileno())
            # Hard-link publication is atomic and fails rather than replacing a record.
            os.link(temp_path, sidecar)
        except OSError as error:
            raise ClipStorageUnavailable("Could not register generated clip ownership.") from error
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _resolve_owned(self, root: Path, filename: str) -> tuple[Path, os.stat_result]:
        if not self.is_managed_filename(filename):
            raise InvalidClipFilename("Invalid generated clip filename.")
        path = root / filename
        try:
            info = path.lstat()
        except FileNotFoundError as error:
            raise ClipOutputNotFound("Generated clip not found.") from error
        except OSError as error:
            raise ClipStorageUnavailable("Generated clip is unavailable.") from error
        if not stat.S_ISREG(info.st_mode):
            raise ClipOutputNotFound("Generated clip not found.")
        try:
            if path.resolve(strict=True).parent != root or not self._has_valid_ownership(root, filename, info):
                raise ClipOutputNotFound("Generated clip not found.")
        except (OSError, RuntimeError, ValueError) as error:
            raise ClipOutputNotFound("Generated clip not found.") from error
        return path, info

    def _has_valid_ownership(self, root: Path, filename: str, info: os.stat_result | None = None) -> bool:
        if info is None:
            try:
                info = (root / filename).lstat()
            except OSError:
                return False
        sidecar = root / self.ownership_filename(filename)
        descriptor = None
        try:
            record_info = sidecar.lstat()
            if not stat.S_ISREG(record_info.st_mode) or sidecar.resolve(strict=True).parent != root:
                return False
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
            if os.open in getattr(os, "supports_dir_fd", set()):
                with self._open_directory(root) as root_fd:
                    descriptor = os.open(self.ownership_filename(filename), flags, dir_fd=root_fd)
            else:
                descriptor = os.open(sidecar, flags)
            opened_info = os.fstat(descriptor)
            if not stat.S_ISREG(opened_info.st_mode) or not os.path.samestat(record_info, opened_info):
                return False
            with os.fdopen(descriptor, "rb") as source:
                descriptor = None
                raw_record = source.read(MAX_OWNERSHIP_SIDECAR_BYTES + 1)
            if len(raw_record) > MAX_OWNERSHIP_SIDECAR_BYTES:
                return False
            record = json.loads(raw_record.decode("utf-8"))
            if not self._matches_record(info, record, filename):
                return False
            signature = record["signature"]
            expected = hmac.new(
                self._load_or_create_key(root),
                self._canonical_record(record),
                hashlib.sha256,
            ).hexdigest()
            return hmac.compare_digest(signature, expected)
        except (OSError, UnicodeError, json.JSONDecodeError, RuntimeError, ValueError, TypeError):
            return False
        finally:
            if descriptor is not None:
                os.close(descriptor)

    @staticmethod
    def _matches_record(info: os.stat_result, record: dict, filename: str | None = None) -> bool:
        if not isinstance(record, dict):
            return False
        expected_keys = {
            "schema_version", "filename", "size_bytes", "mtime_ns", "device", "file_id", "signature"
        }
        if set(record) != expected_keys:
            return False
        if filename is not None and record.get("filename") != filename:
            return False
        signature = record.get("signature")
        if not isinstance(signature, str) or not re.fullmatch(r"[0-9a-f]{64}", signature):
            return False
        return (
            type(record.get("schema_version")) is int
            and record["schema_version"] == OWNERSHIP_SCHEMA_VERSION
            and type(record.get("size_bytes")) is int
            and record["size_bytes"] == info.st_size
            and type(record.get("mtime_ns")) is int
            and record["mtime_ns"] == info.st_mtime_ns
            and type(record.get("device")) is int
            and record["device"] == info.st_dev
            and type(record.get("file_id")) is int
            and record["file_id"] == info.st_ino
        )

    def _unlink_owned(self, root: Path, filename: str) -> None:
        path, expected = self._resolve_owned(root, filename)
        try:
            if os.unlink in getattr(os, "supports_dir_fd", set()):
                with self._open_directory(root) as root_fd:
                    current = os.stat(filename, dir_fd=root_fd, follow_symlinks=False)
                    if not os.path.samestat(expected, current) or not stat.S_ISREG(current.st_mode):
                        raise ClipOutputNotFound("Generated clip not found.")
                    os.unlink(filename, dir_fd=root_fd)
                    try:
                        os.unlink(self.ownership_filename(filename), dir_fd=root_fd)
                    except OSError:
                        # The output is already gone; an orphaned record cannot own a file.
                        pass
            else:
                current = path.lstat()
                if not os.path.samestat(expected, current) or not stat.S_ISREG(current.st_mode):
                    raise ClipOutputNotFound("Generated clip not found.")
                path.unlink()
                try:
                    (root / self.ownership_filename(filename)).unlink(missing_ok=True)
                except OSError:
                    # A leftover sidecar cannot own a missing output and is harmless.
                    pass
        except FileNotFoundError as error:
            raise ClipOutputNotFound("Generated clip not found.") from error
        except ClipOutputNotFound:
            raise
        except OSError as error:
            raise ClipStorageUnavailable("Unable to delete generated clip.") from error

    def _remove_if_same(self, root: Path, filename: str, expected: os.stat_result) -> bool:
        """Best-effort rollback of this render, only when its published file ID remains."""
        if os.unlink not in getattr(os, "supports_dir_fd", set()):
            # Windows has no portable conditional, handle-relative unlink in this module.
            return False
        try:
            with self._open_directory(root) as root_fd:
                current = os.stat(filename, dir_fd=root_fd, follow_symlinks=False)
                if not self._same_file_snapshot(current, expected):
                    return False
                os.unlink(filename, dir_fd=root_fd)
            return True
        except (FileNotFoundError, OSError, RuntimeError, ValueError):
            return False

    @staticmethod
    def _same_file_snapshot(current: os.stat_result, expected: os.stat_result) -> bool:
        return (
            stat.S_ISREG(current.st_mode)
            and os.path.samestat(current, expected)
            and current.st_size == expected.st_size
            and current.st_mtime_ns == expected.st_mtime_ns
            and current.st_dev == expected.st_dev
            and current.st_ino == expected.st_ino
        )

    @staticmethod
    @contextmanager
    def _open_directory(root: Path) -> Iterator[int]:
        """Open each POSIX path component without following symlinks when supported."""
        if os.name == "nt" or os.open not in getattr(os, "supports_dir_fd", set()):
            raise OSError("Directory-relative operations are unavailable.")
        directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        current = os.open(root.anchor or os.sep, directory_flags)
        try:
            for component in root.parts[1:]:
                next_fd = os.open(component, directory_flags, dir_fd=current)
                os.close(current)
                current = next_fd
            yield current
        finally:
            os.close(current)

    def _get_root(self, create: bool) -> Path:
        try:
            configured = self._directory() if callable(self._directory) else self._directory
            lexical_root = Path(os.path.abspath(configured))
            self._assert_no_link_components(lexical_root)
            if create:
                lexical_root.mkdir(parents=True, exist_ok=True)
                self._assert_no_link_components(lexical_root)
            root = lexical_root.resolve(strict=False)
            if lexical_root.exists() and not root.is_dir():
                raise OSError("Clip storage is not a directory.")
            return root
        except (OSError, RuntimeError, ValueError) as error:
            raise ClipStorageUnavailable("Clip storage is unavailable.") from error

    @staticmethod
    def _assert_no_link_components(path: Path) -> None:
        components = [path, *path.parents]
        for component in reversed(components):
            if component.is_symlink():
                raise OSError("Clip storage contains a symbolic link.")
            is_junction = getattr(component, "is_junction", None)
            if is_junction is not None and is_junction():
                raise OSError("Clip storage contains a junction.")

    def _close_reader(self, handle: ClipReadHandle) -> None:
        with self._lock:
            if handle._closed:
                return
            handle._closed = True
            try:
                handle.file.close()
            finally:
                self._decrement_reader(handle.filename)

    def _decrement_reader(self, filename: str) -> None:
        count = self._readers.get(filename, 0)
        if count <= 1:
            self._readers.pop(filename, None)
        else:
            self._readers[filename] = count - 1


def parse_byte_range(value: str | None, size_bytes: int) -> tuple[int, int] | None:
    """Parse one RFC-style byte range; unsupported or unsatisfiable ranges fail closed."""
    if value is None:
        return None
    if size_bytes <= 0 or not value.startswith("bytes=") or "," in value:
        raise InvalidByteRange("Invalid byte range.")
    spec = value[6:].strip()
    if spec.count("-") != 1:
        raise InvalidByteRange("Invalid byte range.")
    first, last = spec.split("-", 1)
    if (first and not first.isdecimal()) or (last and not last.isdecimal()):
        raise InvalidByteRange("Invalid byte range.")
    try:
        if not first:
            suffix_length = int(last)
            if suffix_length <= 0:
                raise ValueError
            start, end = max(0, size_bytes - suffix_length), size_bytes - 1
        else:
            start = int(first)
            end = int(last) if last else size_bytes - 1
            if start < 0 or end < start:
                raise ValueError
            end = min(end, size_bytes - 1)
    except ValueError as error:
        raise InvalidByteRange("Invalid byte range.") from error
    if start >= size_bytes:
        raise InvalidByteRange("Invalid byte range.")
    return start, end
