from enum import StrEnum


class AuthType(StrEnum):
    PASSWORD = "password"
    KEY = "key"


class ServerKind(StrEnum):
    """How vservx reaches a server."""

    SSH = "ssh"
    THIS_MACHINE = "this_machine"


class InstanceSource(StrEnum):
    """What runs an instance."""

    DOCKER = "docker"
    SYSTEMD = "systemd"
    SYSTEMD_USER = "systemd-user"


class ConnectionFailure(StrEnum):
    """Why an SSH hop failed."""

    UNREACHABLE = "unreachable"
    TIMEOUT = "timeout"
    AUTH_FAILED = "auth_failed"
    HOST_KEY_CHANGED = "host_key_changed"
    CREDENTIALS_UNREADABLE = "credentials_unreadable"
    ERROR = "error"


class UserRole(StrEnum):
    """App-wide role. What someone may do inside a workspace is their WorkspaceRole there."""

    ADMIN = "admin"
    MEMBER = "member"


class WorkspaceRole(StrEnum):
    """A member's role inside one workspace, lowest first."""

    VIEWER = "viewer"
    OPERATOR = "operator"
    OWNER = "owner"

    def at_least(self, other: "WorkspaceRole") -> bool:
        order = list(WorkspaceRole)
        return order.index(self) >= order.index(other)


class DatabaseState(StrEnum):
    """How the database's schema compares with this version of vservx."""

    NEW = "new"
    CURRENT = "current"
    UPGRADE_REQUIRED = "upgrade_required"
    NEWER_THAN_APP = "newer_than_app"


class StoreState(StrEnum):
    """Whether the history store can keep and serve history right now."""

    # No store is set: history lives in memory only.
    OFF = "off"
    OK = "ok"
    UNREACHABLE = "unreachable"
    UPGRADE_REQUIRED = "upgrade_required"
    NEWER_THAN_APP = "newer_than_app"


class SnapshotKind(StrEnum):
    """What a snapshot records about its instance."""

    FIRST_SEEN = "first_seen"
    RECREATED = "recreated"
    RECREATED_SAME = "recreated_same"
    CHANGED = "changed"
    REMOVED = "removed"


class ThresholdMetric(StrEnum):
    """A usage reading an instance's warning and critical thresholds apply to, named after its
    UsagePoint field. Higher is worse for each."""

    WAITING = "waiting"
    KV_CACHE_PERCENT = "kv_cache_percent"
    TTFT_SECONDS = "ttft_seconds"


class WatchState(StrEnum):
    """Where vservx stands with watching a server."""

    NOT_TESTED = "not_tested"
    JUMP_ONLY = "jump_only"
    CHECKING = "checking"
    CONNECTED = "connected"
    UNREACHABLE = "unreachable"
    SIGN_IN_FAILED = "sign_in_failed"
    HOST_KEY_CHANGED = "host_key_changed"
    NEEDS_ADMIN_OWNER = "needs_admin_owner"


class DockerStatus(StrEnum):
    """Whether vservx can run docker on a server, and how."""

    UNKNOWN = "unknown"
    PLAIN = "plain"
    SUDO = "sudo"
    NEEDS_SUDO_PASSWORD = "needs_sudo_password"
    SUDO_PASSWORD_REJECTED = "sudo_password_rejected"
    SUDO_NEEDS_TTY = "sudo_needs_tty"
    UNAVAILABLE = "unavailable"


class SystemdStatus(StrEnum):
    """Whether vservx can read systemd services on a server."""

    UNKNOWN = "unknown"
    AVAILABLE = "available"
    # No systemd on the machine; not an error.
    MISSING = "missing"
    # Systemd is there but could not be read; a message says why.
    UNAVAILABLE = "unavailable"


class InstanceState(StrEnum):
    """What a watched instance is doing, from its container and its health check."""

    READY = "ready"
    STARTING = "starting"
    NOT_RESPONDING = "not_responding"
    RESTARTING = "restarting"
    CRASHED = "crashed"
    STOPPED = "stopped"
    PAUSED = "paused"
    # vservx has no way to reach the instance's port.
    UNREACHABLE = "unreachable"


class InstanceAction(StrEnum):
    """What an operator can do to an instance."""

    START = "start"
    STOP = "stop"
    RESTART = "restart"
    KILL = "kill"
    REDEPLOY = "redeploy"


class PreflightKind(StrEnum):
    """What is checked before an instance starts."""

    PORT = "port"
    GPU_MEMORY = "gpu_memory"
    MODEL = "model"


class PreflightResult(StrEnum):
    """What a check before a start found."""

    PASSED = "passed"
    WARNING = "warning"
    # vservx can't tell, and the check's text says why.
    NOT_CHECKED = "not_checked"


class ActionResult(StrEnum):
    """How an action ended, or that it's still running."""

    RUNNING = "running"
    OK = "ok"
    FAILED = "failed"
    # vservx stopped while it ran, so how it ended isn't known.
    INTERRUPTED = "interrupted"


class ActionsOff(StrEnum):
    """Why none of a server's instances offers an action."""

    # VSERVX_ACTIONS_ENABLED is false.
    DISABLED = "disabled"
    # This machine, seen from inside vservx's container.
    READ_ONLY = "read_only"
    # The server's Allow actions switch is off.
    NOT_ALLOWED = "not_allowed"
    NOT_CONNECTED = "not_connected"


class InstanceTestKind(StrEnum):
    """The kind of request a test sent."""

    CHAT = "chat"
    COMPLETION = "completion"
    EMBEDDING = "embedding"


class InstanceTestResult(StrEnum):
    """What a test says about an instance."""

    # It answered.
    WORKING = "working"
    # Text began, and didn't finish in time.
    SLOW = "slow"
    # Nothing came: it was serving others, it produced nothing for anyone, or no readings say which.
    BUSY = "busy"
    STUCK = "stuck"
    NO_ANSWER = "no_answer"
    # An error, a closed port, or an answer that broke off.
    NOT_WORKING = "not_working"
    # Says nothing about the model.
    NOT_TESTED = "not_tested"
