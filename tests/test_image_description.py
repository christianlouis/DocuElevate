"""Tests for describing picture-only documents with a vision model when OCR finds no text."""

import base64
import io
import json
from unittest.mock import MagicMock, patch

import httpx
import pytest
from PIL import Image
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.models import FileRecord, UserProfile
from app.tasks.extract_metadata_with_gpt import extract_metadata_with_gpt
from app.utils.ai_provider import IMAGE_TOKEN_ESTIMATE, OllamaProvider, estimate_message_tokens
from app.utils.image_description import (
    MAX_IMAGE_SIDE,
    ImageDescription,
    build_messages,
    describe_document,
    needs_image_description,
    parse_description,
    pick_pages,
    resolve_document_path,
)
from app.utils.provider_limits import ProviderRateLimited

# OCR output of a real 14-page PDF of photos of a burst pipe: noise, no words.
PHOTO_OCR_NOISE = (
    "\n2\ny\n“4\n©\n>\n>\n\na\n\nAt\n\nLo!\nML.\n\n„nd\nBr >\n\nes\n\n?\n\n\n\n5 # iL %\n„NR e% Da in x\n"
    "TITTEN pe\nER\n\nTr 7\n+ h\n\n\nay\n“ Bin 4 he >\n7 r . A\nras ,\nRs .\n\n\n3\nWage\noot\nma\n"
)
LETTER_TEXT = (
    "Sehr geehrter Herr Muster, vielen Dank für Ihre Anfrage vom 3. März. Wir bestätigen hiermit den "
    "Eingang Ihrer Schadensmeldung und werden den Schaden an der Wasserleitung in den nächsten Tagen "
    "durch einen Gutachter prüfen lassen. Bitte halten Sie die Rechnung des Installateurs bereit und "
    "senden Sie uns die Fotos des Schadens. Mit freundlichen Grüßen, Ihre Versicherung"
)
DESCRIPTION_JSON = json.dumps(
    {
        "is_picture": True,
        "kind": "photo",
        "description": "Fotos eines Wasserschadens: eine geplatzte Kupferleitung unter einer Spüle, nasser Boden.",
        "visible_text": "Geberit",
    }
)
METADATA_JSON = json.dumps(
    {
        "filename": "Fotos_Rohrbruch_Kueche",
        "document_type": "Photo",
        "title": "Fotos Rohrbruch Küche",
        "tags": ["Wasserschaden"],
        "summary": "Fotos eines Rohrbruchs unter der Spüle.",
    }
)


def _photo_pdf(path, pages: int = 3, size=(2400, 1800)) -> None:
    images = [Image.new("RGB", size, (40 * index % 255, 120, 200)) for index in range(pages)]
    images[0].save(path, "PDF", save_all=True, append_images=images[1:])


@pytest.fixture(autouse=True)
def _no_poppler(monkeypatch):
    """Render pages with Pillow so the tests do not need Poppler (CI runners do not install it)."""

    def fake_convert_checked(path, **kwargs):
        with open(path, "rb") as handle:
            if not handle.read(5).startswith(b"%PDF"):
                raise ValueError("not a PDF")
        return [Image.new("RGB", (2400, 1800), (kwargs["first_page"] * 30 % 255, 90, 160))]

    monkeypatch.setattr("pdf2image.convert_from_path", fake_convert_checked)


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    return tmp_path


@pytest.mark.unit
class TestNeedsImageDescription:
    def test_photo_noise_needs_description(self):
        assert needs_image_description(PHOTO_OCR_NOISE) is True

    def test_empty_text_needs_description(self):
        assert needs_image_description("") is True
        assert needs_image_description(None) is True

    def test_real_letter_does_not(self):
        assert needs_image_description(LETTER_TEXT) is False


