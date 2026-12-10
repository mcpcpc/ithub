"""Bulk asset import and export as CSV (managers and administrators).

The file has one row per asset. Core columns use readable references (org
code, location name, owner username) instead of ids, and each active metadata
field has a column named after its key. An export can be edited and imported
again: rows whose tag exists update that asset, other rows create one.

Import is all-or-nothing: every row is validated with the same rules as the
asset form, and nothing is saved unless the whole file is valid.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from ithub.db.models import Asset, Location, Org, User
from ithub.domain.accounts import normalize_username
from ithub.domain.assets import AssetStatus, normalize_asset_tag
from ithub.domain.intune import ExemptReason
from ithub.domain.policies import location_fits_org
from ithub.domain.roles import Permission, Principal
from ithub.services.assets import (
    CUSTOM_FIELD_PREFIX,
    AssetFilters,
    AssetInput,
    AssetService,
    validate_intune_management,
)
from ithub.services.common import ConflictError, ValidationError, require
from ithub.services.metadata_fields import MetadataFieldService

CORE_COLUMNS = ("asset_tag", "name", "status", "org", "location", "owner", "version")
INTUNE_COLUMNS = ("intune", "intune_reason")
INTUNE_EXPECTED = "expected"
INTUNE_NOT_MANAGED = "not_managed"
_INTUNE_VALUES = {
    "expected": True,
    "managed": True,
    "not_managed": False,
    "not managed": False,
}
_REASONS = {
    **{reason.value: reason.value for reason in ExemptReason},
    **{reason.label.casefold(): reason.value for reason in ExemptReason},
}
FILE_ERROR_LINE = 0
_LOAD_CHUNK = 500
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_ERROR_COLUMNS = {
    "org_id": "org",
    "location_id": "location",
    "owner_id": "owner",
    "intune_exempt_reason": "intune_reason",
    "intune_exempt_note": "intune",
}
_STATUSES = {
    **{status.value: status.value for status in AssetStatus},
    **{status.label.casefold(): status.value for status in AssetStatus},
}


@dataclass(frozen=True)
class ImportProblem:
    """One reason a file cannot be imported.

    ``line`` is the file line the row ends on (``FILE_ERROR_LINE`` for a
    problem with the whole file); ``column`` is empty when no single column
    is at fault.
    """

    line: int
    column: str
    message: str


@dataclass
class ImportResult:
    """What an import did, or would do when ``applied`` is False."""

    created: int = 0
    updated: int = 0
    unchanged: int = 0
    problems: list[ImportProblem] = field(default_factory=list)
    applied: bool = False

    @property
    def ok(self) -> bool:
        """Return True when the file had no problems."""
        return not self.problems


def to_cell(value: Any) -> str | int | float:
    """Return a CSV cell for ``value`` that spreadsheets will not run as a formula.

    Text starting with ``= + - @``, a tab or a carriage return gets a leading
    apostrophe, which ``from_cell`` removes again on import. Numbers are
    written as they are.
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, int | float):
        return value
    text = str(value)
    return f"'{text}" if text.startswith(_FORMULA_PREFIXES) else text


def from_cell(text: str) -> str:
    """Undo ``to_cell``'s formula guard on an imported cell."""
    if text.startswith("'") and text[1:].startswith(_FORMULA_PREFIXES):
        return text[1:]
    return text


def _form_value(value: Any) -> str:
    """Return a stored custom value as the text the validators accept back."""
    if isinstance(value, bool):
        return "yes" if value else "no"
    return "" if value is None else str(value)


def _decode(content: bytes) -> str | None:
    """Decode UTF-8 (with or without a byte order mark); None if not UTF-8."""
    try:
        return content.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None


def _delimiter(text: str) -> str:
    """Use semicolons when the header has them and no commas (some Excel locales)."""
    header = text.split("\n", 1)[0]
    return ";" if ";" in header and "," not in header else ","


