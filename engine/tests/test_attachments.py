import base64
import hashlib
import os
from pathlib import Path

import pytest

from epochvane.attachments import (
    MAX_ATTACHMENTS,
    MAX_BYTES,
    Attachment,
    AttachmentError,
    AttachmentStore,
    AttachmentUpload,
    event_data,
    with_image_names,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"pixels"
JPEG = b"\xff\xd8\xff" + b"pixels"
GIF87 = b"GIF87a" + b"pixels"
GIF89 = b"GIF89a" + b"pixels"
WEBP = b"RIFF" + b"\x10\x00\x00\x00" + b"WEBP" + b"pixels"


def upload(name="a.png", mime_type="image/png", raw=PNG):
    return AttachmentUpload(name=name, mime_type=mime_type, data=base64.b64encode(raw).decode())


def store(tmp_path: Path) -> AttachmentStore:
    return AttachmentStore(tmp_path)


@pytest.mark.parametrize(
    ("mime_type", "raw", "extension"),
    [
        ("image/png", PNG, "png"),
        ("image/jpeg", JPEG, "jpg"),
        ("image/gif", GIF87, "gif"),
        ("image/gif", GIF89, "gif"),
        ("image/webp", WEBP, "webp"),
    ],
)
def test_each_accepted_type(tmp_path, mime_type, raw, extension):
    attachments = store(tmp_path).save("run-1", [upload(mime_type=mime_type, raw=raw)])

    assert len(attachments) == 1
    attachment = attachments[0]
    assert attachment.mime_type == mime_type
    assert attachment.file.endswith(f".{extension}")
    assert attachment.file == (f"image-{hashlib.sha256(raw).hexdigest()[:12]}.{extension}")
    assert attachment.size == len(raw)
    assert (tmp_path / "run-1" / attachment.file).read_bytes() == raw


def test_eight_images_accepted(tmp_path):
    attachments = store(tmp_path).save("run-1", [upload() for _ in range(8)])

    assert len(attachments) == MAX_ATTACHMENTS


def test_nine_images_refused(tmp_path):
    with pytest.raises(AttachmentError) as excinfo:
        store(tmp_path).save("run-1", [upload() for _ in range(9)])

    assert str(excinfo.value) == "A message can carry at most 8 images; this one has 9."
    assert not (tmp_path / "run-1").exists()


def test_unaccepted_declared_type_refused(tmp_path):
    with pytest.raises(AttachmentError) as excinfo:
        store(tmp_path).save("run-1", [upload(name="logo.svg", mime_type="image/svg+xml", raw=PNG)])

    assert (
        str(excinfo.value)
        == "logo.svg is image/svg+xml; only PNG, JPEG, WebP and GIF images can be attached."
    )


def test_bad_base64_refused(tmp_path):
    with pytest.raises(AttachmentError) as excinfo:
        store(tmp_path).save(
            "run-1",
            [AttachmentUpload(name="a.png", mime_type="image/png", data="!!!not base64")],
        )

    assert str(excinfo.value) == "a.png could not be read: its data is not valid base64."


def test_oversized_image_refused(tmp_path):
    raw = PNG[:8] + b"x" * (int(12.3 * 1024 * 1024) - len(PNG[:8]))

    with pytest.raises(AttachmentError) as excinfo:
        store(tmp_path).save("run-1", [upload(raw=raw)])

    assert str(excinfo.value) == "a.png is 12.3 MB; an image can be at most 10 MB."


def test_huge_encoded_string_refused_before_decoding(tmp_path):
    data = "!" * ((MAX_BYTES + 100) * 4 // 3 + 4)

    with pytest.raises(AttachmentError) as excinfo:
        store(tmp_path).save(
            "run-1", [AttachmentUpload(name="a.png", mime_type="image/png", data=data)]
        )

    assert str(excinfo.value).endswith("an image can be at most 10 MB.")
    assert "could not be read" not in str(excinfo.value)


def test_unrecognised_content_refused(tmp_path):
    with pytest.raises(AttachmentError) as excinfo:
        store(tmp_path).save("run-1", [upload(raw=b"not an image at all")])

    assert str(excinfo.value) == "a.png is not a PNG, JPEG, WebP or GIF image."


def test_nothing_written_when_one_of_several_is_bad(tmp_path):
    with pytest.raises(AttachmentError):
        store(tmp_path).save(
            "run-1",
            [upload(), upload(name="logo.svg", mime_type="image/svg+xml", raw=PNG)],
        )

    assert not (tmp_path / "run-1").exists()
    assert store(tmp_path).paths("run-1") == ()


def test_exactly_max_bytes_accepted(tmp_path):
    raw = PNG[:8] + b"\x00" * (MAX_BYTES - len(PNG[:8]))

    attachments = store(tmp_path).save("run-1", [upload(raw=raw)])

    assert attachments[0].size == MAX_BYTES
    assert (tmp_path / "run-1" / attachments[0].file).read_bytes() == raw


def test_one_byte_over_max_refused(tmp_path):
    raw = PNG[:8] + b"\x00" * (MAX_BYTES + 1 - len(PNG[:8]))

    with pytest.raises(AttachmentError) as excinfo:
        store(tmp_path).save("run-1", [upload(raw=raw)])

    assert str(excinfo.value) == "a.png is 10.0 MB; an image can be at most 10 MB."


def test_same_image_twice_gives_one_file(tmp_path):
    attachments = store(tmp_path).save("run-1", [upload(), upload()])
    again = store(tmp_path).save("run-1", [upload()])

    assert attachments[0].file == attachments[1].file == again[0].file
    assert len(store(tmp_path).paths("run-1")) == 1
    assert (tmp_path / "run-1" / attachments[0].file).read_bytes() == PNG


def test_mislabelled_jpeg_accepted_as_jpeg(tmp_path):
    attachments = store(tmp_path).save(
        "run-1", [upload(name="a.png", mime_type="image/png", raw=JPEG)]
    )

    assert attachments[0].mime_type == "image/jpeg"
    assert attachments[0].file.endswith(".jpg")


def test_saved_file_mode_and_no_temp_leftovers(tmp_path):
    attachments = store(tmp_path).save("run-1", [upload()])
    directory = tmp_path / "run-1"

    assert sorted(path.name for path in directory.iterdir()) == [attachments[0].file]
    assert (directory / attachments[0].file).stat().st_mode & 0o777 == 0o644


def test_empty_save_creates_nothing(tmp_path):
    assert store(tmp_path).save("run-1", []) == ()
    assert not (tmp_path / "run-1").exists()


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("C:\\Users\\me\\my photo.png", "my photo.png"),
        ("a/b/c.png", "c.png"),
        ("  spaced   name.png  ", "spaced name.png"),
        ("bad\x00name\tfile.png", "bad name file.png"),
        ("a\x01\x02b.png", "a b.png"),
        ("", "image"),
        ("///", "image"),
        ("   ", "image"),
        ("x" * 150 + ".png", ("x" * 150 + ".png")[:100]),
    ],
)
def test_name_cleaning(tmp_path, given, expected):
    attachments = store(tmp_path).save("run-1", [upload(name=given)])

    assert attachments[0].name == expected