@pytest.mark.unit
@pytest.mark.parametrize(
    ("count", "limit", "expected"),
    [(14, 4, [1, 5, 10, 14]), (3, 4, [1, 2, 3]), (5, 1, [1]), (0, 4, []), (10, 2, [1, 10])],
)
def test_pick_pages_spreads_over_document(count, limit, expected):
    assert pick_pages(count, limit) == expected


@pytest.mark.unit
class TestParseDescription:
    def test_valid_json(self):
        result = parse_description(f"```json\n{DESCRIPTION_JSON}\n```", [1, 2])
        assert result == ImageDescription(
            is_picture=True,
            kind="photo",
            description="Fotos eines Wasserschadens: eine geplatzte Kupferleitung unter einer Spüle, nasser Boden.",
            visible_text="Geberit",
            pages=[1, 2],
        )

    @pytest.mark.parametrize("content", [None, "", "no json", "[1]", '{"kind": "photo"}', '{"description": ""}'])
    def test_unusable_answers(self, content):
        assert parse_description(content, [1]) is None

    def test_long_values_are_cut(self):
        result = parse_description(json.dumps({"description": "x" * 5000, "visible_text": "y" * 5000}), [1])
        assert result is not None
        assert len(result.description) == 2000
        assert len(result.visible_text) == 1000
        assert result.kind == "other"


@pytest.mark.unit
def test_metadata_input_names_the_source_and_keeps_fragments():
    description = parse_description(DESCRIPTION_JSON, [1])
    text = description.as_metadata_input("Rohrbruch_Fotos_PDF.pdf", PHOTO_OCR_NOISE)
    assert "Rohrbruch_Fotos_PDF.pdf" in text
    assert "geplatzte Kupferleitung" in text
    assert "Geberit" in text
    assert "written by an AI model" in text


@pytest.mark.unit
def test_build_messages_sends_low_detail_images():
    messages = build_messages(["data:image/jpeg;base64,AAAA"], "fotos.pdf", "German")
    parts = messages[1]["content"]
    assert parts[0]["type"] == "text" and "German" in parts[0]["text"] and "fotos.pdf" in parts[0]["text"]
    assert parts[1] == {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA", "detail": "low"}}


@pytest.mark.unit
def test_token_estimate_counts_images_not_base64():
    huge = "data:image/jpeg;base64," + "A" * 300_000
    messages = build_messages([huge, huge], None, "English")
    estimate = estimate_message_tokens(messages)
    assert 2 * IMAGE_TOKEN_ESTIMATE <= estimate < 2 * IMAGE_TOKEN_ESTIMATE + 1000
    assert estimate_message_tokens([{"role": "user", "content": "x" * 300}]) == 100


@pytest.mark.unit
class TestResolveDocumentPath:
    def test_finds_tmp_file(self, workdir):
        _photo_pdf(workdir / "tmp" / "scan.pdf", pages=1, size=(100, 100))
        assert resolve_document_path("scan.pdf", []) == (workdir / "tmp" / "scan.pdf").resolve()

    def test_rejects_path_outside_workdir(self, workdir, tmp_path_factory):
        outside = tmp_path_factory.mktemp("outside") / "x.pdf"
        _photo_pdf(outside, pages=1, size=(100, 100))
        assert resolve_document_path(str(outside), [str(outside)]) is None

    def test_rejects_traversal_and_symlink(self, workdir, tmp_path_factory):
        outside = tmp_path_factory.mktemp("outside2") / "x.pdf"
        _photo_pdf(outside, pages=1, size=(100, 100))
        (workdir / "tmp" / "link.pdf").symlink_to(outside)
        assert resolve_document_path("link.pdf", []) is None
        assert resolve_document_path("../../" + str(outside), []) is None

    def test_falls_back_to_record_paths(self, workdir):
        (workdir / "processed").mkdir()
        processed = workdir / "processed" / "done.pdf"
        _photo_pdf(processed, pages=1, size=(100, 100))
        assert resolve_document_path("gone.pdf", [None, str(processed)]) == processed.resolve()


@pytest.mark.unit
def test_describe_document_renders_small_jpegs(workdir):
    pdf = workdir / "tmp" / "photos.pdf"
    _photo_pdf(pdf, pages=6)
    provider = MagicMock()
    provider.chat_completion.return_value = DESCRIPTION_JSON

    result = describe_document(pdf, provider, "vision-model", original_name="photos.pdf", max_pages=3)

    assert result is not None and result.pages == [1, 3, 6]
    kwargs = provider.chat_completion.call_args.kwargs
    assert kwargs["model"] == "vision-model"
    images = [part for part in kwargs["messages"][1]["content"] if part["type"] == "image_url"]
    assert len(images) == 3
    for part in images:
        url = part["image_url"]["url"]
        assert url.startswith("data:image/jpeg;base64,")
        with Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1]))) as image:
            assert image.format == "JPEG"
            assert max(image.size) <= MAX_IMAGE_SIDE


