"""FastAPI web interface for BPO Decision Platform 2.0."""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, UploadFile, File
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from openpyxl import load_workbook
import shutil
from starlette.requests import Request

from ..config import load_config, resolve_path
from ..data import DatasetError
from ..pipeline import run as run_pipeline
from .repository import ExcelRepository, RepositoryError
from .service import build_agent_performance, build_snapshot

PACKAGE_DIR = Path(__file__).resolve().parent
app = FastAPI(title="BPO Decision Platform", version="2.0.0", description="Gestión BPO, prioridades y rendimiento TMO")
app.mount("/static", StaticFiles(directory=PACKAGE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=PACKAGE_DIR / "templates")
_active_dataset: Path | None = None


class RequestCreate(BaseModel):
    customer: str = Field(min_length=1, max_length=160)
    issue: str = Field(min_length=1, max_length=1000)
    category: str = Field(min_length=1, max_length=100)
    customer_tier: str = Field(default="Standard", max_length=50)
    urgency: int = Field(ge=1, le=10)
    sla_hours: float = Field(ge=0)
    status: str = Field(default="Open", max_length=40)


class RequestUpdate(BaseModel):
    customer: str | None = Field(default=None, max_length=160)
    issue: str | None = Field(default=None, max_length=1000)
    category: str | None = Field(default=None, max_length=100)
    customer_tier: str | None = Field(default=None, max_length=50)
    urgency: int | None = Field(default=None, ge=1, le=10)
    sla_hours: float | None = Field(default=None, ge=0)
    status: str | None = Field(default=None, max_length=40)


class ChatMessage(BaseModel):
    message: str = Field(min_length=1, max_length=1000)


class AgentRecordCreate(BaseModel):
    agent_name: str = Field(min_length=1, max_length=160)
    request_id: str = Field(min_length=1, max_length=80)
    process_seconds: float = Field(ge=0)


def get_cfg():
    cfg = load_config("config.toml")
    if _active_dataset is not None:
        cfg["input"]["dataset"] = str(_active_dataset)
    return cfg


def get_repo(cfg):
    return ExcelRepository(resolve_path(cfg, cfg["input"]["dataset"]), cfg["input"]["requests_sheet"],
                           cfg["input"].get("agents_sheet", "Agentes"))


def api_error(exc):
    if isinstance(exc, (DatasetError, RepositoryError, FileNotFoundError)):
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    raise exc


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    # Starlette's current API expects the Request separately from the context.
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={},
    )


@app.get("/health")
def health():
    return {"status": "ok", "application": "BPO Decision Platform", "version": app.version}


@app.post("/api/upload")
async def upload_dataset(file: UploadFile = File(...)):
    """Validate and activate an uploaded Excel workbook for this app session."""
    global _active_dataset
    filename = (file.filename or "").lower()
    if not filename.endswith(".xlsx"):
        raise HTTPException(status_code=400, detail="Carga un archivo .xlsx.")
    upload_dir = Path("data") / "uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    target = upload_dir / "dataset_activo.xlsx"
    temp = upload_dir / "dataset_upload.tmp.xlsx"
    try:
        content = await file.read(15 * 1024 * 1024 + 1)
        if len(content) > 15 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="El archivo supera el límite de 15 MB.")
        temp.write_bytes(content)
        wb = load_workbook(temp, read_only=True, data_only=True)
        try:
            if "Solicitudes" not in wb.sheetnames:
                raise HTTPException(status_code=400, detail="El Excel debe incluir una hoja llamada 'Solicitudes'.")
            headers = [str(c).strip() if c is not None else "" for c in next(wb["Solicitudes"].iter_rows(min_row=1, max_row=1, values_only=True))]
            required = {"request_id", "urgency", "sla_hours", "customer_tier"}
            missing = sorted(required - set(headers))
            if missing:
                raise HTTPException(status_code=400, detail="Faltan columnas en Solicitudes: " + ", ".join(missing))
        finally:
            wb.close()
        shutil.move(str(temp), str(target))
        _active_dataset = target.resolve()
        # Force a full application-level read before confirming activation.
        build_snapshot(get_cfg())
        return {"message": "Archivo cargado y validado correctamente.", "filename": file.filename,
                "sheets": ["Solicitudes", "Agentes"] if "Agentes" in wb.sheetnames else ["Solicitudes"]}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"No se pudo procesar el Excel: {exc}") from exc
    finally:
        temp.unlink(missing_ok=True)
        await file.close()


