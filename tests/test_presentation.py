"""Presentation integration tests: real orchestration, no paid model calls."""
import json
import threading
import time
import zipfile
import io

import httpx
import pytest

from evoagents.config import Settings
from evoagents.engine import AgentSpec, SessionEngine
from evoagents.presentation import PresentationController, PresentationServer, RehearsalClient, parse_agents


def wait(controller):
    controller.worker.join(timeout=15)
    assert not controller.worker.is_alive()
    assert controller.error is None, controller.error
    return controller.snapshot()


def test_rehearsal_real_handoff_and_results_survive_restart(tmp_path):
    settings = Settings(data_dir=tmp_path, max_steps=30)
    controller = PresentationController(settings, rehearsal=True)
    controller.start({"task": "Exercise the local interface"})
    state = wait(controller)
    assert state["status"] == "completed"
    assert state["mode"] == "rehearsal"
    assert state["metrics"]["agent_turns"] == 9
    artifact = next(a for a in state["artifacts"] if a["submitted"])
    assert "not an in-class test result" in controller.artifact_file(artifact["id"]).read_text()
    assert all("api_key" not in json.dumps(e).lower() for e in state["events"])
    with zipfile.ZipFile(io.BytesIO(controller.export())) as archive:
        assert "state.json" in archive.namelist()
        assert any(n.endswith("/result.html") for n in archive.namelist())
        assert not any("private/" in n or n.endswith(".env") for n in archive.namelist())
    reloaded = PresentationController(settings, rehearsal=True)
    assert reloaded.snapshot()["status"] == "completed"
    assert reloaded.current_id == state["run_id"]


def test_pause_between_actions_keeps_original_budget(tmp_path):
    controller = PresentationController(Settings(data_dir=tmp_path, max_steps=30), rehearsal=True)
    controller.start({"task": "Exercise pause"})
    with pytest.raises(ValueError, match="正在运行"):
        controller.start({"task": "Duplicate click"})
    controller.pause()
    state = wait(controller)
    assert state["status"] == "paused"
    assert state["turn_limit"] == 30
    assert 0 <= state["metrics"]["agent_turns"] < 9
    # A real client is stateless; scripted replay needs to resume its index.
    index = state["metrics"]["agent_turns"]
    def resume_client():
        client = RehearsalClient()
        client.index = index
        return client
    controller.client_factory = resume_client
    controller.resume({})
    assert wait(controller)["status"] == "completed"
    assert controller.read_state()["turn_limit"] == 30


class ApprovalClient:
    def __init__(self):
        self.count = 0
    def complete(self, *args, **kwargs):
        self.count += 1
        if self.count == 1:
            return json.dumps({"action": "tool", "name": "run_python", "arguments": {"path": "verify.py"}})
        return json.dumps({"action": "finish", "summary": "Execution was denied", "success": False})
    def close(self):
        pass


def test_approval_is_explicit_and_stale_request_cannot_approve(tmp_path):
    client = ApprovalClient()
    controller = PresentationController(Settings(api_key="test-value", data_dir=tmp_path), client_factory=lambda: client)
    controller.start({"task": "Run verify.py", "agents_text": json.dumps([
        {"id": "lead", "name": "Lead", "role": "Coordinate", "allowed_tools": ["run_python"]},
        {"id": "peer", "name": "Peer", "role": "Review", "allowed_tools": []}])})
    state = wait(controller)
    assert state["status"] == "waiting_human"
    request = state["pending"]["id"]
    with pytest.raises(ValueError, match="过期"):
        controller.respond({"pending_id": "wrong", "approved": True})
    with pytest.raises(ValueError, match="明确"):
        controller.respond({"pending_id": request, "text": "yes"})
    controller.respond({"pending_id": request, "approved": False, "text": "Do not execute"})
    assert wait(controller)["status"] == "failed"
    assert controller.read_state()["metrics"]["tool_calls"] == 0


def test_classroom_options_persist_without_changing_base_model(tmp_path):
    settings = Settings(data_dir=tmp_path, provider="deepseek", model="deepseek-flash",
                        reasoning_effort="high", max_output_tokens=16384)
    controller = PresentationController(settings, rehearsal=True)
    assert controller.settings.reasoning_effort == "low"
    assert not controller.auto_approve
    controller.configure({"auto_approve": True})
    loaded = PresentationController(settings, rehearsal=True)
    assert loaded.auto_approve and loaded.fast_mode
    assert loaded.settings.model == settings.model
    assert loaded.settings.max_output_tokens == 16384
    assert settings.reasoning_effort == "high"
    loaded.configure({"fast_mode": False, "auto_approve": False})
    assert loaded.settings.reasoning_effort == "high"
    with pytest.raises(ValueError):
        loaded.configure({"auto_approve": "true"})
    loaded.busy = True
    with pytest.raises(ValueError, match="暂停"):
        loaded.configure({"auto_approve": True})


