from collections.abc import Iterable
from datetime import datetime

from epochvane.resources import CapabilityLease


def is_active(lease: CapabilityLease, now: datetime) -> bool:
    created = lease.metadata.creation_timestamp
    return created is not None and created <= now < created + lease.spec.expires_after


def covering_lease(
    leases: Iterable[CapabilityLease],
    *,
    run: str,
    task: str,
    provider: str,
    tool: str,
    now: datetime,
) -> CapabilityLease | None:
    return next(
        (
            lease
            for lease in leases
            if lease.spec.run_ref == run
            and lease.spec.task_ref == task
            and lease.spec.provider_ref == provider
            and tool in lease.spec.tools
            and is_active(lease, now)
        ),
        None,
    )
