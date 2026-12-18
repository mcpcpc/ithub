"""Intune groups, the Graph sync that snapshots them, and asset-device links.

``IntuneSync`` copies group members into ``intune_devices`` on a schedule or
on request, and everything the UI shows is read from that snapshot (see
``services/fleet.py``). The one exception is ``DeviceHardwareService``: Graph
only gives some details (memory, TPM, IP address, recent sign-ins) on its beta
endpoint one device at a time, so they are read when someone opens a device's
page, cached for an hour and counted against the daily request budget.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session, sessionmaker

from ithub.db.models import (
    Asset,
    AssetDeviceLink,
    IntuneDevice,
    IntuneDeviceGroup,
    IntuneDeviceLookup,
    IntuneGroup,
    IntuneSyncRun,
    Org,
)
from ithub.domain.assets import normalize_asset_tag
from ithub.domain.events import (
    AssetDeviceLinked,
    AssetDeviceUnlinked,
    IntuneGroupAdded,
    IntuneGroupUpdated,
)
from ithub.domain.intune import (
    MatchMethod,
    normalize_object_id,
    normalize_reported_mac,
    normalize_serial,
)
from ithub.domain.roles import Permission, Principal
from ithub.events.outbox import record_event
from ithub.integrations.graph import (
    DeviceHardware,
    EntraDevice,
    GraphClient,
    GraphError,
    GraphNotFoundError,
    GroupInfo,
    ManagedDevice,
)
from ithub.services.common import (
    NotFoundError,
    ValidationError,
    flush_or_invalid,
    require,
    text_field,
)
from ithub.timeutil import utcnow

logger = logging.getLogger(__name__)

GraphClientFactory = Callable[[], GraphClient]

# A run marked "running" for longer than this is treated as crashed.
RUN_LEASE = timedelta(minutes=30)
# Intune details (serial, check-in, user) are re-read this often per device;
# a device Intune didn't know is retried sooner, in case it enrolled since.
DETAILS_REFRESH = timedelta(days=7)
DETAILS_RETRY = timedelta(days=1)


class SyncTrigger:
    """Why a sync ran."""

    SCHEDULE = "schedule"
    REFRESH = "refresh"
    ADMIN = "admin"
    CLI = "cli"


class SyncOutcome:
    """How a sync ended."""

    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


# Groups --------------------------------------------------------------------


class IntuneGroupService:
    """Map Entra device groups to orgs (administrators only)."""

    def __init__(self, session: Session, principal: Principal) -> None:
        self._session = session
        self._principal = principal

    def list(self, *, include_inactive: bool = True) -> list[IntuneGroup]:
        """Return groups ordered by org and label."""
        require(self._principal, Permission.ASSET_VIEW_ALL)
        query = (
            select(IntuneGroup)
            .join(Org, Org.id == IntuneGroup.org_id)
            .order_by(Org.name, IntuneGroup.label)
        )
        if not include_inactive:
            query = query.where(IntuneGroup.active.is_(True))
        return list(self._session.scalars(query))

    def check(
        self, *, org_id: int | None, object_id: str, label: str, client: GraphClient
    ) -> GroupInfo:
        """Validate the form and ask Graph about the group; saves nothing."""
        require(self._principal, Permission.ORG_MANAGE)
        guid, _ = self._validate(org_id, object_id, label)
        return self._lookup(guid, client)

    def add(
        self, *, org_id: int | None, object_id: str, label: str, client: GraphClient
    ) -> IntuneGroup:
        """Map a group to an org after Graph confirms it exists."""
        require(self._principal, Permission.ORG_MANAGE)
        guid, label = self._validate(org_id, object_id, label)
        info = self._lookup(guid, client)
        group = IntuneGroup(
            org_id=org_id,
            object_id=guid,
            label=label or info.display_name[:120] or guid,
            display_name=info.display_name[:256],
            device_count=info.device_count,
        )
        self._session.add(group)
        flush_or_invalid(
            self._session, {"object_id": "This group is already mapped to an org."}
        )
        record_event(
            self._session,
            IntuneGroupAdded(
                entity_id=group.id,
                actor_id=self._principal.id,
                changes={"label": group.label, "object_id": guid, "org_id": org_id},
            ),
        )
        self._session.commit()
        return group

    def set_active(self, group_id: int, active: bool) -> IntuneGroup:
        """Deactivate (stop syncing) or reactivate a group."""
        require(self._principal, Permission.ORG_MANAGE)
        group = self._session.get(IntuneGroup, group_id)
        if group is None:
            raise NotFoundError("Group not found.")
        if group.active != active:
            record_event(
                self._session,
                IntuneGroupUpdated(
                    entity_id=group.id,
                    actor_id=self._principal.id,
                    changes={"active": {"from": group.active, "to": active}},
                ),
            )
            group.active = active
            if not active:
                self._session.execute(
                    delete(IntuneDeviceGroup).where(
                        IntuneDeviceGroup.group_id == group.id
                    )
                )
            self._session.commit()
        return group

    def _validate(
        self, org_id: int | None, object_id: str, label: str
    ) -> tuple[str, str]:
        errors: dict[str, str] = {}
        org = self._session.get(Org, org_id) if org_id is not None else None
        if org is None or not org.active:
            errors["org_id"] = "Pick an active org."
        guid = normalize_object_id(object_id or "")
        if guid is None:
            errors["object_id"] = (
                "Paste the group's object ID, for example "
                "1b4e28ba-2fa1-41d2-883f-0016d3cca427."
            )
        elif self._session.scalar(
            select(IntuneGroup.id).where(IntuneGroup.object_id == guid)
        ):
            errors["object_id"] = "This group is already mapped to an org."
        label = text_field(errors, "label", label, max_length=120)
        if errors:
            raise ValidationError(errors)
        return guid or "", label

    @staticmethod
    def _lookup(guid: str, client: GraphClient) -> GroupInfo:
        try:
            return client.group(guid)
        except GraphNotFoundError:
            raise ValidationError(
                {"object_id": "There's no group with this object ID in your tenant."}
            ) from None
        except GraphError as exc:
            raise ValidationError({"object_id": str(exc)}) from None


# Links ---------------------------------------------------------------------


def _record_link(
    session: Session,
    *,
    asset_id: int,
    actor_id: int | None,
    before: str | None,
    after: str | None,
    method: str | None = None,
) -> None:
    changes: dict = {"intune_device": {"from": before, "to": after}}
    if method:
        changes["matched_by"] = MatchMethod(method).label
    event = AssetDeviceLinked if after else AssetDeviceUnlinked
    record_event(session, event(entity_id=asset_id, actor_id=actor_id, changes=changes))


def _device_name(device: IntuneDevice) -> str:
    return device.display_name or device.serial_number or device.entra_object_id


class IntuneLinkService:
    """Link and unlink assets and Intune devices by hand (IT staff)."""

    def __init__(self, session: Session, principal: Principal) -> None:
        self._session = session
        self._principal = principal

    def device(self, device_id: int) -> IntuneDevice:
        """Return a snapshot device or raise NotFoundError."""
        require(self._principal, Permission.ASSET_VIEW_ALL)
        device = self._session.get(IntuneDevice, device_id)
        if device is None:
            raise NotFoundError("Device not found.")
        return device

    def link(self, device_id: int, asset_tag: str) -> AssetDeviceLink:
        """Link the device to the asset with ``asset_tag``; manual links stick."""
        require(self._principal, Permission.ASSET_WRITE)
        device = self.device(device_id)
        tag = normalize_asset_tag(asset_tag or "")
        if not tag:
            raise ValidationError({"asset_tag": "Enter the asset tag to link."})
        asset = self._session.scalar(select(Asset).where(Asset.asset_tag == tag))
        if asset is None:
            raise ValidationError({"asset_tag": "There's no asset with this tag."})
        if device.link is not None and device.link.asset_id == asset.id:
            return device.link
        taken = self._session.scalar(
            select(AssetDeviceLink).where(AssetDeviceLink.asset_id == asset.id)
        )
        if taken is not None:
            raise ValidationError(
                {
                    "asset_tag": f"{asset.asset_tag} is already linked to "
                    f"{_device_name(taken.device)}. Unlink it there first."
                }
            )
        if device.link is not None:
            self._unlink(device)
        device.auto_match = True
        link = AssetDeviceLink(
            asset_id=asset.id,
            device_id=device.id,
            matched_by=MatchMethod.MANUAL.value,
            linked_by_id=self._principal.id,
        )
        self._session.add(link)
        flush_or_invalid(
            self._session, {"asset_tag": "That asset was just linked elsewhere."}
        )
        _record_link(
            self._session,
            asset_id=asset.id,
            actor_id=self._principal.id,
            before=None,
            after=_device_name(device),
            method=MatchMethod.MANUAL,
        )
        self._session.commit()
        return link

    def unlink(self, device_id: int) -> None:
        """Remove the device's link; the sync won't re-link it by serial."""
        require(self._principal, Permission.ASSET_WRITE)
        device = self.device(device_id)
        if device.link is None:
            return
        self._unlink(device)
        self._session.commit()

    def _unlink(self, device: IntuneDevice) -> None:
        link = device.link
        _record_link(
            self._session,
            asset_id=link.asset_id,
            actor_id=self._principal.id,
            before=_device_name(device),
            after=None,
        )
        # A device unlinked by hand stays unlinked: serial matching skips it
        # until someone links it again.
        device.auto_match = False
        self._session.delete(link)
        self._session.flush()
        self._session.expire(device, ["link"])


# Device hardware (on demand) -------------------------------------------------

# How long details read from Graph's beta endpoint are reused, and how soon a
# failed read is tried again.
HARDWARE_TTL = timedelta(hours=1)
HARDWARE_RETRY = timedelta(minutes=5)


@dataclass(frozen=True)
class HardwareStatus:
    """What the device page can show of the on-demand details, and why."""

    data: dict | None = None
    checked_at: datetime | None = None
    error: str = ""
    # True when the page should ask for a fresh read (it's missing or old).
    due: bool = False
    over_budget: bool = False
    unavailable: bool = False


class DeviceHardwareService:
    """Read a device's Graph beta details when its page is opened (IT staff).

    One request for the device, plus one per user who signed in to it (to
    name them), at most once an hour per device and never past the daily
    request budget. Each read is logged in ``intune_device_lookups``.
    """

    def __init__(
        self,
        session: Session,
        principal: Principal,
        client_factory: GraphClientFactory | None,
        *,
        budget: int,
        now: Callable[[], datetime] = utcnow,
    ) -> None:
        self._session = session
        self._principal = principal
        self._client_factory = client_factory
        self._budget = budget
        self._now = now

    def status(self, device: IntuneDevice) -> HardwareStatus:
        """Return the cached details and whether a fresh read is due; no Graph."""
        require(self._principal, Permission.ASSET_VIEW_ALL)
        data = device.hardware
        error = (data or {}).get("error", "") if data else ""
        checked = device.hardware_checked_at
        unavailable = self._client_factory is None or not device.managed_device_id
        fresh = checked is not None and checked > self._now() - (
            HARDWARE_RETRY if error else HARDWARE_TTL
        )
        return HardwareStatus(
            data=data if data and data.get("read") else None,
            checked_at=checked,
            error=error,
            due=not unavailable and not fresh,
            unavailable=unavailable,
        )

    def refresh(self, device_id: int) -> HardwareStatus:
        """Read the device's details from Graph if they're due and budget allows."""
        require(self._principal, Permission.ASSET_VIEW_ALL)
        device = IntuneLinkService(self._session, self._principal).device(device_id)
        status = self.status(device)
        if not status.due:
            return status
        now = self._now()
        if requests_since(self._session, now - timedelta(days=1)) >= self._budget:
            return HardwareStatus(
                data=status.data,
                checked_at=status.checked_at,
                over_budget=True,
            )
        client = self._client_factory()
        before = getattr(client, "requests", 0)
        previous = {k: v for k, v in (device.hardware or {}).items() if k != "error"}
        error = None
        try:
            hardware = client.device_hardware(device.managed_device_id)
            names = client.users([s.user_id for s in hardware.sign_ins])
            data = _hardware_json(hardware, names)
        except GraphNotFoundError:
            error = "Intune no longer has this device."
        except GraphError as exc:
            error = str(exc)
        if error is not None:
            data = {**previous, "error": error}
        device.hardware = data
        device.hardware_checked_at = now
        self._session.add(
            IntuneDeviceLookup(
                device_id=device.id,
                actor_id=self._principal.id,
                started_at=now,
                requests=getattr(client, "requests", 0) - before,
                error=error,
            )
        )
        self._session.commit()
        return self.status(device)


def _hardware_json(hardware: DeviceHardware, names: dict) -> dict:
    """The JSON stored in ``IntuneDevice.hardware`` (dates as ISO strings)."""
    return {
        "read": True,
        "memory_bytes": hardware.memory_bytes,
        "processor_architecture": hardware.processor_architecture,
        "join_type": hardware.join_type,
        "autopilot_enrolled": hardware.autopilot_enrolled,
        "ip_address": hardware.ip_address,
        "subnet": hardware.subnet,
        "wired_ip_addresses": list(hardware.wired_ip_addresses),
        "bios_version": hardware.bios_version,
        "tpm_version": hardware.tpm_version,
        "tpm_manufacturer": hardware.tpm_manufacturer,
        "os_edition": hardware.os_edition,
        "os_build": hardware.os_build,
        "battery_health_percent": hardware.battery_health_percent,
        "sign_ins": [
            {
                "user_id": sign_in.user_id,
                "last_signin_at": (
                    sign_in.last_signin_at.isoformat()
                    if sign_in.last_signin_at
                    else None
                ),
                "name": (
                    names[sign_in.user_id].display_name
                    if sign_in.user_id in names
                    else ""
                ),
                "upn": (
                    names[sign_in.user_id].user_principal_name
                    if sign_in.user_id in names
                    else ""
                ),
            }
            for sign_in in hardware.sign_ins
        ],
    }


# Sync ----------------------------------------------------------------------


@dataclass
class _Counters:
    changes: int = 0
    devices: int = 0


class IntuneSync:
    """Copies Intune group membership and device state into the snapshot."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        client_factory: GraphClientFactory,
        *,
        now: Callable[[], datetime] = utcnow,
    ) -> None:
        self._session_factory = session_factory
        self._client_factory = client_factory
        self._now = now
        self._lock = threading.Lock()

    def run(
        self,
        *,
        trigger: str,
        org_id: int | None = None,
        actor_id: int | None = None,
    ) -> IntuneSyncRun | None:
        """Sync the active groups (of one org, or all); None if a sync is running.

        A Graph failure rolls back the device changes, so the previous
        snapshot stays in place; the run records what went wrong.
        """
        if not self._lock.acquire(blocking=False):
            return None
        try:
            with self._session_factory() as session:
                if is_sync_running(session, self._now()):
                    return None
                run = IntuneSyncRun(
                    trigger=trigger,
                    org_id=org_id,
                    actor_id=actor_id,
                    started_at=self._now(),
                )
                session.add(run)
                session.commit()
                run_id = run.id
                client = self._client_factory()
                counters = _Counters()
                try:
                    self._sync(session, client, org_id, counters)
                    outcome, error = SyncOutcome.SUCCEEDED, None
                except GraphError as exc:
                    session.rollback()
                    outcome, error = SyncOutcome.FAILED, str(exc)
                except Exception:
                    session.rollback()
                    logger.exception("Intune sync failed unexpectedly")
                    outcome = SyncOutcome.FAILED
                    error = "Unexpected error; see the server log."
                run = session.get(IntuneSyncRun, run_id)
                run.outcome = outcome
                run.error = error
                run.finished_at = self._now()
                run.devices = counters.devices
                run.changes = counters.changes
                run.requests = getattr(client, "requests", 0)
                run.waits = getattr(client, "waits", 0)
                session.commit()
                session.refresh(run)
                session.expunge(run)
                return run
        finally:
            self._lock.release()

    # Steps ---------------------------------------------------------------

    def _sync(
        self,
        session: Session,
        client: GraphClient,
        org_id: int | None,
        counters: _Counters,
    ) -> None:
        now = self._now()
        # Memberships of deactivated groups no longer count.
        inactive = select(IntuneGroup.id).where(IntuneGroup.active.is_(False))
        session.execute(
            delete(IntuneDeviceGroup).where(IntuneDeviceGroup.group_id.in_(inactive))
        )
        query = select(IntuneGroup).where(IntuneGroup.active.is_(True))
        if org_id is not None:
            query = query.where(IntuneGroup.org_id == org_id)
        groups = list(session.scalars(query))
        devices = {d.entra_object_id: d for d in session.scalars(select(IntuneDevice))}
        for group in groups:
            members = client.group_devices(group.object_id)
            member_ids = {
                self._upsert(session, devices, item, now, counters).id
                for item in members
            }
            self._replace_memberships(session, group, member_ids)
            group.device_count = len(member_ids)
            group.last_synced_at = now
        session.flush()
        self._mark_gone(session, now, counters)
        self._fetch_details(session, client, now)
        self._match(session, counters)
        counters.devices = (
            session.scalar(
                select(func.count())
                .select_from(IntuneDevice)
                .where(IntuneDevice.gone_since.is_(None))
            )
            or 0
        )
        session.commit()

    @staticmethod
    def _upsert(
        session: Session,
        devices: dict[str, IntuneDevice],
        item: EntraDevice,
        now: datetime,
        counters: _Counters,
    ) -> IntuneDevice:
        device = devices.get(item.object_id)
        if device is None:
            device = IntuneDevice(
                entra_object_id=item.object_id,
                entra_device_id=item.device_id,
                first_seen_at=now,
            )
            session.add(device)
            devices[item.object_id] = device
            counters.changes += 1
        elif device.gone_since is not None or device.is_compliant != item.is_compliant:
            counters.changes += 1
        if item.is_compliant is False:
            if device.is_compliant is not False or device.non_compliant_since is None:
                device.non_compliant_since = now
        else:
            device.non_compliant_since = None
        device.entra_device_id = item.device_id
        device.display_name = item.display_name[:256]
        device.account_enabled = item.account_enabled
        device.is_compliant = item.is_compliant
        device.is_managed = item.is_managed
        device.last_signin_at = item.last_signin_at
        device.operating_system = item.operating_system[:64]
        device.os_version = item.os_version[:64]
        device.manufacturer = item.manufacturer[:128]
        device.model = item.model[:128]
        device.last_seen_at = now
        device.gone_since = None
        session.flush()
        return device

    @staticmethod
    def _replace_memberships(
        session: Session, group: IntuneGroup, member_ids: set[int]
    ) -> None:
        current = set(
            session.scalars(
                select(IntuneDeviceGroup.device_id).where(
                    IntuneDeviceGroup.group_id == group.id
                )
            )
        )
        stale = current - member_ids
        if stale:
            session.execute(
                delete(IntuneDeviceGroup).where(
                    IntuneDeviceGroup.group_id == group.id,
                    IntuneDeviceGroup.device_id.in_(stale),
                )
            )
        for device_id in member_ids - current:
            session.add(IntuneDeviceGroup(device_id=device_id, group_id=group.id))

    @staticmethod
    def _mark_gone(session: Session, now: datetime, counters: _Counters) -> None:
        in_a_group = select(IntuneDeviceGroup.device_id)
        for device in session.scalars(
            select(IntuneDevice).where(
                IntuneDevice.gone_since.is_(None), IntuneDevice.id.not_in(in_a_group)
            )
        ):
            device.gone_since = now
            device.non_compliant_since = None
            counters.changes += 1

    @staticmethod
    def _fetch_details(session: Session, client: GraphClient, now: datetime) -> None:
        due = list(
            session.scalars(
                select(IntuneDevice).where(
                    IntuneDevice.gone_since.is_(None),
                    or_(
                        IntuneDevice.details_checked_at.is_(None),
                        IntuneDevice.details_checked_at < now - DETAILS_REFRESH,
                        (IntuneDevice.managed_device_id == "")
                        & (IntuneDevice.details_checked_at < now - DETAILS_RETRY),
                    ),
                )
            )
        )
        if not due:
            return
        found: dict[str, ManagedDevice] = client.managed_devices(
            [device.entra_device_id for device in due]
        )
        for device in due:
            record = found.get(device.entra_device_id)
            device.details_checked_at = now
            if record is None:
                continue
            device.managed_device_id = record.managed_device_id[:36]
            device.serial_number = record.serial_number[:128]
            device.compliance_state = record.compliance_state[:32]
            device.last_checkin_at = record.last_checkin_at
            device.primary_user = record.primary_user[:254]
            _store_details(device, record)

    def _match(self, session: Session, counters: _Counters) -> None:
        """Link each device to the asset whose tag is its serial number.

        Links made by hand are never touched.
        """
        by_serial: dict[str, list[Asset]] = {}
        for asset in session.scalars(select(Asset).order_by(Asset.id)):
            serial = normalize_serial(asset.asset_tag)
            if serial:
                by_serial.setdefault(serial, []).append(asset)
        links = list(session.scalars(select(AssetDeviceLink)))
        linked_assets = {link.asset_id for link in links}
        for link in links:
            if link.matched_by != MatchMethod.SERIAL.value:
                continue
            serial = normalize_serial(link.device.serial_number)
            match = _serial_match(by_serial.get(serial, []))
            if match is None or match.id != link.asset_id:
                _record_link(
                    session,
                    asset_id=link.asset_id,
                    actor_id=None,
                    before=_device_name(link.device),
                    after=None,
                )
                linked_assets.discard(link.asset_id)
                session.delete(link)
                counters.changes += 1
        session.flush()
        session.expire_all()
        for device in session.scalars(
            select(IntuneDevice).where(
                IntuneDevice.gone_since.is_(None), IntuneDevice.serial_number != ""
            )
        ):
            if device.link is not None or not device.auto_match:
                continue
            asset = _serial_match(
                by_serial.get(normalize_serial(device.serial_number), [])
            )
            if asset is None or asset.id in linked_assets:
                continue
            session.add(
                AssetDeviceLink(
                    asset_id=asset.id,
                    device_id=device.id,
                    matched_by=MatchMethod.SERIAL.value,
                )
            )
            linked_assets.add(asset.id)
            _record_link(
                session,
                asset_id=asset.id,
                actor_id=None,
                before=None,
                after=_device_name(device),
                method=MatchMethod.SERIAL,
            )
            counters.changes += 1
        session.flush()


