"""Controlled adapter between validated editing jobs and the isolated renderer CLI."""

import errno
import json
import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from app.services.clip_storage import (
    ClipOutputNotFound,
    ClipOutputStore,
    ClipStorageUnavailable,
    InvalidClipFilename,
)
from app.services.job_manager import JobCancelled, JobControl
from app.services.media_asset_library import LocalAssetLibrary
from app.services.resource_limiter import MediaResourceLimiter, ResourceWaitCancelled
from app.services.video_service import MAX_RENDER_OUTPUT_BYTES, get_video_duration, has_video_stream


logger = logging.getLogger(__name__)
MAX_EDITING_DURATION_SECONDS = 90.0
RENDER_TIMEOUT_SECONDS = 330.0
MAX_STDOUT_BYTES = 64 * 1024
MAX_DIAGNOSTIC_BYTES = 8 * 1024
MAX_RENDER_PLAN_BYTES = 4 * 1024 * 1024
MAX_STAGED_ASSET_BYTES = 512 * 1024 * 1024
MINIMUM_NODE_VERSION = (20, 10, 0)
PROCESS_POLL_SECONDS = 0.1
TERMINATE_GRACE_SECONDS = 2.0
CANCELLATION_CLEANUP_SECONDS = 30.0
JOB_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")


class EditingRenderError(RuntimeError):
    pass


class InvalidEditingInput(EditingRenderError):
    public_message = "Invalid input clip."


class RendererUnavailable(EditingRenderError):
    public_message = "Renderer unavailable."


class RenderTimedOut(EditingRenderError):
    public_message = "Render timed out."


class RenderFailed(EditingRenderError):
    public_message = "Render failed."


class MissingApprovedAsset(RenderFailed):
    """An asset disappeared or lost approval after the plan was created."""


class OutputRegistrationFailed(EditingRenderError):
    public_message = "Output registration failed."


class _BoundedCapture:
    def __init__(self, limit: int):
        self.limit = limit
        self.data = bytearray()
        self.total = 0
        self.exceeded = threading.Event()
        self.lock = threading.Lock()

    def read_from(self, stream) -> None:
        try:
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    return
                with self.lock:
                    self.total += len(chunk)
                    if len(self.data) < self.limit:
                        self.data.extend(chunk[: self.limit - len(self.data)])
                    if self.total > self.limit:
                        self.exceeded.set()
        finally:
            stream.close()


def renderer_paths(renderer_root: Path | None = None) -> tuple[Path, Path, Path]:
    root = (renderer_root or Path(__file__).resolve().parents[3] / "renderer").resolve()
    entry = root / "dist" / "src" / "cli.js"
    workspace = root / "workspace"
    return root, entry, workspace


def _find_program(name: str) -> Path | None:
    found = shutil.which(name)
    if not found:
        return None
    try:
        return Path(found).resolve(strict=True)
    except (OSError, RuntimeError):
        return None


def _controlled_environment(node: Path, ffprobe: Path) -> dict[str, str]:
    directories = [str(node.parent), str(ffprobe.parent)]
    allowed = ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE", "LOCALAPPDATA", "APPDATA")
    environment = {key: os.environ[key] for key in allowed if os.environ.get(key)}
    if os.name == "nt":
        system32 = Path(environment.get("SYSTEMROOT", r"C:\Windows")) / "System32"
        directories.append(str(system32))
    else:
        if os.environ.get("HOME"):
            environment["HOME"] = os.environ["HOME"]
        directories.extend(("/usr/bin", "/bin"))
        environment["LANG"] = "C.UTF-8"
    environment["PATH"] = os.pathsep.join(dict.fromkeys(directories))
    return environment


