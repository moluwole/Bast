"""The notes app's recurring jobs, queued by `panther scheduler`."""

from bast import Schedule, daily

from actions.prune import PruneUnuploadedFiles

schedule = [
    Schedule("prune-files", PruneUnuploadedFiles, daily("03:00"), per_organization=True),
]
