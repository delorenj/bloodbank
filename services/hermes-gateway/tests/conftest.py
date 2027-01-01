from __future__ import annotations

import asyncio
import sys
import types
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path

import pytest

KNOWN_PROFILES = {"default", "research", "operations", "bloodbank-pm"}


class Platform(str, Enum):
    BLOODBANK = "bloodbank"


class MessageType(Enum):
    TEXT = "text"


class ProcessingOutcome(Enum):
    SUCCESS = "success"
    FAILURE = "failure"
    CANCELLED = "cancelled"


@dataclass
class SendResult:
    success: bool
    message_id: str | None = None
    error: str | None = None


@dataclass
class MessageEvent:
    text: str
    message_type: MessageType
    source: object
    raw_message: object = None
    message_id: str | None = None
    internal: bool = False


class BasePlatformAdapter:
    """Minimal execution-compatible fake for standalone plugin tests."""

    def __init__(self, config, platform):
        self.config = config
        self.platform = platform
        self._message_handler = None
        self._running = False
        self._background_tasks = set()
        self.connected = False

    def set_message_handler(self, handler):
        self._message_handler = handler

    def build_source(self, **kwargs):
        return types.SimpleNamespace(platform=self.platform, profile=None, **kwargs)

    # -- Hermes session model --------------------------------------------
    # Mirrors the parts of gateway.platforms.base the adapter relies on: one
    # processing task per session key, a "/stop" command that bypasses the
    # active-session guard and cancels that task, and
    # cancel_session_processing().  ``stop_ineffective`` models a turn stuck in
    # a thread that ignores both (the adapter must then say the stop was not
    # confirmed); ``drop_inbound`` models an event Hermes' ingress drops
    # without admitting it.
    stop_ineffective = False
    drop_inbound = False
    # /model --once: how long the switch takes, and whether Hermes refuses the route.
    model_switch_delay = 0.0
    model_reject = False
    # Set by the Hermes runner when it wires the adapter (drain flags live there).
    gateway_runner = None

    @property
    def model_events(self):
        return self.__dict__.setdefault("_model_event_list", [])

    @property
    def session_models(self):
        return self.__dict__.setdefault("_session_model_map", {})

    def _event_session_key(self, event):
        return f"{event.source.profile}:{event.source.chat_id}"

    @property
    def _active_sessions(self):
        return self.__dict__.setdefault("_active_session_map", {})

    @property
    def stop_events(self):
        return self.__dict__.setdefault("_stop_event_list", [])

    async def cancel_session_processing(self, session_key, **_kwargs):
        task = self._active_sessions.get(session_key)
        if task is None or self.stop_ineffective:
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def handle_message(self, event):
        # Hermes stamps every inbound event with whether it was admitted (a
        # processing task started or it was queued for one); a dropped event
        # gets no processing-complete hook at all.
        event._gateway_accepted = False
        key = self._event_session_key(event)
        if event.text.strip() == "/stop":
            self.stop_events.append(event)
            await self.cancel_session_processing(key)
            return
        if self.drop_inbound:
            return
        if event.text.startswith("/model "):
            # Hermes' idle-path /model: a processing task of its own that
            # answers with a confirmation (or an ❌ error) anchored to the
            # command, and holds the session until it is done.
            self.model_events.append(event)
            route = event.text.split()[1]

            async def switch():
                try:
                    await asyncio.sleep(self.model_switch_delay)
                    if self.model_reject:
                        reply = f"❌ Model `{route}` is not available"
                    else:
                        self.session_models[key] = route
                        reply = f"Model switched to {route} (this turn only)"
                    await self.send(event.source.chat_id, reply, reply_to=event.message_id)
                finally:
                    if self._active_sessions.get(key) is asyncio.current_task():
                        del self._active_sessions[key]
                await self.on_processing_complete(event, ProcessingOutcome.SUCCESS)

            task = asyncio.create_task(switch())
            self._active_sessions[key] = task
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
            event._gateway_accepted = True
            return

        async def run():
            outcome = ProcessingOutcome.SUCCESS
            try:
                # a --once model applies to the next turn only
                event.turn_model = self.session_models.pop(key, None)
                response = await self._message_handler(event)
                if response:
                    # The final text is anchored to the triggering message, as
                    # Hermes' _reply_anchor_for_event does for this platform.
                    result = await self.send(
                        event.source.chat_id, response, reply_to=event.message_id
                    )
                    if not result.success:
                        outcome = ProcessingOutcome.FAILURE
            except asyncio.CancelledError:
                outcome = ProcessingOutcome.CANCELLED
                await self.on_processing_complete(event, outcome)
                raise
            except Exception:
                outcome = ProcessingOutcome.FAILURE
            finally:
                if self._active_sessions.get(key) is asyncio.current_task():
                    del self._active_sessions[key]
            await self.on_processing_complete(event, outcome)

        task = asyncio.create_task(run())
        self._active_sessions[key] = task
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        event._gateway_accepted = True

    async def cancel_background_tasks(self):
        tasks = list(self._background_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._background_tasks.clear()

    def _acquire_platform_lock(self, *_args):
        return True

    def _release_platform_lock(self):
        return None

    def _mark_connected(self):
        self.connected = True

    def _mark_disconnected(self):
        self.connected = False

    def _set_fatal_error(self, *_args, **_kwargs):
        return None


gateway = types.ModuleType("gateway")
gateway.__path__ = []
gateway_config = types.ModuleType("gateway.config")
gateway_config.Platform = Platform
gateway_platforms = types.ModuleType("gateway.platforms")
gateway_platforms.__path__ = []
gateway_base = types.ModuleType("gateway.platforms.base")
gateway_base.BasePlatformAdapter = BasePlatformAdapter
gateway_base.MessageEvent = MessageEvent
gateway_base.MessageType = MessageType
gateway_base.ProcessingOutcome = ProcessingOutcome
gateway_base.SendResult = SendResult
gateway_filters = types.ModuleType("gateway.response_filters")
gateway_filters.is_intentional_silence_response = lambda text: (
    " ".join(text.strip().upper().split()) in {"[SILENT]", "SILENT", "NO_REPLY", "NO REPLY"}
)

hermes_cli = types.ModuleType("hermes_cli")
hermes_cli.__path__ = []
hermes_profiles = types.ModuleType("hermes_cli.profiles")
hermes_profiles.normalize_profile_name = lambda name: str(name).strip().lower()


def validate_profile_name(name):
    if not name or not all(c.islower() or c.isdigit() or c in "_-" for c in name):
        raise ValueError("invalid profile")


hermes_profiles.validate_profile_name = validate_profile_name
hermes_profiles.profile_exists = lambda name: name in KNOWN_PROFILES
hermes_profiles.get_profile_dir = lambda name: Path("/fixture") / name
hermes_profiles.get_active_profile_name = lambda: "default"
hermes_plugin_session = types.ModuleType("hermes_cli.plugin_session")
hermes_plugin_session.session_cwd = lambda: "/fixture/workspace"

hermes_constants = types.ModuleType("hermes_constants")
hermes_constants.get_hermes_home = lambda: Path("/fixture/host")


class FixtureRunner:
    config = types.SimpleNamespace(multiplex_profiles=True)

    def __init__(self, handler):
        self.handler = handler

    def _get_proxy_url(self):
        return None

    def _resolve_profile_home_for_source(self, source):
        return hermes_profiles.get_profile_dir(source.profile)

    def _resolve_session_agent_runtime(self, **_kwargs):
        return "fixture-model", {"api_mode": "chat_completions"}

    def _resolve_turn_agent_config(self, _text, _model, runtime):
        return {"runtime": runtime}

    async def handle_message(self, event):
        with sys.modules["gateway.run"]._profile_runtime_scope(
            self._resolve_profile_home_for_source(event.source)
        ):
            return await self.handler(event)


gateway_run = types.ModuleType("gateway.run")
gateway_run._load_gateway_config = dict
gateway_run._profile_runtime_scope = lambda _home: __import__("contextlib").nullcontext()
hermes_plugins = types.ModuleType("hermes_cli.plugins")
hermes_plugins.discover_plugins = lambda: None
hermes_plugins.get_plugin_manager = lambda: types.SimpleNamespace(
    iter_hook_callbacks=lambda name: (getattr(
        sys.modules["bloodbank_hermes_gateway.plugin"], name
    ),)
)

sys.modules.setdefault("gateway", gateway)
sys.modules.setdefault("gateway.config", gateway_config)
sys.modules.setdefault("gateway.platforms", gateway_platforms)
sys.modules.setdefault("gateway.platforms.base", gateway_base)
sys.modules.setdefault("gateway.response_filters", gateway_filters)
sys.modules.setdefault("hermes_cli", hermes_cli)
sys.modules.setdefault("hermes_cli.profiles", hermes_profiles)
sys.modules.setdefault("hermes_cli.plugin_session", hermes_plugin_session)
sys.modules.setdefault("hermes_constants", hermes_constants)
sys.modules.setdefault("hermes_cli.plugins", hermes_plugins)
sys.modules.setdefault("gateway.run", gateway_run)


@pytest.fixture(autouse=True)
def handler_runtime_fixture(monkeypatch):
    from bloodbank_hermes_gateway.adapter import BloodbankAdapter

    original = BloodbankAdapter.set_message_handler

    def install(adapter, handler):
        if getattr(handler, "__self__", None) is None and not getattr(
            handler, "native_handler", False
        ):
            handler = FixtureRunner(handler).handle_message
        original(adapter, handler)

    monkeypatch.setattr(BloodbankAdapter, "set_message_handler", install)


@pytest.fixture
def valid_command():
    command_id = str(uuid.uuid4())
    correlation_id = str(uuid.uuid4())
    return {
        "specversion": "1.0",
        "id": str(uuid.uuid4()),
        "source": "urn:33god:service:test-pm",
        "type": "bloodbank.agent.invocation.start",
        "subject": "agents/bloodbank-pm/invocations/start",
        # Fresh: every turn-starting lane refuses a command older than its
        # staleness bound (AD-9, 24 h by default).
        "time": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "datacontenttype": "application/json",
        "dataschema": "apicurio://holyfields/bloodbank.agent.invocation.start/versions/1",
        "correlationid": correlation_id,
        "causationid": None,
        "producer": "test-pm",
        "service": "bloodbank",
        "domain": "agent",
        "schemaref": "bloodbank.agent.invocation.start.v1",
        "kind": "command",
        "actor": {"type": "agent_api", "agent_id": "test-pm"},
        "command_id": command_id,
        "idempotency_key": f"agent.invocation.start:turn:{command_id}",
        "delivery": "single_consumer",
        "data": {
            "target_agent_id": "bloodbank-pm",
            "thread_id": "thread-1",
            "turn_id": "turn-1",
            "prompt": "Review the current Bloodbank queue.",
            "context": {"priority": "normal"},
        },
    }


@pytest.fixture
def repo_root():
    return Path(__file__).resolve().parents[3]