def test_auto_approval_resumes_original_pending_operation(tmp_path, monkeypatch):
    client = ApprovalClient()
    controller = PresentationController(Settings(api_key="test-value", data_dir=tmp_path),
                                        client_factory=lambda: client)
    controller.start({"task": "Run verify.py", "agents_text": json.dumps([
        {"id": "lead", "name": "Lead", "role": "Coordinate", "allowed_tools": ["run_python"]},
        {"id": "peer", "name": "Peer", "role": "Review", "allowed_tools": []}])})
    state = wait(controller)
    assert state["status"] == "waiting_human"
    original = (state["run_id"], state["task_id"], state["turn_limit"])
    from evoagents.tools import ToolRunner
    calls = []
    def execute(self, agent_id, name, arguments, *, approved=False):
        calls.append((agent_id, name, arguments, approved))
        return {"ok": True, "stdout": "verified"}
    monkeypatch.setattr(ToolRunner, "execute", execute)
    controller.configure({"auto_approve": True})
    controller.resume({})
    state = wait(controller)
    assert state["pending"] is None
    assert (state["run_id"], state["task_id"], state["turn_limit"]) == original
    assert calls == [("lead", "run_python", {"path": "verify.py"}, True)]
    assert state["metrics"]["auto_approved_operations"] == 1


def test_auto_approval_does_not_answer_human_questions(tmp_path):
    class QuestionClient(ApprovalClient):
        def complete(self, *args, **kwargs):
            return json.dumps({"action": "ask_human", "question": "Which private dataset?", "reason": "Missing input"})
    controller = PresentationController(Settings(api_key="test-value", data_dir=tmp_path),
                                        auto_approve=True, client_factory=QuestionClient)
    controller.start({"task": "Analyze my dataset", "scenario": "software"})
    assert wait(controller)["status"] == "waiting_human"
    with pytest.raises(ValueError, match="先回答"):
        controller.resume({})


def test_assisted_delivery_keeps_original_engine_evidence(tmp_path):
    from evoagents.memory import atomic_json
    controller = PresentationController(Settings(data_dir=tmp_path), rehearsal=True)
    controller.start({"task": "Prepare a genuine deliverable"})
    original = wait(controller)
    atomic_json(controller.root() / "assisted-delivery.json", {
        "task_id": original["task_id"], "verified": True,
        "summary": "Assistant-assisted delivery, independently verified.",
        "demo_url": "http://127.0.0.1:8770/"})
    delivered = controller.snapshot()
    assert delivered["status"] == "delivered"
    assert delivered["engine_status"] == original["status"]
    assert delivered["metrics"] == original["metrics"]
    assert controller.read_state()["final_output"] == original["final_output"]
    atomic_json(controller.root() / "assisted-delivery.json", {
        "task_id": "another-task", "verified": True, "summary": "Wrong task"})
    assert controller.snapshot()["status"] == original["status"]


def test_roles_permissions_and_local_input_manifest(tmp_path):
    with pytest.raises(ValueError, match="保留"):
        parse_agents(json.dumps([
            {"id": "lead", "name": "Lead", "role": "Coordinate"},
            {"id": "assistant_delivery", "name": "Dev", "role": "Implement"}]), "custom")
    agents = parse_agents("## Coordinator\nCoordinate work.\n## Analyst\nAnalyze local inputs.", "custom")
    assert len(agents) == 2
    assert all(not {"search_web", "fetch_url", "git_push"} & set(a.allowed_tools) for a in agents)
    controller = PresentationController(Settings(data_dir=tmp_path), rehearsal=True)
    with pytest.raises(ValueError, match="名称唯一"):
        controller.start({"task": "read input", "inputs": [{"name": "../secret", "content": "x"}]})
    controller.start({"task": "read input", "inputs": [{"name": "data.csv", "content": "room,count\nA,2"}]})
    state = wait(controller)
    for agent in state["agents"]:
        files = list((controller.root() / "agents" / agent["id"] / "workspace" / "inputs").glob("*/data.csv.txt"))
        assert len(files) == 1
        assert files[0].read_text().endswith("A,2")
    assert "Input data files copied explicitly" in state["task"]


