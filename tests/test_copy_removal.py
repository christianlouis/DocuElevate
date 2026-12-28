"""How a copy is found, deleted and brought back at each kind of storage. All storages are mocked."""

import io
from unittest.mock import MagicMock, patch

import dropbox
import pytest

from app.utils import copy_removal as cr
from app.utils import destination_cleanup as cleanup

pytestmark = pytest.mark.unit

NAME = "2026-01-07_Strom.pdf"


@pytest.fixture
def copy(tmp_path):
    (tmp_path / NAME).write_bytes(b"our file")
    return cr.DeliveredCopy(NAME, tmp_path / NAME, companion="2026-01-07_Strom.md")


def _answer(status=200, body=None, content=b""):
    answer = MagicMock(status_code=status)
    answer.json.return_value = body
    answer.iter_content.return_value = [content]
    answer.raise_for_status.side_effect = None if status < 400 else RuntimeError(status)
    answer.__enter__.return_value = answer
    return answer


@pytest.mark.parametrize("kind", ["WEBDAV", "NEXTCLOUD"])
def test_webdav_deletes_only_the_same_file(copy, kind):
    place = cr.PLACES[kind]({"url": "https://cloud.example.com/dav", "folder": "Post"}, {"username": "a"})
    with patch.object(cr.requests, "request") as request:
        request.return_value = _answer(content=b"somebody wrote on it")
        with pytest.raises(cr.CopyKept) as kept:
            place.look(copy)
        assert kept.value.reason == cr.KEPT_CHANGED
        request.return_value = _answer(404)
        assert place.look(copy) is None
        request.return_value = _answer(content=b"our file")
        item = place.look(copy)
        assert {call.args[0] for call in request.call_args_list} == {"GET"}
        request.return_value = _answer(204)
        place.take(item)
        assert request.call_args.args == ("DELETE", f"https://cloud.example.com/dav/Post/{NAME}")
        assert request.call_args.kwargs["allow_redirects"] is False
        assert place.put(item) is False
        request.return_value = _answer(423)
        with pytest.raises(RuntimeError):
            place.take(item)


def test_without_the_own_file_nothing_is_the_same(copy, tmp_path):
    place = cr.PLACES["WEBDAV"]({"url": "https://cloud.example.com"}, {})
    with patch.object(cr.requests, "request", return_value=_answer(content=b"")), pytest.raises(cr.CopyKept):
        place.look(cr.DeliveredCopy(NAME, tmp_path / "gone.pdf"))


def test_sftp_deletes_only_the_same_file(copy):
    place = cr.PLACES["SFTP"]({"folder": "/post/"}, {})
    ssh = MagicMock()
    sftp = ssh.open_sftp.return_value
    with patch("app.utils.sftp_client.connect_sftp", return_value=ssh):
        sftp.open.return_value.__enter__.return_value.read = io.BytesIO(b"other").read
        with pytest.raises(cr.CopyKept):
            place.look(copy)
        sftp.open.return_value.__enter__.return_value.read = io.BytesIO(b"our file").read
        sftp.open.return_value.__exit__.return_value = False
        item = place.look(copy)
        place.take(item)
        sftp.remove.assert_called_once_with(f"/post/{NAME}")
        sftp.open.side_effect = FileNotFoundError
        assert place.look(copy) is None
        assert ssh.close.call_count == 4


def test_s3_uses_versions_or_compares(copy):
    place = cr.PLACES["S3"]({"bucket": "b", "folder_prefix": "in"}, {})
    s3 = MagicMock()
    with patch.object(cleanup.S3Handler, "_client", return_value=s3):
        s3.get_bucket_versioning.return_value = {"Status": "Enabled"}
        s3.delete_objects.return_value = {"Deleted": [{"Key": f"in/{NAME}", "DeleteMarkerVersionId": "v1"}]}
        undo = place.take(place.look(copy))
        s3.get_object.assert_not_called()
        assert place.put(undo) is True
        s3.delete_object.assert_called_once_with(Bucket="b", Key=f"in/{NAME}", VersionId="v1")

        s3.get_bucket_versioning.return_value = {}
        s3.get_object.return_value = {"Body": MagicMock(iter_chunks=lambda size: [b"changed"])}
        with pytest.raises(cr.CopyKept):
            place.look(copy)
        s3.get_object.return_value = {"Body": MagicMock(iter_chunks=lambda size: [b"our ", b"file"])}
        assert place.put(place.take(place.look(copy))) is False
        assert s3.delete_object.call_args.kwargs == {"Bucket": "b", "Key": f"in/{NAME}"}


