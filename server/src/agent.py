"""
Agent — Cross-Session Memory Recipe

High-level API for managing Agora Conversational AI Agents with per-user
persistent memory. The pipeline is:

  DeepgramSTT(nova-3, en) → OpenAI (warm assistant with injected memory) → MiniMaxTTS

OpenAI is Agora-managed (keyless by default). Conversation history is read with
session.history() (V3 `GET /sessions/{id}/history`, entries in `items`) BEFORE
stop and persisted per user handle in SQLite. On the next session the same
handle's memory is added to the agent's `instructions`.
"""
import logging
import os
from typing import Any, Dict, List, Optional

from agora_agent import AsyncAgora
from agora_agent.agentkit import Agent as AgoraAgent
from agora_agent.agentkit.vendors import DeepgramSTT, MiniMaxTTS, OpenAI

import memory

logger = logging.getLogger("uvicorn.error")

BASE_SYSTEM = (
    "You are a warm, concise voice assistant. Greet returning users by acknowledging "
    "something you remember about them. Keep replies to one or two sentences."
)
DEFAULT_GREETING = "Hi! Tell me your name and I'll remember you next time."
OPENAI_CHAT_COMPLETIONS_URL = "https://api.openai.com/v1/chat/completions"

# Limits of the v3 API for RTC sessions.
MAX_CHANNEL_NAME_BYTES = 64
MAX_RTC_UID = 2147483647

TURN_DETECTION = {
    "speech_threshold": 0.5,
    "start_of_speech": {
        "type": "vad",
        "interrupt_duration_ms": 160,
        "prefix_padding_ms": 300,
    },
    "end_of_speech": {"type": "vad", "silence_duration_ms": 480},
}


def validate_session_args(channel_name: str, agent_uid: int, user_uid: int) -> None:
    """Reject values the v3 API would refuse before calling it."""
    if not channel_name or not str(channel_name).strip():
        raise ValueError("channel_name is required and cannot be empty")
    if len(str(channel_name).encode("utf-8")) > MAX_CHANNEL_NAME_BYTES:
        raise ValueError(f"channel_name must be at most {MAX_CHANNEL_NAME_BYTES} bytes")
    if agent_uid <= 0:
        raise ValueError("agent_uid is required and cannot be empty")
    if user_uid <= 0:
        raise ValueError("user_uid is required and cannot be empty")
    if agent_uid > MAX_RTC_UID or user_uid > MAX_RTC_UID:
        raise ValueError(f"agent_uid and user_uid must be at most {MAX_RTC_UID}")


