import csv
import logging
from datetime import timedelta, timezone

import pytest

import utils
from utils import (apply_corrections, check_primary_keys, is_valid_email, parse_timestamp,
                   read_raw_csv, write_csv)


# --- parse_timestamp -------------------------------------------------------

def test_timestamp_already_utc_is_kept_without_warning():
    assert parse_timestamp("2023-01-15T10:30:00Z") == ("2023-01-15T10:30:00Z", None)


def test_timestamp_without_timezone_is_assumed_utc():
    result, warning = parse_timestamp("2023-02-20 14:15:00")
    assert result == "2023-02-20T14:15:00Z"
    assert "assumed UTC" in warning


def test_timestamp_with_t_but_without_timezone_is_assumed_utc():
    result, warning = parse_timestamp("2023-02-20T14:15:00")
    assert result == "2023-02-20T14:15:00Z"
    assert "assumed UTC" in warning


def test_date_only_gets_midnight():
    result, warning = parse_timestamp("2023-03-05")
    assert result == "2023-03-05T00:00:00Z"
    assert "00:00:00" in warning


def test_changing_source_timezone_only_affects_values_without_timezone(monkeypatch):
    # Pretend the source system runs on UTC+1.
    monkeypatch.setattr(utils, "SOURCE_TIMEZONE", timezone(timedelta(hours=1)))

    # Values ending in "Z" are already UTC and must not change ...
    assert parse_timestamp("2023-01-15T10:30:00Z")[0] == "2023-01-15T10:30:00Z"
    # ... values without a timezone are converted from UTC+1 to UTC.
    result, warning = parse_timestamp("2023-02-20 14:15:00")
    assert result == "2023-02-20T13:15:00Z"
    assert "UTC+01:00" in warning


@pytest.mark.parametrize("value", ["", "not a date", "2023-13-01", "05.03.2023"])
def test_unparseable_timestamp_becomes_empty(value):
    result, warning = parse_timestamp(value)
    assert result == ""
    assert "could not be parsed" in warning


# --- is_valid_email --------------------------------------------------------

@pytest.mark.parametrize("value", ["jane.doe@example.com", "john.smith@domain.com", "a@b.co"])
def test_valid_emails(value):
    assert is_valid_email(value)


@pytest.mark.parametrize("value", [
    "invalid-email-format",
    "",
    "no-at-sign.com",
    "two@@example.com",
    "missing-tld@example",
    "has space@example.com",
])
def test_invalid_emails(value):
    assert not is_valid_email(value)


# --- read_raw_csv / write_csv ----------------------------------------------

COLUMNS = ["id", "name", "status"]


def write_raw(tmp_path, text):
    path = tmp_path / "raw.csv"
    path.write_text("id,name,status\n" + text, encoding="utf-8")
    return path


def test_read_raw_csv_strips_whitespace_and_keeps_line_numbers(tmp_path):
    path = write_raw(tmp_path, "1, Jane ,active\n\n2,Bob,inactive\n")  # includes a blank line

    rows, rejected, joined = read_raw_csv(path, COLUMNS)

    assert rows == [
        (2, {"id": "1", "name": "Jane", "status": "active"}),
        (4, {"id": "2", "name": "Bob", "status": "inactive"}),
    ]
    assert rejected == []


def test_read_raw_csv_repairs_line_split_after_a_field(tmp_path):
    # Same pattern as CST-005: the name field is followed by a line break.
    path = write_raw(tmp_path, "1, Charlie Brown\n,active\n")

    rows, rejected, joined = read_raw_csv(path, COLUMNS)

    assert rows == [(2, {"id": "1", "name": "Charlie Brown", "status": "active"})]
    assert rejected == []
    assert joined == 1


def test_read_raw_csv_does_not_merge_two_broken_records(tmp_path):
    # Two different records, both broken. The field counts add up (2 + 2 - 1 = 3),
    # but the second line starts with its own id, so it is a new record, not a continuation.
    path = write_raw(tmp_path, "1,Ann Lee\n2,active\n")

    rows, rejected, joined = read_raw_csv(path, COLUMNS)

    assert rows == []
    assert [r["values"] for r in rejected] == ["1,Ann Lee", "2,active"]
    assert joined == 0