def _store_details(device: IntuneDevice, record: ManagedDevice) -> None:
    """Copy the network, security, enrollment and user details of ``record``."""
    device.primary_user_id = record.primary_user_id[:36]
    device.primary_user_name = record.primary_user_name[:256]
    device.primary_user_email = record.primary_user_email[:254]
    device.wifi_mac = normalize_reported_mac(record.wifi_mac)
    device.ethernet_mac = normalize_reported_mac(record.ethernet_mac)
    device.imei = record.imei[:32]
    device.meid = record.meid[:32]
    device.phone_number = record.phone_number[:32]
    device.carrier = record.carrier[:64]
    device.storage_total_bytes = record.storage_total_bytes
    device.storage_free_bytes = record.storage_free_bytes
    device.is_encrypted = record.is_encrypted
    device.is_supervised = record.is_supervised
    device.jailbroken = record.jailbroken[:16]
    device.threat_state = record.threat_state[:32]
    device.cert_expires_at = record.cert_expires_at
    device.grace_period_ends_at = record.grace_period_ends_at
    device.enrolled_at = record.enrolled_at
    device.enrollment_type = record.enrollment_type[:64]
    device.ownership = record.ownership[:16]
    device.management_agent = record.management_agent[:64]
    device.category = record.category[:128]


