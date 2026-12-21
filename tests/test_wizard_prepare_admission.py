import threading

import pytest


def test_repeated_prepare_observes_same_job_without_cancelling(tmp_path, monkeypatch):
    from core.project import create_project
    from server.api import create_app
    from server.wizard import WizardJob
    monkeypatch.setenv("ZUCKER_DATA_ROOT", str(tmp_path / "home"))
    app = create_app()
    state = app.config["ZUCKER_STATE"]
    project = create_project("Admission", str(tmp_path / "admission.zuckervid"))
    project.data["inputs"].update(master={"path": str(tmp_path / "master.wav")},
                                  videos=[{"path": str(tmp_path / "camera.mp4")}])
    project.data["settings"].setdefault("wizard", {})["platform"] = "youtube"
    state.project = project
    job = WizardJob(id="current", project_path=str(project.folder), stage="sync")
    state.wizard._job = job
    def must_not_reset():
        pytest.fail("A retry cancelled the active job")
    monkeypatch.setattr(state.wizard, "reset", must_not_reset)
    body = {"project_id": str(project.folder), "platform": "youtube",
            "master": str(tmp_path / "master.wav"), "videos": [str(tmp_path / "camera.mp4")]}
    response = app.test_client().post("/api/v1/wizard/prepare", json=body)
    assert response.status_code == 202
    assert response.get_json()["stage"] == "sync"
    assert not job.cancel_event.is_set()
    # A different input set cannot borrow or cancel the running job.
    body["videos"] = [str(tmp_path / "other.mp4")]
    assert app.test_client().post("/api/v1/wizard/prepare", json=body).status_code == 409
    assert not job.cancel_event.is_set()
    job.status = "cancelling"
    assert app.test_client().post("/api/v1/wizard/prepare", json=body).status_code == 409


def test_visual_media_cancellation_reaps_child_and_preserves_signal(monkeypatch):
    import subprocess
    import sys
    from server import camera_sync
    from server.wizard import WizardCancelled
    started = threading.Event()
    cancelled = threading.Event()
    children = []
    real_popen = subprocess.Popen
    def spawn(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        children.append(process)
        started.set()
        return process
    monkeypatch.setattr(camera_sync.subprocess, "Popen", spawn)
    def check():
        if cancelled.is_set():
            raise WizardCancelled()
    def request_cancel():
        assert started.wait(5)
        cancelled.set()
    requester = threading.Thread(target=request_cancel)
    requester.start()
    with pytest.raises(WizardCancelled), camera_sync.cancellation_checks(check):
        camera_sync._run_media([sys.executable, "-c", "import time; time.sleep(30)"], timeout=60)
    requester.join(timeout=2)
    assert not requester.is_alive()
    assert children and children[0].poll() is not None
    assert cancelled.is_set()


def test_visual_media_drains_output_and_preserves_failures():
    import subprocess
    import sys
    from server.camera_sync import _run_media
    result = _run_media([sys.executable, "-c", "import sys; sys.stdout.write('x'*200000); sys.stderr.write('y'*200000)"], timeout=5)
    assert len(result.stdout) == len(result.stderr) == 200000
    with pytest.raises(subprocess.CalledProcessError) as error:
        _run_media([sys.executable, "-c", "import sys; sys.stderr.write('failed'); sys.exit(7)"], timeout=5)
    assert error.value.returncode == 7 and error.value.stderr == b"failed"


def test_page_lease_cancels_abandoned_job_but_rejects_other_pages(tmp_path):
    from server.wizard import WizardJob, WizardRunner
    page = "12345678-1234-1234-1234-123456789abc"
    project = str(tmp_path / "current.zuckervid")
    job = WizardJob(id="current", project_path=project)
    runner = WizardRunner(_job=job)
    runner.claim_page(page)
    assert runner.heartbeat_page(page, project)
    assert not runner.heartbeat_page("another-page", project)
    assert not runner.heartbeat_page(page, str(tmp_path / "other.zuckervid"))
    with pytest.raises(RuntimeError):
        runner.claim_page("87654321-1234-1234-1234-123456789abc")
    with runner._lock:
        job.page_deadline = 0
    assert job.cancel_event.wait(3)
    assert job.status == "cancelling"