def test_read_raw_csv_does_not_repair_line_split_inside_a_value(tmp_path):
    # "Charlie" + "Brown" could only be joined by guessing (and would lose the space).
    path = write_raw(tmp_path, "1,Charlie\nBrown,active\n")

    rows, rejected, joined = read_raw_csv(path, COLUMNS)

    assert rows == []
    assert [r["line_number"] for r in rejected] == [2, 3]
    assert joined == 0


def test_read_raw_csv_does_not_merge_short_line_into_valid_next_line(tmp_path):
    # "1" + "2,Bob,inactive" would give 3 fields, but that would corrupt a valid row.
    path = write_raw(tmp_path, "1\n2,Bob,inactive\n")

    rows, rejected, joined = read_raw_csv(path, COLUMNS)

    assert rows == [(3, {"id": "2", "name": "Bob", "status": "inactive"})]
    assert rejected == [{"line_number": 2, "reason": "wrong number of fields", "values": "1"}]


def test_rejected_values_keep_fields_with_commas_unambiguous(tmp_path):
    # A quoted field containing a comma must stay one field in the rejected file.
    path = write_raw(tmp_path, '1,"Doe, Jane",active,extra\n')

    _, rejected, _ = read_raw_csv(path, COLUMNS)
    assert rejected[0]["values"] == '1,"Doe, Jane",active,extra'

    # Round trip: write the rejected file and read the original fields back.
    rejected_file = tmp_path / "rejected.csv"
    write_csv(rejected_file, ["line_number", "reason", "values"], rejected)
    with open(rejected_file, newline="", encoding="utf-8") as f:
        stored = next(csv.DictReader(f))["values"]
    assert next(csv.reader([stored])) == ["1", "Doe, Jane", "active", "extra"]


def test_read_raw_csv_quarantines_unrepairable_lines(tmp_path):
    path = write_raw(tmp_path, "1,John,active,extra\n2,Broken\n")  # too many / too few at the end

    rows, rejected, joined = read_raw_csv(path, COLUMNS)

    assert rows == []
    assert [r["line_number"] for r in rejected] == [2, 3]
    assert rejected[0]["values"] == "1,John,active,extra"


def test_read_raw_csv_accepts_file_with_bom(tmp_path):
    path = tmp_path / "raw.csv"
    path.write_text("\ufeffid,name,status\n1,Jane,active\n", encoding="utf-8")  # BOM as in Excel exports

    rows, _, _ = read_raw_csv(path, COLUMNS)

    assert rows == [(2, {"id": "1", "name": "Jane", "status": "active"})]


def test_read_raw_csv_rejects_empty_file(tmp_path):
    path = tmp_path / "raw.csv"
    path.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="file is empty"):
        read_raw_csv(path, COLUMNS)


def test_read_raw_csv_rejects_unexpected_header(tmp_path):
    path = tmp_path / "raw.csv"
    path.write_text("wrong,header\n", encoding="utf-8")
    with pytest.raises(ValueError):
        read_raw_csv(path, ["id", "name"])


# --- check_primary_keys ----------------------------------------------------

def test_unique_keys_are_kept():
    rows = [(2, {"id": "1", "name": "Jane"}), (3, {"id": "2", "name": "Bob"})]
    assert check_primary_keys(rows, "id") == (rows, [], 0)


def test_empty_key_is_quarantined():
    kept, rejected, dropped = check_primary_keys([(2, {"id": "", "name": "Jane"})], "id")
    assert kept == []
    assert rejected == [{"line_number": 2, "reason": "empty primary key", "values": ",Jane"}]


def test_exact_duplicate_is_kept_once(caplog):
    rows = [(2, {"id": "1", "name": "Jane"}), (3, {"id": "1", "name": "Jane"})]
    kept, rejected, dropped = check_primary_keys(rows, "id")
    assert kept == [(2, {"id": "1", "name": "Jane"})]
    assert rejected == []
    assert dropped == 1
    assert "identical data" in caplog.text