def test_dropbox_follows_the_link_and_restores_the_revision(copy):
    place = cr.PLACES["DROPBOX"]({"folder": "/New folder"}, {})
    client = MagicMock()
    client.files_get_metadata.return_value = dropbox.files.FileMetadata(
        name=NAME, id="id:1", rev="123456789", path_display=f"/Old/{NAME}"
    )
    linked = cr.DeliveredCopy(NAME, link=f"https://www.dropbox.com/home/Old?preview={NAME}")
    with patch.object(cleanup.DropboxHandler, "_client", return_value=client):
        item = place.look(linked)
        client.files_get_metadata.assert_called_with(f"/Old/{NAME}")
        place.look(copy)
        client.files_get_metadata.assert_called_with(f"/New folder/{NAME}")
        assert place.put(item) is True
        client.files_restore.assert_called_once_with(f"/Old/{NAME}", "123456789")
        client.files_delete_batch.return_value.is_async_job_id.return_value = False
        client.files_delete_batch.return_value.get_complete.return_value.entries = [MagicMock(is_success=lambda: False)]
        with pytest.raises(RuntimeError):
            place.take(item)
        missing = dropbox.files.GetMetadataError.path(dropbox.files.LookupError.not_found)
        client.files_get_metadata.side_effect = dropbox.exceptions.ApiError("1", missing, None, None)
        assert place.look(copy) is None


def test_google_drive_does_not_guess_between_two_files(copy):
    place = cr.PLACES["GOOGLE_DRIVE"]({"folder_id": "f"}, {})
    service = MagicMock()
    listed = service.files.return_value.list
    with patch.object(cleanup.GoogleDriveHandler, "_service", return_value=service):
        listed.return_value.execute.return_value = {"files": [{"id": "1", "name": NAME}, {"id": "2", "name": NAME}]}
        with pytest.raises(cr.CopyKept) as kept:
            place.look(copy)
        assert kept.value.reason == cr.KEPT_UNCLEAR
        listed.return_value.execute.return_value = {"files": []}
        assert place.look(copy) is None
        place.look(cr.DeliveredCopy("it's.pdf"))
        assert "name = 'it\\'s.pdf' and 'f' in parents" in listed.call_args.kwargs["q"]
        service.files.return_value.get.return_value.execute.return_value = {"id": "9", "name": NAME, "trashed": False}
        linked = cr.DeliveredCopy(NAME, link="https://drive.google.com/file/d/9/view")
        assert place.look(linked) == {"id": "9", "name": NAME}


def test_onedrive_asks_for_the_exact_path(copy):
    place = cr.PLACES["ONEDRIVE"]({"folder_path": "/Post & mehr/"}, {})
    with (
        patch.object(cleanup.OneDriveHandler, "_headers", return_value={}),
        patch.object(cr.requests, "get", return_value=_answer(body={"id": "x", "name": NAME})) as get,
    ):
        assert place.look(copy) == {"id": "x", "name": NAME}
        assert f"/me/drive/root:/Post%20%26%20mehr/{NAME}?" in get.call_args.args[0]
        get.return_value = _answer(404)
        assert place.look(copy) is None


def test_notion_takes_the_linked_page_or_the_one_that_names_the_file(copy):
    place = cr.PLACES["NOTION"]({}, {})
    page = "0123456789abcdef0123456789abcdef"
    request = MagicMock(return_value=_answer(body={"id": page, "in_trash": False}))
    line = {"paragraph": {"rich_text": [{"plain_text": f"DocuElevate file: {NAME}"}]}}
    with (
        patch.object(cleanup.NotionHandler, "_request", request),
        patch("app.utils.delivered_copies._notion_pages", return_value=["one", "two"]) as pages,
    ):
        linked = cr.DeliveredCopy(NAME, link=f"https://www.notion.so/Strom-{page}")
        assert place.look(linked) == {"id": page, "name": NAME}
        pages.assert_not_called()
        request.side_effect = lambda method, path: _answer(body={"results": [line] if "/two/" in path else []})
        assert place.look(copy) == {"id": "two", "name": NAME}
        request.side_effect = lambda method, path: _answer(body={"results": [line]})
        with pytest.raises(cr.CopyKept):
            place.look(copy)
        request.side_effect = lambda method, path: _answer(body={"results": []})
        assert place.look(copy) is None  # only the title is the same


def test_paperless_without_a_trash_keeps_the_copy(copy):
    place = cr.PLACES["PAPERLESS"]({"host": "https://paper.example.com"}, {"api_token": "t"})
    linked = cr.DeliveredCopy(NAME, link="https://paper.example.com/documents/12/details")
    with (
        patch.object(cr.requests, "get", return_value=_answer(body={"id": 12})) as get,
        patch.object(cleanup.PaperlessHandler, "has_trash", return_value=True) as has_trash,
        patch("app.tasks.upload_to_paperless.find_document_by_checksum", return_value=None) as by_checksum,
    ):
        assert place.look(linked) == {"id": 12, "name": NAME}
        by_checksum.assert_not_called()
        assert place.look(copy) is None and by_checksum.called
        elsewhere = cr.DeliveredCopy(NAME, link="https://other.example.com/documents/12/")
        assert place.look(elsewhere) is None
        has_trash.return_value = False
        with pytest.raises(cr.CopyKept) as kept:
            place.look(linked)
        assert kept.value.reason == cr.KEPT_NO_TRASH
        get.return_value = _answer(404)
        assert place.look(linked) is None
