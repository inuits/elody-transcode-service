from pathlib import Path
from unittest.mock import MagicMock
from zipfile import ZipFile

import app  # noqa: F401  # loads the app before the transcoder (circular import)
import pytest
from transcoders.transcoder import MAX_NAME_BYTES, Transcoder, _safe_file_name


def production(entity_id, title):
    return {"_id": entity_id, "id": entity_id, "metadata": [{"key": "title", "value": title}]}


@pytest.fixture
def zip_run(monkeypatch):
    """Runs create_zip without services; returns the zip's name, entries and statuses."""
    transcoder = Transcoder(storage_service=MagicMock())
    entities = {}
    result = {"statuses": []}

    def add_file(zipfile, working_dir, mediafile, headers, destination_path="", **_):
        zipfile.writestr(str(Path(destination_path) / mediafile["original_filename"]), b"x")

    def upload(entity_id, zip_location, *args, **kwargs):
        result["name"] = zip_location.name
        with ZipFile(zip_location) as uploaded:
            result["entries"] = sorted(uploaded.namelist())

    def get_entity(entity_id, headers=None):
        if entity_id not in entities:
            raise RuntimeError("404 Not Found")
        return entities[entity_id]

    for name, fake in {
        "get_entity": get_entity,
        "get_entity_mediafiles": lambda *a, **k: {
            "results": [{"_id": "MF-1", "original_filename": "poster.jpg"}]
        },
        "add_single_file_to_zip": add_file,
        "upload_zip_to_download_entity": upload,
        "set_download_entity_progress": lambda entity_id, status, headers=None: result[
            "statuses"
        ].append(status),
    }.items():
        monkeypatch.setattr(transcoder, f"_Transcoder__{name}", fake)

    def run(*productions, **body):
        entities.update({entity["id"]: entity for entity in productions})
        transcoder.create_zip(
            {
                "entities": [entity["id"] for entity in productions],
                "mediafiles": [],
                "download_entity_id": "DL-1",
                "download_entity_title": "Download",
                **body,
            }
        )
        return result

    run.transcoder = transcoder
    return run


def test_names_the_zip_and_its_folder_after_the_entity(zip_run):
    result = zip_run(production("PR-1", "Hamlet"), entity_name_key="title")

    assert result["name"].startswith("Hamlet-")
    assert result["entries"] == ["Hamlet/poster.jpg"]


def test_keeps_the_id_as_folder_and_the_title_as_zip_name_by_default(zip_run):
    result = zip_run(production("PR-1", "Hamlet"))

    assert result["name"].startswith("Download-")
    assert result["entries"] == ["PR-1/poster.jpg"]


def test_entities_with_the_same_name_get_their_own_folder(zip_run):
    result = zip_run(
        production("PR-1", "Hamlet"), production("PR-2", "Hamlet"), entity_name_key="title"
    )

    assert result["entries"] == ["Hamlet (PR-2)/poster.jpg", "Hamlet/poster.jpg"]


def test_a_long_name_still_gives_a_zip(zip_run):
    result = zip_run(production("PR-1", "é" * 300), entity_name_key="title")

    assert result["statuses"][-1] == "Finished"
    assert len(result["name"].encode()) < 255


def test_a_failing_name_lookup_falls_back_to_the_title(zip_run, monkeypatch):
    lookups = iter([RuntimeError("503"), production("PR-1", "Hamlet")])

    def flaky_get_entity(entity_id, headers=None):
        outcome = next(lookups)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(zip_run.transcoder, "_Transcoder__get_entity", flaky_get_entity)
    result = zip_run(production("PR-1", "Hamlet"), entity_name_key="title")

    assert result["name"].startswith("Download-")
    assert result["statuses"][-1] == "Finished"


def test_safe_file_name_caps_bytes_without_splitting_characters():
    name = _safe_file_name("é" * 300)

    assert len(name.encode()) <= MAX_NAME_BYTES
    assert name == "é" * (MAX_NAME_BYTES // 2)


def test_safe_file_name_replaces_path_separators():
    assert _safe_file_name(" Hamlet / Macbeth ") == "Hamlet _ Macbeth"