class AssetCsvService:
    """Export visible assets to CSV and import a CSV of new or changed assets."""

    def __init__(self, session: Session, principal: Principal) -> None:
        self._session = session
        self._principal = principal
        self._assets = AssetService(session, principal)
        self._fields = MetadataFieldService(session, principal)

    # Export ---------------------------------------------------------------

    def export(self, filters: AssetFilters) -> str:
        """Return every visible asset matching ``filters`` as CSV text."""
        require(self._principal, Permission.ASSET_EXPORT)
        keys = [f.key for f in self._fields.list()]
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow([*CORE_COLUMNS, *INTUNE_COLUMNS, *keys])
        for asset in self._assets.matching(filters):
            custom = asset.custom_fields or {}
            core = (
                asset.asset_tag,
                asset.name,
                asset.status,
                asset.org.code,
                asset.location.name,
                asset.owner.username if asset.owner else "",
                asset.version,
                INTUNE_EXPECTED if asset.intune_managed else INTUNE_NOT_MANAGED,
                asset.intune_exempt_reason,
            )
            writer.writerow(
                [to_cell(v) for v in (*core, *(custom.get(k) for k in keys))]
            )
        return out.getvalue()

    # Import ---------------------------------------------------------------

    def import_csv(self, content: bytes, *, dry_run: bool = False) -> ImportResult:
        """Create or update one asset per row, all or nothing.

        With ``dry_run`` every row is checked and counted, then rolled back.
        """
        require(self._principal, Permission.ASSET_WRITE)
        result = ImportResult()
        text = _decode(content)
        if text is None:
            return self._fail(result, "Save the file as CSV UTF-8 and try again.")
        rows = csv.reader(io.StringIO(text, newline=""), delimiter=_delimiter(text))
        try:
            header = next(rows, None)
            columns = self._parse_header(header or [], result)
            if columns is None:
                return result
            assets = AssetService(
                self._session,
                self._principal,
                definitions=self._fields.active_definitions(),
            )
            importer = _RowImporter(self._session, assets, columns, result)
            # Nothing is written while rows are checked, so the database stays
            # free for other users until the single write at the end.
            with self._session.no_autoflush:
                importer.run(rows)
            if result.ok and not dry_run:
                importer.write()
                self._session.commit()
                result.applied = True
            else:
                self._session.rollback()
        except csv.Error:
            self._session.rollback()
            return self._fail(result, "The file is not valid CSV.", reset=True)
        except (IntegrityError, StaleDataError):
            self._session.rollback()
            return self._fail(
                result,
                "Someone changed assets while the file was importing. "
                "Nothing was imported; try again.",
                reset=True,
            )
        return result

    def _parse_header(
        self, header: list[str], result: ImportResult
    ) -> list[str] | None:
        """Return the normalized column names, or None after recording problems."""
        if not any(cell.strip() for cell in header):
            self._fail(
                result, "The file is empty. The first row must name the columns."
            )
            return None
        fields = {f.key: f.active for f in self._fields.list(include_inactive=True)}
        columns = [cell.strip().casefold() for cell in header]
        seen: set[str] = set()
        for column in columns:
            if column in seen:
                message = "This column appears more than once."
            elif not column:
                message = "A column has no name."
            elif column in CORE_COLUMNS or column in INTUNE_COLUMNS:
                message = ""
            elif fields.get(column):
                message = ""
            elif column in fields:
                message = "This metadata field is retired. Remove the column."
            else:
                message = "There is no column or metadata field with this name."
            seen.add(column)
            if message:
                result.problems.append(ImportProblem(1, column, message))
        if "asset_tag" not in seen:
            self._fail(result, "Add an asset_tag column.")
        return None if result.problems else columns

    @staticmethod
    def _fail(
        result: ImportResult, message: str, *, reset: bool = False
    ) -> ImportResult:
        """Record a problem with the whole file; ``reset`` discards the counts."""
        if reset:
            result.created = result.updated = result.unchanged = 0
        result.problems.append(ImportProblem(FILE_ERROR_LINE, "", message))
        return result


