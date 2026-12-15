import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, ClassVar

import pyodbc
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.openapi.utils import get_openapi
from pydantic import BaseModel, Field, field_validator

from .config import settings
from .db import get_connection, get_db, rows_to_json
from .queries import NAMED_QUERIES, bind_params

logging.basicConfig(level=settings.LOG_LEVEL)
log = logging.getLogger("lakehouse-api")


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("starting %s", settings.APP_NAME)
    yield
    log.info("shutting down %s", settings.APP_NAME)


app = FastAPI(title=settings.APP_NAME, lifespan=lifespan, openapi_version="3.0.2")


def custom_openapi():
    if app.openapi_schema:
        return app.openapi_schema
    openapi_schema = get_openapi(
        title=app.title,
        version=app.version,
        openapi_version="3.0.2",
        description=app.description,
        routes=app.routes,
    )
    app.openapi_schema = openapi_schema
    return app.openapi_schema


app.openapi = custom_openapi


def _validate_lookup_strings(
    lookups: list[str],
    part_count: int,
    lookup_format: str,
) -> list[str]:
    for lookup in lookups:
        parts = [part.strip() for part in lookup.split("|")]
        if len(parts) != part_count or any(not part for part in parts):
            raise ValueError(
                f"each lookup must contain {part_count} non-empty values "
                f"({lookup_format}) separated by '|'."
            )
    return lookups


class LookupBatchRequest(BaseModel):
    lookups: list[str] = Field(min_length=1, max_length=700)
    lookup_part_count: ClassVar[int]
    lookup_format: ClassVar[str]

    @field_validator("lookups")
    @classmethod
    def validate_lookups(cls, lookups: list[str]) -> list[str]:
        return _validate_lookup_strings(
            lookups, cls.lookup_part_count, cls.lookup_format
        )


class VisitLookupRequest(LookupBatchRequest):
    lookup_part_count: ClassVar[int] = 3
    lookup_format: ClassVar[str] = "FacilityCode, PID, and VisitNumber"

class PatientSinceRequest(BaseModel):
    since: datetime

class MRNLookupRequest(LookupBatchRequest):
    lookup_part_count: ClassVar[int] = 2
    lookup_format: ClassVar[str] = "FacilityCode, PID"


class ItemLookupRequest(LookupBatchRequest):
    lookup_part_count: ClassVar[int] = 2
    lookup_format: ClassVar[str] = "FacilityCode and the endpoint-specific ID"


