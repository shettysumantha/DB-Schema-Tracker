import csv
import json
import logging
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Optional

import openpyxl
import psycopg2
import xlrd
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from openpyxl.styles import Alignment, Font, PatternFill
from pydantic import BaseModel, Field, validator

import connection_manager
import document_generator
import job_store
from database import get_table_columns, get_tables_columns, list_tables, search_tables, test_connection
from google_sheets import GoogleSheetsClient

logger = logging.getLogger(__name__)

app = FastAPI(title="Database Schema Documentation API", version="1.0")


@app.get("/")
def root() -> Dict[str, str]:
    return {"status": "ok", "message": "Backend is running", "docs": "/docs"}


app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class DatabaseConnectionCreate(BaseModel):
    id: Optional[str] = None
    name: str = Field(..., min_length=1)
    type: str = Field(...)
    host: str = Field(..., min_length=1)
    port: int = Field(default=5432)
    database: str = Field(..., min_length=1)
    username: str = Field(..., min_length=1)
    password: Optional[str] = Field(default="")
    schema: str = Field(default="public")

    @validator("name", "host", "database", "username", "password", "schema", pre=True)
    def strip_whitespace(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip()
        return value

    @validator("type")
    def validate_db_type(cls, value: str) -> str:
        if value.lower() != "postgresql":
            raise ValueError("Only PostgreSQL is supported")
        return value.lower()


class TableDocumentationRequest(BaseModel):
    connection_id: str
    table_name: str


class UploadDocumentationRequest(BaseModel):
    connection_id: str


class JobStatusResponse(BaseModel):
    id: str
    type: str
    status: str
    connection_id: str
    tables: List[str]
    summary: Dict[str, Any]
    artifact: Dict[str, Any]
    errors: List[Any]
    created_at: str
    updated_at: str


@app.post("/api/databases/test")
def api_test_connection(connection: DatabaseConnectionCreate) -> Dict[str, Any]:
    try:
        test_connection(connection.dict())
        return {"ok": True, "message": "Database connection successful"}
    except psycopg2.Error:
        raise HTTPException(status_code=400, detail="Unable to connect to database. Please verify the connection details.")
    except Exception:
        raise HTTPException(status_code=400, detail="Unable to connect to database. Please verify the connection details.")


@app.post("/api/databases")
def api_save_database(connection: DatabaseConnectionCreate) -> Dict[str, Any]:
    try:
        test_connection(connection.dict())
        connection_record = connection_manager.save_connection(connection.dict())
        return connection_record
    except psycopg2.Error:
        raise HTTPException(status_code=400, detail="Unable to connect to database. Please verify the connection details.")
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/databases")
def api_list_databases() -> List[Dict[str, Any]]:
    return connection_manager.list_connections()


@app.put("/api/databases/{connection_id}/connect")
def api_connect_database(connection_id: str) -> Dict[str, Any]:
    connection_record = connection_manager.get_connection_record(connection_id)
    if not connection_record:
        raise HTTPException(status_code=404, detail="Database connection not found")
    try:
        test_connection(connection_record)
        updated = connection_manager.set_connection_status(connection_id, True)
        return updated
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc) or "Unable to connect to database")


@app.put("/api/databases/{connection_id}/disconnect")
def api_disconnect_database(connection_id: str) -> Dict[str, Any]:
    try:
        return connection_manager.set_connection_status(connection_id, False)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.delete("/api/databases/{connection_id}")
