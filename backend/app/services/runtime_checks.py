import shutil
import subprocess


_MEDIA_TOOLS = ("ffmpeg", "ffprobe")


def check_media_tools() -> dict[str, str]:
    """Check that FFmpeg and FFprobe are on PATH and can report their versions."""
    executables = {name: shutil.which(name) for name in _MEDIA_TOOLS}
    missing = [name for name, path in executables.items() if path is None]
    if missing:
        names = ", ".join(missing)
        raise RuntimeError(
            f"Required media tool(s) not found on PATH: {names}. "
            "Install FFmpeg, add its bin directory to PATH, and restart ClipForge AI."
        )

    versions = {}
    for name, executable in executables.items():
        try:
            result = subprocess.run(
                [executable, "-version"],
                capture_output=True,
                text=True,
                check=True,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise RuntimeError(
                f"Could not run {name} from PATH. Verify the FFmpeg installation "
                "and PATH, then restart ClipForge AI."
            ) from error

        versions[name] = next(
            (line.strip() for line in result.stdout.splitlines() if line.strip()),
            "version unavailable",
        )

    return versions
