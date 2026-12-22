"""Folder check with a suggestion (#1600) and the notice about fixed years (#1601)."""

from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.models import UserIntegration, UserProfile
from app.services import folder_structure as fs
from app.services.folder_structure import fixed_years, suggest, with_year_template, year_in_folder

ANNA = "anna@example.com"
DATES = [f"2026_0{month}_1{day}" for month in range(1, 10) for day in range(5)]
YEARS = [f"{year}ff" for year in range(2010, 2027)]


@pytest.mark.unit
class TestSuggest:
    def test_years_between_date_folders(self):
        found = suggest("/Posteingang", YEARS + DATES)
        assert (found.kind, found.template) == ("year", "/Posteingang/{Eingangsjahr}ff")
        assert (found.example, found.since) == ("2026ff", 2010)

    def test_fixed_year_with_its_siblings(self):
        found = suggest("/Posteingang/2026ff", YEARS)
        assert (found.template, found.since) == ("/Posteingang/{Eingangsjahr}ff", 2010)
        assert suggest("/Posteingang/2026ff", []).template == "/Posteingang/{Eingangsjahr}ff"

    def test_the_more_common_suffix_wins(self):
        assert suggest("/P", ["2024", "2025", "2026", "2025 alt", "2026 alt"]).template == "/P/{Eingangsjahr}"

    def test_own_folder(self):
        found = suggest("/", ["Anna", "Ben"], own_names={"anna"}, own_folders=["2025", "2026"])
        assert (found.kind, found.template) == ("person", "/Anna/{Eingangsjahr}")
        assert suggest("/", ["Ben", "Cleo"], own_names={"anna"}).kind == "other"

    def test_topics(self):
        names = ["Steuer", "Versicherung", "Haus"]
        assert suggest("/D", names, topics=["Steuer", "Haus"]).template == "/D/{Bereich}"
        found = suggest("/D", names)
        assert (found.kind, found.template) == ("topic", None)

    @pytest.mark.parametrize("names", [[], DATES])
    def test_no_structure_yet(self, names):
        assert suggest("/D/", names).template == "/D/{Eingangsjahr}"

    def test_nothing_to_change(self):
        assert suggest("/D/{Eingangsjahr}", YEARS).template is None
        assert suggest("/D", ["Kram", "2026"]).template is None

    @pytest.mark.parametrize(
        ("folder", "year", "template"),
        [
            ("/Posteingang/2026ff", 2026, "/Posteingang/{Eingangsjahr}ff"),
            ("2026/Post", 2026, "{Eingangsjahr}/Post"),
            ("/2020/2026", 2026, "/2020/{Eingangsjahr}"),
            ("/Post", None, "/Post"),
            ("/Projekt 2026x1/12026", None, "/Projekt 2026x1/12026"),
            ("/{Eingangsjahr}/2026", None, "/{Eingangsjahr}/{Eingangsjahr}"),
        ],
    )
    def test_year_in_folder(self, folder, year, template):
        assert (year_in_folder(folder), with_year_template(folder)) == (year, template)


def _destination(db, folder: str | None, owner: str = ANNA, itype: str = "DROPBOX", **config) -> int:
    key = fs.FOLDER_KEYS.get(itype, "folder")
    row = UserIntegration(
        owner_id=owner,
        direction="DESTINATION",
        integration_type=itype,
        name=f"Ziel {folder}",
        config=json.dumps({key: folder, "extra": 1, **config}),
        is_active=True,
    )
    db.add(row)
    db.commit()
    return int(row.id)


def _folder(db, integration_id: int) -> str:
    db.expire_all()
    return json.loads(db.get(UserIntegration, integration_id).config)["folder"]


@pytest.fixture
def as_anna(client, db_session):
    """Requests come from Anna."""
    from app.api.integrations import _get_owner_id
    from app.main import app

    db_session.add(UserProfile(user_id=ANNA, display_name="Anna Beispiel"))
    db_session.commit()
    app.dependency_overrides[_get_owner_id] = lambda: ANNA
    yield client
    app.dependency_overrides.pop(_get_owner_id, None)


