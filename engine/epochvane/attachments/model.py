from collections.abc import Iterable

from pydantic import Field

from epochvane.resources.base import Model


class AttachmentUpload(Model):
    name: str
    mime_type: str
    data: str = Field(repr=False)


class Attachment(Model):
    file: str
    name: str
    mime_type: str
    size: int


def event_data(attachments: Iterable[Attachment]) -> list[dict[str, object]]:
    return [
        {"name": attachment.name, "mimeType": attachment.mime_type, "size": attachment.size}
        for attachment in attachments
    ]


def with_image_names(text: str, attachments: Iterable[Attachment]) -> str:
    items = list(attachments)
    if not items:
        return text
    names = ", ".join(attachment.file for attachment in items)
    return f"{text}\n(Images sent with this message: {names})"
