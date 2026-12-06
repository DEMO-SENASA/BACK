"""Plantilla e importación de vehículos desde Excel."""

import zipfile
from io import BytesIO

from openpyxl import Workbook, load_workbook

from app.vehicles import service
from tests.test_requests import as_guest, as_user

URL = "/api/vehicles/import"
XLSX = service.XLSX_MEDIA_TYPE


def workbook(rows, headers=("Placa", "Descripción (opcional)"), sheet="Vehículos") -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = sheet
    ws.append(list(headers))
    for row in rows:
        ws.append(list(row))
    for cells in ws.iter_rows(min_row=2):
        for cell in cells:  # que "=..." se guarde como texto, no como fórmula
            if isinstance(cell.value, str) and cell.value.startswith("="):
                cell.data_type = "s"
    out = BytesIO()
    wb.save(out)
    return out.getvalue()


async def upload(client, data: bytes, name="vehiculos.xlsx"):
    return await client.post(URL, files={"file": (name, data, XLSX)})


def rezip(data: bytes, extra: dict[str, bytes] | None = None, declared: int | None = None):
    """Copia el xlsx agregando entradas (para probar límites del ZIP)."""
    out = BytesIO()
    with (
        zipfile.ZipFile(BytesIO(data)) as src,
        zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst,
    ):
        for info in src.infolist():
            dst.writestr(info, src.read(info))
        for name, content in (extra or {}).items():
            dst.writestr(name, content, zipfile.ZIP_DEFLATED)
    return out.getvalue()


async def test_template_is_public_and_parseable(client):
    r = await client.get("/api/vehicles/template")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith(XLSX)
    assert 'filename="plantilla-vehiculos.xlsx"' in r.headers["content-disposition"]
    wb = load_workbook(BytesIO(r.content))
    assert wb.sheetnames == ["Vehículos", "Instrucciones"]
    assert [c.value for c in wb["Vehículos"][1]] == ["Placa", "Descripción (opcional)"]
    assert wb["Vehículos"]["A1"].font.bold
    # La plantilla vacía es importable.
    await as_user_import_ok(client, r.content)


async def as_user_import_ok(client, data):
    as_guest(client)
    r = await upload(client, data)
    assert r.status_code == 200 and r.json() == {"vehicles": [], "errors": []}


async def test_import_valid_as_user_and_guest(client, db):
    data = workbook([("abc 123", "Camioneta"), ("xyz-987", None), (None, None)])
    as_guest(client)
    r = await upload(client, data)
    assert r.status_code == 200, r.text
    assert r.json() == {
        "vehicles": [
            {"plate": "ABC123", "description": "Camioneta"},
            {"plate": "XYZ-987", "description": None},
        ],
        "errors": [],
    }
    client.cookies.clear()
    await as_user(client, db)
    assert (await upload(client, data)).status_code == 200


async def test_import_requires_session(client):
    r = await upload(client, workbook([("ABC123", None)]))
    assert r.status_code == 401


async def test_row_errors(client):
    as_guest(client)
    data = workbook(
        [
            ("AB", None),  # fila 2: placa inválida
            ("ABC123", "ok"),
            ("abc-123", "x"),  # fila 4: válida (distinta de ABC123)
            ("ABC 123", "dup"),  # fila 5: duplicada
            ("QWE456", "=cmd|' /C calc'!A0"),  # fila 6: fórmula
            ("QWE457", "@SUM(1)"),  # fila 7
            ("QWE458", "x" * 101),  # fila 8
            (None, "sin placa"),  # fila 9
        ]
    )
    body = (await upload(client, data)).json()
    assert [v["plate"] for v in body["vehicles"]] == ["ABC123", "ABC-123"]
    assert [e["row"] for e in body["errors"]] == [2, 5, 6, 7, 8, 9]


async def test_headers_tolerate_case_and_accents(client):
    as_guest(client)
    data = workbook([("ABC123", None)], headers=("PLACA", "DESCRIPCION"))
    assert (await upload(client, data)).json()["vehicles"][0]["plate"] == "ABC123"
    bad = workbook([("ABC123", None)], headers=("Matricula", "Nota"))
    r = await upload(client, bad)
    assert r.status_code == 422 and r.json()["error"]["code"] == "FILE_INVALID"


async def test_too_many_rows(client):
    as_guest(client)
    ok = workbook([(f"PLA{i:03d}", None) for i in range(20)])
    assert len((await upload(client, ok)).json()["vehicles"]) == 20
    r = await upload(client, workbook([(f"PLA{i:03d}", None) for i in range(21)]))
    assert r.status_code == 422 and r.json()["error"]["code"] == "TOO_MANY_ROWS"


async def test_not_zip_or_wrong_extension(client):
    as_guest(client)
    for name, data in (
        ("a.xlsx", b"no soy un zip"),
        ("a.csv", b"Placa,Descripcion\nABC123,x"),
        ("a.xlsm", workbook([("ABC123", None)])),
        ("a.xls", workbook([("ABC123", None)])),
    ):
        r = await upload(client, data, name)
        assert r.status_code == 415 and r.json()["error"]["code"] == "FILE_TYPE_INVALID", name


async def test_corrupt_zip_is_generic_422(client):
    as_guest(client)
    r = await upload(client, b"PK\x03\x04" + b"basura" * 20)
    assert r.status_code == 422 and r.json()["error"]["code"] == "FILE_INVALID"


async def test_macro_and_path_traversal_entries_rejected(client):
    as_guest(client)
    base = workbook([("ABC123", None)])
    for extra in ({"xl/vbaProject.bin": b"x"}, {"../evil.txt": b"x"}, {"/abs.txt": b"x"}):
        r = await upload(client, rezip(base, extra))
        assert r.status_code == 422 and r.json()["error"]["code"] == "FILE_INVALID", extra


async def test_zip_bomb_rejected(client):
    as_guest(client)
    base = workbook([("ABC123", None)])
    # Declarado > 5 MB descomprimido pero muy pequeño comprimido.
    bomb = rezip(base, {"xl/big.bin": b"\0" * (6 * 1024 * 1024)})
    assert len(bomb) < service.MAX_BYTES
    r = await upload(client, bomb)
    assert r.status_code == 422 and r.json()["error"]["code"] == "FILE_INVALID"
    many = rezip(base, {f"xl/f{i}.xml": b"" for i in range(101)})
    r = await upload(client, many)
    assert r.status_code == 422 and r.json()["error"]["code"] == "FILE_INVALID"


async def test_file_too_large(client):
    as_guest(client)
    big = b"PK\x03\x04" + b"\0" * (service.MAX_BYTES + 10)
    r = await upload(client, big)
    assert r.status_code == 413 and r.json()["error"]["code"] == "FILE_TOO_LARGE"


async def test_rate_limit(client):
    as_guest(client)
    data = workbook([("ABC123", None)])
    codes = [(await upload(client, data)).status_code for _ in range(11)]
    assert codes[:10] == [200] * 10 and codes[10] == 429
