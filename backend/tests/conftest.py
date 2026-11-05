"""Settings shared by every backend test."""
import pytest


@pytest.fixture(autouse=True)
def _writes_go_to_a_temporary_folder(tmp_path_factory, monkeypatch):
    # The app writes run traces (REQ-504), uploaded documents (REQ-406) and training datasets under
    # data/ in the working directory by default. Tests keep all three in a temporary folder, so
    # running them leaves the clone clean and nothing from a test can reach an image built from it.
    # A test may still point any of them elsewhere itself.
    from backend import applications, lora_pipeline, traces
    monkeypatch.setattr(traces, "TRACES_DIR", tmp_path_factory.mktemp("traces"))
    monkeypatch.setattr(applications, "UPLOAD_ROOT", str(tmp_path_factory.mktemp("uploads")))
    monkeypatch.setattr(lora_pipeline, "DATASET_DIR", tmp_path_factory.mktemp("datasets"))