def test_paths_sorted_by_mtime_then_name(tmp_path):
    first, second = store(tmp_path).save(
        "run-1",
        [upload(name="first.png", raw=PNG), upload(name="second.png", raw=JPEG)],
    )
    os.utime(tmp_path / "run-1" / first.file, ns=(2_000_000_000, 2_000_000_000))
    os.utime(tmp_path / "run-1" / second.file, ns=(1_000_000_000, 1_000_000_000))

    assert store(tmp_path).paths("run-1") == (
        tmp_path / "run-1" / second.file,
        tmp_path / "run-1" / first.file,
    )


def test_paths_empty_for_unknown_run(tmp_path):
    assert store(tmp_path).paths("run-1") == ()


def test_directory_none_when_empty_and_absolute_when_present(tmp_path):
    assert store(tmp_path).directory("run-1") is None

    store(tmp_path).save("run-1", [upload()])

    directory = store(tmp_path).directory("run-1")
    assert directory == (tmp_path / "run-1").resolve()
    assert directory.is_absolute()


def test_inherit_copies_and_is_repeatable(tmp_path):
    saved = store(tmp_path).save(
        "parent", [upload(name="a.png", raw=PNG), upload(name="b.jpg", raw=JPEG)]
    )

    store(tmp_path).inherit("parent", "child")
    assert [path.name for path in store(tmp_path).paths("child")] == [
        path.name for path in store(tmp_path).paths("parent")
    ]
    for attachment in saved:
        assert (tmp_path / "child" / attachment.file).read_bytes() == (
            PNG if attachment.file.endswith(".png") else JPEG
        )
        assert (tmp_path / "child" / attachment.file).stat().st_mtime_ns == (
            tmp_path / "parent" / attachment.file
        ).stat().st_mtime_ns

    store(tmp_path).inherit("parent", "child")
    assert len(store(tmp_path).paths("child")) == 2