def _safe_renderer_diagnostic(data: bytes) -> str:
    """Map renderer stderr to safe diagnostics without echoing arbitrary payload text."""
    message = data.decode("utf-8", errors="replace").casefold()
    if "another renderer process is active" in message or "stale renderer lock" in message:
        return "Renderer workspace is locked; check for another active renderer before retrying."
    if "browser" in message and any(term in message for term in ("not found", "unavailable", "chromium", "remotion")):
        return "Remotion browser runtime is unavailable; check the provisioned local browser."
    if "ffmpeg" in message or "ffprobe" in message:
        return "Local media tooling failed; check FFmpeg, FFprobe, and input codec support."
    if "input media" in message or "input is unavailable" in message:
        return "Renderer could not read its staged input media; validate the source and retry."
    if "worker failed" in message:
        return "Remotion worker failed; check the local browser, media tools, and source codec."
    return "Renderer returned a nonzero exit; check local browser, media tools, codecs, and input media."


def ensure_renderer_available(renderer_root: Path | None = None) -> tuple[Path, Path, dict[str, str]]:
    root, entry, _ = renderer_paths(renderer_root)
    node = _find_program("node")
    ffprobe = _find_program("ffprobe")
    if node is None or ffprobe is None or not root.is_dir() or not entry.is_file():
        raise RendererUnavailable("The local Remotion renderer is unavailable.")
    environment = _controlled_environment(node, ffprobe)
    try:
        version = subprocess.run(
            [str(node), "--version"],
            cwd=str(root),
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=3,
            check=False,
            shell=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
        value = version.stdout.decode("ascii", "ignore").strip().removeprefix("v")
        components = tuple(int(part) for part in value.split(".")[:3])
        components = (components + (0, 0, 0))[:3]
    except (OSError, subprocess.SubprocessError, UnicodeError, ValueError):
        raise RendererUnavailable("The local Remotion renderer is unavailable.") from None
    if version.returncode != 0 or components < MINIMUM_NODE_VERSION:
        raise RendererUnavailable("The local Remotion renderer is unavailable.")
    return root, entry, environment


def _open_managed_input(store: ClipOutputStore, clips_directory: Path, filename: str):
    if not store.is_managed_filename(filename):
        raise InvalidEditingInput("The input clip is not a managed clip.")
    handle = None
    try:
        handle = store.open_for_read(filename)
        root = clips_directory.resolve(strict=True)
        candidate = root / filename
        info = candidate.lstat()
        opened = os.fstat(handle.file.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_ISLNK(info.st_mode)
            or not os.path.samestat(info, opened)
            or candidate.resolve(strict=True).parent != root
        ):
            raise InvalidEditingInput("The input clip is not a safe managed file.")
        return handle, candidate
    except (ClipOutputNotFound, InvalidClipFilename, FileNotFoundError) as error:
        if handle is not None:
            handle.close()
        raise InvalidEditingInput("The input clip is unavailable.") from error
    except ClipStorageUnavailable as error:
        if handle is not None:
            handle.close()
        raise InvalidEditingInput("The managed clip storage is unavailable.") from error
    except (OSError, RuntimeError) as error:
        if handle is not None:
            handle.close()
        raise InvalidEditingInput("The input clip is unavailable.") from error


def validate_source_clip(
    store: ClipOutputStore,
    clips_directory: Path,
    filename: str,
    source_start_seconds: float,
    duration_seconds: float,
) -> Path:
    if duration_seconds <= 0 or duration_seconds > MAX_EDITING_DURATION_SECONDS or source_start_seconds < 0:
        raise InvalidEditingInput("The requested render interval is outside supported limits.")
    handle, path = _open_managed_input(store, clips_directory, filename)
    try:
        source_duration = get_video_duration(str(path))
        if not has_video_stream(str(path)):
            raise InvalidEditingInput("The input clip does not contain video.")
    except RuntimeError as error:
        raise InvalidEditingInput("The input clip is not readable video media.") from error
    finally:
        handle.close()
    if source_start_seconds + duration_seconds > source_duration + 0.05:
        raise InvalidEditingInput("The requested render interval exceeds the input clip.")
    return path


def _stage_managed_input(
    store: ClipOutputStore,
    clips_directory: Path,
    filename: str,
    destination: Path,
) -> None:
    handle, source_path = _open_managed_input(store, clips_directory, filename)
    try:
        try:
            os.link(source_path, destination)
        except OSError as error:
            if error.errno not in {errno.EXDEV, errno.EPERM, errno.EOPNOTSUPP, errno.ENOTSUP}:
                raise InvalidEditingInput("The input clip could not be staged safely.") from error
            duplicate = os.dup(handle.file.fileno())
            with os.fdopen(duplicate, "rb") as source, destination.open("xb") as output:
                shutil.copyfileobj(source, output, length=1024 * 1024)
                output.flush()
                os.fsync(output.fileno())
    except InvalidEditingInput:
        raise
    except OSError as error:
        raise InvalidEditingInput("The input clip could not be staged safely.") from error
    finally:
        handle.close()


def _inside(root: Path, candidate: Path) -> bool:
    try:
        candidate.resolve(strict=False).relative_to(root.resolve(strict=True))
        return candidate.resolve(strict=False) != root.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return False


def _terminate_process_tree(process: subprocess.Popen, process_group: bool) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        # Give the CLI time to stop its Remotion worker and remove its lock and
        # per-render files. Killing the tree immediately leaves a stale lock
        # that prevents every later render in this renderer workspace.
        try:
            process.send_signal(signal.CTRL_BREAK_EVENT)
            process.wait(timeout=TERMINATE_GRACE_SECONDS)
            return
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
        system_root = os.environ.get("SYSTEMROOT", r"C:\Windows")
        taskkill = Path(system_root) / "System32" / "taskkill.exe"
        if taskkill.is_file():
            try:
                subprocess.run(
                    [str(taskkill), "/PID", str(process.pid), "/T", "/F"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    check=False,
                    shell=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except (OSError, subprocess.TimeoutExpired):
                pass
    elif process_group:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except (OSError, ProcessLookupError):
            pass
    else:
        process.terminate()
    try:
        process.wait(timeout=TERMINATE_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        pass
    if os.name != "nt" and process_group:
        # Kill any descendants that remained after the group-wide graceful signal.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (OSError, ProcessLookupError):
            pass
    elif process.poll() is None:
        process.kill()
    process.wait(timeout=5)


def _run_renderer(
    *,
    node: Path,
    entry: Path,
    renderer_root: Path,
    environment: dict[str, str],
    input_name: str,
    plan_name: str,
    output_name: str,
    job_id: str,
    control: JobControl,
    cancellation_file: Path | None = None,
    timeout_seconds: float = RENDER_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    args = [str(node), str(entry), "--input", input_name, "--plan", plan_name, "--output", output_name]
    if cancellation_file is not None:
        cancellation_name = cancellation_file.relative_to(renderer_root / "workspace").as_posix()
        args.extend(("--cancel-file", cancellation_name))
    process_group = os.name != "nt"
    kwargs: dict[str, Any] = {
        "cwd": str(renderer_root),
        "env": environment,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "shell": False,
        "close_fds": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        kwargs["start_new_session"] = True
    try:
        process = subprocess.Popen(args, **kwargs)
    except OSError as error:
        logger.warning("event=editing_renderer_start_failed job_id=%s error_type=%s", job_id, type(error).__name__)
        raise RendererUnavailable("The local Remotion renderer could not be started.") from error

    stdout = _BoundedCapture(MAX_STDOUT_BYTES)
    stderr = _BoundedCapture(MAX_DIAGNOSTIC_BYTES)
    readers = [
        threading.Thread(target=stdout.read_from, args=(process.stdout,), daemon=True),
        threading.Thread(target=stderr.read_from, args=(process.stderr,), daemon=True),
    ]
    for reader in readers:
        reader.start()
    started = time.monotonic()
    stop_error: EditingRenderError | None = None
    try:
        while process.poll() is None:
            if control.cancel_event.is_set():
                stop_error = JobCancelled("Editing job was cancelled.")
                if cancellation_file is None:
                    _terminate_process_tree(process, process_group)
                    break
                try:
                    descriptor = os.open(cancellation_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    os.close(descriptor)
                    process.wait(timeout=CANCELLATION_CLEANUP_SECONDS)
                except FileExistsError:
                    try:
                        process.wait(timeout=CANCELLATION_CLEANUP_SECONDS)
                    except subprocess.TimeoutExpired:
                        _terminate_process_tree(process, process_group)
                except (OSError, subprocess.TimeoutExpired):
                    _terminate_process_tree(process, process_group)
                break
            if stdout.exceeded.is_set():
                stop_error = RenderFailed("Renderer returned excessive output.")
                _terminate_process_tree(process, process_group)
                break
            if time.monotonic() - started >= timeout_seconds:
                stop_error = RenderTimedOut("The Remotion render timed out.")
                _terminate_process_tree(process, process_group)
                break
            time.sleep(PROCESS_POLL_SECONDS)
        process.wait()
    except BaseException:
        _terminate_process_tree(process, process_group)
        raise
    finally:
        for reader in readers:
            reader.join(timeout=2)

    if stop_error is not None:
        logger.info(
            "event=editing_renderer_stopped job_id=%s outcome=%s stdout_bytes=%d stderr_bytes=%d",
            job_id,
            "cancelled" if isinstance(stop_error, JobCancelled) else "bounded_stop",
            stdout.total,
            stderr.total,
        )
        raise stop_error
    if stdout.exceeded.is_set():
        logger.warning("event=editing_renderer_output_exceeded job_id=%s stdout_bytes=%d", job_id, stdout.total)
        raise RenderFailed("Renderer returned excessive output.")
    if process.returncode != 0:
        logger.warning(
            "event=editing_renderer_failed job_id=%s exit_code=%s stderr_bytes=%d diagnostic=%s",
            job_id,
            process.returncode,
            stderr.total,
            _safe_renderer_diagnostic(bytes(stderr.data)) or "No renderer diagnostic was returned.",
        )
        raise RenderFailed("The Remotion renderer failed.")
    try:
        result = json.loads(stdout.data.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as error:
        logger.warning("event=editing_renderer_protocol_error job_id=%s stdout_bytes=%d", job_id, stdout.total)
        raise RenderFailed("The Remotion renderer returned an invalid result.") from error
    if (
        not isinstance(result, dict)
        or set(result) != {"status", "output", "width", "height", "fps", "duration_seconds", "audio_preserved"}
        or result.get("status") != "completed"
        or type(result.get("width")) is not int
        or type(result.get("height")) is not int
        or type(result.get("fps")) is not int
        or type(result.get("audio_preserved")) is not bool
        or not isinstance(result.get("output"), str)
        or isinstance(result.get("duration_seconds"), bool)
        or not isinstance(result.get("duration_seconds"), (float, int))
    ):
        logger.warning("event=editing_renderer_protocol_error job_id=%s reason=shape", job_id)
        raise RenderFailed("The Remotion renderer returned an invalid result.")
    if not (0 < float(result["duration_seconds"]) <= MAX_EDITING_DURATION_SECONDS):
        raise RenderFailed("The Remotion renderer returned invalid media metadata.")
    return result


def _publish_to_managed_store(rendered: Path, store: ClipOutputStore) -> str:
    try:
        with store.writing() as target:
            temp_path: Path | None = None
            try:
                try:
                    os.link(rendered, target)
                except OSError as error:
                    if error.errno not in {errno.EXDEV, errno.EPERM, errno.EOPNOTSUPP, errno.ENOTSUP}:
                        raise
                    descriptor, name = tempfile.mkstemp(prefix=".editing-publish-", suffix=".partial.mp4", dir=target.parent)
                    temp_path = Path(name)
                    with os.fdopen(descriptor, "wb") as output, rendered.open("rb") as source:
                        shutil.copyfileobj(source, output, length=1024 * 1024)
                        output.flush()
                        os.fsync(output.fileno())
                    os.link(temp_path, target)
                info = target.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_size <= 0 or info.st_size > MAX_RENDER_OUTPUT_BYTES:
                    raise OutputRegistrationFailed("The rendered output failed storage checks.")
                store.record_published_identity(target.name, info)
            finally:
                if temp_path is not None:
                    temp_path.unlink(missing_ok=True)
            return target.name
    except OutputRegistrationFailed:
        raise
    except Exception as error:
        raise OutputRegistrationFailed("The rendered output could not be registered.") from error


def _cleanup_job_directories(job_directories: list[Path], roots: dict[str, Path]) -> None:
    for directory in job_directories:
        root = roots.get(directory.parent.name)
        if root is None or directory.parent.resolve() != root.resolve():
            continue
        try:
            info = directory.lstat()
            if stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode):
                shutil.rmtree(directory)
        except FileNotFoundError:
            pass
        except OSError:
            logger.warning("event=editing_workspace_cleanup_failed workspace=%s", directory.parent.name)


def _stage_library_asset(
    library: LocalAssetLibrary, asset_id: str, inputs_directory: Path,
    expected_category: set[str], control: JobControl, max_bytes: int,
) -> tuple[dict, Path, str]:
    try:
        asset, source = library.resolve_approved_path(asset_id, expected_category)
    except ValueError as error:
        raise MissingApprovedAsset("A planned local asset is unavailable or no longer approved.") from error
    if asset["file_size"] > max_bytes:
        raise RenderFailed("Selected render assets exceed the per-job staging limit.")
    asset_directory = inputs_directory / "assets"
    asset_directory.mkdir(exist_ok=True)
    filename = f"{asset_id}{source.suffix.lower()}"
    destination = asset_directory / filename
    if not _inside(asset_directory.parent, destination):
        raise RenderFailed("A selected local asset reference is unsafe.")
    try:
        os.link(source, destination)
    except OSError as error:
        if error.errno not in {errno.EXDEV, errno.EPERM, errno.EOPNOTSUPP, errno.ENOTSUP}:
            raise RenderFailed("A selected local asset could not be staged.") from error
        try:
            with source.open("rb") as input_stream, destination.open("xb") as output_stream:
                while chunk := input_stream.read(1024 * 1024):
                    control.raise_if_cancelled()
                    output_stream.write(chunk)
                output_stream.flush()
                os.fsync(output_stream.fileno())
        except BaseException:
            destination.unlink(missing_ok=True)
            raise
    return asset, destination, f"assets/{filename}"


def _run_audio_mix(
    *, ffmpeg: Path, rendered: Path, output: Path, layers: list[tuple[dict, Path]],
    duration: float, source_gain: float, source_has_audio: bool, control: JobControl,
) -> None:
    """Mix approved local layers with bounded gains, speech ducking and a true-peak limiter."""
    args = [str(ffmpeg), "-y", "-v", "error", "-i", str(rendered)]
    for layer, path in layers:
        if layer["role"] in {"music", "ambience"}:
            args.extend(["-stream_loop", "-1"])
        args.extend(["-i", str(path)])
    filters: list[str] = []
    mix_labels: list[str] = []
    audio_input = 1
    if source_has_audio:
        filters.append(f"[0:a]atrim=duration={duration:.6f},asetpts=PTS-STARTPTS,volume={source_gain:.4f}[speech]")
        mix_labels.append("[speech]")
    for index, (layer, _path) in enumerate(layers, start=1):
        label = f"layer{index}"
        play_duration = min(duration, float(layer["duration"]))
        start = float(layer["start"])
        delay_ms = round(start * 1000)
        fade_in = min(float(layer["fade_in"]), play_duration / 2)
        fade_out = min(float(layer["fade_out"]), play_duration / 2)
        chain = [f"atrim=duration={play_duration:.6f}", "asetpts=PTS-STARTPTS", f"volume={float(layer['volume']):.4f}"]
        if fade_in > 0:
            chain.append(f"afade=t=in:st=0:d={fade_in:.4f}")
        if fade_out > 0:
            chain.append(f"afade=t=out:st={max(0.0, play_duration-fade_out):.4f}:d={fade_out:.4f}")
        if delay_ms:
            chain.append(f"adelay={delay_ms}:all=1")
        filters.append(f"[{audio_input}:a]{','.join(chain)}[{label}pre]")
        source_label = f"[{label}pre]"
        if source_has_audio and layer.get("duck_under_speech"):
            filters.append(f"{source_label}[speech]sidechaincompress=threshold=0.035:ratio=6:attack=20:release=300[{label}duck]")
            source_label = f"[{label}duck]"
        filters.append(f"{source_label}apad=whole_dur={duration:.6f}[{label}out]")
        mix_labels.append(f"[{label}out]")
        audio_input += 1
    if not mix_labels:
        raise RenderFailed("Sound design produced no audio layers to mix.")
    filters.append(f"{' '.join(mix_labels)}amix=inputs={len(mix_labels)}:duration=longest:normalize=0,alimiter=limit=0.95:attack=5:release=50[aout]")
    args.extend([
        "-filter_complex", ";".join(filters), "-map", "0:v:0", "-map", "[aout]",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-t", f"{duration:.6f}",
        "-movflags", "+faststart", str(output),
    ])
    try:
        process = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.PIPE, shell=False, close_fds=True,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
                                   start_new_session=os.name != "nt")
    except OSError as error:
        raise RendererUnavailable("The local audio mixer could not be started.") from error
    diagnostic = _BoundedCapture(MAX_DIAGNOSTIC_BYTES)
    reader = threading.Thread(target=diagnostic.read_from, args=(process.stderr,), daemon=True)
    reader.start()
    started = time.monotonic()
    try:
        while process.poll() is None:
            if control.cancel_event.is_set():
                _terminate_process_tree(process, os.name != "nt")
                raise JobCancelled("Editing job was cancelled during audio mixing.")
            if time.monotonic() - started > 60:
                _terminate_process_tree(process, os.name != "nt")
                raise RenderTimedOut("Audio mixing exceeded its time limit.")
            try:
                if output.stat().st_size > MAX_RENDER_OUTPUT_BYTES:
                    _terminate_process_tree(process, os.name != "nt")
                    raise RenderFailed("Mixed output exceeded the configured size limit.")
            except FileNotFoundError:
                pass
            time.sleep(PROCESS_POLL_SECONDS)
        process.wait()
    except BaseException:
        if process.poll() is None:
            _terminate_process_tree(process, os.name != "nt")
        raise
    finally:
        reader.join(timeout=2)
    if (
        process.returncode != 0 or not output.is_file()
        or output.stat().st_size <= 0 or output.stat().st_size > MAX_RENDER_OUTPUT_BYTES
    ):
        logger.warning("event=editing_audio_mix_failed exit_code=%s stderr_bytes=%d", process.returncode, diagnostic.total)
        raise RenderFailed("The requested local sound design could not be rendered.")


def run_editing_render(
    *,
    control: JobControl,
    limiter: MediaResourceLimiter,
    store: ClipOutputStore,
    clips_directory: Path,
    renderer_root: Path,
    request: dict[str, Any],
    asset_library: LocalAssetLibrary | None = None,
) -> str:
    if not JOB_ID_PATTERN.fullmatch(control.job_id):
        raise RenderFailed("The editing job identifier is invalid.")
    try:
        with limiter.acquire_cancellable(control.cancel_event, operation="editing_render"):
            control.raise_if_cancelled()
            control.set_stage("preparing_renderer")
            source = validate_source_clip(
                store,
                clips_directory,
                request["input_clip_filename"],
                request["source_start_seconds"],
                request["duration_seconds"],
            )
            root, entry, environment = ensure_renderer_available(renderer_root)
            node = _find_program("node")
            if node is None:
                raise RendererUnavailable("The local Remotion renderer is unavailable.")
            _, _, workspace = renderer_paths(root)
            roots = {name: workspace / name for name in ("inputs", "plans", "outputs", "cancellations")}
            workspace.mkdir(parents=True, exist_ok=True)
            workspace_info = workspace.lstat()
            if (
                not stat.S_ISDIR(workspace_info.st_mode)
                or stat.S_ISLNK(workspace_info.st_mode)
                or workspace.resolve(strict=True).parent != root.resolve(strict=True)
            ):
                raise RenderFailed("The renderer workspace is unsafe.")
            for root_dir in roots.values():
                root_dir.mkdir(parents=True, exist_ok=True)
                root_info = root_dir.lstat()
                if (
                    not stat.S_ISDIR(root_info.st_mode)
                    or stat.S_ISLNK(root_info.st_mode)
                    or root_dir.resolve(strict=True).parent != workspace.resolve(strict=True)
                ):
                    raise RenderFailed("The renderer workspace is unsafe.")
            workspace_directories = [roots[name] / control.job_id for name in roots]
            for directory in workspace_directories:
                if not _inside(directory.parent, directory):
                    raise RenderFailed("The renderer workspace is unsafe.")
                directory.mkdir(parents=True, exist_ok=False)
            input_file = workspace_directories[0] / "source.mp4"
            plan_file = workspace_directories[1] / "plan.json"
            output_file = workspace_directories[2] / "render.mp4"
            library = asset_library or LocalAssetLibrary()
            staged_assets: dict[str, tuple[dict, Path]] = {}
            broll_plan = request.get("broll_plan", {"placements": [], "motion_graphics": [], "rationale": "No optional visual plan supplied."})
            sound_plan = request.get("sound_design_plan", {
                "enabled": False, "duration": request["duration_seconds"], "source_gain": 1.0,
                "layers": [], "ducking": "none", "limiter": "sample_peak_0_95",
                "rationale": "No optional sound-design plan supplied.",
            })
            staged_size = 0
            available_placements = []
            for placement in broll_plan.get("placements", []):
                try:
                    asset, staged, relative_name = _stage_library_asset(library, placement["asset_id"], workspace_directories[0], {"footage"}, control, MAX_STAGED_ASSET_BYTES - staged_size)
                except MissingApprovedAsset:
                    logger.warning("event=editing_asset_skipped role=footage reason=unavailable_or_unapproved")
                    continue
                staged_size += staged.stat().st_size
                if staged_size > MAX_STAGED_ASSET_BYTES:
                    raise RenderFailed("Selected render assets exceed the per-job staging limit.")
                staged_assets[placement["asset_id"]] = (asset, staged)
                placement["asset_file"] = relative_name
                available_placements.append(placement)
            broll_plan["placements"] = available_placements
            audio_layers: list[tuple[dict, Path]] = []
            available_sound_layers = []
            for layer in sound_plan.get("layers", []):
                try:
                    asset, staged, relative_name = _stage_library_asset(
                        library, layer["asset_id"], workspace_directories[0], {layer["role"]},
                        control, MAX_STAGED_ASSET_BYTES - staged_size,
                    )
                except MissingApprovedAsset:
                    logger.warning("event=editing_asset_skipped role=%s reason=unavailable_or_unapproved", layer["role"])
                    continue
                staged_size += staged.stat().st_size
                if staged_size > MAX_STAGED_ASSET_BYTES:
                    raise RenderFailed("Selected render assets exceed the per-job staging limit.")
                staged_assets[layer["asset_id"]] = (asset, staged)
                layer["asset_file"] = relative_name
                audio_layers.append((layer, staged))
                available_sound_layers.append(layer)
            sound_plan["layers"] = available_sound_layers
            if not available_sound_layers:
                sound_plan["ducking"] = "none"
            plan = {
                "schema_version": 1,
                "configuration": request["configuration"],
                "source_start_seconds": request["source_start_seconds"],
                "duration_seconds": request["duration_seconds"],
                "fps": request["fps"],
                "captions": request["captions"],
                "broll_plan": broll_plan,
                "sound_design_plan": sound_plan,
            }
            encoded_plan = json.dumps(plan, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if len(encoded_plan) > MAX_RENDER_PLAN_BYTES:
                raise RenderFailed("The editing plan exceeds the renderer input limit.")
            descriptor = os.open(plan_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "wb") as plan_stream:
                plan_stream.write(encoded_plan)
                plan_stream.flush()
                os.fsync(plan_stream.fileno())
            _stage_managed_input(store, clips_directory, request["input_clip_filename"], input_file)
            control.raise_if_cancelled()
            control.set_stage("rendering")
            result = _run_renderer(
                node=node,
                entry=entry,
                renderer_root=root,
                environment=environment,
                input_name=f"{control.job_id}/source.mp4",
                plan_name=f"{control.job_id}/plan.json",
                output_name=f"{control.job_id}/render.mp4",
                cancellation_file=workspace_directories[3] / "cancel",
                job_id=control.job_id,
                control=control,
            )
            control.raise_if_cancelled()
            if result["output"] != f"outputs/{control.job_id}/render.mp4":
                raise RenderFailed("The Remotion renderer returned an unexpected output reference.")
            if result["width"] != 720 or result["height"] != 1280 or result["fps"] != request["fps"]:
                raise RenderFailed("The Remotion renderer output does not match the requested format.")
            output_info = output_file.lstat()
            if (
                not stat.S_ISREG(output_info.st_mode)
                or stat.S_ISLNK(output_info.st_mode)
                or output_file.resolve(strict=True).parent != workspace_directories[2].resolve(strict=True)
            ):
                raise RenderFailed("The Remotion renderer did not produce a regular video file.")
            if output_info.st_size <= 0 or output_info.st_size > MAX_RENDER_OUTPUT_BYTES:
                raise RenderFailed("The rendered video is outside configured output limits.")
            if not has_video_stream(str(output_file)):
                raise RenderFailed("The Remotion renderer output is not valid video media.")
            output_duration = get_video_duration(str(output_file))
            expected_duration = request["duration_seconds"]
            if abs(output_duration - expected_duration) > max(0.12, 1 / request["fps"]):
                raise RenderFailed("The rendered video duration does not match its plan.")
            apply_source_gain = bool(result["audio_preserved"]) and float(sound_plan["source_gain"]) != 1.0
            if audio_layers or apply_source_gain:
                ffmpeg = _find_program("ffmpeg")
                if ffmpeg is None:
                    raise RendererUnavailable("FFmpeg is required for local audio mixing.")
                mixed_file = workspace_directories[2] / "mixed.mp4"
                _run_audio_mix(
                    ffmpeg=ffmpeg, rendered=output_file, output=mixed_file, layers=audio_layers,
                    duration=expected_duration, source_gain=float(sound_plan["source_gain"]),
                    source_has_audio=bool(result["audio_preserved"]), control=control,
                )
                if not has_video_stream(str(mixed_file)):
                    raise RenderFailed("The mixed output is not valid video media.")
                mixed_duration = get_video_duration(str(mixed_file))
                if abs(mixed_duration - expected_duration) > max(0.12, 1 / request["fps"]):
                    raise RenderFailed("The mixed output duration does not match its plan.")
                os.replace(mixed_file, output_file)
            control.raise_if_cancelled()
            if not control.begin_commit():
                raise JobCancelled("Editing job was cancelled before output registration.")
            filename = _publish_to_managed_store(output_file, store)
            return filename
    except ResourceWaitCancelled as error:
        raise JobCancelled("Editing job was cancelled while waiting for resources.") from error
    finally:
        if "workspace_directories" in locals():
            _cleanup_job_directories(workspace_directories, roots)