def test_artifact_symlink_and_traversal_are_not_served(tmp_path):
    controller = PresentationController(Settings(data_dir=tmp_path), rehearsal=True)
    controller.start({"task": "Exercise file boundaries"})
    state = wait(controller)
    workspace = controller.root() / "agents" / "writer" / "workspace"
    secret = tmp_path / "secret.txt"
    secret.write_text("do not expose")
    (workspace / "linked.txt").symlink_to(secret)
    (workspace / ".env").write_text("private")
    assert not {"linked.txt", ".env"} & {a["name"] for a in controller.snapshot()["artifacts"]}
    artifact = next(a for a in state["artifacts"] if a["submitted"])
    with pytest.raises(ValueError):
        controller.artifact_file(artifact["id"], "../../../../secret.txt")


def test_http_csrf_preview_sandbox_and_download(tmp_path):
    controller = PresentationController(Settings(data_dir=tmp_path), rehearsal=True)
    server = PresentationServer(("127.0.0.1", 0), controller)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", trust_env=False) as http:
            assert http.get("/").status_code == 200
            assert http.post("/api/start", json={"task": "demo"}).status_code == 403
            assert http.post("/api/start", json={"task": "demo"}, headers={"X-Evo-Presentation": "1", "Origin": "https://evil.invalid"}).status_code == 403
            response = http.post("/api/start", json={"task": "demo"}, headers={"X-Evo-Presentation": "1"})
            assert response.status_code == 202
            state = wait(controller)
            artifact = next(a for a in state["artifacts"] if a["submitted"])
            response = http.get(f"/api/preview/{artifact['id']}/")
            assert response.status_code == 200
            assert "sandbox allow-scripts" in response.headers["content-security-policy"]
            assert "connect-src 'none'" in response.headers["content-security-policy"]
            response = http.get(f"/api/artifacts/{artifact['id']}")
            assert "attachment" in response.headers["content-disposition"]
            assert http.get("/api/export").content[:2] == b"PK"
            assert http.get("/api/state", headers={"Host": "evil.invalid"}).status_code == 403
    finally:
        server.shutdown()
        server.server_close()


def test_engine_pause_does_not_consume_turn_or_extend_budget(tmp_path):
    engine = SessionEngine.create(tmp_path / "engine", [AgentSpec("lead", "Lead", "Coordinate"), AgentSpec("peer", "Peer", "Review")], None, max_steps=12)
    engine.start_task("A real task")
    engine.should_pause = lambda: True
    result = engine.run()
    assert result["status"] == "running"
    assert result["metrics"]["agent_turns"] == 0
    assert engine.state["turn_limit"] == 12


def test_wifi_viewer_requires_link_and_cannot_control_or_switch_run(tmp_path):
    controller = PresentationController(Settings(data_dir=tmp_path), rehearsal=True)
    controller.start({"task": "Prepare a result for teammates"})
    state = wait(controller)
    viewer = PresentationController(Settings(data_dir=tmp_path), rehearsal=True)
    server = PresentationServer(("127.0.0.1", 0), viewer, view_only=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", trust_env=False) as http:
            assert http.get("/api/state").status_code == 403
            landing = http.get("/")
            assert landing.status_code == 200
            assert "共享链接或访问码" in landing.text
            assert http.get("/join/wrong").status_code == 403
            response = http.get(f"/join/{server.viewer_token}")
            assert response.status_code == 303
            assert "HttpOnly" in response.headers["set-cookie"]
            assert "SameSite=Lax" in response.headers["set-cookie"]
            assert 'class="viewer present"' in http.get("/").text
            snapshot = http.get("/api/state").json()
            assert snapshot["view_only"] and snapshot["status"] == "completed"
            assert snapshot["pending"] is None and snapshot["runs"] == []
            for route in ("start", "pause", "resume", "respond", "options"):
                assert http.post(f"/api/{route}", json={}, headers={"X-Evo-Presentation": "1"}).status_code == 403
            assert http.get(f"/api/runs/{state['run_id']}").status_code == 403
            assert http.get("/api/export").status_code == 403
            artifact = next(a for a in state["artifacts"] if a["submitted"])
            assert http.get(f"/api/preview/{artifact['id']}/").status_code == 200
            assert http.get(f"/api/artifacts/{artifact['id']}").status_code == 200
            assert http.get("/api/state", headers={"Host":"evil.invalid"}).status_code == 403
            # Changes selected on the controller are picked up without restarting.
            controller.start({"task": "Second result"})
            wait(controller)
            assert http.get("/api/state").json()["run_id"] == controller.current_id
    finally:
        server.shutdown()
        server.server_close()