@pytest.mark.integration
class TestEndpoints:
    def test_check_and_accept(self, as_anna, db_session):
        target = _destination(db_session, "/Posteingang/2026ff")
        reader = MagicMock(return_value=YEARS + DATES + [".x"])
        with patch.dict(fs._READERS, {"DROPBOX": reader}):
            answer = as_anna.post(f"/api/integrations/{target}/folder-structure").json()
        assert answer["template"] == "/Posteingang/{Eingangsjahr}ff"
        assert "2010" in answer["message"] and "2026ff" in answer["message"]
        assert reader.call_args.args[0]["folder"] == "/Posteingang"
        assert _folder(db_session, target) == "/Posteingang/2026ff", "nothing changes without a click"

        saved = as_anna.put(f"/api/integrations/{target}/folder-template", json={"folder": answer["template"]})
        assert saved.status_code == 200
        assert _folder(db_session, target) == "/Posteingang/{Eingangsjahr}ff"
        assert json.loads(db_session.get(UserIntegration, target).config)["extra"] == 1

    def test_own_folder_is_found_by_name(self, as_anna, db_session):
        target = _destination(db_session, "/Post")
        reader = MagicMock(side_effect=[["Anna", "Ben"], ["2025", "2026"]])
        with patch.dict(fs._READERS, {"DROPBOX": reader}):
            answer = as_anna.post(f"/api/integrations/{target}/folder-structure").json()
        assert answer["template"] == "/Post/Anna/{Eingangsjahr}"

    def test_only_the_owner(self, as_anna, db_session):
        foreign = _destination(db_session, "/Post/2026", owner="ben@example.com")
        reader = MagicMock()
        with patch.dict(fs._READERS, {"DROPBOX": reader}):
            assert as_anna.post(f"/api/integrations/{foreign}/folder-structure").status_code == 404
        reader.assert_not_called()
        for body in ({"folder": "/x"}, {"keep": True}):
            assert as_anna.put(f"/api/integrations/{foreign}/folder-template", json=body).status_code == 404
        assert _folder(db_session, foreign) == "/Post/2026"

    @pytest.mark.parametrize(
        ("itype", "config"),
        [
            ("WEBDAV", {"url": "http://10.0.0.5/dav"}),
            ("NEXTCLOUD", {"url": "http://192.168.1.2/remote.php"}),
            ("SFTP", {"host": "127.0.0.1"}),
            ("S3", {"endpoint_url": "http://10.0.0.5:9000", "bucket": "b"}),
        ],
    )
    def test_private_hosts_are_refused(self, as_anna, db_session, itype, config):
        target = _destination(db_session, "/Post", itype=itype, **config)
        reader = MagicMock()
        with patch.dict(fs._READERS, {itype: reader}):
            answer = as_anna.post(f"/api/integrations/{target}/folder-structure").json()
        assert (answer["kind"], answer["template"]) == ("unavailable", None)
        reader.assert_not_called()

    def test_ftp_is_not_read_at_all(self, as_anna, db_session):
        target = _destination(db_session, "/Post", itype="FTP", host="10.0.0.5")
        assert as_anna.post(f"/api/integrations/{target}/folder-structure").json()["kind"] == "unavailable"

    def test_errors_do_not_leak_names(self, as_anna, db_session, caplog):
        target = _destination(db_session, "/Geheim")
        reader = MagicMock(side_effect=ValueError("path /Geheim/Scheidung not found"))
        with patch.dict(fs._READERS, {"DROPBOX": reader}):
            answer = as_anna.post(f"/api/integrations/{target}/folder-structure").json()
        assert answer["kind"] == "unavailable" and "Geheim" not in str(answer)
        assert "Scheidung" not in caplog.text

    def test_bad_folder_is_refused(self, as_anna, db_session):
        target = _destination(db_session, "/Post")
        url = f"/api/integrations/{target}/folder-template"
        assert as_anna.put(url, json={"folder": "/{Quatsch}"}).status_code == 400
        assert as_anna.put(url, json={}).status_code == 400
        source = UserIntegration(owner_id=ANNA, direction="SOURCE", integration_type="IMAP", name="Mail", config="{}")
        db_session.add(source)
        db_session.commit()
        assert as_anna.post(f"/api/integrations/{source.id}/folder-structure").status_code == 400