def api_delete_database(connection_id: str) -> Dict[str, Any]:
    deleted = connection_manager.delete_connection(connection_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Database connection not found")
    return {"ok": True}


@app.get("/api/tables")
def api_list_tables(connection_id: str, q: Optional[str] = None, limit: int = 50) -> Dict[str, Any]:
    connection_record = connection_manager.get_connection_record(connection_id)
    if not connection_record:
        raise HTTPException(status_code=404, detail="Database connection not found")
    try:
        if q:
            tables = search_tables(connection_record, q, exact=False, limit=limit)
        else:
            tables = list_tables(connection_record, limit=limit)
    except psycopg2.OperationalError:
        raise HTTPException(
            status_code=503,
            detail="Unable to reach the PostgreSQL database. Check the saved host, port, and network access, then reconnect.",
        )
    return {"tables": tables}


@app.get("/api/tables/search")
def api_search_tables(connection_id: str, q: Optional[str] = None) -> Dict[str, Any]:
    if not q:
        return {"tables": []}
    connection_record = connection_manager.get_connection_record(connection_id)
    if not connection_record:
        raise HTTPException(status_code=404, detail="Database connection not found")
    try:
        tables = search_tables(connection_record, q)
    except psycopg2.OperationalError:
        raise HTTPException(
            status_code=503,
            detail="Unable to reach the PostgreSQL database. Check the saved host, port, and network access, then reconnect.",
        )
    return {"tables": tables}


@app.get("/api/tables/{table_name}/schema")
def api_get_table_schema(table_name: str, connection_id: str) -> Dict[str, Any]:
    connection_record = connection_manager.get_connection_record(connection_id)
    if not connection_record:
        raise HTTPException(status_code=404, detail="Database connection not found")
    try:
        tables = search_tables(connection_record, table_name, exact=True)
        if table_name not in tables:
            raise HTTPException(status_code=404, detail="Table not found in selected database")
        columns = get_table_columns(connection_record, table_name)
        return {
            "table_name": table_name,
            "connection_name": connection_record["name"],
            "schema": connection_record.get("schema", "public"),
            "columns": columns,
            "column_count": len(columns),
        }
    except psycopg2.Error:
        raise HTTPException(status_code=500, detail="Unable to retrieve table schema")


@app.post("/api/documentation/table")
def api_document_single_table(request: TableDocumentationRequest) -> Dict[str, Any]:
    connection_record = connection_manager.get_connection_record(request.connection_id)
    if not connection_record:
        raise HTTPException(status_code=404, detail="Database connection not found")

    try:
        tables = search_tables(connection_record, request.table_name, exact=True)
        if request.table_name not in tables:
            raise HTTPException(status_code=404, detail="Table not found in selected database")
        columns = get_table_columns(connection_record, request.table_name)
        job = job_store.create_job("single", request.connection_id, [request.table_name])
        output_path = job_store.download_path(job["id"])
        document_generator.generate_excel_documentation({request.table_name: columns}, output_path, connection_record["name"])
        job_store.update_job(job["id"], status="completed", summary={"processed": 1, "not_found": 0}, artifact={"excel": str(output_path.name)})
        return {"job_id": job["id"], "download_url": f"/api/documentation/{job['id']}/download"}
    except psycopg2.Error:
        raise HTTPException(status_code=500, detail="Unable to retrieve table schema")
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Unable to generate documentation")


def _load_table_names_from_csv(content: str) -> List[str]:
    reader = csv.DictReader(content.splitlines())
    if not reader.fieldnames:
        raise ValueError("Uploaded file does not contain a valid header row.")
    mapping = {field.strip().lower(): field for field in reader.fieldnames}
    accepted = ["table_name", "table", "tablename", "table name"]
    column_name = next((mapping[name] for name in accepted if name in mapping), None)
    if column_name is None:
        # If the file has only one column, assume that column contains table names
        if len(reader.fieldnames) == 1:
            column_name = reader.fieldnames[0]
        else:
            raise ValueError("Uploaded file does not contain a valid table name column.")
    result = [row[column_name].strip() for row in reader if row.get(column_name) and row[column_name].strip()]
    return result


def _load_excel_rows(file_bytes: bytes, is_xls: bool = False) -> List[List[Any]]:
    if is_xls:
        workbook = xlrd.open_workbook(file_contents=file_bytes)
        sheet = workbook.sheet_by_index(0)
        return [sheet.row_values(i) for i in range(sheet.nrows)]
    workbook = openpyxl.load_workbook(BytesIO(file_bytes), read_only=True, data_only=True)
    try:
        sheet = workbook.active
        return [list(row) for row in sheet.iter_rows(values_only=True)]
    finally:
        workbook.close()


def _load_table_names_from_excel(file_bytes: bytes, is_xls: bool = False) -> List[str]:
    rows = _load_excel_rows(file_bytes, is_xls)
    if not rows:
        raise ValueError("Uploaded file is empty")
    headers = [str(cell).strip().lower() if cell is not None else "" for cell in rows[0]]
    accepted = ["table_name", "table", "tablename", "table name"]
    column_index = next((idx for idx, name in enumerate(headers) if name in accepted), None)
    if column_index is None and len(rows[0]) == 1:
        column_index = 0
    if column_index is None:
        raise ValueError("Uploaded file does not contain a valid table name column.")
    result = []
    for row in rows[1:]:
        if len(row) > column_index and row[column_index] is not None:
            value = str(row[column_index]).strip()
            if value:
                result.append(value)
    return result


def _load_user_table_mappings_from_rows(rows: List[List[Any]]) -> List[tuple[str, str]]:
    if not rows:
        raise ValueError("Uploaded file is empty")
    headers = [
        str(cell).strip().lower().replace("_", " ") if cell is not None else ""
        for cell in rows[0]
    ]
    table_column = next(
        (index for index, name in enumerate(headers) if name in {"table name", "table", "tablename"}),
        None,
    )
    username_column = next(
        (index for index, name in enumerate(headers) if name in {"username", "user name", "user"}),
        None,
    )
    if table_column is None or username_column is None:
        raise ValueError("User-wise template must include 'Table Name' and 'Username' columns.")

    mappings = []
    for row_number, row in enumerate(rows[1:], start=2):
        table_name = str(row[table_column]).strip() if len(row) > table_column and row[table_column] is not None else ""
        if not table_name:
            continue
        username = str(row[username_column]).strip() if len(row) > username_column and row[username_column] is not None else ""
        if not username:
            raise ValueError(f"Username is required for table '{table_name}' on row {row_number}.")
        mappings.append((username, table_name))
    if not mappings:
        raise ValueError("Uploaded file does not contain any table/user rows.")
    return mappings


def _load_user_table_mappings_from_csv(content: str) -> List[tuple[str, str]]:
    return _load_user_table_mappings_from_rows(list(csv.reader(content.splitlines())))


def _load_user_table_mappings_from_excel(file_bytes: bytes, is_xls: bool = False) -> List[tuple[str, str]]:
    return _load_user_table_mappings_from_rows(_load_excel_rows(file_bytes, is_xls))


@app.get("/api/documentation/upload-template")
def api_download_upload_template(template_type: str = "table") -> StreamingResponse:
    if template_type not in {"table", "user-wise"}:
        raise HTTPException(status_code=400, detail="Unsupported upload template type.")

    workbook = openpyxl.Workbook()
    worksheet = workbook.active
    worksheet.title = "Table Names"
    headers = ["Table Name", "Username"] if template_type == "user-wise" else ["Table Name"]
    for column_index, header in enumerate(headers, start=1):
        cell = worksheet.cell(row=1, column=column_index, value=header)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill(fill_type="solid", fgColor="1F4E78")
        cell.alignment = Alignment(horizontal="center", vertical="center")
    worksheet.column_dimensions["A"].width = 36
    if template_type == "user-wise":
        worksheet.column_dimensions["B"].width = 28
    worksheet.row_dimensions[1].height = 22
    worksheet.freeze_panes = "A2"

    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    filename = "user_wise_table_names_template.xlsx" if template_type == "user-wise" else "table_names_template.xlsx"
    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/api/documentation/upload")
def api_upload_documentation(
    connection_id: str,
    file: UploadFile = File(...),
    template_type: str = "table",
) -> Dict[str, Any]:
    connection_record = connection_manager.get_connection_record(connection_id)
    if not connection_record:
        raise HTTPException(status_code=404, detail="Database connection not found")

    try:
        raw_bytes = file.file.read()
        if template_type not in {"table", "user-wise"}:
            raise ValueError("Unsupported upload template type.")
        is_csv = file.filename.lower().endswith(".csv")
        is_xlsx = file.filename.lower().endswith(".xlsx")
        is_xls = file.filename.lower().endswith(".xls")
        if not (is_csv or is_xlsx or is_xls):
            raise ValueError("Unsupported file type. Supported files: CSV, XLSX, XLS.")

        if template_type == "user-wise":
            if is_csv:
                user_table_mappings = _load_user_table_mappings_from_csv(raw_bytes.decode("utf-8-sig"))
            else:
                user_table_mappings = _load_user_table_mappings_from_excel(raw_bytes, is_xls=is_xls)
            user_table_mappings = list(dict.fromkeys(user_table_mappings))
            table_names = list(dict.fromkeys(table_name for _, table_name in user_table_mappings))
        else:
            if is_csv:
                table_names = _load_table_names_from_csv(raw_bytes.decode("utf-8-sig"))
            else:
                table_names = _load_table_names_from_excel(raw_bytes, is_xls=is_xls)
            table_names = [name.strip() for name in table_names if name.strip()]
            table_names = list(dict.fromkeys(table_names))
        if not table_names:
            raise ValueError("Uploaded file does not contain any table names.")

        retrieved_schemas = get_tables_columns(connection_record, table_names)
        found = [name for name in table_names if retrieved_schemas.get(name)]
        not_found = [name for name in table_names if name not in found]
        schema_map = {name: retrieved_schemas[name] for name in found}
        if not found:
            raise HTTPException(status_code=404, detail="None of the uploaded table names were found in the selected database.")

        job = job_store.create_job("bulk", connection_id, table_names)
        output_path = job_store.download_path(job["id"])
        if template_type == "user-wise":
            user_schema_map: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
            for username, table_name in user_table_mappings:
                columns = retrieved_schemas.get(table_name)
                if columns:
                    user_schema_map.setdefault(username, {})[table_name] = columns
            document_generator.generate_userwise_excel_documentation(user_schema_map, output_path)
        else:
            document_generator.generate_excel_documentation(schema_map, output_path, connection_record["name"])
        job_store.update_job(
            job["id"],
            status="completed",
            summary={
                "template_type": template_type,
                "total": len(table_names),
                "processed": len(found),
                "not_found": len(not_found),
                "found": found,
                "not_found_list": not_found,
            },
            artifact={"excel": str(output_path.name)},
        )
        return {
            "job_id": job["id"],
            "summary": {
                "template_type": template_type,
                "total": len(table_names),
                "processed": len(found),
                "not_found": len(not_found),
                "found": found,
                "not_found_list": not_found,
            },
            "download_url": f"/api/documentation/{job['id']}/download",
        }
    except HTTPException:
        raise
    except psycopg2.OperationalError:
        raise HTTPException(
            status_code=503,
            detail="Unable to reach the PostgreSQL database. Check the saved host, port, and network access, then reconnect.",
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception:
        logger.exception("Failed to process bulk documentation upload")
        raise HTTPException(status_code=500, detail="Unable to process uploaded table list")


@app.get("/api/documentation/jobs")
def api_list_jobs() -> Dict[str, Any]:
    return {"jobs": job_store.list_jobs(20)}


@app.get("/api/documentation/{job_id}/status")
def api_job_status(job_id: str) -> JobStatusResponse:
    job = job_store.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return JobStatusResponse(**job)


@app.get("/api/documentation/{job_id}/download")
def api_job_download(job_id: str) -> FileResponse:
    job = job_store.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    excel_file = job_store.download_path(job_id)
    if not excel_file.exists():
        raise HTTPException(status_code=404, detail="Documentation file not found")
    return FileResponse(excel_file, filename=excel_file.name, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.get("/api/documentation/{job_id}/excel")
def api_job_excel(job_id: str) -> FileResponse:
    return api_job_download(job_id)


@app.post("/api/documentation/{job_id}/google-sheet")
def api_job_google_sheet(job_id: str) -> Dict[str, Any]:
    job = job_store.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    connection_record = connection_manager.get_connection_record(job["connection_id"])
    if not connection_record:
        raise HTTPException(status_code=404, detail="Database connection not found")

    try:
        schema_map = {}
        for table_name in job.get("tables", []):
            matches = search_tables(connection_record, table_name, exact=True)
            if table_name in matches:
                schema_map[table_name] = get_table_columns(connection_record, table_name)
        if not schema_map:
            raise HTTPException(status_code=400, detail="No valid tables available to publish")
        gs = GoogleSheetsClient()
        gs.update_documentation(connection_record["name"], schema_map)
        return {"ok": True, "message": "Google Sheet generated successfully"}
    except FileNotFoundError:
        raise HTTPException(status_code=500, detail="Google credentials are not configured on the backend.")
    except Exception:
        raise HTTPException(status_code=500, detail="Unable to generate Google Sheet documentation")