class _RowImporter:
    """Resolves and stages the rows of one import inside the caller's transaction."""

    def __init__(
        self,
        session: Session,
        assets: AssetService,
        columns: list[str],
        result: ImportResult,
    ) -> None:
        self._session = session
        self._assets = assets
        self._columns = columns
        self._result = result
        self._present = set(columns)
        self._custom_keys = [
            c for c in columns if c not in CORE_COLUMNS and c not in INTUNE_COLUMNS
        ]
        self._orgs = self._session.scalars(select(Org)).all()
        self._locations = self._session.scalars(select(Location)).all()
        self._users = {u.username: u for u in self._session.scalars(select(User))}
        self._tags = dict(
            self._session.execute(select(Asset.asset_tag, Asset.id)).all()
        )
        self._lines: dict[str, int] = {}
        self._loaded: list[Asset] = []
        self._created: list[Asset] = []

    def run(self, reader: Iterator[list[str]]) -> None:
        """Stage every row of a ``csv.reader``, recording each row's problems."""
        rows: list[tuple[int, dict[str, str]]] = []
        for cells in reader:
            line = getattr(reader, "line_num", FILE_ERROR_LINE)
            if not any(cell.strip() for cell in cells):
                continue
            if len(cells) != len(self._columns):
                self._problem(
                    line,
                    "",
                    "This row has a different number of cells than the header.",
                )
                continue
            values = {
                c: from_cell(v) for c, v in zip(self._columns, cells, strict=True)
            }
            rows.append((line, values))
        self._load_assets(
            normalize_asset_tag(values["asset_tag"]) for _, values in rows
        )
        for line, values in rows:
            self._stage(line, values)
        self._result.problems.sort(key=lambda problem: problem.line)

    def write(self) -> None:
        """Write the staged changes in one flush and record the new assets' events."""
        self._session.flush()
        for asset in self._created:
            self._assets.record_created(asset)

    def _load_assets(self, tags: Iterable[str]) -> None:
        """Load the file's existing assets in a few queries instead of one per row."""
        ids = sorted({self._tags[tag] for tag in tags if tag in self._tags})
        for start in range(0, len(ids), _LOAD_CHUNK):
            query = select(Asset).where(Asset.id.in_(ids[start : start + _LOAD_CHUNK]))
            # Keep references: the session's identity map holds rows weakly.
            self._loaded.extend(self._session.scalars(query).unique())

    # Rows -------------------------------------------------------------------

    def _stage(self, line: int, values: Mapping[str, str]) -> None:
        """Resolve one row's references, then create or update its asset."""
        tag = normalize_asset_tag(values["asset_tag"])
        if not tag:
            self._problem(line, "asset_tag", "Asset tag is required.")
            return
        if tag in self._lines:
            self._problem(
                line,
                "asset_tag",
                f"This tag is already on line {self._lines[tag]} of the file.",
            )
            return
        self._lines[tag] = line
        asset_id = self._tags.get(tag)
        current = self._assets.get(asset_id) if asset_id is not None else None
        errors: dict[str, str] = {}
        data = self._input(values, tag, current, errors)
        intune = self._intune(values, current, errors)
        version = self._version(values, errors) if current is not None else None
        if errors:
            form_errors = self._form_errors(data, current)
            if "org" in errors:  # the location couldn't be matched without it
                form_errors.pop("location", None)
            self._problems(line, {**form_errors, **errors})
            return
        try:
            if current is None:
                asset = self._assets.prepare_create(data)
                if intune is not None:
                    asset.intune_managed = intune["intune_managed"]
                    asset.intune_exempt_reason = intune["intune_exempt_reason"]
                    asset.intune_exempt_note = intune["intune_exempt_note"]
                self._created.append(asset)
                self._result.created += 1
                return
            _, changed = self._assets.stage_update(
                current.id, data, expected_version=version
            )
            if intune is not None:
                _, flag_changed = self._assets.stage_intune_management(
                    current.id,
                    managed=intune["intune_managed"],
                    reason=intune["intune_exempt_reason"],
                    note=intune["intune_exempt_note"],
                    expected_version=None,
                )
                changed = changed or flag_changed
        except ValidationError as exc:
            self._problems(line, exc.errors)
            return
        except ConflictError:
            self._problem(
                line,
                "version",
                f"This asset changed after it was exported (now version "
                f"{current.version}). Export it again and redo the edit.",
            )
            return
        if changed:
            self._result.updated += 1
        else:
            self._result.unchanged += 1

    def _input(
        self,
        values: Mapping[str, str],
        tag: str,
        current: Asset | None,
        errors: dict[str, str],
    ) -> AssetInput:
        """Build the asset input: the row's columns over the current values."""
        name = current.name if current else ""
        status = current.status if current else ""
        org_id = current.org_id if current else None
        location_id = current.location_id if current else None
        owner_id = current.owner_id if current else None
        custom = {
            key: _form_value(value)
            for key, value in ((current.custom_fields or {}) if current else {}).items()
        }
        if "name" in self._present:
            name = values["name"]
        if "status" in self._present:
            status = self._status(values["status"], errors)
        if "org" in self._present:
            org_id = self._org(values["org"], errors)
        if "location" in self._present and "org" not in errors:
            location_id = self._location(values["location"], org_id, errors)
        elif "location" in self._present:
            location_id = None  # can't be matched without the org
        if "owner" in self._present:
            owner_id = self._owner(values["owner"], errors)
        for key in self._custom_keys:
            custom[key] = values[key]
        return AssetInput(
            asset_tag=tag,
            name=name,
            status=status,
            org_id=org_id,
            location_id=location_id,
            owner_id=owner_id,
            custom_fields=custom,
            # Columns left out of the file keep their values; for a yes/no
            # field with none, that means staying unset rather than "no".
            partial_custom_fields=current is not None,
        )

    def _intune(
        self,
        values: Mapping[str, str],
        current: Asset | None,
        errors: dict[str, str],
    ) -> dict[str, Any] | None:
        """Return the row's Intune flag, or None to keep it (or the default)."""
        if "intune" not in self._present:
            return None
        text = values["intune"].strip().casefold()
        if not text:
            return None
        if text not in _INTUNE_VALUES:
            errors["intune"] = f"Use {INTUNE_EXPECTED} or {INTUNE_NOT_MANAGED}."
            return None
        managed = _INTUNE_VALUES[text]
        reason_text = values.get("intune_reason", "").strip().casefold()
        reason = _REASONS.get(reason_text, reason_text)
        if not managed and not reason and current is not None:
            reason = current.intune_exempt_reason
        note = current.intune_exempt_note if current is not None else ""
        try:
            return validate_intune_management(managed, reason, note)
        except ValidationError as exc:
            if "intune_exempt_reason" in exc.errors:
                choices = ", ".join(r.value for r in ExemptReason)
                errors["intune_reason"] = (
                    f"Not managed needs a reason. Use one of: {choices}."
                )
            return None

    # References -------------------------------------------------------------

    @staticmethod
    def _status(text: str, errors: dict[str, str]) -> str:
        key = text.strip().casefold()
        if key not in _STATUSES:
            choices = ", ".join(s.value for s in AssetStatus)
            errors["status"] = f"Use one of: {choices}."
            return ""
        return _STATUSES[key]

    def _org(self, text: str, errors: dict[str, str]) -> int | None:
        """Match an org by code, then by name, ignoring case."""
        key = text.strip().casefold()
        if not key:
            return None
        for attribute in ("code", "name"):
            for org in self._orgs:
                if getattr(org, attribute).casefold() == key:
                    return org.id
        errors["org"] = "No org has this code or name."
        return None

    def _location(
        self, text: str, org_id: int | None, errors: dict[str, str]
    ) -> int | None:
        """Match a location by name among those the asset's org may use."""
        key = text.strip().casefold()
        if not key:
            return None
        matches = [
            loc
            for loc in self._locations
            if loc.name.casefold() == key
            and (org_id is None or location_fits_org(loc.org_id, org_id))
        ]
        if len(matches) == 1:
            return matches[0].id
        errors["location"] = (
            "No location with this name is available to this org."
            if not matches
            else "Several locations have this name. Set the org column too."
        )
        return None

    def _owner(self, text: str, errors: dict[str, str]) -> int | None:
        username = normalize_username(text)
        if not username:
            return None
        user = self._users.get(username)
        if user is None:
            errors["owner"] = "No user has this username."
            return None
        return user.id

    @staticmethod
    def _version(values: Mapping[str, str], errors: dict[str, str]) -> int | None:
        """Return the exported version to check, or None when there is none."""
        text = values.get("version", "").strip()
        if not text:
            return None
        if not text.isascii() or not text.isdigit() or len(text) > 9:
            errors["version"] = "Leave version as exported, or empty it."
            return None
        return int(text)

    # Problems ---------------------------------------------------------------

    def _form_errors(self, data: AssetInput, current: Asset | None) -> dict[str, str]:
        """Return the asset form's errors for ``data``, keyed by CSV column.

        Used when a row already has problems, so the row reports them all at once.
        """
        try:
            self._assets.validate(data, current=current)
        except ValidationError as exc:
            return {_column(key): message for key, message in exc.errors.items()}
        return {}

    def _problem(self, line: int, column: str, message: str) -> None:
        self._result.problems.append(ImportProblem(line, column, message))

    def _problems(self, line: int, errors: Mapping[str, str]) -> None:
        for key, message in errors.items():
            self._problem(line, _column(key), message)


def _column(key: str) -> str:
    """Return the CSV column for an asset form error key."""
    if key.startswith(CUSTOM_FIELD_PREFIX):
        return key[len(CUSTOM_FIELD_PREFIX) :]
    return _ERROR_COLUMNS.get(key, key)