def _fetch_lookup_table(
    table_name: str,
    lookups: list[str],
    columns: tuple[str, ...],
    conn: pyodbc.Connection,
    json_array_columns: tuple[str, ...] = (),
    select_columns: tuple[tuple[str, str], ...] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    parsed_lookups = [
        tuple(part.strip() for part in lookup.split("|"))
        for lookup in lookups
    ]
    predicates = [
        "(" + " AND ".join(f"[{column}] = ?" for column in columns) + ")"
        for _ in parsed_lookups
    ]
    values = [value for lookup in parsed_lookups for value in lookup]
    selection = (
        "*"
        if select_columns is None
        else ", ".join(
            f"[{source}] AS [{alias}]" if source != alias else f"[{source}]"
            for source, alias in select_columns
        )
    )
    cur = conn.execute(
        f"SELECT {selection} FROM [dbo].[{table_name}] WHERE "
        + " OR ".join(predicates),
        *values,
    )
    result_columns = {description[0] for description in cur.description}
    missing_columns = set(json_array_columns) - result_columns
    if missing_columns:
        missing = ", ".join(sorted(missing_columns))
        raise HTTPException(
            status_code=502,
            detail=f"SQL endpoint did not return expected JSON column(s): {missing}",
        )

    rows = rows_to_json(cur)
    for row_number, row in enumerate(rows, start=1):
        for column in json_array_columns:
            value = row[column]
            if value is None:
                continue
            try:
                decoded = json.loads(value)
            except json.JSONDecodeError as exc:
                raise HTTPException(
                    status_code=502,
                    detail=(
                        f"database column {table_name}.{column} contains invalid JSON "
                        f"at result row {row_number}, character {exc.pos}: {exc.msg}"
                    ),
                ) from exc
            except TypeError as exc:
                raise HTTPException(
                    status_code=502,
                    detail=(
                        f"database column {table_name}.{column} did not return "
                        f"JSON text at result row {row_number}"
                    ),
                ) from exc
            if not isinstance(decoded, list):
                raise HTTPException(
                    status_code=502,
                    detail=(
                        f"database column {table_name}.{column} must contain "
                        f"a JSON array at result row {row_number}"
                    ),
                )
            row[column] = decoded
    return {"rows": rows}


def _fetch_keyed_rows(
    table_name: str,
    keys: list[tuple[Any, ...]],
    key_columns: tuple[str, ...],
    selected_columns: tuple[str, ...],
    conn: pyodbc.Connection,
    result_label: str,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    selection = ", ".join(f"[{column}]" for column in selected_columns)
    for offset in range(0, len(keys), 1000):
        batch = keys[offset : offset + 1000]
        predicates = [
            "(" + " AND ".join(f"[{column}] = ?" for column in key_columns) + ")"
            for _ in batch
        ]
        values = [value for key in batch for value in key]
        cur = conn.execute(
            f"SELECT {selection} FROM [dbo].[{table_name}] WHERE "
            + " OR ".join(predicates),
            *values,
        )
        result_columns = {description[0] for description in cur.description}
        missing_columns = set(key_columns) - result_columns
        if missing_columns:
            missing = ", ".join(sorted(missing_columns))
            raise HTTPException(
                status_code=502,
                detail=(
                    f"{result_label} query did not return required key "
                    f"column(s): {missing}"
                ),
            )
        rows.extend(rows_to_json(cur))
    return rows


def _fetch_bill_details(
    bill_keys: list[tuple[Any, Any]],
    conn: pyodbc.Connection,
) -> list[dict[str, Any]]:
    return _fetch_keyed_rows(
        "patient_billdetail",
        bill_keys,
        ("FacilityCode", "BillHeaderID"),
        (
            "FacilityCode",
            "BillHeaderID",
            "ItemID",
            "ItemCode",
            "ItemDesc",
            "Quantity",
            "ReturnQuantity",
            "UnitPrice",
            "Amount",
            "OrderDate",
            "OrderedDocRegNum",
            "OrderedDoctorName",
        ),
        conn,
        "Bill detail",
    )


@app.get("/")
def root():
    endpoints = [
        "/healthz",
        "/readyz",
        "/patient",
        "/patient/registered-since",
        "/patient-bill-info",
    ]
    if settings.ENABLE_DEV_ENDPOINTS:
        endpoints.extend(["/tables", "/queries", "/queries/{name}", "/query"])
    return {
        "name": settings.APP_NAME,
        "endpoints": endpoints,
    }


@app.get("/healthz")
def healthz():
    return {"status": "ok"}


@app.get("/readyz")
def readyz():
    """Verifies the data path: authenticates via Managed Identity and runs SELECT 1.

    Opens the connection (and acquires the token) inside the try block so
    that auth/driver/network failures surface with a real message instead of
    a bare 500.
    """
    try:
        conn = get_connection()
        try:
            conn.execute("SELECT 1").fetchone()
        finally:
            conn.close()
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail=f"{type(exc).__name__}: {exc}",
        )
    return {"status": "ready"}


@app.post("/patient")
def get_patient(
    params: VisitLookupRequest,
    conn: pyodbc.Connection = Depends(get_db),
):
    patients = _fetch_lookup_table(
        "patient_viz_info",
        params.lookups,
        ("FacilityCode", "PID", "VisitNumber"),
        conn,
    )["rows"]
    if not patients:
        return {"rows": []}

    lookup_columns = ("FacilityCode", "PID", "VisitNumber")
    diagnosis_rows = _fetch_lookup_table(
        "patient_diagnosis",
        params.lookups,
        lookup_columns,
        conn,
        ("PrimaryICD", "OtherICD", "Procedure"),
        select_columns=(
            ("FacilityCode", "FacilityCode"),
            ("PID", "PID"),
            ("VisitNumber", "VisitNumber"),
            ("PrimaryICD", "PrimaryICD"),
            ("OtherICD", "OtherICD"),
            ("Procedure", "Procedure"),
        ),
    )["rows"]
    diagnoses_by_patient = {
        (row["FacilityCode"], row["PID"], row["VisitNumber"]): row
        for row in diagnosis_rows
    }

    progress_note_rows = _fetch_lookup_table(
        "patient_progressnotes",
        params.lookups,
        lookup_columns,
        conn,
        select_columns=(
            ("FacilityCode", "FacilityCode"),
            ("PID", "PID"),
            ("VisitNumber", "VisitNumber"),
            ("ProgressNoteID", "ProgressNoteID"),
            ("NoteType", "NoteType"),
        ),
    )["rows"]
    note_keys = list(
        dict.fromkeys(
            (row["FacilityCode"], row["ProgressNoteID"])
            for row in progress_note_rows
            if row["FacilityCode"] is not None
            and row["ProgressNoteID"] is not None
        )
    )
    free_text_rows = _fetch_keyed_rows(
        "patient_progressnotes_freetext",
        note_keys,
        ("FacilityCode", "ProgressNoteID"),
        (
            "FacilityCode",
            "ProgressNoteID",
            "ProgressNoteDateTime",
            "DoctorName",
            "ProgressNoteDesc",
        ),
        conn,
        "Progress-note free-text",
    )
    free_text_by_note = {
        (row["FacilityCode"], row["ProgressNoteID"]): row
        for row in free_text_rows
    }

    notes_by_patient: dict[tuple[Any, Any, Any], list[dict[str, Any]]] = {}
    for note in progress_note_rows:
        patient_key = (
            note["FacilityCode"],
            note["PID"],
            note["VisitNumber"],
        )
        free_text = free_text_by_note.get(
            (note["FacilityCode"], note["ProgressNoteID"]),
            {},
        )
        notes_by_patient.setdefault(patient_key, []).append(
            {
                "ProgressNoteID": note["ProgressNoteID"],
                "NoteType": note["NoteType"],
                "ProgressNoteDateTime": free_text.get("ProgressNoteDateTime"),
                "DoctorName": free_text.get("DoctorName"),
                "ProgressNoteDesc": free_text.get("ProgressNoteDesc"),
            }
        )

    doctor_rows = _fetch_lookup_table(
        "patient_doctors",
        params.lookups,
        lookup_columns,
        conn,
    )["rows"]

    doctors_by_patient: dict[tuple[Any, Any, Any], list[str]] = {}
    for row in doctor_rows:
        patient_key = (
            row["FacilityCode"], 
            row["PID"], 
            row["VisitNumber"]
        )
        names = row.get("DoctorName") or []
        if isinstance(names, str):
            names = [names]
        doctors_by_patient\
            .setdefault(patient_key, [])\
            .extend(names)

    array_columns = ("PrimaryICD", "OtherICD", "Procedure", "ProgressNotes", "InvolvedDoctors")
    for patient in patients:
        patient_key = tuple(patient[column] for column in lookup_columns)
        diagnosis = diagnoses_by_patient.get(patient_key, {})
        for column in array_columns:
            patient.pop(column, None)
        patient["PrimaryICD"] = diagnosis.get("PrimaryICD") or []
        patient["OtherICD"] = diagnosis.get("OtherICD") or []
        patient["Procedure"] = diagnosis.get("Procedure") or []
        patient["ProgressNotes"] = notes_by_patient.get(patient_key, [])
        patient["InvolvedDoctors"] = doctors_by_patient.get(patient_key, [])

    return {"rows": patients}

@app.post("/patient-past-reg")
def get_patient_past_registration(
    params: MRNLookupRequest,
    conn: pyodbc.Connection = Depends(get_db),
):
    patients = _fetch_lookup_table(
        "patient_viz_past",
        params.lookups,
        ("FacilityCode", "PID"),
        conn,
    )["rows"]
    if not patients:
        return {"rows": []}
    return patients

@app.post("/patient/registered-since")
def get_patients_registered_since(
    params: PatientSinceRequest,
    conn: pyodbc.Connection = Depends(get_db),
):
    cur = conn.execute(
        "SELECT [FacilityCode], [PID], [VisitNumber] "
        "FROM [dbo].[patient_viz_info] WHERE [RegDate] >= ?",
        params.since,
    )
    return {"rows": rows_to_json(cur)}


@app.post("/patient-bill-info")
def get_patient_bill_info(
    params: VisitLookupRequest,
    conn: pyodbc.Connection = Depends(get_db),
):
    headers = _fetch_lookup_table(
        "patient_billheader",
        params.lookups,
        ("FacilityCode", "PID", "VisitNumber"),
        conn,
        select_columns=(
            ("FacilityCode", "FacilityCode"),
            ("PID", "PID"),
            ("VisitNumber", "VisitNumber"),
            ("BillHeaderID", "BillHeaderID"),
            ("BillDateTime", "BillDateTime"),
            ("BillNumber", "BillNumber"),
            ("BillTotalAmount", "BillTotalAmount"),
            ("IsFinalBill", "IsFinalBill"),
        ),
    )["rows"]
    if not headers:
        return {"rows": []}

    missing_columns = {"FacilityCode", "BillHeaderID"} - headers[0].keys()
    if missing_columns:
        missing = ", ".join(sorted(missing_columns))
        raise HTTPException(
            status_code=502,
            detail=f"Bill header query did not return required key column(s): {missing}",
        )

    bill_keys = list(
        dict.fromkeys(
            (header["FacilityCode"], header["BillHeaderID"])
            for header in headers
            if header["FacilityCode"] is not None
            and header["BillHeaderID"] is not None
        )
    )
    detail_rows = _fetch_bill_details(bill_keys, conn)

    details_by_bill: dict[tuple[Any, Any], list[dict[str, Any]]] = {}
    for detail in detail_rows:
        key = (detail["FacilityCode"], detail["BillHeaderID"])
        item = {
            column: value
            for column, value in detail.items()
            if column not in {"FacilityCode", "BillHeaderID"}
        }
        details_by_bill.setdefault(key, []).append(item)

    for header in headers:
        key = (header["FacilityCode"], header["BillHeaderID"])
        header["BillDetails"] = details_by_bill.get(key, [])

    return {"rows": headers}


class QueryRequest(BaseModel):
    sql: str
    params: list[Any] = Field(default_factory=list)


def _assert_read_only(sql: str) -> str:
    """Soft guard: reject multi-statement and non-SELECT/WITH input.

    The Fabric SQL analytics endpoint is itself read-only, so this is
    defense-in-depth, not the security boundary. Treat /query as dev-only.
    """
    stripped = sql.strip().rstrip(";").strip()
    if ";" in stripped:
        raise HTTPException(status_code=400, detail="only a single statement is allowed")
    upper = stripped.upper()
    if not (upper.startswith("SELECT") or upper.startswith("WITH")):
        raise HTTPException(status_code=400, detail="only SELECT / WITH queries are allowed")
    return stripped


if settings.ENABLE_DEV_ENDPOINTS:

    @app.get("/tables")
    def list_tables(conn: pyodbc.Connection = Depends(get_db)):
        cur = conn.execute(
            "SELECT TABLE_SCHEMA, TABLE_NAME "
            "FROM INFORMATION_SCHEMA.TABLES "
            "WHERE TABLE_TYPE = 'BASE TABLE' "
            "ORDER BY TABLE_SCHEMA, TABLE_NAME"
        )
        return rows_to_json(cur)

    @app.post("/query")
    def adhoc_query(req: QueryRequest, conn: pyodbc.Connection = Depends(get_db)):
        """DEV ONLY: run an ad-hoc read query against the lakehouse.

        Useful while trying things out. Gate or remove this route (e.g. via APIM)
        before production use.
        """
        sql = _assert_read_only(req.sql)
        try:
            cur = conn.execute(sql, *req.params)
            return {"columns": [c[0] for c in cur.description], "rows": rows_to_json(cur)}
        except pyodbc.Error as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/queries")
    def list_queries():
        return [
            {
                "name": k,
                "sql": v["sql"],
                "params": v.get("params", []),
                "request_params": v.get("request_params", []),
            }
            for k, v in NAMED_QUERIES.items()
        ]

    @app.get("/queries/{name}")
    def run_named_query(
        name: str,
        request: Request,
        conn: pyodbc.Connection = Depends(get_db),
    ):
        q = NAMED_QUERIES.get(name)
        if q is None:
            raise HTTPException(status_code=404, detail=f"unknown query: {name}")
        try:
            bind = bind_params(q, request.query_params)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        try:
            cur = conn.execute(q["sql"], *bind)
            return {"name": name, "columns": [c[0] for c in cur.description], "rows": rows_to_json(cur)}
        except pyodbc.Error as exc:
            raise HTTPException(status_code=400, detail=str(exc))
