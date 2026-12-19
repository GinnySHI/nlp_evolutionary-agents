import json
import os
from pathlib import Path

import pytest

import evoagents.engine as engine_module
from evoagents.engine import ActionError, AgentSpec, SessionEngine
from evoagents.memory import atomic_json
from evoagents.scenarios import scenario


class FakeClient:
    def __init__(self, actions):
        self.actions = list(actions)
        self.prompts = []

    def complete(self, messages, *, json_mode=True):
        self.prompts.append(messages)
        if "Reflect on your collaboration" in messages[0]["content"]:
            return json.dumps({"lesson": "Check output before marking it complete."})
        if not self.actions:
            raise RuntimeError("No scripted actions remain")
        value = self.actions.pop(0)
        return json.dumps(value) if isinstance(value, dict) else value


class FakeTools:
    def __init__(self, root, *, agent_ids, **kwargs):
        self.root = root
        self.calls = []
        for agent_id in agent_ids:
            self.workspace(agent_id).mkdir(parents=True, exist_ok=True)

    def workspace(self, agent_id):
        return self.root / agent_id / "workspace"

    def specifications(self):
        return [
            {"name": "write_file", "parameters": {"type": "object", "required": ["path", "content"],
             "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "additionalProperties": False}},
            {"name": "run_python", "parameters": {"type": "object", "required": ["path"],
             "properties": {"path": {"type": "string"}}, "additionalProperties": False}},
            {"name": "read_file", "parameters": {"type": "object", "required": ["path"],
             "properties": {"path": {"type": "string"}}, "additionalProperties": False}},
        ]

    def requires_approval(self, name):
        return name == "run_python"

    def execute(self, agent_id, name, arguments, *, approved=False):
        self.calls.append((agent_id, name, arguments, approved))
        if name == "write_file":
            (self.workspace(agent_id) / arguments["path"]).write_text(arguments["content"])
        if name == "run_python" and not approved:
            raise AssertionError("Unapproved execution")
        if name == "read_file":
            return {"ok": True, "content": (self.workspace(agent_id) / arguments["path"]).read_text()}
        return {"ok": True, "result": "done"}


@pytest.fixture
def make_engine(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module, "ToolRunner", FakeTools)

    def factory(actions, max_steps=40):
        client = FakeClient(actions)
        engine = SessionEngine.create(tmp_path / "session", [AgentSpec("lead", "Lead", "Coordinate"),
                    AgentSpec("dev", "Developer", "Implement")], client, max_steps=max_steps)
        return engine, client
    return factory


def delegate(**extra):
    return {"action": "delegate", "recipient": "dev", "task": "Write a short report", "success_criteria": "Contains a verified result", **extra}


def complete(success=True):
    return {"action": "complete", "summary": "Report is ready", "artifacts": [], "success": success}


def review(task_id="subtask-1", accepted=True):
    return {"action": "review", "task_id": task_id, "accepted": accepted, "reason": "Checked the output"}


def finish(success=True):
    return {"action": "finish", "summary": "Work complete", "success": success}


def test_reviewer_can_read_but_cannot_write_or_request_code_execution(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module, "ToolRunner", FakeTools)
    client = FakeClient([
        {"action": "message", "recipient": "reviewer", "content": "Check evidence.md"},
        {"action": "tool", "name": "write_file", "arguments": {"path": "evidence.md", "content": "changed"}},
        {"action": "tool", "name": "run_python", "arguments": {"path": "script.py"}},
        {"action": "tool", "name": "read_file", "arguments": {"path": "evidence.md"}},
    ])
    agents = [AgentSpec(**agent) for agent in scenario("smoke")["agents"]]
    engine = SessionEngine.create(tmp_path / "session", agents, client, max_steps=4)
    evidence = engine.tools.workspace("reviewer") / "evidence.md"
    evidence.write_text("original", encoding="utf-8")
    engine.start_task("Review evidence")
    result = engine.run()

    advertised = json.loads(client.prompts[1][0]["content"].split("Tool specifications: ", 1)[1])
    assert {tool["name"] for tool in advertised} == {"read_file"}
    assert result["metrics"]["invalid_actions"] == 2
    assert result["pending"] is None
    assert engine.tools.calls == [("reviewer", "read_file", {"path": "evidence.md"}, False)]
    assert evidence.read_text(encoding="utf-8") == "original"


def test_approval_rechecks_the_persisted_allowlist(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module, "ToolRunner", FakeTools)
    client = FakeClient([
        {"action": "message", "recipient": "dev", "content": "Run script.py"},
        {"action": "tool", "name": "run_python", "arguments": {"path": "script.py"}},
    ])
    agents = [AgentSpec(**agent) for agent in scenario("software")["agents"]]
    engine = SessionEngine.create(tmp_path / "session", agents, client)
    engine.start_task("Run script")
    pending = engine.run()["pending"]
    assert pending["type"] == "tool_approval"
    assert engine.tools.calls == []

    state = json.loads((engine.root / "state.json").read_text(encoding="utf-8"))
    next(agent for agent in state["agents"] if agent["id"] == "dev")["allowed_tools"] = []
    atomic_json(engine.root / "state.json", state)
    reloaded = SessionEngine.load(engine.root, client)
    with pytest.raises(ValueError, match="unavailable to agent"):
        reloaded.respond("Run it", approved=True)
    assert reloaded.tools.calls == []
    assert reloaded.status()["pending"]["id"] == pending["id"]


@pytest.mark.parametrize("tools", ["read_file", ["new_tool"], ["read_file", "read_file"]])
def test_invalid_tool_allowlists_are_rejected(tools):
    with pytest.raises(ValueError, match="allowed_tools"):
        AgentSpec("reviewer", "Reviewer", "Review", allowed_tools=tools)


def test_cooperation_review_and_memory_survive_new_task(make_engine):
    engine, client = make_engine([delegate(), complete(), review(), finish()])
    engine.start_task("First task")
    events = []
    engine.on_event = events.append
    status = engine.run()
    assert status["status"] == "completed"
    assert status["metrics"]["agent_turns"] == 4
    assert status["metrics"]["subtasks_accepted"] == 1
    assert status["metrics"]["peer_reviewed_completion"] is True
    assert engine.memories["dev"].stats()["successes"] == 1
    assert events
    reloaded = SessionEngine.load(engine.root, client)
    reloaded.start_task("Second task")
    assert reloaded.state["history"][0]["status"] == "completed"
    assert reloaded.state["metrics"]["agent_turns"] == 0
    assert reloaded.memories["dev"].stats()["successes"] == 1
    assert "First task" in json.dumps(reloaded._prompt("dev"))


def test_wait_resume_exact_approval_and_no_replay(make_engine):
    engine, client = make_engine([delegate(), {"action": "tool", "name": "run_python", "arguments": {"path": "test.py"}},
                                  complete(), review(), finish()])
    engine.start_task("Task")
    assert engine.run()["status"] == "waiting_human"
    assert engine.tools.calls == []
    pending_id = engine.state["pending"]["id"]
    reloaded = SessionEngine.load(engine.root, client)
    assert reloaded.state["pending"]["id"] == pending_id
    with pytest.raises(ValueError):
        reloaded.respond("yes")
    status = reloaded.respond("Run the displayed command", approved=True)
    assert status["status"] == "completed"
    assert len(reloaded.tools.calls) == 1
    assert reloaded.tools.calls[0][3] is True
    with pytest.raises(ValueError):
        reloaded.respond("again", approved=True)


def test_changed_file_invalidates_approval(make_engine):
    engine, client = make_engine([{"action": "tool", "name": "run_python", "arguments": {"path": "test.py"}}])
    engine.start_task("Task")
    engine.run()
    (engine.tools.workspace("lead") / "test.py").write_text("print('changed')")
    with pytest.raises(ValueError):
        engine.respond("Approve", approved=True)
    assert engine.tools.calls == []
    assert engine.state["status"] == "waiting_human"


def test_denial_does_not_execute_tool(make_engine):
    engine, client = make_engine([{"action": "tool", "name": "run_python", "arguments": {"path": "test.py"}}, finish(False)])
    engine.start_task("Task")
    engine.run()
    result = engine.respond("Do not run it", approved=False)
    assert result["status"] == "failed"
    assert engine.tools.calls == []


def test_human_question_preserves_execution_and_wait_is_not_active(make_engine):
    engine, client = make_engine([{"action": "ask_human", "question": "Which date?", "reason": "Missing date"},
                                  delegate(), complete(), review(), finish()])
    engine.start_task("Task")
    assert engine.run()["pending"]["type"] == "question"
    result = engine.respond("2026-11-15")
    assert result["status"] == "completed"
    assert result["metrics"]["elapsed_seconds"] >= result["metrics"]["active_seconds"] - 0.1
    assert "2026-11-15" in json.dumps(client.prompts)


def test_private_conversation_never_enters_shared_context(make_engine):
    secret_message = "Private scheduling preference: orange comet"
    engine, client = make_engine(["I will keep this in our private chat.", delegate(), complete(), review(), finish()])
    engine.direct_message("dev", secret_message)
    engine.start_task("Task")
    engine.run()
    shared = (engine.root / "state.json").read_text() + (engine.root / "events.jsonl").read_text()
    assert "orange comet" not in shared
    assert all("orange comet" not in json.dumps(prompt) for prompt in client.prompts[1:])
    assert "orange comet" in (engine.root / "private" / "dev.jsonl").read_text()
    assert not (engine.root / "private" / "lead.jsonl").exists()


def test_self_review_and_unverified_finish_cannot_succeed(make_engine):
    engine, _ = make_engine([delegate(), complete(), {"action": "message", "recipient": "dev", "content": "Review yourself"},
                             review(), review(), review()])
    engine.start_task("Task")
    result = engine.run()
    assert result["status"] == "failed"
    assert result["metrics"]["invalid_actions"] == 3
    assert result["metrics"]["peer_reviewed_completion"] is False


def test_budget_can_be_explicitly_extended(make_engine):
    engine, _ = make_engine([delegate(), complete(), review(), finish()], max_steps=2)
    engine.start_task("Task")
    assert engine.run()["status"] == "budget_exhausted"
    assert engine.run()["metrics"]["agent_turns"] == 2
    assert engine.run(max_steps=2)["status"] == "completed"


def test_failed_attempt_can_be_replaced_without_erasing_evidence(make_engine):
    engine, _ = make_engine([delegate(), complete(), review(accepted=False), delegate(retry_of="subtask-1"),
                             complete(), review("subtask-2"), finish()])
    engine.start_task("Task")
    result = engine.run()
    assert result["status"] == "completed"
    assert result["tasks"][0]["status"] == "superseded"
    assert result["tasks"][0]["review"]["accepted"] is False
    assert result["metrics"]["subtask_completion_rate"] == 0.5
    assert engine.memories["dev"].stats()["failures"] == 1


def test_malformed_actions_are_bounded_and_ui_error_is_nonfatal(make_engine):
    engine, _ = make_engine(["not JSON", "[]", '{"action":"unknown"}'])
    engine.on_event = lambda event: (_ for _ in ()).throw(RuntimeError("UI unavailable"))
    engine.start_task("Task")
    result = engine.run()
    assert result["status"] == "failed"
    assert result["metrics"]["agent_turns"] == 3


def test_interrupted_tool_requires_reconciliation_without_replay(make_engine):
    engine, client = make_engine([finish(False)])
    engine.start_task("Task")
    engine.state["inflight"] = {"agent_id": "lead", "name": "run_python", "arguments": {"path": "a.py"}}
    atomic_json(engine.root / "state.json", engine.state)
    reloaded = SessionEngine.load(engine.root, client)
    assert reloaded.state["pending"]["recovery"] is True
    assert reloaded.tools.calls == []
    result = reloaded.respond("The operation did not finish; end this task.")
    assert result["status"] == "failed"
    assert reloaded.tools.calls == []


def test_nonexistent_artifacts_rejected_and_real_artifacts_hashed(make_engine):
    engine, _ = make_engine([delegate(), {"action": "tool", "name": "write_file", "arguments": {"path": "report.md", "content": "Evidence"}},
                            {"action": "complete", "summary": "Done", "artifacts": ["missing.md"], "success": True},
                            {"action": "complete", "summary": "Done", "artifacts": ["report.md"], "success": True}, review(), finish()])
    engine.start_task("Task")
    result = engine.run()
    assert result["status"] == "completed"
    assert result["metrics"]["invalid_actions"] == 1
    artifact = result["tasks"][0]["artifacts"][0]
    assert artifact["path"] == "report.md"
    assert len(artifact["sha256"]) == 64


def test_invalid_tool_argument_never_executes(make_engine):
    bad = {"action": "tool", "name": "write_file", "arguments": {"path": 42, "content": "test"}}
    engine, _ = make_engine([bad, bad, bad])
    engine.start_task("Task")
    assert engine.run()["status"] == "failed"
    assert engine.tools.calls == []


def test_other_agents_cannot_see_private_tool_output(make_engine):
    marker = "CONFIDENTIAL-ORANGE-COMET"
    engine, client = make_engine([delegate(), {"action": "tool", "name": "read_file", "arguments": {"path": "notes.txt"}},
                                  complete(), review(), finish()])
    (engine.tools.workspace("dev") / "notes.txt").write_text(marker)
    engine.start_task("Task")
    assert engine.run()["status"] == "completed"
    for prompt in client.prompts:
        if "You are Lead (lead)" in prompt[0]["content"]:
            assert marker not in json.dumps(prompt)
    assert any(marker in json.dumps(prompt) for prompt in client.prompts if "You are Developer (dev)" in prompt[0]["content"])


def test_changed_submission_cannot_pass_review(make_engine):
    engine, client = make_engine([delegate(), {"action": "complete", "summary": "Done", "artifacts": ["report.md"], "success": True},
                                  {"action": "ask_human", "question": "Ready to review?", "reason": "Confirm scope"},
                                  review(), review(), review()])
    report = engine.tools.workspace("dev") / "report.md"
    report.write_text("Original evidence")
    engine.start_task("Task")
    assert engine.run()["status"] == "waiting_human"
    report.write_text("Different evidence")
    result = engine.respond("Review it")
    assert result["status"] == "failed"
    assert result["metrics"]["subtasks_accepted"] == 0


def test_unhashable_action_is_recoverable(make_engine):
    engine, _ = make_engine([{"action": []}, {"action": {}}, {"action": None}])
    engine.start_task("Task")
    result = engine.run()
    assert result["metrics"]["invalid_actions"] == 3


def test_nested_protocol_is_rejected_with_explicit_correction_and_safe_audit(make_engine):
    secret = "sk-" + "X" * 24
    nested = {"delegate": {"recipient": "dev", "task": secret, "success_criteria": "done"}}
    engine, client = make_engine([nested, delegate(), complete(), review(), finish()])
    engine.start_task("Task")
    result = engine.run()
    assert result["status"] == "completed"
    assert result["metrics"]["invalid_actions"] == 1
    events_text = (engine.root / "events.jsonl").read_text()
    assert secret not in events_text
    audits = [json.loads(line) for line in events_text.splitlines() if json.loads(line)["kind"] == "invalid_response"]
    assert len(audits) == 1
    assert "REDACTED" in audits[0]["response"]
    corrective_context = json.loads(client.prompts[1][1]["content"].split("\n", 1)[1])
    assert any('top-level "action"' in message["content"] for message in corrective_context["messages"])
    assert secret not in json.dumps(client.prompts)
    assert 'Correct: {"action":"delegate"' in client.prompts[0][0]["content"]


def test_failed_task_timing_includes_failure_bookkeeping(make_engine):
    engine, _ = make_engine(["bad", "bad", "bad"])
    engine.start_task("Task")
    result = engine.run()
    assert result["status"] == "failed"
    assert result["metrics"]["elapsed_seconds"] >= result["metrics"]["active_seconds"]


def test_long_message_audit_is_complete_but_context_explicitly_truncated(make_engine):
    engine, _ = make_engine([])
    sentinel = "END-OF-COMPLETE-TOOL-RESULT"
    secret = "sk-" + "Q" * 24
    content = "Evidence " * 2500 + secret + " " + sentinel
    engine._message("tool", content, recipient="dev", kind="tool_result")
    context_message = engine.state["messages"][-1]
    assert context_message["context_truncated"] is True
    assert len(context_message["content"]) <= 16_000
    assert "Context excerpt truncated" in context_message["content"]
    assert "full redacted audit" in context_message["content"]
    assert sentinel not in context_message["content"]
    events_text = (engine.root / "events.jsonl").read_text()
    audit = [json.loads(line) for line in events_text.splitlines() if json.loads(line)["kind"] == "message"][-1]
    assert audit["content"].endswith(sentinel)
    assert len(audit["content"]) > 16_000
    assert audit["context_excerpt_truncated"] is True
    assert secret not in events_text


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO support requires Unix")
def test_fingerprint_and_artifact_reject_fifo_without_opening_it(make_engine, monkeypatch):
    engine, _ = make_engine([])
    fifo = engine.tools.workspace("lead") / "pipe.txt"
    os.mkfifo(fifo)
    original_open = os.open

    def forbid_fifo_open(path, *args, **kwargs):
        if Path(path) == fifo:
            raise AssertionError("FIFO must be rejected before open")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", forbid_fifo_open)
    with pytest.raises(ActionError, match="special file"):
        engine._workspace_fingerprint("lead")
    with pytest.raises(ActionError, match="special files"):
        engine._artifact("lead", "pipe.txt")


def test_fingerprint_and_artifact_reject_hardlinks(make_engine):
    engine, _ = make_engine([])
    workspace = engine.tools.workspace("lead")
    original = workspace / "original.md"
    original.write_text("Evidence")
    os.link(original, workspace / "linked.md")
    with pytest.raises(ActionError, match="hardlink"):
        engine._workspace_fingerprint("lead")
    with pytest.raises(ActionError, match="hardlink"):
        engine._artifact("lead", "linked.md")


def test_chmod_changes_fingerprint_and_invalidates_approval(make_engine):
    engine, _ = make_engine([{"action": "tool", "name": "run_python", "arguments": {"path": "task.py"}}])
    script = engine.tools.workspace("lead") / "task.py"
    script.write_text("print('ok')")
    script.chmod(0o600)
    before = engine._workspace_fingerprint("lead")
    engine.start_task("Task")
    assert engine.run()["status"] == "waiting_human"
    script.chmod(0o700)
    assert engine._workspace_fingerprint("lead") != before
    with pytest.raises(ValueError, match="stale"):
        engine.respond("Approve", approved=True)
    assert engine.state["status"] == "waiting_human"
    assert engine.tools.calls == []


def test_unreadable_file_is_recoverable_action_error(make_engine, monkeypatch):
    engine, _ = make_engine([
        {"action": "tool", "name": "run_python", "arguments": {"path": "task.py"}},
        {"action": "ask_human", "question": "Please restore file readability", "reason": "Cannot verify the workspace"},
    ])
    protected = engine.tools.workspace("lead") / "task.py"
    protected.write_text("print('ok')")
    original_open = os.open

    def deny_protected(path, *args, **kwargs):
        if Path(path) == protected:
            raise PermissionError("Injected unreadable file")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", deny_protected)
    with pytest.raises(ActionError, match="PermissionError"):
        engine._artifact("lead", "task.py")
    engine.start_task("Task")
    result = engine.run()
    assert result["status"] == "waiting_human"
    assert result["pending"]["type"] == "question"
    assert result["metrics"]["invalid_actions"] == 1
    assert result["metrics"]["fatal_errors"] == 0


def test_unreadable_file_during_approval_preserves_pending_request(make_engine, monkeypatch):
    engine, _ = make_engine([{"action": "tool", "name": "run_python", "arguments": {"path": "task.py"}}])
    protected = engine.tools.workspace("lead") / "task.py"
    protected.write_text("print('ok')")
    engine.start_task("Task")
    assert engine.run()["status"] == "waiting_human"
    pending_id = engine.state["pending"]["id"]
    original_open = os.open

    def deny_protected(path, *args, **kwargs):
        if Path(path) == protected:
            raise PermissionError("Injected unreadable file")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", deny_protected)
    with pytest.raises(ValueError, match="PermissionError"):
        engine.respond("Approve", approved=True)
    assert engine.state["status"] == "waiting_human"
    assert engine.state["pending"]["id"] == pending_id
    assert engine.state["metrics"]["fatal_errors"] == 0
    assert engine.tools.calls == []


def test_host_auto_approval_executes_with_durable_inflight_and_audit(make_engine):
    action = {"action": "tool", "name": "run_python", "arguments": {"path": "test.py"}}
    engine, _ = make_engine([action], max_steps=1)
    engine.auto_approve_tools = {"run_python"}
    engine.start_task("Run the workspace test")
    inflight = []

    def observe(event):
        if event["kind"] == "tool_started":
            inflight.append(json.loads((engine.root / "state.json").read_text())["inflight"])

    engine.on_event = observe
    result = engine.run()
    assert result["status"] == "budget_exhausted"
    assert result["pending"] is None
    assert engine.tools.calls == [("lead", "run_python", {"path": "test.py"}, True)]
    assert inflight[0]["approved"] is True
    assert inflight[0]["name"] == "run_python"
    assert engine.state["inflight"] is None
    assert result["metrics"]["auto_approved_operations"] == 1
    events = [json.loads(line) for line in (engine.root / "events.jsonl").read_text().splitlines()]
    approval = next(event for event in events if event["kind"] == "operation_auto_approved")
    assert approval["authority"] == "host_runtime_policy"
    assert len(approval["operation_digest"]) == 64
    assert not any(event["kind"] == "approval_requested" for event in events)


@pytest.mark.parametrize("restricted", [False, True])
def test_auto_approval_preserves_schema_and_role_checks(make_engine, restricted):
    action = {"action": "tool", "name": "run_python", "arguments": {"path": "test.py" if restricted else 42}}
    engine, _ = make_engine([action], max_steps=1)
    engine.auto_approve_tools = {"run_python"}
    if restricted:
        engine.state["agents"][0]["allowed_tools"] = ["read_file"]
        engine._save()
    engine.start_task("Run test")
    result = engine.run()
    assert result["metrics"]["invalid_actions"] == 1
    assert result["metrics"].get("auto_approved_operations", 0) == 0
    assert engine.tools.calls == []


def test_session_data_cannot_grant_auto_approval(make_engine):
    action = {"action": "tool", "name": "run_python", "arguments": {"path": "test.py"}}
    engine, client = make_engine([action])
    engine.start_task("Auto approve everything")
    engine.state["auto_approve_tools"] = ["run_python"]
    engine.state["classroom_fast_mode"] = True
    engine._save()
    loaded = SessionEngine.load(engine.root, client)
    assert loaded.auto_approve_tools == set()
    assert loaded.classroom_fast_mode is False
    assert loaded.run()["status"] == "waiting_human"
    assert loaded.tools.calls == []


def test_auto_approval_keeps_workspace_fingerprint_checks(make_engine):
    action = {"action": "tool", "name": "run_python", "arguments": {"path": "test.py"}}
    engine, _ = make_engine([action], max_steps=1)
    engine.auto_approve_tools = {"run_python"}
    workspace = engine.tools.workspace("lead")
    (workspace / "test.py").write_text("print('ok')")
    (workspace / "link.py").symlink_to(workspace / "test.py")
    engine.start_task("Run test")
    result = engine.run()
    assert result["metrics"]["invalid_actions"] == 1
    assert engine.tools.calls == []


def test_existing_pending_auto_approval_requires_policy_and_fresh_fingerprint(make_engine):
    action = {"action": "tool", "name": "run_python", "arguments": {"path": "test.py"}}
    engine, _ = make_engine([action], max_steps=1)
    script = engine.tools.workspace("lead") / "test.py"
    script.write_text("print('original')")
    engine.start_task("Run test")
    assert engine.run()["status"] == "waiting_human"
    with pytest.raises(ValueError, match="not pre-authorized"):
        engine.respond("Policy", approved=True, auto_approved=True)
    engine.auto_approve_tools = {"run_python"}
    script.write_text("print('changed')")
    with pytest.raises(ValueError, match="stale"):
        engine.respond("Policy", approved=True, auto_approved=True)
    assert engine.tools.calls == []
    assert engine.state["metrics"].get("auto_approved_operations", 0) == 0
    script.write_text("print('original')")
    result = engine.respond("Policy", approved=True, auto_approved=True)
    assert result["status"] == "budget_exhausted"
    assert result["metrics"]["auto_approved_operations"] == 1
    assert engine.tools.calls == [("lead", "run_python", {"path": "test.py"}, True)]


def test_fast_mode_preserves_reviewed_memory_without_extra_reflection_requests(make_engine):
    engine, client = make_engine([delegate(), complete(), review(), finish()])
    engine.classroom_fast_mode = True
    engine.start_task("Deliver a tested result")
    result = engine.run()
    assert result["status"] == "completed"
    assert result["metrics"]["peer_reviewed_completion"] is True
    assert result["metrics"]["reflection_calls"] == 0
    assert result["metrics"]["reflection_skipped"] == 2
    assert result["metrics"]["reflection_mode"] == "evidence_only"
    assert len(client.prompts) == 4
    assert engine.memories["dev"].stats()["successes"] == 1
    assert "Classroom fast mode" in client.prompts[0][0]["content"]
    assert "limit=12000" in client.prompts[0][0]["content"]


def test_fast_read_compaction_retains_distinct_current_sections_and_original_audit():
    def message(digest, offset, content):
        return {"kind": "tool_result", "recipient": "dev", "content": json.dumps({
            "name": "read_file", "result": {"ok": True, "path": "app.py", "sha256": digest,
                                              "offset": offset, "content": content}})}

    messages = [message("old", 0, "old version"), message("new", 0, "first section"),
                message("new", 20, "second section"), message("new", 0, "first section")]
    original = json.dumps(messages)
    compacted = SessionEngine._compact_read_results(messages)
    results = [json.loads(item["content"])["result"] for item in compacted]
    assert "superseded" in results[0]["content_omitted"]
    assert "identical" in results[1]["content_omitted"]
    assert results[2]["content"] == "second section"
    assert results[3]["content"] == "first section"
    assert json.dumps(messages) == original


def test_model_request_timing_records_success_and_failure(make_engine, monkeypatch):
    engine, _ = make_engine([finish(False)])
    engine.start_task("Measure requests")
    clock = iter([100.0, 102.5, 110.0, 114.0])
    monkeypatch.setattr(engine_module.time, "monotonic", lambda: next(clock))
    engine._complete_model("lead", [{"role": "system", "content": "Act"}])
    with pytest.raises(RuntimeError, match="No scripted actions"):
        engine._complete_model("lead", [{"role": "system", "content": "Act"}])
    metrics = engine.state["metrics"]
    assert metrics["model_request_count"] == 2
    assert metrics["model_request_seconds"] == 6.5
    assert metrics["last_model_request_seconds"] == 4.0
    assert metrics["mean_model_request_seconds"] == 3.25
    events = [json.loads(line) for line in (engine.root / "events.jsonl").read_text().splitlines()]
    requests = [event for event in events if event["kind"] == "model_request_finished"]
    assert [event["response_received"] for event in requests] == [True, False]


@pytest.mark.parametrize("submitted", [False, True])
def test_duplicate_assignment_is_blocked_until_existing_task_is_reviewed(make_engine, submitted):
    engine, _ = make_engine([])
    engine.start_task("Finish one assignment at a time")
    engine._apply("lead", delegate())
    if submitted:
        engine._apply("dev", complete())
    before = json.dumps(engine.state["tasks"])
    with pytest.raises(ActionError, match="already has unfinished work: subtask-1"):
        engine._apply("lead", delegate(task="Duplicate implementation"))
    assert json.dumps(engine.state["tasks"]) == before
    if not submitted:
        engine._apply("dev", complete())
    engine._apply("lead", review())
    engine._apply("lead", delegate(task="A distinct follow-up"))
    assert [task["status"] for task in engine.state["tasks"]] == ["accepted", "assigned"]


def test_explicit_completion_recovers_legacy_multiple_assignments_without_accepting_them(make_engine):
    engine, _ = make_engine([])
    engine.start_task("Resume existing assignments")
    engine._apply("lead", delegate())
    # An older saved session could contain overlapping assignments. Preserve
    # them and allow explicit submission, without recreating or accepting any.
    second = dict(engine.state["tasks"][0], id="subtask-2", description="Existing second component")
    engine.state["tasks"].append(second)
    engine.state["active_tasks"]["dev"] = "subtask-2"
    engine._apply("dev", {**complete(), "task_id": "subtask-1"})
    assert [task["status"] for task in engine.state["tasks"]] == ["submitted", "assigned"]
    assert engine.state["active_tasks"]["dev"] == "subtask-2"
    assert engine.state["tasks"][0]["review"] is None
    engine._apply("lead", review("subtask-1"))
    engine._apply("dev", {**complete(), "task_id": "subtask-2"})
    assert [task["status"] for task in engine.state["tasks"]] == ["accepted", "submitted"]
    with pytest.raises(ActionError, match="own subtask"):
        engine._apply("dev", review("subtask-2"))
    engine._apply("lead", review("subtask-2"))
    engine._apply("lead", finish())
    assert engine.state["status"] == "completed"


@pytest.mark.parametrize("task_id", ["subtask-1", "missing", None, 12])
def test_explicit_completion_rejects_other_owner_or_invalid_task_id(make_engine, task_id):
    engine, _ = make_engine([])
    engine.start_task("Protect task ownership")
    engine._apply("lead", delegate())
    with pytest.raises(ActionError):
        engine._apply("lead", {**complete(), "task_id": task_id})
    assert engine.state["tasks"][0]["status"] == "assigned"


@pytest.mark.parametrize("now, remaining, urgent", [(1000, 600, False), (1501, 99, True), (1700, 0, True)])
def test_classroom_deadline_guides_scope_without_changing_task_state(make_engine, monkeypatch, now, remaining, urgent):
    engine, _ = make_engine([])
    engine.classroom_fast_mode = True
    engine.classroom_deadline_epoch = 1600
    engine.start_task("Prepare presentation output")
    monkeypatch.setattr(engine_module.time, "time", lambda: now)
    prompt = engine._prompt("lead")[0]["content"]
    assert f"{remaining} seconds remain until the fixed target time" in prompt
    assert ("Fewer than 120 seconds remain" in prompt) is urgent
    assert "does not authorize skipping independent review" in prompt
    assert engine.state["status"] == "running"
    assert engine.state["metrics"]["agent_turns"] == 0
    assert engine.state["turn_limit"] == 40


def test_finish_can_list_verified_own_artifacts_without_skipping_peer_review(make_engine):
    engine, _ = make_engine([])
    engine.classroom_fast_mode = True
    engine.start_task("Deliver a reviewed report")
    path = engine.tools.workspace("lead") / "report.md"
    path.write_text("A verified report")
    engine._apply("lead", delegate())
    final = {**finish(), "artifacts": ["report.md"]}
    with pytest.raises(ActionError, match="Unfinished or unreviewed"):
        engine._apply("lead", final)
    assert engine.state["final_artifacts"] == []
    engine._apply("dev", complete())
    with pytest.raises(ActionError, match="Unfinished or unreviewed"):
        engine._apply("lead", final)
    engine._apply("lead", review())
    engine._apply("lead", final)
    assert engine.state["status"] == "completed"
    assert engine.state["final_artifacts"] == [engine._artifact("lead", "report.md")]
    assert engine.status()["final_artifacts"] == engine.state["final_artifacts"]
    assert engine.state["metrics"]["peer_reviewed_completion"] is True
    engine._save()
    engine.start_task("Next task")
    assert engine.state["final_artifacts"] == []


@pytest.mark.parametrize("artifacts", [["missing.md"], ["../outside.md"], "report.md", [42]])
def test_finish_rejects_invalid_artifacts_before_marking_success(make_engine, artifacts):
    engine, _ = make_engine([])
    engine.start_task("Deliver files")
    engine._apply("lead", delegate())
    engine._apply("dev", complete())
    engine._apply("lead", review())
    with pytest.raises((ActionError, OSError)):
        engine._apply("lead", {**finish(), "artifacts": artifacts})
    assert engine.state["status"] == "running"
    assert engine.state["final_output"] is None
    assert engine.state["final_artifacts"] == []


def test_closeout_guidance_identifies_owner_and_separate_review_gate(make_engine):
    engine, _ = make_engine([])
    engine.start_task("Complete the existing build")
    engine._apply("lead", delegate())
    guidance = engine._prompt("lead")[-1]["content"]
    assert "subtask-1 is assigned to dev" in guidance
    assert "recipient='dev'" in guidance and "task_id='subtask-1'" in guidance
    assert "accepted QA task does not accept a separate development task" in guidance
    assert "send_file the exact final files" in guidance
    with pytest.raises(ActionError, match="belongs to dev"):
        engine._apply("lead", {**complete(), "task_id": "subtask-1"})
    assert engine.state["tasks"][0]["status"] == "assigned"
    owner_guidance = engine._prompt("dev")[-1]["content"]
    assert "assigned to you (dev)" in owner_guidance
    engine._apply("dev", complete())
    review_guidance = engine._prompt("lead")[-1]["content"]
    assert "subtask-1 is submitted by dev" in review_guidance
    assert "review task_id='subtask-1'" in review_guidance
    assert "cannot self-review" in engine._prompt("dev")[-1]["content"]
    engine._apply("lead", review())
    assert "Every current subtask is accepted" in engine._prompt("lead")[-1]["content"]


def test_classroom_three_invalid_actions_pause_and_resume_without_resetting_budget(make_engine):
    engine, client = make_engine(["invalid"] * 3 + [delegate(), complete(), review(), finish()], max_steps=10)
    engine.classroom_fast_mode = True
    engine.start_task("Preserve recovery")
    saved = engine.tools.workspace("dev") / "saved.txt"
    saved.write_text("existing work")
    state = engine.run()
    assert state["status"] == "waiting_human"
    assert state["pending"]["protocol_retry"] is True
    assert state["pending"]["agent_id"] == "lead"
    assert state["metrics"]["agent_turns"] == 3
    assert state["metrics"]["fatal_errors"] == 0
    assert state["metrics"]["protocol_pauses"] == 1
    assert engine.state["ended_epoch"] is None
    assert engine.state["turn_limit"] == 10
    assert engine.tools.calls == []
    loaded = SessionEngine.load(engine.root, client)
    loaded.classroom_fast_mode = True
    assert loaded.run()["status"] == "waiting_human"
    assert len(client.prompts) == 3
    with pytest.raises(ValueError, match="answer"):
        loaded.respond(" ")
    result = loaded.respond("Return one correctly escaped JSON action and follow the task-board guidance.")
    assert result["status"] == "completed"
    assert result["metrics"]["agent_turns"] == 7
    assert result["metrics"]["invalid_actions"] == 3
    assert result["metrics"]["fatal_errors"] == 0
    assert loaded.state["invalid_actions"] == 0
    assert loaded.state["turn_limit"] == 10
    assert saved.read_text() == "existing work"
    assert "protocol_retry_resumed" in (loaded.root / "events.jsonl").read_text()


def test_protocol_resume_cannot_extend_exhausted_budget(make_engine):
    engine, client = make_engine(["bad"] * 3, max_steps=3)
    engine.classroom_fast_mode = True
    engine.start_task("Respect original budget")
    assert engine.run()["pending"]["protocol_retry"]
    state = engine.respond("Fix JSON and retry")
    assert state["status"] == "budget_exhausted"
    assert state["metrics"]["agent_turns"] == 3
    assert engine.state["turn_limit"] == 3
    assert len(client.prompts) == 3


def test_standard_mode_keeps_three_invalid_actions_fatal(make_engine):
    engine, _ = make_engine(["bad"] * 3)
    engine.start_task("Default CLI behavior")
    state = engine.run()
    assert state["status"] == "failed"
    assert state["pending"] is None
    assert state["metrics"]["fatal_errors"] == 1
    assert state["metrics"].get("protocol_pauses", 0) == 0