def _serial_match(candidates: Sequence[Asset]) -> Asset | None:
    """The one asset a serial number points at, or None when it's ambiguous.

    Tags are unique, but matching ignores spaces and dashes, so ``AB-12`` and
    ``AB12`` would both claim serial ``AB12``; neither is linked then.
    """
    return candidates[0] if len(candidates) == 1 else None


# Run bookkeeping -------------------------------------------------------------


def is_sync_running(session: Session, now: datetime) -> bool:
    """Return True when a sync started within the lease and hasn't finished."""
    return (
        session.scalar(
            select(IntuneSyncRun.id).where(
                IntuneSyncRun.outcome == SyncOutcome.RUNNING,
                IntuneSyncRun.started_at > now - RUN_LEASE,
            )
        )
        is not None
    )


def recent_runs(session: Session, limit: int = 20) -> list[IntuneSyncRun]:
    """Return the latest sync runs, newest first."""
    query = select(IntuneSyncRun).order_by(IntuneSyncRun.id.desc()).limit(limit)
    return list(session.scalars(query))


def last_success(session: Session) -> IntuneSyncRun | None:
    """Return the latest run that finished successfully."""
    return session.scalar(
        select(IntuneSyncRun)
        .where(IntuneSyncRun.outcome == SyncOutcome.SUCCEEDED)
        .order_by(IntuneSyncRun.id.desc())
        .limit(1)
    )


