"""SQLAlchemy ORM models. Schema changes require an Alembic migration."""

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    ForeignKey,
    Index,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    true,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from ithub.timeutil import utcnow

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    """Declarative base with a naming convention so migrations are deterministic."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)
    type_annotation_map = {dict[str, Any]: JSON, list[str]: JSON}


class Org(Base):
    """An organizational unit that assets and users are assigned to."""

    __tablename__ = "orgs"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120), unique=True)
    code: Mapped[str] = mapped_column(String(20), unique=True)
    active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class Location(Base):
    """A pre-configured installation location maintained by IT staff.

    A location with an ``org_id`` belongs to that org; one without is shared by
    every org.
    """

    __tablename__ = "locations"

    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int | None] = mapped_column(ForeignKey("orgs.id"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    site: Mapped[str] = mapped_column(String(120), default="")
    building: Mapped[str] = mapped_column(String(120), default="")
    room: Mapped[str] = mapped_column(String(60), default="")
    active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    org: Mapped[Org | None] = relationship(lazy="joined")

    __table_args__ = (
        UniqueConstraint("org_id", "name", name="uq_locations_org_id_name"),
    )


class User(Base):
    """A local user account. ``display_name`` and ``email`` are PII: never log them."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    display_name: Mapped[str] = mapped_column(String(120))
    email: Mapped[str] = mapped_column(String(254), default="")
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(16))
    org_id: Mapped[int | None] = mapped_column(ForeignKey("orgs.id"), index=True)
    active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    org: Mapped[Org | None] = relationship(lazy="joined")


class UserSession(Base):
    """A server-side sign-in session; only the cookie token's hash is stored."""

    __tablename__ = "user_sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    revoked_at: Mapped[datetime | None]


class MetadataField(Base):
    """An admin-defined custom field; ``key`` and ``field_type`` are immutable."""

    __tablename__ = "metadata_fields"

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(64), unique=True)
    label: Mapped[str] = mapped_column(String(120))
    field_type: Mapped[str] = mapped_column(String(16))
    required: Mapped[bool] = mapped_column(default=False)
    choices: Mapped[list[str]] = mapped_column(default=list)
    sort_order: Mapped[int] = mapped_column(default=0)
    active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class Asset(Base):
    """A tracked IT asset. ``version`` provides optimistic locking."""

    __tablename__ = "assets"

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_tag: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(200), default="")
    status: Mapped[str] = mapped_column(String(16), index=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("orgs.id"), index=True)
    location_id: Mapped[int] = mapped_column(ForeignKey("locations.id"), index=True)
    owner_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), index=True)
    custom_fields: Mapped[dict[str, Any]] = mapped_column(default=dict)
    # False when IT decided this asset is never enrolled in Intune (engineering
    # or test equipment, offline machines); it then isn't reported as missing.
    intune_managed: Mapped[bool] = mapped_column(default=True, server_default=true())
    intune_exempt_reason: Mapped[str] = mapped_column(
        String(32), default="", server_default=""
    )
    intune_exempt_note: Mapped[str] = mapped_column(
        String(200), default="", server_default=""
    )
    version: Mapped[int] = mapped_column(default=1)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)

    org: Mapped[Org] = relationship(lazy="joined")
    location: Mapped[Location] = relationship(lazy="joined")
    owner: Mapped[User | None] = relationship(lazy="joined")

    __mapper_args__ = {"version_id_col": version}


class IntuneGroup(Base):
    """An Entra ID device group whose members are compared with an org's assets."""

    __tablename__ = "intune_groups"

    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("orgs.id"), index=True)
    object_id: Mapped[str] = mapped_column(String(36), unique=True)
    label: Mapped[str] = mapped_column(String(120))
    display_name: Mapped[str] = mapped_column(String(256), default="")
    active: Mapped[bool] = mapped_column(default=True)
    device_count: Mapped[int | None]
    last_synced_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    org: Mapped[Org] = relationship(lazy="joined")


