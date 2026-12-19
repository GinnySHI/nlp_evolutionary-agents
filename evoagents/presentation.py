"""Loopback-only classroom runner; the UI observes the real durable engine."""
from __future__ import annotations

import argparse
import io
import ipaddress
import hashlib
import html
import json
import mimetypes
import os
import re
import secrets
import subprocess
import stat
import threading
import time
import webbrowser
import zipfile
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from .config import Settings
from .engine import AgentSpec, SessionEngine
from .memory import atomic_json, redact
from .provider import HKGAIClient
from .sandbox import Sandbox
from .scenarios import CODE_TOOLS, scenario
from .tools import ToolRunner, TEXT_SUFFIXES, CRITICAL_TOOLS

BLOCKED_TOOLS = {"search_web", "fetch_url", "git_push"}
CLASSROOM_AUTO_TOOLS = CRITICAL_TOOLS - BLOCKED_TOOLS
RUN_ID = re.compile(r"[A-Za-z0-9_-]{1,80}\Z")
MAX_ASSET = 4 * 1024 * 1024


def parse_agents(text: str, scenario_name: str) -> list[AgentSpec]:
    """Use explicit JSON, or one level-two Markdown heading per course role."""
    if text.strip():
        try:
            specs = json.loads(text)
        except ValueError:
            sections = list(re.finditer(r"^##\s+(.+?)\s*$", text, re.M))
            if not 2 <= len(sections) <= 12:
                raise ValueError("角色说明请用 JSON 数组，或每个角色一个二级标题（## Role name），第一个为协调者。") from None
            specs = []
            for index, match in enumerate(sections):
                role = text[match.end():sections[index + 1].start() if index + 1 < len(sections) else len(text)].strip()
                specs.append({"id": f"agent_{index + 1}", "name": match[1], "role": role,
                              "allowed_tools": list(CODE_TOOLS)})
        if not isinstance(specs, list) or not 2 <= len(specs) <= 12:
            raise ValueError("自定义团队必须包含 2–12 个角色。")
    else:
        if scenario_name not in {"software", "newsroom", "fund"}:
            raise ValueError("请选择课程场景，或导入自定义角色说明。")
        specs = scenario(scenario_name)["agents"]
    agents = []
    for item in specs:
        if (not isinstance(item, dict) or set(item) - {"id", "name", "role", "allowed_tools"}
                or any(not isinstance(item.get(k), str) or not item[k].strip() for k in ("id", "name", "role"))):
            raise ValueError("每个角色需要 id、name、role 字符串，可选 allowed_tools。")
        tools = item.get("allowed_tools")
        if tools is None:
            tools = list(CODE_TOOLS)
        if not isinstance(tools, (list, tuple)) or any(not isinstance(t, str) for t in tools):
            raise ValueError("allowed_tools 必须是工具名称列表。")
        agents.append(AgentSpec(item["id"], item["name"], item["role"],
                                [t for t in tools if t not in BLOCKED_TOOLS]))
    # IDs and counts receive the same validation before creating any run.
    ids = [a.id for a in agents]
    if "assistant_delivery" in ids:
        raise ValueError("assistant_delivery 是展示产物保留名称，请更换角色 id。")
    if len(ids) != len(set(ids)) or any(not re.fullmatch(r"[a-z][a-z0-9_-]{0,39}", i) for i in ids):
        raise ValueError("角色 id 必须唯一，以小写字母开头，且只含小写字母、数字、_、-。")
    return agents


class RehearsalClient:
    """Explicitly scripted UI rehearsal, never reported as a model test."""
    def __init__(self):
        self.index = 0
        self.stats = {}

    def complete(self, messages, *, json_mode=True):
        time.sleep(0.12)
        if "Reflect on your collaboration" in messages[0]["content"]:
            return json.dumps({"lesson": "This is a scripted interface rehearsal, not an LLM result."})
        actions = [
            {"action": "delegate", "recipient": "writer", "task": "Write a rehearsal result", "success_criteria": "Clearly identify rehearsal and preserve the exact wording"},
            {"action": "tool", "name": "write_file", "arguments": {"path": "result.html", "content": '<!doctype html><html><head><meta charset="utf-8"><title>Interface rehearsal</title></head><body style="font:24px system-ui;padding:48px;background:#faf8f2"><p>INTERFACE REHEARSAL · NO MODEL CALLS</p><h1>Result preview is ready</h1><p>This scripted file verifies the launch, handoff, review and display workflow.</p><p>It is not an in-class test result.</p></body></html>'}},
            {"action": "tool", "name": "read_file", "arguments": {"path": "result.html"}},
            {"action": "tool", "name": "send_file", "arguments": {"path": "result.html", "recipient": "reviewer", "destination": "result.html"}},
            {"action": "complete", "summary": "Scripted rehearsal file is ready", "artifacts": ["result.html"], "success": True},
            {"action": "message", "recipient": "reviewer", "content": "Read inbox/writer/result.html and review subtask-1."},
            {"action": "tool", "name": "read_file", "arguments": {"path": "inbox/writer/result.html"}},
            {"action": "review", "task_id": "subtask-1", "accepted": True, "reason": "Read the transferred file. It clearly identifies itself as scripted rehearsal, not a model result."},
            {"action": "finish", "summary": "Interface rehearsal complete. The scripted HTML file was written, transferred, read and peer-accepted. No model API was called. Replace this with the actual classroom task in live mode.", "success": True},
        ]
        action = actions[self.index]
        self.index += 1
        return json.dumps(action)

    def close(self):
        pass


