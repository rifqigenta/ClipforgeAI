import os
from pathlib import Path


BACKEND_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MEDIA_WORKSPACE = BACKEND_ROOT / "storage" / "media"


class MediaPathOutsideWorkspace(ValueError):
    pass


class MediaFileNotFound(FileNotFoundError):
    pass


def get_media_workspace() -> Path:
    configured = os.getenv("CLIPFORGE_MEDIA_DIR")
    workspace = Path(configured).expanduser() if configured else DEFAULT_MEDIA_WORKSPACE
    if not workspace.is_absolute():
        workspace = BACKEND_ROOT / workspace
    return workspace.resolve()


def resolve_media_path(input_path: str) -> Path:
    try:
        workspace = get_media_workspace()
        workspace.mkdir(parents=True, exist_ok=True)
    except (OSError, RuntimeError, ValueError) as error:
        raise OSError("Configured media workspace is unavailable.") from error

    candidate = Path(input_path).expanduser()
    if not candidate.is_absolute():
        candidate = workspace / candidate

    try:
        resolved = candidate.resolve()
        resolved.relative_to(workspace)
    except (OSError, RuntimeError, ValueError) as error:
        raise MediaPathOutsideWorkspace(
            "Media path must be inside the configured media workspace."
        ) from error

    if not resolved.is_file():
        raise MediaFileNotFound("Media file not found in the configured workspace.")

    return resolved
