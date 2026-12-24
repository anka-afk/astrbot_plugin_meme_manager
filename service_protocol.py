from typing import Literal, Protocol, TypedDict

from astrbot.api.star import service_contract


class MemeResult(TypedDict):
    """JSON-compatible result of one independent selection or delivery."""

    status: Literal["picked", "sent", "skipped", "error"]
    reason: str
    paths: list[str]
    sent: int


@service_contract("meme-send")
class MemeSendService(Protocol):
    """Select or deliver memes for a target session without a message event."""

    async def pick_meme(
        self, *, umo: str, text: str, persona_id: str | None = None
    ) -> MemeResult:
        """Select original local files without sending or recording a delivery.

        Args:
            umo: Target unified message origin.
            text: Text to match, such as a scheduled summary.
            persona_id: Optional override for the target session's persona.

        Returns:
            A picked result with read-only paths owned by the pack, or a
            skipped/error result with a reason. The sent count is always zero.
        """
        ...

    async def send_meme(
        self, *, umo: str, text: str, persona_id: str | None = None
    ) -> MemeResult:
        """Select and send only the images, leaving text delivery to the caller.

        Args:
            umo: Target unified message origin.
            text: Text to match, such as a scheduled summary.
            persona_id: Optional override for the target session's persona.

        Returns:
            A sent, skipped or error result with the successful delivery count,
            an empty paths list and a reason for skips or errors. A partial
            failure can have a positive sent count.
        """
        ...