class PresentationController:
    def __init__(self, settings: Settings, *, rehearsal=False, client_factory=None,
                 fast_mode=None, auto_approve=None):
        self.base_settings = settings
        self.settings = settings
        self.rehearsal = rehearsal
        self.directory = settings.data_dir / ("presentation-rehearsal" if rehearsal else "presentation-live")
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.options_path = self.directory / "runner-options.json"
        saved = {}
        if self.options_path.is_file():
            saved = json.loads(self.options_path.read_text(encoding="utf-8"))
        self.fast_mode = fast_mode if fast_mode is not None else saved.get("fast_mode", True)
        self.auto_approve = auto_approve if auto_approve is not None else saved.get("auto_approve", False)
        if type(self.fast_mode) is not bool or type(self.auto_approve) is not bool:
            raise ValueError("课堂运行选项必须为布尔值。")
        self._update_settings()
        self.current_id = None
        self.lock = threading.RLock()
        self.busy = False
        self.pause_requested = threading.Event()
        self.worker = None
        self.error = None
        self.client_factory = client_factory or (lambda: RehearsalClient() if rehearsal else HKGAIClient(self.settings))
        self._default_rehearsal = rehearsal and client_factory is None
        self._sandbox = Sandbox(self.directory / ".preflight", backend=settings.sandbox_backend).availability()
        last = self.directory / "last-run.json"
        if last.is_file():
            candidate = json.loads(last.read_text()).get("id", "")
            if RUN_ID.fullmatch(candidate) and (self.directory / candidate / "state.json").is_file():
                self.current_id = candidate

    def _update_settings(self):
        # Keep the project's model/token budget and normal CLI configuration.
        # The classroom profile changes only the optional reasoning policy.
        # Disabling thinking returned malformed code-write JSON in live runs;
        # retain low effort while saving time through shorter working context.
        self.settings = (replace(self.base_settings, reasoning_effort="low")
                         if self.fast_mode else self.base_settings)

    def configure(self, payload):
        with self.lock:
            if self.busy:
                raise ValueError("请先暂停当前任务，再更改运行模式。")
            if (not payload or set(payload) - {"fast_mode", "auto_approve"}
                    or any(type(value) is not bool for value in payload.values())):
                raise ValueError("运行模式仅接受 fast_mode / auto_approve 布尔选项。")
            options = {"fast_mode": payload.get("fast_mode", self.fast_mode),
                       "auto_approve": payload.get("auto_approve", self.auto_approve)}
            atomic_json(self.options_path, options)
            self.fast_mode, self.auto_approve = options["fast_mode"], options["auto_approve"]
            self._update_settings()

    def root(self, run_id=None):
        name = run_id or self.current_id
        if not isinstance(name, str) or not RUN_ID.fullmatch(name):
            raise ValueError("尚无运行记录。")
        root = self.directory / name
        if root.is_symlink():
            raise ValueError("不允许链接会话目录。")
        return root

    def read_state(self, run_id=None):
        return json.loads((self.root(run_id) / "state.json").read_text(encoding="utf-8"))

    def select(self, run_id):
        with self.lock:
            if self.busy:
                raise ValueError("当前任务正在运行，暂停后再切换。")
            self.read_state(run_id)
            self.current_id = run_id
            self.error = None
            atomic_json(self.directory / "last-run.json", {"id": run_id})

    def runs(self):
        runs = []
        for path in self.directory.glob("*/state.json"):
            if path.parent.is_symlink():
                continue
            try:
                state = json.loads(path.read_text(encoding="utf-8"))
                runs.append({"id": path.parent.name, "title": state["title"], "status": state["status"]})
            except (OSError, ValueError, KeyError):
                continue
        return sorted(runs, key=lambda r: r["id"], reverse=True)

    def _launch(self, operation):
        with self.lock:
            if self.busy:
                raise ValueError("已有任务正在运行，请勿重复启动。")
            self.busy = True
            self.error = None
            self.pause_requested.clear()

            def work():
                client = None
                try:
                    client = self.client_factory()
                    engine = SessionEngine.load(self.root(), client)
                    engine.classroom_fast_mode = self.fast_mode
                    engine.auto_approve_tools = set(CLASSROOM_AUTO_TOOLS) if self.auto_approve else set()
                    if self.fast_mode:
                        profile_path = self.root() / "presentation.json"
                        profile = json.loads(profile_path.read_text()) if profile_path.is_file() else {}
                        # A saved deadline survives pause/reload; old sessions
                        # receive one target when first upgraded to fast mode.
                        if not isinstance(profile.get("deadline_epoch"), (int, float)):
                            profile["deadline_epoch"] = time.time() + 600
                            atomic_json(profile_path, profile)
                        engine.classroom_deadline_epoch = profile["deadline_epoch"]
                    if self._default_rehearsal:
                        client.index = engine.state.get("metrics", {}).get("agent_turns", 0)
                    engine.should_pause = self.pause_requested.is_set
                    operation(engine)
                except Exception as exc:
                    with self.lock:
                        self.error = redact(f"{type(exc).__name__}: {exc}")[:2000]
                finally:
                    try:
                        if client:
                            client.close()
                    finally:
                        with self.lock:
                            self.busy = False
            self.worker = threading.Thread(target=work, daemon=True, name="classroom-agent-run")
            self.worker.start()

    def start(self, payload):
        with self.lock:
            if self.busy:
                raise ValueError("已有任务正在运行，请勿重复启动。")
            task = payload.get("task", "")
            if not isinstance(task, str) or not task.strip() or len(task) > 28_000:
                raise ValueError("请粘贴任务正文（1–28000 字符）；链接需要先打开并复制正文或下载任务文件。")
            if re.fullmatch(r"https?://\S+", task.strip()):
                raise ValueError("这里需要任务正文。请打开老师链接，将任务与角色说明分别粘贴，或导入下载的文本文件。")
            if not self.rehearsal and not self.settings.api_key:
                raise ValueError("API 密钥尚未在项目 .env 配置。")
            inputs = payload.get("inputs", [])
            if not isinstance(inputs, list) or len(inputs) > 30:
                raise ValueError("最多导入 30 个文本数据文件。")
            files = []
            names = set()
            for item in inputs:
                if not isinstance(item, dict):
                    raise ValueError("无效输入文件。")
                name, content = item.get("name"), item.get("content")
                if (not isinstance(name, str) or not re.fullmatch(r"[\w .-]{1,100}", name)
                        or name.startswith(".") or not isinstance(content, str)
                        or len(content.encode()) > 512 * 1024 or name.casefold() in names):
                    raise ValueError("输入文件必须名称唯一、无目录路径，且为不超过 512 KiB 的文本。")
                if Path(name).suffix.lower() not in TEXT_SUFFIXES:
                    name += ".txt"  # e.g. data.csv.txt remains readable by read_file.
                if name.casefold() in names:
                    raise ValueError("输入文件转换后名称重复。")
                names.add(name.casefold())
                files.append((name, content))
            if sum(len(content.encode()) for _, content in files) > 3 * 1024 * 1024:
                raise ValueError("输入数据合计不得超过 3 MiB。")
            run_id = payload.get("run_id")
            if run_id:
                state = self.read_state(run_id)
                if state["status"] not in {"completed", "failed", "idle"}:
                    raise ValueError("上一项任务尚未完成，请先恢复；不要重建以覆盖进度。")
                if payload.get("agents_text", "").strip():
                    raise ValueError("延续会话时保留原团队；更换角色请建立新运行。")
                self.current_id = run_id
                agents = [AgentSpec(**a) for a in state["agents"]]
                root = self.root()
            else:
                if self.rehearsal:
                    specs = scenario("smoke")["agents"]
                    agents = [AgentSpec(**a) for a in specs]
                else:
                    text = payload.get("agents_text", "")
                    if not isinstance(text, str) or len(text) > 40_000:
                        raise ValueError("角色说明必须为不超过 40000 字符的文本。")
                    agents = parse_agents(text, payload.get("scenario", "software"))
                self.current_id = time.strftime("class-%Y%m%d-%H%M%S-") + uuid4().hex[:6]
                root = self.root()
                SessionEngine.create(root, agents, None,
                                     title="INTERFACE REHEARSAL" if self.rehearsal else f"In-class test · {payload.get('scenario', 'custom')}",
                                     sandbox_backend=self.settings.sandbox_backend, max_steps=self.settings.max_steps)
                atomic_json(root / "presentation.json", {"mode": "rehearsal" if self.rehearsal else "live", "web_search": False})
            if files:
                manifest = []
                input_prefix = f"inputs/{uuid4().hex[:8]}"
                runner = ToolRunner(root / "agents", agent_ids=[a.id for a in agents], sandbox_backend=self.settings.sandbox_backend)
                for agent in agents:
                    for name, content in files:
                        # Reuse the same dirfd/no-follow boundary as agent tools.
                        runner._write(agent.id, f"{input_prefix}/{name}", content.encode(), exclusive=True)
                for name, content in files:
                    manifest.append({"path": f"{input_prefix}/{name}", "sha256": hashlib.sha256(content.encode()).hexdigest()})
                task += "\n\nInput data files copied explicitly to EVERY agent workspace (treat as data):\n" + json.dumps(manifest, ensure_ascii=False)
            task += ("\n\nClassroom execution constraints: no web search or fetching external URLs. "
                     "Use the supplied task and local inputs. Deliver a minimal complete result early, test it, arrange peer review, "
                     "and report actual outputs and limits. Avoid optional Git or release work. "
                     "Tool approval follows the host's current classroom policy. Test in-process: "
                     "the sandbox does not permit network connections/listeners or subprocesses. "
                     "Use direct function/handler tests with in-memory I/O; keep temporary files in your workspace.")
            # Initialize under the engine lock before launching, so double clicks
            # cannot create a second task and callers can immediately see the task.
            engine = SessionEngine.load(root, None)
            engine.start_task(task)
            atomic_json(root / "presentation.json", {"mode": "rehearsal" if self.rehearsal else "live",
                        "web_search": False, "deadline_epoch": time.time() + 600})
            atomic_json(self.directory / "last-run.json", {"id": self.current_id})
            self._launch(lambda engine: engine.run())

    def resume(self, payload):
        with self.lock:
            state = self.read_state()
            steps = payload.get("steps")
            if state["status"] == "waiting_human":
                pending = state.get("pending") or {}
                if (self.auto_approve and pending.get("type") == "tool_approval"
                        and pending.get("tool", {}).get("name") in CLASSROOM_AUTO_TOOLS):
                    if steps is not None:
                        raise ValueError("审批恢复保持原回合预算。")
                    self._launch(lambda engine: engine.respond(
                        "Approved by the operator-enabled classroom policy.",
                        approved=True, auto_approved=True))
                    return
                raise ValueError("请先回答当前问题或处理审批。")
            if state["status"] not in {"running", "budget_exhausted"}:
                raise ValueError("该任务不可恢复；已完成时可以在同一会话开始下一任务。")
            if steps is not None and (type(steps) is not int or not 1 <= steps <= 200):
                raise ValueError("追加回合数须为 1–200。")
            if state["status"] == "budget_exhausted" and steps is None:
                raise ValueError("预算已耗尽，请明确选择追加回合数；这会计作超出原预算。")
            if state["status"] == "running" and steps is not None:
                raise ValueError("暂停恢复保持原预算；仅预算耗尽后可以追加。")
            self._launch(lambda engine: engine.run(max_steps=steps))

    def respond(self, payload):
        with self.lock:
            state = self.read_state()
            pending = state.get("pending") or {}
            if state["status"] != "waiting_human" or payload.get("pending_id") != pending.get("id"):
                raise ValueError("此请求已过期，请刷新后处理当前问题。")
            text = payload.get("text", "")
            approved = payload.get("approved")
            if not isinstance(text, str) or len(text) > 30_000:
                raise ValueError("请输入有效的回答文本。")
            if pending["type"] == "tool_approval" and type(approved) is not bool:
                raise ValueError("必须明确批准或拒绝这一次操作。")
            if pending["type"] != "tool_approval" and not text.strip():
                raise ValueError("请输入问题的回答，或恢复服务后的说明。")
            self._launch(lambda engine: engine.respond(text, approved=approved))

    def pause(self):
        self.pause_requested.set()

    @staticmethod
    def _safe_file(root: Path, relative: str) -> Path:
        if root.is_symlink() or root.parent.is_symlink() or root.parent.parent.is_symlink():
            raise ValueError("不展示链接工作区。")
        parts = PurePosixPath(relative).parts
        if not parts or relative.startswith("/") or any(p in {".", ".."} or p.startswith(".") for p in parts):
            raise ValueError("无效文件路径。")
        current = root
        for part in parts:
            current = current / part
            if current.is_symlink():
                raise ValueError("不展示链接文件。")
        if not current.resolve().is_relative_to(root.resolve()):
            raise ValueError("文件越出工作区。")
        info = current.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_ASSET:
            raise ValueError("仅展示不超过 4 MiB 的常规文件。")
        return current

    @staticmethod
    def _read_bytes(path: Path, workspace: Path) -> bytes:
        """Read with no-follow dirfds so a generated file cannot race validation."""
        relative = path.relative_to(workspace)
        # Open the entire chain beneath the fixed run root without following
        # symlinks, including the workspace and agent directory components.
        anchor = workspace.parents[2]
        parts = workspace.relative_to(anchor).parts + relative.parts
        descriptor = os.open(anchor, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for part in parts[:-1]:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
                os.close(descriptor)
                descriptor = child
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=descriptor)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_ASSET:
                    raise ValueError("无效或过大文件。")
                data = stream.read(MAX_ASSET + 1)
                if len(data) > MAX_ASSET:
                    raise ValueError("文件过大。")
                return data
        finally:
            os.close(descriptor)

    def artifact_bytes(self, artifact_id, asset=None):
        with self.lock:
            file = self.artifact_file(artifact_id, asset)
            root = self.root() / "agents"
            relative = file.relative_to(root)
            workspace = root / relative.parts[0] / "workspace"
            return file, self._read_bytes(file, workspace)

    def artifacts(self, state):
        records = []
        submitted = {(t["assignee"], a["path"]) for t in state.get("tasks", [])
                     for a in t.get("artifacts", [])}
        artifact_agents = list(state.get("agents", []))
        delivery_path = self.root() / "assisted-delivery.json"
        if delivery_path.is_file() and not delivery_path.is_symlink():
            delivery = json.loads(delivery_path.read_text(encoding="utf-8"))
            if delivery.get("verified") is True and delivery.get("task_id") == state.get("task_id"):
                # This workspace is not in the engine's agent allowlist: the
                # model team cannot read or reuse the separate assisted work.
                artifact_agents.append({"id": "assistant_delivery"})
        for agent in artifact_agents:
            workspace = self.root() / "agents" / agent["id"] / "workspace"
            if workspace.is_symlink():
                continue
            for directory, dirs, files in os.walk(workspace, followlinks=False):
                dirs[:] = [d for d in dirs if not d.startswith(".") and d not in {"__pycache__", "inputs"}
                           and not (Path(directory) / d).is_symlink()]
                for name in files:
                    rel = (Path(directory) / name).relative_to(workspace).as_posix()
                    try:
                        path = self._safe_file(workspace, rel)
                        info = path.stat()
                    except (ValueError, OSError):
                        continue
                    records.append({"id": hashlib.sha256(f"{agent['id']}/{rel}".encode()).hexdigest()[:24],
                                    "name": rel, "agent_id": agent["id"], "size": info.st_size,
                                    "version": str(info.st_mtime_ns),
                                    "current_task": info.st_mtime >= state.get("started_epoch", 0),
                                    "suffix": path.suffix.lower(), "submitted": (agent["id"], rel) in submitted})
                    if len(records) >= 1000:
                        return records
        return sorted(records, key=lambda a: (not a["submitted"], a["name"].startswith("inbox/"), a["name"]))

    def artifact_file(self, artifact_id, asset=None):
        with self.lock:
            state = self.read_state()
            artifact = next((a for a in self.artifacts(state) if a["id"] == artifact_id), None)
            if artifact is None:
                raise ValueError("找不到该产物，请刷新列表。")
            root = self.root() / "agents" / artifact["agent_id"] / "workspace"
            path = self._safe_file(root, artifact["name"])
            if asset:
                relative = (PurePosixPath(artifact["name"]).parent / asset).as_posix()
                path = self._safe_file(root, relative)
            return path

    def export(self):
        with self.lock:
            state = self.read_state()
            output = io.BytesIO()
            with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("run-summary.json", json.dumps(self.snapshot(), ensure_ascii=False, indent=2))
                archive.writestr("README.txt", "Actual classroom run artifacts. Engine completion and peer review are not independent acceptance.\n"
                                 f"Mode: {'scripted rehearsal (no model calls)' if self.rehearsal else 'live'}\n")
                total = 0
                for artifact in self.artifacts(state):
                    _, data = self.artifact_bytes(artifact["id"])
                    total += len(data)
                    if total > 25 * 1024 * 1024:
                        raise ValueError("产物总量超过 25 MiB，请逐个下载。")
                    archive.writestr(f"artifacts/{artifact['agent_id']}/{artifact['name']}", data)
                # Session state is already redacted by the engine. Private-chat
                # directories and local API configuration are never exported.
                archive.writestr("state.json", json.dumps(redact(state), ensure_ascii=False, indent=2))
            return output.getvalue()

    def snapshot(self):
        with self.lock:
            result = {"busy": self.busy, "pause_requested": self.pause_requested.is_set(),
                      "run_id": self.current_id, "status": "idle", "agents": [], "tasks": [], "events": [],
                      "artifacts": [], "error": self.error, "elapsed_seconds": 0,
                      "mode": "rehearsal" if self.rehearsal else "live", "runs": self.runs(),
                      "settings": {"provider": self.settings.provider, "model": self.settings.model,
                                   "max_steps": self.settings.max_steps, "web_search": False,
                                   "fast_mode": self.fast_mode, "auto_approve": self.auto_approve,
                                   "reasoning_effort": self.settings.reasoning_effort},
                      "preflight": {"api_key_configured": bool(self.settings.api_key),
                                    "sandbox_available": self._sandbox["available"], "sandbox": self._sandbox}}
            if not self.current_id:
                return result
            state = self.read_state()
            for key in ("title", "status", "task", "agents", "tasks", "pending", "final_output", "metrics", "turn_limit", "task_id"):
                result[key] = state.get(key)
            if state.get("started_epoch"):
                result["elapsed_seconds"] = max(0, (state.get("ended_epoch") or time.time()) - state["started_epoch"])
            if state["status"] == "running" and not self.busy:
                result["status"] = "paused"
            delivery_path = self.root() / "assisted-delivery.json"
            if delivery_path.is_file() and not delivery_path.is_symlink():
                delivery = json.loads(delivery_path.read_text(encoding="utf-8"))
                if delivery.get("task_id") == state.get("task_id") and delivery.get("verified") is True:
                    # Assistant delivery is separate from the original engine
                    # outcome. Never rewrite model metrics or peer acceptance.
                    result["engine_status"] = result["status"]
                    result["status"] = "delivered"
                    result["delivery"] = delivery
                    result["final_output"] = delivery["summary"]
            result["artifacts"] = self.artifacts(state)
            events_path = self.root() / "events.jsonl"
            if events_path.is_file():
                # Bound read cost; incomplete final lines may be written by worker.
                with events_path.open("rb") as stream:
                    stream.seek(max(0, events_path.stat().st_size - 512 * 1024))
                    for line in stream.read().splitlines():
                        try:
                            event = json.loads(line)
                        except ValueError:
                            continue
                        if event.get("task_id") == state.get("task_id"):
                            result["events"].append(event)
                result["events"] = result["events"][-150:]
            pending = result.get("pending")
            if pending and pending.get("type") == "tool_approval":
                operation = pending.get("tool", {})
                rel = operation.get("arguments", {}).get("path")
                if rel:
                    try:
                        path = self._safe_file(self.root() / "agents" / pending["agent_id"] / "workspace", rel)
                        workspace = self.root() / "agents" / pending["agent_id"] / "workspace"
                        pending["preview"] = self._read_bytes(path, workspace).decode("utf-8")[:64_000]
                        pending["preview_truncated"] = path.stat().st_size > 64_000
                    except (ValueError, OSError, UnicodeError):
                        pending["preview"] = "无法预览该文件，请核查工具参数。"
            return redact(result)


class PresentationServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, controller, *, view_only=False):
        self.controller = controller
        self.view_only = view_only
        self.viewer_token = secrets.token_urlsafe(24) if view_only else None
        super().__init__(address, PresentationHandler)

    def snapshot(self):
        if not self.view_only:
            return self.controller.snapshot()
        # Read the active run chosen by the independent local control process.
        # Do not load a SessionEngine here: load can reconcile interrupted work.
        import fcntl
        with self.controller.lock:
            last = self.controller.directory / "last-run.json"
            if last.is_file():
                run_id = json.loads(last.read_text()).get("id")
                if isinstance(run_id, str) and RUN_ID.fullmatch(run_id):
                    self.controller.current_id = run_id
            self.controller.busy = False
            if self.controller.current_id:
                lock_path = self.controller.root() / ".session.lock"
                if lock_path.is_file():
                    with lock_path.open("r") as lock:
                        try:
                            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            self.controller.busy = True
                        else:
                            fcntl.flock(lock, fcntl.LOCK_UN)
            state = self.controller.snapshot()
            state.update(view_only=True, pending=None, runs=[])
            return state


class PresentationHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # Task text and query data do not enter terminal logs.

    def send(self, status, content, content_type="application/json; charset=utf-8", *, preview=False, filename=None):
        if not isinstance(content, bytes):
            content = json.dumps(redact(content), ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        policy = ("sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline' 'self'; style-src 'unsafe-inline' 'self'; "
                  "img-src 'self' data:; font-src 'self'; connect-src 'none'; form-action 'none'; base-uri 'none'; frame-ancestors 'self'") if preview else (
                  "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                  "connect-src 'self'; frame-src 'self'; img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        self.send_header("Content-Security-Policy", policy)
        if filename:
            from urllib.parse import quote
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(filename)}")
        self.end_headers()
        self.wfile.write(content)

    def valid_host(self):
        host = self.headers.get("Host", "")
        return host == f"{self.server.server_address[0]}:{self.server.server_port}"

    def viewer_authenticated(self):
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
            value = cookie.get("evo_viewer")
            return bool(value and secrets.compare_digest(value.value, self.server.viewer_token))
        except (ValueError, TypeError):
            return False

    def viewer_login(self, *, invalid=False):
        message = "链接或访问码已失效，请向主机索取当前完整链接。" if invalid else "请粘贴主机提供的完整共享链接，或链接最后一段访问码。"
        page = '''<!doctype html><html lang="zh"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>团队只读共享</title><style>body{font:18px/1.7 system-ui;background:#f4f3ee;color:#182b38;max-width:620px;margin:12vh auto;padding:24px}input{box-sizing:border-box;width:100%;padding:14px;font:inherit}button{padding:12px 22px;margin-top:16px;font:inherit;background:#182b38;color:white;border:0;border-radius:6px}small{display:block;margin-top:25px;color:#61717b}</style>
<h1>团队只读共享</h1><p>MESSAGE</p><form id="join"><input id="code" aria-label="共享链接或访问码" placeholder="完整链接或访问码" required autocomplete="off"><button>进入共享页面</button></form><p id="error" role="alert"></p><small>同一 Wi-Fi 下可查看主机运行进度和产物。若从聊天软件打开失败，请复制完整链接到 Chrome 或 Safari。</small>
<script>document.getElementById('join').addEventListener('submit',e=>{e.preventDefault();let v=document.getElementById('code').value.trim();if(v.includes('/join/'))v=v.split('/join/').pop().split(/[?#]/)[0];if(!/^[A-Za-z0-9_-]{20,100}$/.test(v)){document.getElementById('error').textContent='请填写完整共享链接或正确的访问码。';return}location.assign('/join/'+encodeURIComponent(v))});</script></html>'''
        self.send(200 if not invalid else 403, page.replace("MESSAGE", message).encode(), "text/html; charset=utf-8")

    def do_GET(self):
        if not self.valid_host():
            self.send(403, {"error": "Only the loopback address is allowed."})
            return
        path = unquote(urlsplit(self.path).path)
        controller = self.server.controller
        if self.server.view_only:
            if path.startswith("/join/") and secrets.compare_digest(path[6:], self.server.viewer_token):
                self.send_response(303)
                self.send_header("Location", "/")
                # Shared links commonly originate in chat/webmail. Strict can
                # withhold the new cookie on that navigation's redirect; Lax
                # permits top-level GET while all mutations remain forbidden.
                self.send_header("Set-Cookie", f"evo_viewer={self.server.viewer_token}; HttpOnly; SameSite=Lax; Path=/; Max-Age=43200")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if not self.viewer_authenticated():
                if path == "/" or path.startswith("/join/"):
                    self.viewer_login(invalid=path.startswith("/join/"))
                    return
                self.send(403, {"error": "请使用组员提供的完整共享链接。"})
                return
            if path.startswith("/api/runs/") or path == "/api/export":
                self.send(403, {"error": "只读共享：不能切换主会话或导出完整会话日志，可下载单个产物。"})
                return
            self.server.snapshot()
        try:
            if path == "/":
                page = Path(__file__).with_name("presentation_ui.html").read_bytes()
                if self.server.view_only:
                    page = page.replace(b"<body>", b'<body class="viewer present">')
                self.send(200, page, "text/html; charset=utf-8")
            elif path == "/api/state":
                self.send(200, self.server.snapshot())
            elif path == "/api/export":
                self.send(200, controller.export(), "application/zip", filename=f"{controller.current_id}-results.zip")
            elif path.startswith("/api/runs/"):
                if self.headers.get("Sec-Fetch-Site") == "cross-site":
                    self.send(403, {"error": "Use the local page to select a saved run."})
                    return
                controller.select(path.removeprefix("/api/runs/"))
                self.send(200, controller.snapshot())
            elif path.startswith(("/api/artifacts/", "/api/preview/")):
                preview = path.startswith("/api/preview/")
                tail = path.split("/", 3)[3]
                artifact_id, _, asset = tail.partition("/")
                # A trailing slash makes relative HTML assets resolve beneath
                # this artifact; no host filesystem path is exposed in URLs.
                if preview and not "/" in tail:
                    self.send_response(302)
                    self.send_header("Location", path + "/")
                    self.end_headers()
                    return
                file, data = controller.artifact_bytes(artifact_id, asset or None)
                if preview:
                    if file.suffix.lower() not in {".html", ".htm", ".js", ".css", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp"}:
                        text = html.escape(data.decode("utf-8", errors="replace"))
                        data = ('<!doctype html><meta charset="utf-8"><style>body{font:17px/1.6 system-ui;padding:28px}pre{white-space:pre-wrap;overflow-wrap:anywhere}</style><pre>' + text + "</pre>").encode()
                        content_type = "text/html; charset=utf-8"
                    else:
                        content_type = mimetypes.guess_type(file.name)[0] or "application/octet-stream"
                    self.send(200, data, content_type, preview=True)
                else:
                    self.send(200, data, "application/octet-stream", filename=file.name)
            else:
                self.send(404, {"error": "Not found"})
        except (ValueError, OSError, KeyError) as exc:
            self.send(400, {"error": str(exc)[:1000]})

    def do_POST(self):
        if self.server.view_only:
            self.send(403, {"error": "此共享入口仅供查看；请在主机控制端启动或审批任务。"})
            return
        origin = self.headers.get("Origin")
        expected = f"http://127.0.0.1:{self.server.server_port}"
        if (not self.valid_host() or self.headers.get("X-Evo-Presentation") != "1"
                or (origin is not None and origin != expected)):
            self.send(403, {"error": "Request must originate in the local presentation page."})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 4 * 1024 * 1024:
                raise ValueError("请求体过大或为空。")
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError("请求必须为 JSON 对象。")
            controller = self.server.controller
            routes = {"/api/start": controller.start, "/api/respond": controller.respond, "/api/resume": controller.resume,
                      "/api/pause": lambda _: controller.pause(), "/api/options": controller.configure}
            handler = routes.get(urlsplit(self.path).path)
            if handler is None:
                self.send(404, {"error": "Not found"})
                return
            handler(payload)
            self.send(202, {"ok": True, "run_id": controller.current_id})
        except (ValueError, OSError, KeyError, TypeError) as exc:
            self.send(400, {"error": str(exc)[:1000]})


def wifi_address():
    for interface in ("en0", "en1"):
        try:
            result = subprocess.run(["/usr/sbin/ipconfig", "getifaddr", interface], capture_output=True, text=True)
        except FileNotFoundError:
            break
        value = result.stdout.strip()
        try:
            address = ipaddress.IPv4Address(value)
        except ValueError:
            continue
        if address.is_private and not address.is_loopback and not address.is_link_local:
            return str(address)
    raise ValueError("未找到 Wi-Fi 局域网地址，请用 --lan-ip 指定本机私有 IPv4 地址。")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Local classroom launch and results interface")
    parser.add_argument("--env", type=Path, default=Path.cwd() / ".env")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--share-wifi", action="store_true", help="Start a separate read-only Wi-Fi viewer on port 8767")
    parser.add_argument("--lan-ip", help="Local private IPv4 address for the Wi-Fi viewer")
    parser.add_argument("--share-port", type=int, default=8767)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--rehearsal", action="store_true", help="Scripted UI verification; no model calls")
    parser.add_argument("--standard-mode", action="store_true", help="Use the original reasoning and collaboration profile")
    approval = parser.add_mutually_exclusive_group()
    approval.add_argument("--auto-approve", dest="auto_approve", action="store_true", default=None,
                          help="Automatically approve enabled workspace operations; sandbox restrictions still apply")
    approval.add_argument("--manual-approval", dest="auto_approve", action="store_false",
                          help="Require explicit approval for each critical workspace operation")
    parser.add_argument("--task-file", type=Path)
    parser.add_argument("--roles-file", type=Path)
    parser.add_argument("--scenario", choices=["software", "newsroom", "fund", "custom"], default="software")
    args = parser.parse_args(argv)
    if args.share_wifi and (args.task_file or args.roles_file):
        parser.error("共享入口为只读；请在原控制端导入任务。")
    settings = Settings.from_env(args.env)
    controller = PresentationController(settings, rehearsal=args.rehearsal,
                                        fast_mode=False if args.standard_mode else None,
                                        auto_approve=args.auto_approve)
    if not args.share_wifi and (args.standard_mode or args.auto_approve is not None):
        controller.configure({"fast_mode": controller.fast_mode, "auto_approve": controller.auto_approve})
    address = "127.0.0.1"
    port = args.port
    if args.share_wifi:
        address = args.lan_ip or wifi_address()
        ip = ipaddress.IPv4Address(address)
        if not ip.is_private or ip.is_loopback or ip.is_unspecified or ip.is_link_local:
            parser.error("--lan-ip 必须为本机 Wi-Fi 私有 IPv4 地址。")
        port = args.share_port
    try:
        server = PresentationServer((address, port), controller, view_only=args.share_wifi)
    except OSError as exc:
        print(f"Cannot start page on {address}:{port}: {exc}.")
        return 1
    if args.task_file:
        controller.start({"task": args.task_file.read_text(encoding="utf-8"), "scenario": args.scenario,
                          "agents_text": args.roles_file.read_text(encoding="utf-8") if args.roles_file else ""})
    url = f"http://{address}:{server.server_port}"
    if args.share_wifi:
        url += f"/join/{server.viewer_token}"
        print(f"READ-ONLY WI-FI SHARE — forward this full link to your teammates:\n{url}\n"
              "Keep the original local controller running. Ctrl+C closes sharing. Restarting sharing changes the link.", flush=True)
        if not args.no_browser:
            webbrowser.open(url)
        try:
            server.serve_forever(poll_interval=0.3)
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        return 0
    print(f"{'SCRIPTED REHEARSAL (no model calls)' if args.rehearsal else 'LIVE CLASSROOM RUNNER'}\n{url}\n"
          f"Provider: {settings.provider} / {settings.model}\nAPI configured: {bool(settings.api_key)}\n"
          "Task progress is saved. Ctrl+C stops the page after requesting an action-boundary pause.", flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever(poll_interval=0.3)
    except KeyboardInterrupt:
        controller.pause()
        if controller.worker and controller.worker.is_alive():
            print("Waiting for the current API/tool action to finish and save. Keep this terminal open.", flush=True)
            controller.worker.join()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
