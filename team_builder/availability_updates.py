"""Merge repeatable practice-availability form responses into player and coach exports."""
from __future__ import annotations

import argparse
import csv
from collections import Counter
from datetime import datetime
from pathlib import Path

from .rosterbuddy_merge import OTTO_DAYS, read_raw_csv
from .pipeline import write_csv

UUID_FIELD = "UUID"
TIMESTAMP_FIELD = "Registration Date/Time"
TIMESTAMP_FORMAT = "%m/%d/%Y %H:%M:%S"
VALID_AVAILABILITY_VALUES = frozenset({
    "Available early only - 5:30 pm to 7:30 pm",
    "Available late only - 7:00 pm to 9:00 pm",
    "Available either slot",
    "Unavailable",
})


def parse_registration_datetime(value: str) -> datetime:
    try:
        return datetime.strptime(value.strip(), TIMESTAMP_FORMAT)
    except ValueError as error:
        raise ValueError(
            f"{TIMESTAMP_FIELD} must use {TIMESTAMP_FORMAT!r}"
        ) from error


def validate_availability_row(row: dict[str, str]) -> dict[str, str]:
    values = {day: row[day].strip() for day in OTTO_DAYS}
    invalid_days = [day for day, value in values.items() if value not in VALID_AVAILABILITY_VALUES]
    if invalid_days:
        raise ValueError(
            "Invalid availability for "
            + ", ".join(invalid_days)
            + "; each day must use an availability value from the form."
        )
    return values