class Agent:
    """
    High-level wrapper for Agora Conversational AI Agent with cross-session memory.

    Uses the managed OpenAI vendor (Agora-managed, keyless). Conversation turns
    are stored per user handle in SQLite and re-injected into the agent's
    instructions on subsequent sessions. The SDK signs the agent's RTC + RTM token and authenticates
    the REST calls from the App ID and App Certificate.
    """

    def __init__(self):
        self.app_id = os.getenv("AGORA_APP_ID")
        self.app_certificate = os.getenv("AGORA_APP_CERTIFICATE")
        self.greeting = os.getenv("AGENT_GREETING", DEFAULT_GREETING)

        # OpenAI is Agora-managed (keyless). OPENAI_API_KEY is optional.
        self.openai_api_key = os.getenv("OPENAI_API_KEY")
        self.openai_model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")

        if not self.app_id or not self.app_certificate:
            raise ValueError("AGORA_APP_ID and AGORA_APP_CERTIFICATE are required")

        self.client = AsyncAgora(
            app_id=self.app_id,
            app_certificate=self.app_certificate,
        )

        # Track active sessions by session ID
        self._sessions: Dict[str, Any] = {}
        # Map session ID -> user_key for memory capture on stop
        self._agent_users: Dict[str, str] = {}

    def _llm(self) -> OpenAI:
        # Without a key the LLM uses Agora-managed credentials. A BYO key needs the endpoint.
        byok = (
            {"api_key": self.openai_api_key, "base_url": OPENAI_CHAT_COMPLETIONS_URL}
            if self.openai_api_key
            else {}
        )
        return OpenAI(
            model=self.openai_model,
            failure_message="Please wait a moment.",
            max_history=50,
            temperature=0.7,
            **byok,
        )

    def instructions(self, user_key: Optional[str] = None) -> str:
        """Base prompt plus what this user's earlier sessions are remembered to contain."""
        if not user_key:
            return BASE_SYSTEM
        conn = memory.get_db()
        try:
            past_turns = memory.get_memory(conn, user_key)
        finally:
            conn.close()
        remembered = memory.build_memory_instructions(past_turns)
        return f"{BASE_SYSTEM}\n\n{remembered}" if remembered else BASE_SYSTEM

    def configuration(self, user_key: Optional[str] = None) -> AgoraAgent:
        stt = DeepgramSTT(model="nova-3", language="en")
        tts = MiniMaxTTS(model="speech-2.6-turbo", voice_id="English_captivating_female1")

        return (
            AgoraAgent(
                client=self.client,
                instructions=self.instructions(user_key),
                greeting=self.greeting,
                turn_detection=TURN_DETECTION,
            )
            .with_stt(stt)
            .with_llm(self._llm())
            .with_tts(tts)
        )

    async def start(
        self,
        channel_name: str,
        agent_uid: int,
        user_uid: int,
        user_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Start memory-enabled assistant agent."""
        validate_session_args(channel_name, agent_uid, user_uid)

        session = self.configuration(user_key).create_async_session(
            channel=channel_name,
            agent_uid=str(agent_uid),
            remote_uids=[str(user_uid)],
            idle_timeout=30,
            max_duration=3600,  # hard stop after one hour (seconds)
            audio_scenario="chorus",  # web client → ultra-low-latency chorus profile
        )

        logger.info(
            "Starting memory agent channel=%s agent_uid=%s user_uid=%s user_key=%s",
            channel_name,
            agent_uid,
            user_uid,
            user_key or "(anonymous)",
        )

        try:
            # start() returns the session ID, which /stopAgent needs.
            agent_id = await session.start()
        except Exception:
            logger.exception(
                "Failed to start memory agent channel=%s agent_uid=%s user_uid=%s",
                channel_name,
                agent_uid,
                user_uid,
            )
            raise

        # Save session (and optional user key) for memory capture on stop
        self._sessions[agent_id] = session
        if user_key:
            self._agent_users[agent_id] = user_key

        logger.info(
            "Started memory agent agent_id=%s channel=%s",
            agent_id,
            channel_name,
        )

        return {
            "agent_id": agent_id,
            "channel_name": channel_name,
            "status": "started",
        }

    async def _capture_memory(self, agent_id: str, session: Any, user_key: str) -> None:
        """Read the session history and persist it for user_key. Never raises."""
        try:
            history = await session.history()
            turns = turns_from_history(history)
            conn = memory.get_db()
            try:
                memory.save_memory(conn, user_key, turns)
            finally:
                conn.close()
            logger.info("Saved %d turns for user_key=%s agent_id=%s", len(turns), user_key, agent_id)
        except Exception:
            logger.warning("memory capture failed agent_id=%s", agent_id, exc_info=True)

    async def stop(self, agent_id: str) -> None:
        """Capture history, persist memory, then stop the agent.

        Succeeds if the session has already ended or is already stopping.
        """
        if not agent_id or not str(agent_id).strip():
            raise ValueError("agent_id is required and cannot be empty")

        session = self._sessions.pop(agent_id, None)
        user_key = self._agent_users.pop(agent_id, None)

        # Capture the conversation BEFORE stopping: history is only served while running.
        if session and user_key:
            await self._capture_memory(agent_id, session, user_key)

        try:
            if session:
                await session.stop()
            else:
                # Not started by this process, for example after a restart.
                await self.client.stop_agent(agent_id)
        except Exception:
            # The agent may still be running. Keep the session so the caller can retry.
            if session:
                self._sessions[agent_id] = session
                if user_key:
                    self._agent_users[agent_id] = user_key
            logger.exception("Failed to stop agent agent_id=%s", agent_id)
            raise

        logger.info("Stopped agent agent_id=%s", agent_id)


def turns_from_history(history: Any) -> List[Dict[str, str]]:
    """Convert a V3 SessionHistory into memory turns.

    agora-agents 3 returns SessionHistory as a dict, so read ``history["items"]``:
    on a dict, ``history.items`` is the built-in method, not the entries.
    """
    if isinstance(history, dict):
        items = history.get("items") or []
    else:
        items = getattr(history, "items", None)
        items = [] if callable(items) or items is None else items
    turns = []
    for item in items:
        get = item.get if isinstance(item, dict) else (lambda key, default=None: getattr(item, key, default))
        content = get("content", "")
        if content:
            turns.append({"role": get("role", "user"), "content": content})
    return turns