def test_conflicting_duplicates_are_all_quarantined():
    rows = [
        (2, {"id": "1", "name": "Jane"}),
        (3, {"id": "2", "name": "Bob"}),
        (4, {"id": "1", "name": "Janet"}),
    ]
    kept, rejected, dropped = check_primary_keys(rows, "id")
    assert kept == [(3, {"id": "2", "name": "Bob"})]
    assert [(r["line_number"], r["reason"]) for r in rejected] == [
        (2, "conflicting duplicate id"),
        (4, "conflicting duplicate id"),
    ]


# --- apply_corrections -----------------------------------------------------

CORRECTIONS_HEADER = "id,field,old_value,new_value,reason,decided_by,date\n"


def correction_rows():
    return [(2, {"id": "1", "name": "Jane", "status": "actve"}),
            (3, {"id": "2", "name": "Bob", "status": "active"})]


def apply(tmp_path, text, rows):
    path = tmp_path / "corrections.csv"
    path.write_text(CORRECTIONS_HEADER + text, encoding="utf-8")
    return apply_corrections(rows, path, COLUMNS, "id")


def test_matching_correction_is_applied_and_logged(tmp_path, caplog):
    caplog.set_level(logging.INFO)  # an applied correction is logged as INFO
    rows = correction_rows()
    applied = apply(tmp_path, '1,status,actve,active,"typo, confirmed by sales",L. L.,2026-12-15\n',
                    rows)
    assert applied == 1
    assert rows[0][1]["status"] == "active"
    assert rows[1][1]["status"] == "active"  # other rows untouched
    assert "typo, confirmed by sales" in caplog.text
    assert "L. L." in caplog.text


def test_correction_is_skipped_when_old_value_differs(tmp_path, caplog):
    # A newer delivery already contains another value: never overwrite it blindly.
    rows = correction_rows()
    applied = apply(tmp_path, "2,status,inactive,active,reason,L. L.,2026-12-15\n", rows)
    assert applied == 0
    assert rows[1][1]["status"] == "active"
    assert "not applied" in caplog.text


def test_correction_for_unknown_record_is_skipped(tmp_path, caplog):
    rows = correction_rows()
    assert apply(tmp_path, "9,status,actve,active,reason,L. L.,2026-12-15\n", rows) == 0
    assert "record not in this delivery" in caplog.text


def test_missing_corrections_file_changes_nothing(tmp_path):
    rows = correction_rows()
    assert apply_corrections(rows, None, COLUMNS, "id") == 0
    assert apply_corrections(rows, tmp_path / "missing.csv", COLUMNS, "id") == 0
    assert rows == correction_rows()


def test_header_only_template_changes_nothing(tmp_path):
    rows = correction_rows()
    assert apply(tmp_path, "", rows) == 0
    assert rows == correction_rows()


@pytest.mark.parametrize("field", ["unknown", "id"])
def test_unknown_field_or_key_column_stops_the_run(tmp_path, field):
    with pytest.raises(ValueError, match="cannot be corrected"):
        apply(tmp_path, f"1,{field},actve,active,reason,L. L.,2026-12-15\n", correction_rows())


@pytest.mark.parametrize("line", [
    "1,status,actve,active,,L. L.,2026-12-15",     # no reason
    "1,status,actve,active,reason,,2026-12-15",    # no decided_by
    "1,status,actve,active,reason,L. L.,",         # no date
])
def test_undocumented_correction_stops_the_run(tmp_path, line):
    with pytest.raises(ValueError, match="required"):
        apply(tmp_path, line + "\n", correction_rows())


def test_corrections_file_with_wrong_header_stops_the_run(tmp_path):
    path = tmp_path / "corrections.csv"
    path.write_text("id,field,new_value\n1,status,active\n", encoding="utf-8")
    with pytest.raises(ValueError, match="header must be"):
        apply_corrections(correction_rows(), path, COLUMNS, "id")


def test_write_csv_creates_folders_and_header(tmp_path):
    path = tmp_path / "Contact" / "Contact.csv"
    write_csv(path, ["a", "b"], [{"a": "1", "b": "2"}])
    assert path.read_text(encoding="utf-8").splitlines() == ["a,b", "1,2"]