class IntuneDevice(Base):
    """A snapshot of one Entra ID device seen in an Intune group.

    ``primary_user`` (a user principal name), the other ``primary_user_*``
    columns, ``phone_number`` and the users in ``hardware`` are personal data:
    show them, never log them.
    """

    __tablename__ = "intune_devices"

    id: Mapped[int] = mapped_column(primary_key=True)
    entra_object_id: Mapped[str] = mapped_column(String(36), unique=True)
    entra_device_id: Mapped[str] = mapped_column(String(36), index=True)
    managed_device_id: Mapped[str] = mapped_column(String(36), default="")
    display_name: Mapped[str] = mapped_column(String(256), default="")
    serial_number: Mapped[str] = mapped_column(String(128), default="", index=True)
    manufacturer: Mapped[str] = mapped_column(String(128), default="")
    model: Mapped[str] = mapped_column(String(128), default="")
    operating_system: Mapped[str] = mapped_column(String(64), default="")
    os_version: Mapped[str] = mapped_column(String(64), default="")
    account_enabled: Mapped[bool] = mapped_column(default=True)
    is_compliant: Mapped[bool | None]
    is_managed: Mapped[bool | None]
    compliance_state: Mapped[str] = mapped_column(String(32), default="")
    primary_user: Mapped[str] = mapped_column(String(254), default="")
    last_signin_at: Mapped[datetime | None]
    last_checkin_at: Mapped[datetime | None]
    non_compliant_since: Mapped[datetime | None]
    details_checked_at: Mapped[datetime | None]
    first_seen_at: Mapped[datetime] = mapped_column(default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(default=utcnow)
    gone_since: Mapped[datetime | None]
    # False after someone unlinked the device by hand: serial matching then
    # leaves it alone until it is linked again.
    auto_match: Mapped[bool] = mapped_column(default=True)

    # Read with the serial number by the sync (Graph v1.0, refreshed weekly).
    primary_user_id: Mapped[str] = mapped_column(
        String(36), default="", server_default=""
    )
    primary_user_name: Mapped[str] = mapped_column(
        String(256), default="", server_default=""
    )
    primary_user_email: Mapped[str] = mapped_column(
        String(254), default="", server_default=""
    )
    wifi_mac: Mapped[str] = mapped_column(String(17), default="", server_default="")
    ethernet_mac: Mapped[str] = mapped_column(String(17), default="", server_default="")
    imei: Mapped[str] = mapped_column(String(32), default="", server_default="")
    meid: Mapped[str] = mapped_column(String(32), default="", server_default="")
    phone_number: Mapped[str] = mapped_column(String(32), default="", server_default="")
    carrier: Mapped[str] = mapped_column(String(64), default="", server_default="")
    storage_total_bytes: Mapped[int | None] = mapped_column(BigInteger)
    storage_free_bytes: Mapped[int | None] = mapped_column(BigInteger)
    is_encrypted: Mapped[bool | None]
    is_supervised: Mapped[bool | None]
    jailbroken: Mapped[str] = mapped_column(String(16), default="", server_default="")
    threat_state: Mapped[str] = mapped_column(String(32), default="", server_default="")
    cert_expires_at: Mapped[datetime | None]
    grace_period_ends_at: Mapped[datetime | None]
    enrolled_at: Mapped[datetime | None]
    enrollment_type: Mapped[str] = mapped_column(
        String(64), default="", server_default=""
    )
    ownership: Mapped[str] = mapped_column(String(16), default="", server_default="")
    management_agent: Mapped[str] = mapped_column(
        String(64), default="", server_default=""
    )
    category: Mapped[str] = mapped_column(String(128), default="", server_default="")
    # Graph beta details, read when someone opens the device's page (see
    # services/intune.py: DeviceHardwareService); None until then.
    hardware: Mapped[dict[str, Any] | None]
    hardware_checked_at: Mapped[datetime | None]

    memberships: Mapped[list["IntuneDeviceGroup"]] = relationship(
        back_populates="device", cascade="all, delete-orphan", lazy="selectin"
    )
    link: Mapped["AssetDeviceLink | None"] = relationship(
        back_populates="device", lazy="selectin"
    )


class IntuneDeviceGroup(Base):
    """Membership of a device in an Intune group, as of the last sync."""

    __tablename__ = "intune_device_groups"

    device_id: Mapped[int] = mapped_column(
        ForeignKey("intune_devices.id"), primary_key=True
    )
    group_id: Mapped[int] = mapped_column(
        ForeignKey("intune_groups.id"), primary_key=True, index=True
    )

    device: Mapped[IntuneDevice] = relationship(back_populates="memberships")
    group: Mapped[IntuneGroup] = relationship(lazy="joined")


class AssetDeviceLink(Base):
    """Which Intune device an asset is; one device per asset and vice versa."""

    __tablename__ = "asset_device_links"

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("assets.id"), unique=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("intune_devices.id"), unique=True)
    matched_by: Mapped[str] = mapped_column(String(16))
    linked_at: Mapped[datetime] = mapped_column(default=utcnow)
    linked_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))

    asset: Mapped[Asset] = relationship(lazy="joined")
    device: Mapped[IntuneDevice] = relationship(back_populates="link")