@pytest.mark.integration
class TestFixedYears:
    def test_december_and_january(self, db_session):
        _destination(db_session, "/Post/2026ff")
        _destination(db_session, "/Post/{Eingangsjahr}ff")
        _destination(db_session, "/Post")
        _destination(db_session, "/Post/2026", owner="ben@example.com")
        assert fixed_years(db_session, ANNA, date(2026, 11, 30)) == []
        (notice,) = fixed_years(db_session, ANNA, date(2026, 12, 1))
        assert (notice.folder, notice.template, notice.over) == ("/Post/2026ff", "/Post/{Eingangsjahr}ff", False)
        for day in (date(2027, 1, 1), date(2027, 3, 1)):
            (notice,) = fixed_years(db_session, ANNA, day)
            assert notice.over
        assert fixed_years(db_session, None, date(2026, 12, 1)) == []

    def test_next_year_is_fine(self, db_session):
        _destination(db_session, "/Post/2027")
        assert fixed_years(db_session, ANNA, date(2026, 12, 24)) == []

    def test_keep_and_switch_end_the_notice(self, as_anna, db_session):
        keep, switch = _destination(db_session, "/Archiv/2026"), _destination(db_session, "/Post/2026")
        assert len(fixed_years(db_session, ANNA, date(2026, 12, 1))) == 2
        assert as_anna.put(f"/api/integrations/{keep}/folder-template", json={"keep": True}).status_code == 200
        folder = {"folder": "/Post/{Eingangsjahr}"}
        assert as_anna.put(f"/api/integrations/{switch}/folder-template", json=folder).status_code == 200
        db_session.expire_all()
        for day in (date(2026, 12, 1), date(2027, 1, 2)):
            assert fixed_years(db_session, ANNA, day) == []
        assert _folder(db_session, keep) == "/Archiv/2026"

    def test_start_page_card(self):
        from app.views.start_tasks import StartContext, build_start_tasks

        assert "fixed_year" not in {card["key"] for card in build_start_tasks(StartContext())}
        (card,) = [c for c in build_start_tasks(StartContext(fixed_years=2)) if c["key"] == "fixed_year"]
        assert (card["path"], card["count"]) == ("/account/places", 2)


@pytest.mark.unit
class TestReaders:
    def test_webdav_returns_folders_only(self):
        body = b"""<?xml version="1.0"?><d:multistatus xmlns:d="DAV:">
        <d:response><d:href>/dav/Post/</d:href><d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop></d:propstat></d:response>
        <d:response><d:href>/dav/Post/2026%20ff/</d:href><d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop></d:propstat></d:response>
        <d:response><d:href>/dav/Post/brief.pdf</d:href><d:propstat><d:prop><d:resourcetype/></d:prop></d:propstat></d:response>
        </d:multistatus>"""
        with patch("requests.request", return_value=MagicMock(content=body)) as request:
            names = fs._webdav({"url": "https://cloud.example.com/dav", "folder": "Post"}, {})
        assert names == ["2026 ff"]
        assert request.call_args.kwargs["timeout"] == fs.TIMEOUT_SECONDS
        assert request.call_args.kwargs["allow_redirects"] is False

    def test_s3_uses_prefixes(self):
        client = MagicMock()
        client.list_objects_v2.return_value = {"CommonPrefixes": [{"Prefix": "post/2025/"}, {"Prefix": "post/2026/"}]}
        with patch.object(fs.S3Handler, "_client", return_value=client):
            assert fs._s3({"bucket": "b", "folder_prefix": "post"}, {}) == ["2025", "2026"]

    def test_sftp_skips_files(self):
        sftp, ssh = MagicMock(), MagicMock()
        sftp.listdir_attr.return_value = [
            SimpleNamespace(filename="2026", st_mode=0o040755),
            SimpleNamespace(filename="brief.pdf", st_mode=0o100644),
        ]
        with patch.object(fs.SftpHandler, "_connect", return_value=(ssh, sftp)):
            assert fs._sftp({"folder": "/Post"}, {}) == ["2026"]
        ssh.close.assert_called_once()

    def test_dropbox_skips_files(self):
        import dropbox

        client = MagicMock()
        client.clone.return_value = client
        client.files_list_folder.return_value = MagicMock(
            entries=[dropbox.files.FolderMetadata(name="2026ff"), dropbox.files.FileMetadata(name="brief.pdf")],
            has_more=False,
        )
        with patch.object(fs.DropboxHandler, "_client", return_value=client):
            assert fs._dropbox({"folder": "/"}, {}) == ["2026ff"]
        assert client.files_list_folder.call_args.args == ("",)