def requests_since(session: Session, since: datetime) -> int:
    """Return the Graph requests made since ``since``: syncs and device lookups."""
    runs = session.scalar(
        select(func.coalesce(func.sum(IntuneSyncRun.requests), 0)).where(
            IntuneSyncRun.started_at >= since
        )
    )
    lookups = session.scalar(
        select(func.coalesce(func.sum(IntuneDeviceLookup.requests), 0)).where(
            IntuneDeviceLookup.started_at >= since
        )
    )
    return (runs or 0) + (lookups or 0)


def refresh_available_at(
    session: Session, *, org_id: int | None, cooldown: timedelta, now: datetime
) -> datetime | None:
    """Return when a manual refresh of ``org_id`` (or all) may run, or None if now.

    Any run that covered the same scope (the org, or everything) starts the
    cooldown, whatever triggered it.
    """
    query = select(func.max(IntuneSyncRun.started_at)).where(
        IntuneSyncRun.started_at > now - cooldown
    )
    if org_id is not None:
        query = query.where(
            or_(IntuneSyncRun.org_id.is_(None), IntuneSyncRun.org_id == org_id)
        )
    latest = session.scalar(query)
    return latest + cooldown if latest is not None else None


def due_for_schedule(session: Session, *, interval: timedelta, now: datetime) -> bool:
    """Return True when no full sync has started within ``interval``."""
    latest = session.scalar(
        select(func.max(IntuneSyncRun.started_at)).where(IntuneSyncRun.org_id.is_(None))
    )
    return latest is None or latest <= now - interval


def has_active_groups(session: Session, org_ids: Iterable[int] | None = None) -> bool:
    """Return True when at least one active group exists (in ``org_ids``)."""
    query = select(IntuneGroup.id).where(IntuneGroup.active.is_(True))
    if org_ids is not None:
        query = query.where(IntuneGroup.org_id.in_(list(org_ids)))
    return session.scalar(query.limit(1)) is not None


def scheduled_sync_if_due(
    sync: IntuneSync,
    session_factory: sessionmaker[Session],
    *,
    interval: timedelta,
    now: Callable[[], datetime] = utcnow,
) -> IntuneSyncRun | None:
    """Run a full scheduled sync when one is due and there are groups to sync."""
    with session_factory() as session:
        if not has_active_groups(session):
            return None
        if not due_for_schedule(session, interval=interval, now=now()):
            return None
    return sync.run(trigger=SyncTrigger.SCHEDULE)
