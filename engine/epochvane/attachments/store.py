import base64
import hashlib
import os
import re
import shutil
import tempfile
from collections.abc import Sequence
from pathlib import Path

from epochvane.resources.run import UID_PATTERN

from .model import Attachment, AttachmentUpload

MAX_ATTACHMENTS = 8
MAX_BYTES = 10 * 1024 * 1024

_ACCEPTED = {"image/png", "image/jpeg", "image/webp", "image/gif"}


class AttachmentError(ValueError):
    pass


def _clean_name(name: str) -> str:
    base = re.split(r"[/\\]", name)[-1]
    cleaned = re.sub(r"[\x00-\x1f\x7f-\x9f\s]+", " ", base).strip()[:100]
    return cleaned or "image"


def _detect(data: bytes) -> tuple[str, str] | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpg"
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return "image/gif", "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", "webp"
    return None


def _size_error(name: str, size: int) -> AttachmentError:
    return AttachmentError(
        f"{name} is {size / (1024 * 1024):.1f} MB; an image can be at most 10 MB."
    )


class AttachmentStore:
    def __init__(self, root: Path) -> None:
        self._root = Path(root)

    def save(self, run: str, uploads: Sequence[AttachmentUpload]) -> tuple[Attachment, ...]:
        directory = self._directory(run)
        if len(uploads) > MAX_ATTACHMENTS:
            raise AttachmentError(
                f"A message can carry at most {MAX_ATTACHMENTS} images; "
                f"this one has {len(uploads)}."
            )
        if not uploads:
            return ()
        prepared = [self._prepare(upload) for upload in uploads]
        directory.mkdir(parents=True, exist_ok=True)
        for attachment, raw in prepared:
            self._write(directory, attachment.file, raw)
        return tuple(attachment for attachment, _ in prepared)

    def paths(self, run: str) -> tuple[Path, ...]:
        directory = self._directory(run)
        if not directory.is_dir():
            return ()
        files = [
            path
            for path in directory.iterdir()
            if path.is_file() and path.name.startswith("image-")
        ]
        files.sort(key=lambda path: (path.stat().st_mtime_ns, path.name))
        return tuple(files)

    def directory(self, run: str) -> Path | None:
        directory = self._directory(run)
        if not self.paths(run):
            return None
        return directory.resolve()

    def inherit(self, parent: str, run: str) -> None:
        self._directory(parent)
        target = self._directory(run)
        sources = self.paths(parent)
        if not sources:
            return
        target.mkdir(parents=True, exist_ok=True)
        for path in sources:
            destination = target / path.name
            if not destination.exists():
                shutil.copy2(path, destination)

    def discard(self, run: str) -> None:
        shutil.rmtree(self._directory(run), ignore_errors=True)

    def _directory(self, run: str) -> Path:
        if not re.fullmatch(UID_PATTERN, run):
            raise AttachmentError(f"{run!r} is not a valid run id.")
        return self._root / run

    def _prepare(self, upload: AttachmentUpload) -> tuple[Attachment, bytes]:
        name = _clean_name(upload.name)
        if upload.mime_type not in _ACCEPTED:
            raise AttachmentError(
                f"{name} is {upload.mime_type}; "
                "only PNG, JPEG, WebP and GIF images can be attached."
            )
        estimated = len(upload.data) * 3 // 4
        if estimated > MAX_BYTES + 2:
            raise _size_error(name, estimated)
        try:
            raw = base64.b64decode(upload.data, validate=True)
        except ValueError:
            raise AttachmentError(
                f"{name} could not be read: its data is not valid base64."
            ) from None
        if len(raw) > MAX_BYTES:
            raise _size_error(name, len(raw))
        detected = _detect(raw)
        if detected is None:
            raise AttachmentError(f"{name} is not a PNG, JPEG, WebP or GIF image.")
        mime_type, extension = detected
        digest = hashlib.sha256(raw).hexdigest()[:12]
        attachment = Attachment(
            file=f"image-{digest}.{extension}",
            name=name,
            mime_type=mime_type,
            size=len(raw),
        )
        return attachment, raw

    @staticmethod
    def _write(directory: Path, filename: str, raw: bytes) -> None:
        fd, temp_name = tempfile.mkstemp(prefix=".", dir=directory)
        temp = Path(temp_name)
        try:
            with os.fdopen(fd, "wb") as file:
                file.write(raw)
            os.chmod(temp, 0o644)
            os.replace(temp, directory / filename)
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