@pytest.mark.unit
def test_describe_document_returns_none_for_unreadable_pdf(workdir):
    broken = workdir / "tmp" / "broken.pdf"
    broken.write_bytes(b"not a pdf")
    provider = MagicMock()
    assert describe_document(broken, provider, "m") is None
    provider.chat_completion.assert_not_called()


@pytest.mark.unit
@patch("app.tasks.extract_metadata_with_gpt.embed_metadata_into_pdf")
@patch("app.tasks.extract_metadata_with_gpt.log_task_progress")
@patch("app.tasks.extract_metadata_with_gpt.get_ai_provider")
class TestExtractMetadataWithPictures:
    @pytest.fixture(autouse=True)
    def _record(self, db_session, monkeypatch):
        db_session.add(
            FileRecord(
                id=987654,
                filehash="photo-doc",
                local_filename="/tmp/photos.pdf",
                original_filename="Rohrbruch_Fotos_PDF.pdf",
                file_size=1,
                owner_id="alice",
            )
        )
        db_session.add(UserProfile(user_id="alice", default_document_language="de"))
        db_session.commit()
        factory = sessionmaker(bind=db_session.get_bind(), autoflush=False)
        monkeypatch.setattr("app.tasks.extract_metadata_with_gpt.SessionLocal", factory)
        monkeypatch.setattr(
            "app.tasks.extract_metadata_with_gpt._metadata_for_embedding",
            lambda _file_id, extracted, _observed=None: extracted,
        )

    def _run(self, workdir, provider, mock_get_provider, monkeypatch, *, enabled=True, text=PHOTO_OCR_NOISE):
        monkeypatch.setattr(settings, "image_description_enabled", enabled)
        monkeypatch.setattr(settings, "text_repair_enabled", False)
        _photo_pdf(workdir / "tmp" / "photos.pdf", pages=2, size=(400, 300))
        mock_get_provider.return_value = provider
        extract_metadata_with_gpt.request.id = "task-image-description"
        return extract_metadata_with_gpt.__wrapped__("photos.pdf", text, 987654)

    def test_description_feeds_metadata(self, mock_get_provider, mock_log, mock_embed, workdir, monkeypatch):
        provider = MagicMock()
        provider.chat_completion.side_effect = [DESCRIPTION_JSON, METADATA_JSON]

        result = self._run(workdir, provider, mock_get_provider, monkeypatch)

        assert provider.chat_completion.call_count == 2
        vision_messages = provider.chat_completion.call_args_list[0].kwargs["messages"]
        assert any(part["type"] == "image_url" for part in vision_messages[1]["content"])
        instruction = vision_messages[1]["content"][0]["text"]
        assert "German" in instruction  # the owner's document language as the last fallback
        assert "language of the file name" in instruction
        assert "Rohrbruch_Fotos_PDF.pdf" in instruction
        metadata_prompt = provider.chat_completion.call_args_list[1].kwargs["messages"][1]["content"]
        assert "geplatzte Kupferleitung" in metadata_prompt
        assert result["metadata"]["image_description"]["kind"] == "photo"
        assert result["metadata"]["image_description"]["pages"] == [1, 2]
        # The document's own text stays the OCR text; the description lives in the metadata.
        assert mock_embed.delay.call_args.args[1] == PHOTO_OCR_NOISE
        steps = [c.args[1:3] for c in mock_log.call_args_list]
        assert ("describe_images", "success") in steps

    def test_switch_off_sends_no_images(self, mock_get_provider, _mock_log, _mock_embed, workdir, monkeypatch):
        provider = MagicMock()
        provider.chat_completion.return_value = METADATA_JSON

        result = self._run(workdir, provider, mock_get_provider, monkeypatch, enabled=False)

        provider.chat_completion.assert_called_once()
        assert "image_description" not in result["metadata"]

    def test_readable_text_sends_no_images(self, mock_get_provider, _mock_log, _mock_embed, workdir, monkeypatch):
        provider = MagicMock()
        provider.chat_completion.return_value = METADATA_JSON

        self._run(workdir, provider, mock_get_provider, monkeypatch, text=LETTER_TEXT)

        provider.chat_completion.assert_called_once()

    def test_metadata_backfill_sends_no_images(self, mock_get_provider, _mock_log, _mock_embed, workdir, monkeypatch):
        monkeypatch.setattr(settings, "image_description_enabled", True)
        _photo_pdf(workdir / "tmp" / "photos.pdf", pages=1, size=(200, 200))
        provider = MagicMock()
        provider.chat_completion.return_value = METADATA_JSON
        mock_get_provider.return_value = provider
        extract_metadata_with_gpt.request.id = "task-backfill"

        extract_metadata_with_gpt.__wrapped__("photos.pdf", PHOTO_OCR_NOISE, 987654, allow_text_repair=False)

        provider.chat_completion.assert_called_once()

    def test_local_model_without_vision_is_not_asked(
        self, mock_get_provider, mock_log, mock_embed, workdir, monkeypatch
    ):
        """A text-only local model gets no pictures; the step says why and the document goes on."""
        provider = OllamaProvider("http://ollama:11434")
        shown = httpx.Response(
            200, json={"capabilities": ["completion", "tools"]}, request=httpx.Request("POST", "x:/")
        )
        answer = httpx.Response(200, json={"message": {"content": METADATA_JSON}}, request=httpx.Request("POST", "x:/"))
        with patch("httpx.post", side_effect=[shown, answer]) as post:
            result = self._run(workdir, provider, mock_get_provider, monkeypatch)

        assert [call.args[0].rsplit("/", 1)[1] for call in post.call_args_list] == ["show", "chat"]
        assert not any(message.get("images") for message in post.call_args.kwargs["json"]["messages"])
        assert "image_description" not in result["metadata"]
        mock_embed.delay.assert_called_once()
        note = next(c.args[3] for c in mock_log.call_args_list if c.args[1] == "describe_images")
        assert "cannot read pictures" in note

    def test_vision_error_continues_without_description(
        self, mock_get_provider, mock_log, mock_embed, workdir, monkeypatch
    ):
        provider = MagicMock()
        provider.chat_completion.side_effect = [ValueError("model does not accept images"), METADATA_JSON]

        result = self._run(workdir, provider, mock_get_provider, monkeypatch)

        assert "image_description" not in result["metadata"]
        mock_embed.delay.assert_called_once()
        assert ("describe_images", "failure") in [c.args[1:3] for c in mock_log.call_args_list]

    def test_rate_limit_is_raised_for_retry(self, mock_get_provider, _mock_log, mock_embed, workdir, monkeypatch):
        provider = MagicMock()
        provider.chat_completion.side_effect = ProviderRateLimited("slow down", 5)

        with pytest.raises(ProviderRateLimited):
            self._run(workdir, provider, mock_get_provider, monkeypatch)
        mock_embed.delay.assert_not_called()