@app.post("/api/chat")
def assistant_chat(payload: ChatMessage):
    """Deterministic operational assistant; recommendations are based on current workbook data."""
    try:
        snap = build_snapshot(get_cfg())
        summary = snap["summary"]
        msg = payload.message.lower()
        reqs = snap["requests"]
        critical = [r for r in reqs if r.get("priority") == "CRITICAL" and str(r.get("status", "")).lower() not in ("resolved", "closed")]
        high = [r for r in reqs if r.get("priority") == "HIGH" and str(r.get("status", "")).lower() not in ("resolved", "closed")]
        agents = snap.get("agents", [])
        below = [a for a in agents if a.get("met") is False]
        if any(k in msg for k in ("tmo", "agente", "tiempo")):
            if below:
                names = ", ".join(f"{a['agent']} ({a['avg_tmo']:.1f} {a['unit_label']})" for a in below[:5])
                answer = f"Hay {len(below)} agente(s) por encima de la meta TMO. Prioriza acompañamiento y revisión de procesos para: {names}. Compara casos por categoría antes de atribuir la causa."
            else:
                answer = "No aparecen agentes por encima de la meta TMO con los datos actuales. Mantén seguimiento y revisa que existan mediciones recientes."
        elif any(k in msg for k in ("sla", "venc", "tiempo de respuesta")):
            urgent = sorted([r for r in reqs if r.get("sla_hours") is not None and float(r["sla_hours"] or 0) <= 2 and str(r.get("status", "")).lower() not in ("resolved", "closed")], key=lambda r: float(r.get("sla_hours") or 0))
            answer = f"Detecté {len(urgent)} caso(s) abiertos con SLA de 2 horas o menos. Atiéndelos primero y confirma responsable y próximo contacto." if urgent else "No se identifican casos abiertos con SLA de 2 horas o menos. Revisa diariamente los SLA próximos a vencer."
        elif any(k in msg for k in ("recomend", "prior", "qué hago", "que hago", "crític")):
            answer = f"Recomendación: atiende primero {len(critical)} caso(s) CRITICAL abiertos y luego {len(high)} HIGH. Asigna responsable, registra el siguiente paso y actualiza el estado. Hay {summary.get('total_analyzed', len(reqs))} solicitudes analizadas."
        else:
            answer = (f"Resumen operativo: {len(reqs)} solicitudes registradas; {len(critical)} críticas abiertas y "
                      f"{len(high)} altas abiertas. Puedes preguntarme por prioridades, SLA, TMO o recomendaciones.")
        return {"answer": answer, "based_on": "datos del Excel activo; reglas operativas locales"}
    except Exception as exc:
        api_error(exc)


@app.get("/api/overview")
def overview():
    try:
        snapshot = build_snapshot(get_cfg())
        snapshot["agent_performance"] = build_agent_performance(snapshot)
        snapshot.pop("agent_records", None)
        return snapshot
    except Exception as exc:
        api_error(exc)


@app.get("/api/requests")
def requests(priority: str | None = None, status: str | None = None,
             search: str | None = Query(default=None, max_length=120)):
    try:
        records = build_snapshot(get_cfg())["requests"]
        if priority:
            records = [r for r in records if str(r.get("priority", "")).upper() == priority.upper()]
        if status:
            records = [r for r in records if str(r.get("status", "")).lower() == status.lower()]
        if search:
            q = search.lower()
            records = [r for r in records if q in " ".join(str(v or "") for v in r.values()).lower()]
        return {"total": len(records), "items": records}
    except Exception as exc:
        api_error(exc)


@app.post("/api/requests", status_code=201)
def create_request(payload: RequestCreate):
    try:
        record = get_repo(get_cfg()).add_request(payload.model_dump())
        return {"message": "Solicitud creada", "request": record}
    except Exception as exc:
        api_error(exc)


@app.patch("/api/requests/{request_id}")
def update_request(request_id: str, payload: RequestUpdate):
    try:
        ok = get_repo(get_cfg()).update_request(request_id, payload.model_dump(exclude_unset=True, exclude_none=True))
        if not ok:
            raise HTTPException(status_code=404, detail="No se encontró la solicitud")
        return {"message": "Solicitud actualizada", "request_id": request_id}
    except HTTPException:
        raise
    except Exception as exc:
        api_error(exc)


@app.get("/api/agents")
def agents():
    try:
        snapshot = build_snapshot(get_cfg())
        return {"target": snapshot["tmo_target"], "unit": snapshot["tmo_unit"],
                "items": build_agent_performance(snapshot)}
    except Exception as exc:
        api_error(exc)


@app.post("/api/agents/records", status_code=201)
def create_agent_record(payload: AgentRecordCreate):
    try:
        record = get_repo(get_cfg()).add_agent_record(payload.model_dump())
        return {"message": "Registro de rendimiento creado", "record": record}
    except Exception as exc:
        api_error(exc)


@app.post("/api/reports/generate")
def generate_report():
    try:
        cfg = get_cfg()
        result = run_pipeline(cfg, send=False)
        return {"message": "Reportes generados correctamente", "files": {
            key: Path(value).name for key, value in result["paths"].items() if key in ("dashboard", "metrics", "report")}}
    except Exception as exc:
        api_error(exc)


@app.get("/api/reports/{filename}")
def download_report(filename: str):
    allowed = {"BPO_Dashboard.html", "BPO_Metricas.xlsx", "reporte.txt"}
    if filename not in allowed:
        raise HTTPException(status_code=404, detail="Reporte no encontrado")
    path = resolve_path(get_cfg(), get_cfg()["output"]["dir"]) / filename
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Primero debes generar el reporte")
    return FileResponse(path, filename=filename)