class IntuneDeviceLookup(Base):
    """One on-demand read of a device's Graph beta details, for the request budget."""

    __tablename__ = "intune_device_lookups"

    id: Mapped[int] = mapped_column(primary_key=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("intune_devices.id"))
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    started_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)
    requests: Mapped[int] = mapped_column(default=0)
    error: Mapped[str | None] = mapped_column(Text)


class IntuneSyncRun(Base):
    """One sync with Microsoft Graph: what triggered it, what it cost, how it went."""

    __tablename__ = "intune_sync_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    trigger: Mapped[str] = mapped_column(String(16))
    org_id: Mapped[int | None] = mapped_column(ForeignKey("orgs.id"))
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    started_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)
    finished_at: Mapped[datetime | None]
    outcome: Mapped[str] = mapped_column(String(16), default="running")
    devices: Mapped[int] = mapped_column(default=0)
    changes: Mapped[int] = mapped_column(default=0)
    requests: Mapped[int] = mapped_column(default=0)
    waits: Mapped[int] = mapped_column(default=0)
    error: Mapped[str | None] = mapped_column(Text)

    org: Mapped[Org | None] = relationship(lazy="joined")
    actor: Mapped[User | None] = relationship(lazy="joined")


class AssetRequest(Base):
    """A ticket asking IT to provide, repair, move or take back an asset."""

    __tablename__ = "asset_requests"

    id: Mapped[int] = mapped_column(primary_key=True)
    request_type: Mapped[str] = mapped_column(String(16))
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(16), index=True)
    requester_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    assignee_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), index=True)
    asset_id: Mapped[int | None] = mapped_column(ForeignKey("assets.id"), index=True)
    target_org_id: Mapped[int | None] = mapped_column(ForeignKey("orgs.id"))
    target_location_id: Mapped[int | None] = mapped_column(ForeignKey("locations.id"))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
    resolved_at: Mapped[datetime | None]

    requester: Mapped[User] = relationship(foreign_keys=[requester_id], lazy="joined")
    assignee: Mapped[User | None] = relationship(
        foreign_keys=[assignee_id], lazy="joined"
    )
    asset: Mapped[Asset | None] = relationship(lazy="joined")
    target_org: Mapped[Org | None] = relationship(lazy="joined")
    target_location: Mapped[Location | None] = relationship(lazy="joined")


class RequestComment(Base):
    """A comment on an asset request."""

    __tablename__ = "request_comments"

    id: Mapped[int] = mapped_column(primary_key=True)
    request_id: Mapped[int] = mapped_column(ForeignKey("asset_requests.id"), index=True)
    author_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    author: Mapped[User] = relationship(lazy="joined")


class OutboxEvent(Base):
    """A domain event written in the same transaction as the change that raised it."""

    __tablename__ = "outbox_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[str] = mapped_column(String(32), unique=True)
    event_type: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict[str, Any]]
    actor_id: Mapped[int | None]
    occurred_at: Mapped[datetime]
    delivered_at: Mapped[datetime | None] = mapped_column(index=True)
    attempts: Mapped[int] = mapped_column(default=0)
    last_error: Mapped[str | None] = mapped_column(Text)


class AuditLogEntry(Base):
    """An immutable record of a delivered domain event (the audit projection)."""

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[str] = mapped_column(String(32), unique=True)
    occurred_at: Mapped[datetime] = mapped_column(index=True)
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    event_type: Mapped[str] = mapped_column(String(64))
    entity_type: Mapped[str] = mapped_column(String(32))
    entity_id: Mapped[int]
    changes: Mapped[dict[str, Any]] = mapped_column(default=dict)

    actor: Mapped[User | None] = relationship(lazy="joined")

    __table_args__ = (Index("ix_audit_log_entity", "entity_type", "entity_id"),)
