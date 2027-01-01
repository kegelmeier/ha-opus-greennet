"""Restore: the run that puts the parts in their order."""

from __future__ import annotations

from ..texts import tr, when_text
from .common import say
from .restore_content import ContentRestore

# So many notes of a backup are repeated: the log is for what would be changed.
MAX_NOTES = 200


class Restorer(ContentRestore):
    """The run that puts the parts in their order."""

    async def run(self) -> int:
        """Run all restore steps."""
        if self.report.dry_run:
            say(tr("Dry run: nothing is changed."))
        say(
            tr(
                "Backup of {created_at} (HA {ha_version}), target HA {ha_version_2}",
                created_at=when_text(self.backup.get("created_at")),
                ha_version=self.backup.get("ha_version") or tr("unknown"),
                ha_version_2=self.client.ha_version,
            )
        )
        notes = self.backup.get("warnings", [])
        for line in notes[:MAX_NOTES]:
            self.report.info(tr("Note from the backup: {line}", line=line))
        if (more := len(notes) - MAX_NOTES) > 0:
            self.report.info(tr("Further notes from the backup: {count}", count=more))
        await self.refresh()
        await self.restore_structure()
        try:
            await self.restore_integration()
            await self.refresh()
            await self.restore_storage_helpers()
            await self.restore_entry_helpers()
            await self.refresh()
            await self.restore_area_sensors()
            await self.restore_configs()
        finally:
            # Also if it stops halfway: the next run finds nothing left to set.
            await self.load_gateways()
        self.report.summary()
        return 1 if self.report.errors else 0