def test_inherit_skips_existing_files(tmp_path):
    saved = store(tmp_path).save("parent", [upload()])
    child_dir = tmp_path / "child"
    child_dir.mkdir()
    (child_dir / saved[0].file).write_bytes(b"keep me")

    store(tmp_path).inherit("parent", "child")

    assert (child_dir / saved[0].file).read_bytes() == b"keep me"


def test_inherit_from_empty_parent_creates_nothing(tmp_path):
    store(tmp_path).inherit("parent", "child")

    assert not (tmp_path / "child").exists()
    assert store(tmp_path).paths("child") == ()


def test_discard_removes_directory_and_ignores_missing(tmp_path):
    store(tmp_path).save("run-1", [upload()])
    store(tmp_path).discard("run-1")

    assert not (tmp_path / "run-1").exists()
    assert store(tmp_path).paths("run-1") == ()
    store(tmp_path).discard("run-1")


@pytest.mark.parametrize("bad", ["..", "a/b", "", ".hidden", "-run", "a b", "a\\b"])
def test_bad_run_ids_refused(tmp_path, bad):
    with pytest.raises(AttachmentError):
        store(tmp_path).save(bad, [upload()])
    with pytest.raises(AttachmentError):
        store(tmp_path).paths(bad)
    with pytest.raises(AttachmentError):
        store(tmp_path).directory(bad)
    with pytest.raises(AttachmentError):
        store(tmp_path).discard(bad)
    with pytest.raises(AttachmentError):
        store(tmp_path).inherit(bad, "run-1")
    with pytest.raises(AttachmentError):
        store(tmp_path).inherit("run-1", bad)


def test_event_data_holds_only_name_mime_type_and_size():
    attachments = [
        Attachment(file="image-abc123.png", name="a.png", mime_type="image/png", size=15),
        Attachment(file="image-def456.jpg", name="b.jpg", mime_type="image/jpeg", size=20),
    ]

    result = event_data(attachments)

    assert result == [
        {"name": "a.png", "mimeType": "image/png", "size": 15},
        {"name": "b.jpg", "mimeType": "image/jpeg", "size": 20},
    ]
    assert all(set(item) == {"name", "mimeType", "size"} for item in result)
    assert event_data([]) == []


def test_with_image_names():
    attachments = [
        Attachment(file="image-abc123.png", name="a.png", mime_type="image/png", size=15),
        Attachment(file="image-def456.jpg", name="b.jpg", mime_type="image/jpeg", size=20),
    ]

    assert with_image_names("hello", []) == "hello"
    assert with_image_names("hello", attachments) == (
        "hello\n(Images sent with this message: image-abc123.png, image-def456.jpg)"
    )


def test_attachment_upload_hides_data_from_repr():
    assert "pixels" not in repr(upload())
    assert base64.b64encode(PNG).decode() not in repr(upload())
