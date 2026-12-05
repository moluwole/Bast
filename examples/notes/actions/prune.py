from datetime import UTC, datetime, timedelta

from bast import Context, Job
from bast.storage import disk

from models.files import NoteFile


class PruneUnuploadedFiles(Job):
    """Delete the records of files that were never uploaded, a day after their link was made."""

    policy = "note_files.prune"
    timeout = 120
    retries = 1

    async def handle(self, ctx: Context) -> None:
        cutoff = datetime.now(UTC) - timedelta(days=1)
        stale = await NoteFile.where(created_at__lt=cutoff).get()
        removed = 0
        for record in stale:
            if not await disk().exists(record.path):
                await record.delete()
                removed += 1
        await ctx.progress(removed, len(stale), f"removed {removed} of {len(stale)} old records")
