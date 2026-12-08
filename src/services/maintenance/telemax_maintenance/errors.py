"""Expected errors that the CLI can display without a traceback."""


class MaintenanceError(Exception):
    """Base class for operator-facing maintenance errors."""


class ConfigurationError(MaintenanceError):
    """Configuration is missing, invalid, or targets the wrong deployment."""


class OperationBusy(MaintenanceError):
    """Another operation owns the lock or is waiting to run."""


class RecoveryRequired(MaintenanceError):
    """An unsuccessful operation needs operator acknowledgement."""


class UnsupportedOperation(MaintenanceError):
    """An operation has no implementation yet."""


class StateError(MaintenanceError):
    """Operation state is missing, inconsistent, or unreadable."""


class BackupError(MaintenanceError):
    """Backup cannot be considered complete or safely resumed."""


class CommandTimeout(BackupError):
    """A timed-out Docker command may require manual inspection before resume."""
