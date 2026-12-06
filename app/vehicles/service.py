"""Plantilla e importación de vehículos desde Excel (.xlsx), sin guardar el archivo."""

import unicodedata
import zipfile
from io import BytesIO
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font

from app.core.errors import AppError
from app.requests.schemas import normalize_plate

MAX_BYTES = 256 * 1024
MAX_ROWS = 20
MAX_SCANNED_ROWS = 1000  # tope de filas leídas (incluye vacías) para no recorrer hojas enormes
MAX_ZIP_ENTRIES = 100
MAX_UNCOMPRESSED = 5 * 1024 * 1024
ZIP_SIGNATURE = b"PK\x03\x04"
SHEET_NAME = "Vehículos"
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t")
XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _invalid() -> AppError:
    return AppError("FILE_INVALID", "El archivo no es un Excel (.xlsx) válido.", 422)


def build_template() -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_NAME
    ws.append(["Placa", "Descripción (opcional)"])
    for cell in ws[1]:
        cell.font = Font(bold=True)
    ws.column_dimensions["A"].width = 18
    ws.column_dimensions["B"].width = 40
    info = wb.create_sheet("Instrucciones")
    for line in (
        "Instrucciones",
        "Placa: de 5 a 10 caracteres entre letras, números y guion (por ejemplo ABC-123).",
        "Descripción: opcional, hasta 100 caracteres. No debe empezar con = + - @.",
        f"Máximo {MAX_ROWS} vehículos (filas).",
        "No modifiques los encabezados de la fila 1 de la hoja «Vehículos».",
    ):
        info.append([line])
    info["A1"].font = Font(bold=True)
    info.column_dimensions["A"].width = 90
    out = BytesIO()
    wb.save(out)
    return out.getvalue()


def _check_container(filename: str, data: bytes) -> None:
    if len(data) > MAX_BYTES:
        raise AppError("FILE_TOO_LARGE", "El archivo supera el máximo de 256 KB.", 413)
    if not filename.lower().endswith(".xlsx") or not data.startswith(ZIP_SIGNATURE):
        raise AppError("FILE_TYPE_INVALID", "Solo se admiten archivos Excel (.xlsx).", 415)
    try:
        with zipfile.ZipFile(BytesIO(data)) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_ZIP_ENTRIES:
                raise _invalid()
            if sum(i.file_size for i in infos) > MAX_UNCOMPRESSED:
                raise _invalid()
            for i in infos:
                name = i.filename.replace("\\", "/")
                if (
                    name.startswith("/")
                    or ".." in name.split("/")
                    or name.lower().endswith("vbaproject.bin")
                ):
                    raise _invalid()
    except zipfile.BadZipFile as exc:
        raise _invalid() from exc


def _fold(value: Any) -> str:
    text = unicodedata.normalize("NFD", str(value or "")).lower()
    return "".join(c for c in text if not unicodedata.combining(c)).strip()


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def parse_vehicles(filename: str, data: bytes) -> dict[str, list[dict[str, Any]]]:
    """Valida el archivo y devuelve `{vehicles, errors}`; no conserva ni registra el contenido."""
    _check_container(filename, data)
    try:
        wb = load_workbook(BytesIO(data), read_only=True, data_only=True)
        ws = wb[SHEET_NAME] if SHEET_NAME in wb.sheetnames else wb.worksheets[0]
        rows = list(ws.iter_rows(min_col=1, max_col=2, max_row=MAX_SCANNED_ROWS, values_only=True))
        wb.close()
    except Exception as exc:  # noqa: BLE001 - nunca filtrar el detalle del parseo
        raise _invalid() from exc
    if not rows or _fold(rows[0][0]) != "placa" or not _fold(rows[0][1]).startswith("descripcion"):
        raise AppError("FILE_INVALID", "Los encabezados no coinciden con la plantilla.", 422)

    filled = [
        (n, _text(row[0]), _text(row[1] if len(row) > 1 else None))
        for n, row in enumerate(rows[1:], start=2)
        if _text(row[0]) or _text(row[1] if len(row) > 1 else None)
    ]
    if len(filled) > MAX_ROWS:
        raise AppError("TOO_MANY_ROWS", f"El archivo supera el máximo de {MAX_ROWS} filas.", 422)

    vehicles: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    seen: set[str] = set()
    for n, raw_plate, description in filled:
        try:
            plate = normalize_plate(raw_plate)
        except ValueError:
            errors.append(
                {"row": n, "message": "Placa inválida: usa de 5 a 10 letras, números o guion."}
            )
            continue
        if plate in seen:
            errors.append({"row": n, "message": "Placa duplicada en el archivo."})
        elif len(description) > 100:
            errors.append({"row": n, "message": "La descripción supera los 100 caracteres."})
        elif description.startswith(FORMULA_PREFIXES):
            errors.append({"row": n, "message": "La descripción no puede empezar con = + - @."})
        else:
            seen.add(plate)
            vehicles.append({"plate": plate, "description": description or None})
    return {"vehicles": vehicles, "errors": errors}