def merge_latest_availability(
    players_path: Path,
    updates_path: Path,
    output_path: Path,
    report_path: Path,
    *,
    availability_fields: dict[str, str] | None = None,
    first_name_field: str = "Player First Name",
    last_name_field: str = "Player Last Name",
    report_name_field: str = "player_name",
    other_uuids: set[str] | None = None,
    entity_label: str = "player",
    allow_duplicate_uuids: bool = False,
) -> dict[str, int]:
    input_paths = {players_path.resolve(), updates_path.resolve()}
    if input_paths.intersection({output_path.resolve(), report_path.resolve()}):
        raise ValueError("Output and report files must differ from the source players and updates files.")
    if output_path.resolve() == report_path.resolve():
        raise ValueError("Output and report files must differ from each other.")

    availability_fields = availability_fields or {day: day for day in OTTO_DAYS}
    other_uuids = other_uuids or set()
    player_fields, players = read_raw_csv(players_path)
    update_fields, updates = read_raw_csv(updates_path)
    required_player_fields = {UUID_FIELD, *availability_fields.values()}
    required_update_fields = {UUID_FIELD, TIMESTAMP_FIELD, *OTTO_DAYS}
    missing_player_fields = required_player_fields - set(player_fields)
    missing_update_fields = required_update_fields - set(update_fields)
    if missing_player_fields:
        raise ValueError(
            f"Otto players export is missing columns: {', '.join(sorted(missing_player_fields))}"
        )
    if missing_update_fields:
        raise ValueError(
            f"Availability updates export is missing columns: {', '.join(sorted(missing_update_fields))}"
        )

    player_ids = Counter(player[UUID_FIELD].strip() for player in players)
    valid_updates: dict[str, list[tuple[int, datetime, dict[str, str]]]] = {}
    report: list[dict[str, str]] = []
    selected_updates: dict[str, dict[str, str]] = {}

    for index, update in enumerate(updates, start=2):
        uuid = update[UUID_FIELD].strip()
        timestamp = update[TIMESTAMP_FIELD].strip()
        if not uuid:
            status, detail = "INVALID_UUID", "Availability update has no UUID; it was ignored."
        elif uuid in other_uuids and uuid in player_ids:
            status, detail = "AMBIGUOUS_UUID", "UUID is present in both player and coach exports; it was ignored."
        elif uuid not in player_ids:
            if uuid in other_uuids:
                continue
            status, detail = "UNKNOWN_UUID", f"UUID is not present in the canonical {entity_label} file; it was ignored."
        elif player_ids[uuid] > 1 and not allow_duplicate_uuids:
            status, detail = (
                f"DUPLICATE_{entity_label.upper()}_UUID",
                f"Canonical {entity_label} file has this UUID more than once; it was ignored.",
            )
        else:
            try:
                parsed_timestamp = parse_registration_datetime(timestamp)
                availability = validate_availability_row(update)
            except ValueError as error:
                status, detail = "INVALID_UPDATE", f"{error}; it was ignored."
            else:
                valid_updates.setdefault(uuid, []).append((index, parsed_timestamp, availability))
                continue
        report.append({
            "status": status,
            "uuid": uuid,
            "registration_date_time": timestamp,
            "source_row": str(index),
            "player_name": "",
            "detail": detail,
        })

    for uuid, candidates in valid_updates.items():
        latest_timestamp = max(timestamp for _, timestamp, _ in candidates)
        latest = [candidate for candidate in candidates if candidate[1] == latest_timestamp]
        if len(latest) > 1:
            for index, timestamp, _ in latest:
                report.append({
                    "status": "TIMESTAMP_TIE",
                    "uuid": uuid,
                    "registration_date_time": timestamp.strftime(TIMESTAMP_FORMAT),
                    "source_row": str(index),
                    "player_name": "",
                    "detail": "Multiple valid updates share the latest timestamp; availability was retained.",
                })
            for index, timestamp, _ in candidates:
                if timestamp != latest_timestamp:
                    report.append({
                        "status": "SUPERSEDED",
                        "uuid": uuid,
                        "registration_date_time": timestamp.strftime(TIMESTAMP_FORMAT),
                        "source_row": str(index),
                        "player_name": "",
                        "detail": "A later update has an ambiguous timestamp; availability was retained.",
                    })
            continue

        selected_index, selected_timestamp, selected_availability = latest[0]
        selected_updates[uuid] = selected_availability
        for index, timestamp, _ in candidates:
            status = "UPDATED" if index == selected_index else "SUPERSEDED"
            if status == "UPDATED" and allow_duplicate_uuids and player_ids[uuid] > 1:
                detail = (
                    "Latest valid availability update was applied to all "
                    f"{player_ids[uuid]} canonical {entity_label} rows."
                )
            else:
                detail = (
                    "Latest valid availability update was applied."
                    if status == "UPDATED"
                    else "A later valid availability update was applied."
                )
            report.append({
                "status": status,
                "uuid": uuid,
                "registration_date_time": timestamp.strftime(TIMESTAMP_FORMAT),
                "source_row": str(index),
                "player_name": "",
                "detail": detail,
            })

    updated_rows: list[dict[str, str]] = []
    names_by_uuid: dict[str, str] = {}
    for player in players:
        uuid = player[UUID_FIELD].strip()
        row = dict(player)
        player_name = " ".join(
            (player.get(first_name_field, ""), player.get(last_name_field, ""))
        ).strip()
        names_by_uuid[uuid] = player_name
        if uuid in selected_updates:
            row.update({
                availability_fields[day]: selected_updates[uuid][day]
                for day in OTTO_DAYS
            })
        updated_rows.append(row)

    for row in report:
        row[report_name_field] = names_by_uuid.get(row["uuid"], "")

    report.sort(key=lambda row: int(row["source_row"]))
    output_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    write_csv(output_path, player_fields, updated_rows)
    write_csv(
        report_path,
        ["status", "uuid", "registration_date_time", "source_row", report_name_field, "detail"],
        report,
    )
    return dict(Counter(row["status"] for row in report))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Apply the latest valid practice-availability form response to player and coach exports by UUID."
    )
    parser.add_argument("--input-dir", type=Path, default=Path("../otto-data"))
    parser.add_argument("--downloads-dir", type=Path)
    parser.add_argument("--processed-dir", type=Path)
    parser.add_argument("--players-file", type=Path)
    parser.add_argument("--coaches-file", type=Path)
    parser.add_argument("--updates-file", type=Path)
    parser.add_argument("--players-output-file", "--output-file", dest="players_output_file", type=Path)
    parser.add_argument("--coaches-output-file", type=Path)
    parser.add_argument("--players-report-file", "--report-file", dest="players_report_file", type=Path)
    parser.add_argument("--coaches-report-file", type=Path)
    args = parser.parse_args(argv)
    downloads_dir = args.downloads_dir or args.input_dir / "downloads"
    processed_dir = args.processed_dir or args.input_dir / "processed"
    players_file = args.players_file or downloads_dir / "players.csv"
    coaches_file = args.coaches_file or downloads_dir / "coaches.csv"
    updates_file = args.updates_file or downloads_dir / "availability-updates.csv"
    players_output_file = args.players_output_file or processed_dir / "updated-players.csv"
    coaches_output_file = args.coaches_output_file or processed_dir / "updated-coaches.csv"
    players_report_file = args.players_report_file or processed_dir / "player-availability-report.csv"
    coaches_report_file = args.coaches_report_file or processed_dir / "coach-availability-report.csv"
    try:
        sources = {players_file.resolve(), coaches_file.resolve(), updates_file.resolve()}
        outputs = {
            players_output_file.resolve(),
            coaches_output_file.resolve(),
            players_report_file.resolve(),
            coaches_report_file.resolve(),
        }
        if len(outputs) != 4 or sources.intersection(outputs):
            raise ValueError("All source, output, and report files must be distinct.")
        player_uuids = {
            row[UUID_FIELD].strip()
            for row in read_raw_csv(players_file)[1]
            if row.get(UUID_FIELD, "").strip()
        }
        coach_uuids = {
            row[UUID_FIELD].strip()
            for row in read_raw_csv(coaches_file)[1]
            if row.get(UUID_FIELD, "").strip()
        }
        player_summary = merge_latest_availability(
            players_file,
            updates_file,
            players_output_file,
            players_report_file,
            other_uuids=coach_uuids,
        )
        coach_summary = merge_latest_availability(
            coaches_file,
            updates_file,
            coaches_output_file,
            coaches_report_file,
            availability_fields={day: f"{day}_1" for day in OTTO_DAYS},
            first_name_field="Volunteer First Name",
            last_name_field="Volunteer Last Name",
            report_name_field="coach_name",
            other_uuids=player_uuids,
            entity_label="coach",
            allow_duplicate_uuids=True,
        )
    except (OSError, ValueError, csv.Error) as error:
        parser.error(str(error))
    print("Player availability merge: " + (", ".join(f"{status}={count}" for status, count in sorted(player_summary.items())) or "no updates"))
    print("Coach availability merge: " + (", ".join(f"{status}={count}" for status, count in sorted(coach_summary.items())) or "no updates"))
    return 0
