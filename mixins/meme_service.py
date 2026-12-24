"""Event-free meme selection and delivery for other AstrBot plugins."""

from __future__ import annotations

from typing import TYPE_CHECKING

from astrbot.api import logger
from astrbot.api.event import MessageChain
from astrbot.api.provider import LLMResponse

from ..astrbot_compat import MessageSession
from ..backend.message_tool import OutgoingEvent

if TYPE_CHECKING:
    from ..service_protocol import MemeResult


class MemeServiceMixin:
    """Use the configured post-reply selector for an explicit target session."""

    async def pick_meme(
        self, *, umo: str, text: str, persona_id: str | None = None
    ) -> MemeResult:
        """Pick original image paths without converting or sending them.

        Args:
            umo: Unified message origin of the destination.
            text: Text to illustrate.
            persona_id: Optional override for the session persona.

        Returns:
            Service result with the selected paths on success.
        """
        return await self._run_meme_service(umo, text, persona_id, send=False)

    async def send_meme(
        self, *, umo: str, text: str, persona_id: str | None = None
    ) -> MemeResult:
        """Send only the selected images to the destination.

        Args:
            umo: Unified message origin of the destination.
            text: Selection context, never forwarded to the target.
            persona_id: Optional override for the session persona.

        Returns:
            Service result including the number of successful sends.
        """
        return await self._run_meme_service(umo, text, persona_id, send=True)

    async def _run_meme_service(
        self, umo: str, text: str, persona_id: str | None, *, send: bool
    ) -> MemeResult:
        """Run an isolated selection without requiring a source message.

        Args:
            umo: Destination in AstrBot session format.
            text: Visible text to pass to the selector.
            persona_id: Optional persona used to resolve the pack binding.
            send: Whether to deliver images instead of returning paths.

        Returns:
            Status, reason, original paths and successful send count.
        """
        result: MemeResult = {"status": "skipped", "reason": "", "paths": [], "sent": 0}
        invalid: MemeResult = {**result, "status": "error", "reason": "invalid_request"}
        if (
            not isinstance(umo, str)
            or not isinstance(text, str)
            or not text.strip()
            or (persona_id is not None and not isinstance(persona_id, str))
        ):
            return invalid
        try:
            session = MessageSession.from_str(umo.strip())
        except ValueError:
            return invalid
        if not session.platform_id.strip() or not session.session_id.strip():
            return invalid

        event = OutgoingEvent(None, session)
        failure = "selection_failed"
        try:
            if getattr(self, "meme_tool_only", False):
                return {**result, "reason": "tool_only"}
            if not self.emotion_llm_enabled:
                return {**result, "reason": "selector_disabled"}
            if getattr(self, "max_memes_per_message", -1) == 0:
                return {**result, "reason": "limit"}
            if not self._meme_send_allowed(event):
                return {**result, "reason": "probability"}

            await self._resolve_outgoing_event(
                event, persona_id=(persona_id or "").strip()
            )
            if getattr(self, "selection_backend", "chat") == "decision":
                client = getattr(self, "decision_client", None)
                if not getattr(client, "ready", False):
                    return {**result, "reason": "selector_unavailable"}
            else:
                provider_id = await self._resolve_emotion_llm_provider_id(event)
                get_provider = getattr(self.context, "get_provider_by_id", None)
                if not provider_id or (
                    self.emotion_llm_provider_id
                    and callable(get_provider)
                    and get_provider(provider_id) is None
                ):
                    return {**result, "reason": "selector_unavailable"}

            await self._process_meme_response(
                event, LLMResponse(role="assistant", completion_text=text)
            )
            selection = event.get_extra("meme_manager_selection_result")
            if selection and selection.status == "failed":
                return {**result, "status": "error", "reason": failure}
            if not selection or selection.status != "selected":
                return {**result, "reason": "no_match"}

            semantic = self._semantic_mode_active(event)
            selections = event.get_extra(
                "meme_manager_semantic_selected_ids" if semantic else "found_emotions"
            )
            if not send:
                paths = [
                    str(path)
                    async for _, path in self._selected_meme_sources(
                        event, selections, semantic=semantic
                    )
                ]
                if not paths:
                    return {**result, "reason": "no_match"}
                return {**result, "status": "picked", "paths": paths}

            images, _ = await self._build_selected_meme_images(
                event, selections, semantic=semantic
            )
            if not images:
                return {**result, "reason": "no_match"}
            failure = "send_failed"
            for image in images:
                sent = await self.context.send_message(
                    event.unified_msg_origin, MessageChain([image])
                )
                if sent is False:
                    return {**result, "status": "error", "reason": failure}
                result["sent"] += 1
                await self._confirm_meme_delivery(event, [image])
            return {**result, "status": "sent"}
        except Exception:
            logger.exception("[meme_manager] Meme service failed (%s)", failure)
            return {**result, "status": "error", "reason": failure}
        finally:
            await self._cleanup_outgoing_files(event)
