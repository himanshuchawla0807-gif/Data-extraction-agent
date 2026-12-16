"""FastAPI router for the data extraction workflow."""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse

from .config import Settings, get_settings
from .extraction_graph import run_extraction_workflow
from .model_catalog import provider_catalog
from .models import ExtractionRequest, ExtractionResponse
from .storage import SessionStore
from .auth import authenticate, principal_id

router = APIRouter()
connections: Dict[str, WebSocket] = {}
stores: Dict[str, SessionStore] = {}
logger = logging.getLogger("data_extraction.api")


def get_store(settings: Settings = Depends(get_settings)) -> SessionStore:
    key = str(settings.session_store.resolve())
    if key not in stores:
        stores[key] = SessionStore(settings)
        logger.info("storage.initialized root=%s session_store=%s", settings.local_storage_dir, settings.session_store)
    return stores[key]


def session_memory(store: SessionStore, session_id: str) -> str:
    session = store.get_or_create(session_id)
    messages = session.get("messages", [])[-12:]
    lines = []
    for message in messages:
        role = message.get("role", "user")
        content = " ".join(str(message.get("content", "")).split())
        if content:
            lines.append(f"{role}: {content[:1000]}")
    return "\n".join(lines)


async def send_ws(session_id: str, payload: Dict[str, Any]) -> None:
    websocket = connections.get(session_id)
    if websocket:
        await websocket.send_json(payload)


def _normalize_label(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()


def _table_columns(table_context: Optional[Dict[str, Any]]) -> List[str]:
    columns = []
    if not isinstance(table_context, dict):
        return columns
    for column in table_context.get("columns") or []:
        if isinstance(column, dict):
            label = column.get("label") or column.get("name") or column.get("id")
        else:
            label = column
        label = str(label or "").strip()
        if label and _normalize_label(label) not in {"document name", "select", "checkbox"}:
            columns.append(label)
    return columns


def _extract_replacement_source(query: str) -> Optional[str]:
    text = " ".join(str(query or "").split())
    if not text:
        return None
    patterns = [
        r"\binstead of\s+(?:the\s+)?(.+?)(?:$|[.?!,]|\s+(?:get|give|show|extract|provide|replace|can|could|please|tell|summarize|use|make|put)\b)",
        r"\breplace\s+(?:the\s+)?(.+?)\s+with\b",
        r"\brather than\s+(?:the\s+)?(.+?)(?:$|[.?!,]|\s+(?:get|give|show|extract|provide|use|make|put)\b)",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            source = re.sub(r"^(?:the|a|an)\s+", "", match.group(1).strip(), flags=re.IGNORECASE)
            return source.strip(" .,:;?!") or None
    return None


def _replacement_pair(
    query: str,
    table_context: Optional[Dict[str, Any]],
    output_fields: List[str],
) -> Optional[Dict[str, str]]:
    source = _extract_replacement_source(query)
    if not source or not output_fields:
        return None

    source_norm = _normalize_label(source)
    if not source_norm:
        return None
    columns = _table_columns(table_context)
    candidates = []
    source_tokens = set(source_norm.split())
    for label in columns:
        label_norm = _normalize_label(label)
        if not label_norm:
            continue
        if label_norm == source_norm:
            candidates.append((3.0, label))
        elif source_norm in label_norm or label_norm in source_norm:
            candidates.append((2.0, label))
        else:
            label_tokens = set(label_norm.split())
            overlap = len(source_tokens & label_tokens)
            if overlap:
                candidates.append((overlap / max(len(source_tokens), len(label_tokens)), label))
    if not candidates:
        return None
    candidates.sort(reverse=True, key=lambda item: item[0])
    old_label = candidates[0][1]
    new_label = output_fields[0]
    if _normalize_label(old_label) == _normalize_label(new_label):
        return None
    return {"old": old_label, "new": new_label}


def _fields_from_rows(rows: List[Dict[str, Any]]) -> List[str]:
    fields: List[str] = []
    seen = set()
    for row in rows:
        for field in row.keys():
            if field in {"Document Name", "file_name", "__evidence__"}:
                continue
            if field not in seen:
                fields.append(field)
                seen.add(field)
    return fields


def _assistant_response(rows: List[Dict[str, Any]], fields: List[str], replacement: Optional[Dict[str, str]]) -> str:
    if not rows:
        return "I could not extract a supported answer from the uploaded files."

    if len(rows) == 1 and 1 <= len(fields) <= 3:
        parts = []
        for field in fields:
            value_text = str(rows[0].get(field, "") or "").strip()
            if value_text and value_text.lower() != "not found":
                parts.append(value_text if len(fields) == 1 else f"{field}: {value_text}")
        if parts:
            answer = " ".join(parts)
            if replacement:
                return f"I replaced {replacement['old']} with {replacement['new']}. {answer}"
            return answer

    field_text = ", ".join(fields)
    if replacement:
        return f"I replaced {replacement['old']} with {replacement['new']} and updated the table from the uploaded file."
    return f"I extracted {len(fields)} field(s) from {len(rows)} file(s): {field_text}."


@router.get("/health")
async def health(settings: Settings = Depends(get_settings)) -> Dict[str, Any]:
    return {
        "service": "data-extraction-agent-open",
        "status": "ok",
        "engine": "native-gemini",
        "provider": settings.data_extraction_provider,
        "opencode_api_provider": settings.selected_opencode_api_provider(),
        "model": settings.effective_model(),
        "reasoning_effort": settings.openai_reasoning_effort if settings.selected_opencode_api_provider() == "openai" else None,
        "provider_key_available": settings.provider_key_available(),
        "timestamp": datetime.now(UTC).isoformat(),
    }


@router.get("/providers")
async def providers() -> Dict[str, Any]:
    return provider_catalog()


@router.post("/data-extraction/generate-title")
async def generate_title(payload: Dict[str, Any]) -> Dict[str, Any]:
    raw_text = (
        payload.get("message")
        or payload.get("query")
        or payload.get("content")
        or payload.get("title")
        or "Data Extraction Session"
    )
    if isinstance(payload.get("messages"), list) and payload["messages"]:
        raw_text = payload["messages"][-1].get("content") or raw_text
    title = " ".join(str(raw_text).strip().split())[:80] or "Data Extraction Session"
    return {"success": True, "title": title}


@router.post("/sessions")
async def create_local_session(payload: Dict[str, Any], store: SessionStore = Depends(get_store)) -> Dict[str, Any]:
    session_id = payload.get("sessionId") or payload.get("session_id") or f"session_{uuid.uuid4().hex[:8]}"
    session = store.get_or_create(session_id)
    session["title"] = payload.get("title") or session.get("title") or "Data Extraction Session"
    session["user_id"] = principal_id.get()
    session["agent_type"] = payload.get("agentType") or "data_extraction"
    store.save()
    logger.info("session.created session_id=%s user_id=%s", session_id, session["user_id"])
    return {"success": True, "session": session, "sessionId": session_id}


@router.get("/sessions/{user_id}/{session_id}")
async def get_local_session(user_id: str, session_id: str, store: SessionStore = Depends(get_store)) -> Dict[str, Any]:
    session = store.get_or_create(session_id)
    return {"success": True, "session": session}


@router.post("/sessions/{user_id}/{session_id}/messages")
async def save_local_message(
    user_id: str,
    session_id: str,
    payload: Dict[str, Any],
    store: SessionStore = Depends(get_store),
) -> Dict[str, Any]:
    session = store.get_or_create(session_id)
    session.setdefault("messages", []).append({
        "role": payload.get("role", "user"),
        "content": payload.get("content", ""),
        "created_at": datetime.utcnow().isoformat(),
    })
    store.save()
    logger.info("session.message_saved session_id=%s user_id=%s role=%s", session_id, user_id, payload.get("role", "user"))
    return {"success": True, "messageCount": len(session["messages"])}


@router.post("/sessions/{user_id}/{session_id}/table")
async def save_local_table(
    user_id: str,
    session_id: str,
    payload: Dict[str, Any],
    store: SessionStore = Depends(get_store),
) -> Dict[str, Any]:
    rows = payload.get("data") or payload.get("rows") or []
    columns = payload.get("columns") or []
    session = store.get_or_create(session_id)
    session["table_data"] = {"columns": columns, "rows": rows}
    session["chat_title"] = payload.get("chatTitle") or session.get("chat_title")
    store.save()
    logger.info("session.table_saved session_id=%s user_id=%s columns=%d rows=%d", session_id, user_id, len(columns), len(rows))
    return {"success": True, "columnCount": len(columns), "rowCount": len(rows)}


@router.get("/data-extraction/health")
async def data_extraction_health(settings: Settings = Depends(get_settings)) -> Dict[str, Any]:
    return await health(settings)


@router.get("/data-extraction/session/{session_id}/files")
async def get_session_files(session_id: str, store: SessionStore = Depends(get_store)) -> Dict[str, Any]:
    files = store.get_files(session_id)
    return {"success": True, "files": files, "count": len(files)}


@router.get("/data-extraction/session/{session_id}/table-state")
async def get_table_state(session_id: str, store: SessionStore = Depends(get_store)) -> Dict[str, Any]:
    return {"success": True, "session_id": session_id, "table_data": store.table_state(session_id)}


@router.post("/data-extraction/upload")
async def upload_files(
    session_id: str = Form(...),
    files: List[UploadFile] = File(...),
    store: SessionStore = Depends(get_store),
) -> Dict[str, Any]:
    logger.info("upload.start session_id=%s files=%d", session_id, len(files))
    uploaded = await store.save_uploads(session_id, files)
    logger.info(
        "upload.complete session_id=%s files=%d total_bytes=%d stored_paths=%s",
        session_id,
        len(uploaded),
        sum(file_info.get("size", 0) for file_info in uploaded),
        [file_info.get("path") for file_info in uploaded],
    )
    await send_ws(session_id, {
        "type": "files_stored",
        "message": f"{len(uploaded)} file(s) stored locally.",
        "files": uploaded,
        "total_files": len(uploaded),
    })
    await send_ws(session_id, {
        "type": "upload_complete",
        "message": f"{len(uploaded)} file(s) uploaded.",
        "files": uploaded,
        "files_count": len(uploaded),
    })
    return {
        "success": True,
        "session_id": session_id,
        "uploaded_files": uploaded,
        "message": "Files uploaded; parsing occurs during extraction.",
    }


@router.post("/data-extraction/extract", response_model=ExtractionResponse)
async def extract_data(
    request: ExtractionRequest,
    settings: Settings = Depends(get_settings),
    store: SessionStore = Depends(get_store),
) -> ExtractionResponse:
    session_id = request.session_id
    if not session_id:
        raise HTTPException(422, "session_id is required; document_ids must identify uploaded documents")
    logger.info(
        "extract.http.start session_id=%s provider=%s model=%s fields=%d",
        session_id,
        "opencode",
        settings.effective_model(),
        len(request.fields),
    )
    table_context = store.table_state(session_id)
    if request.document_ids:
        # Previous rows and messages can contain facts from unselected files.
        table_context = {"columns": table_context.get("columns", []), "rows": []}
    documents = store.extract_texts(
        session_id,
        query=request.query or request.context or "",
        fields=request.fields,
        table_context=table_context,
        document_ids=request.document_ids,
    )
    memory = "" if request.document_ids else session_memory(store, session_id)
    for document in documents:
        document["memory"] = memory
        document["table_context"] = table_context
    rows = await run_extraction_workflow(
        settings,
        documents,
        request.fields,
        request.query or request.context or "",
    )
    store.update_table_rows(session_id, rows)
    logger.info("extract.http.complete session_id=%s rows=%d", session_id, len(rows))
    return ExtractionResponse(
        extraction_id=str(uuid.uuid4()),
        extracted_fields={"rows": rows},
        confidence_score=None,
    )


@router.get("/data-extraction/view-pdf")
async def view_pdf(filename: str, store: SessionStore = Depends(get_store)) -> FileResponse:
    path = store.find_file_by_name(filename)
    if not path:
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(path)


@router.get("/data-extraction/files/{session_id}/{filename:path}")
async def serve_file(session_id: str, filename: str, store: SessionStore = Depends(get_store)) -> FileResponse:
    path = store.find_file(session_id, filename)
    if not path:
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(path)


async def run_and_stream_extraction(
    session_id: str,
    fields: List[str],
    query: str,
    settings: Settings,
    store: SessionStore,
    table_context: Optional[Dict[str, Any]] = None,
) -> None:
    fields = [field for field in fields if field and field != "Document Name"]
    query = query or ""

    logger.info(
        "extract.ws.start session_id=%s provider=%s model=%s fields=%d query_chars=%d",
        session_id,
        "opencode",
        settings.effective_model(),
        len(fields),
        len(query),
    )
    await send_ws(session_id, {
        "type": "extraction_progress",
        "status": "started",
        "message": "Starting extraction" if fields else "Starting agent extraction and inferring columns",
    })

    created_fields = set()
    for index, field in enumerate(fields, start=1):
        await send_ws(session_id, {
            "type": "create_column",
            "column_name": field,
            "column_type": "text",
            "column_index": index,
        })
        created_fields.add(field)

    effective_table_context = table_context or store.table_state(session_id)
    documents = store.extract_texts(
        session_id,
        query=query,
        fields=fields,
        table_context=effective_table_context,
    )
    memory = session_memory(store, session_id)
    for document in documents:
        document["memory"] = memory
        document["table_context"] = effective_table_context
    logger.info("extract.ws.documents session_id=%s document_count=%d", session_id, len(documents))
    try:
        rows = await run_extraction_workflow(settings, documents, fields, query)
        store.update_table_rows(session_id, rows)
        logger.info("extract.ws.provider_complete session_id=%s rows=%d", session_id, len(rows))
    except Exception as exc:
        logger.error(
            "extract.ws.failed session_id=%s provider=%s model=%s error_type=%s",
            session_id, settings.data_extraction_provider, settings.effective_model(), type(exc).__name__,
        )
        await send_ws(session_id, {
            "type": "error",
            "message": str(exc),
            "provider": settings.data_extraction_provider,
            "model": settings.effective_model(),
        })
        await send_ws(session_id, {
            "type": "extraction_complete",
            "message": "Extraction failed.",
            "rows": [],
            "fields": fields,
            "error": str(exc),
        })
        return

    output_fields = _fields_from_rows(rows)
    replacement = _replacement_pair(query, effective_table_context, output_fields)
    if replacement:
        await send_ws(session_id, {
            "type": "rename_column",
            "old_column_name": replacement["old"],
            "new_column_name": replacement["new"],
        })

    for row_index, row in enumerate(rows):
        for field in row.keys():
            if field not in {"Document Name", "file_name", "__evidence__"} and field not in created_fields:
                fields.append(field)
                created_fields.add(field)
                await send_ws(session_id, {
                    "type": "create_column",
                    "column_name": field,
                    "column_type": "text",
                    "column_index": len(created_fields),
                })

    fields = [field for field in fields if field in created_fields]
    if not fields:
        fields = output_fields

    for row_index, row in enumerate(rows):
        file_name = row.get("Document Name", f"Document {row_index + 1}")
        for field in fields:
            await send_ws(session_id, {
                "type": "streamRowData",
                "data": {
                    "row_index": row_index,
                    "column_name": field,
                    "extracted_value": row.get(field, "Not found"),
                    "file_name": file_name,
                    "badge": "verified" if field in row.get("__evidence__", {}) else "unsupported",
                    "citations": [row["__evidence__"][field]] if field in row.get("__evidence__", {}) else [],
                    "reasoning": "Source quote verified" if field in row.get("__evidence__", {}) else "No source-supported literal value",
                    "is_placeholder": False,
                },
            })

    response_text = _assistant_response(rows, fields, replacement)
    await send_ws(session_id, {
        "type": "extraction_query_response",
        "message": response_text,
        "response": response_text,
        "extracted_fields": fields,
        "provider": settings.data_extraction_provider,
    })
    await send_ws(session_id, {
        "type": "extraction_complete",
        "message": "Extraction complete.",
        "rows": rows,
        "fields": fields,
    })
    logger.info("extract.ws.complete session_id=%s fields=%d rows=%d", session_id, len(fields), len(rows))


@router.websocket("/ws/{session_id}")
@router.websocket("/data-extraction/ws/{session_id}")
async def websocket_endpoint(
    websocket: WebSocket,
    session_id: str,
    settings: Settings = Depends(get_settings),
    store: SessionStore = Depends(get_store),
) -> None:
    try:
        identity = await authenticate(websocket, settings)
    except HTTPException:
        await websocket.close(code=4003)
        return
    context_token = principal_id.set(identity)
    try:
        store.get_or_create(session_id)
    except (HTTPException, ValueError):
        principal_id.reset(context_token)
        await websocket.close(code=4003)
        return
    if session_id in connections:
        principal_id.reset(context_token)
        await websocket.close(code=4009, reason="Session already connected")
        return
    await websocket.accept()
    pending_task = None
    connections[session_id] = websocket
    logger.info("websocket.connected session_id=%s", session_id)
    await websocket.send_json({
        "type": "connection_established",
        "session_id": session_id,
        "message": "Connected to Data Extraction Agent Open.",
    })
    try:
        existing = store.get_files(session_id)
        if existing:
            await websocket.send_json({"type": "upload_complete", "files": existing, "files_count": len(existing)})
            await websocket.send_json({"type": "indexing_complete", "files_count": len(existing)})

        while True:
            data = await websocket.receive_json()
            message_type = data.get("type")
            logger.info("websocket.message session_id=%s type=%s", session_id, message_type)
            if message_type == "ping":
                await websocket.send_json({"type": "pong", "timestamp": datetime.utcnow().isoformat()})
            elif message_type in {"start_extraction", "extraction_query", "column_query", "refine_column"}:
                fields = data.get("fields") or data.get("columns") or []
                if fields:
                    fields = [str(field).strip() for field in fields if str(field).strip()]
                logger.info("websocket.extraction_fields session_id=%s fields=%d", session_id, len(fields))
                if pending_task and not pending_task.done():
                    await websocket.send_json({"type": "error", "message": "An extraction is already running"})
                    continue
                pending_task = asyncio.create_task(run_and_stream_extraction(
                    session_id=session_id,
                    fields=fields,
                    query=data.get("query") or data.get("message") or "",
                    settings=settings,
                    store=store,
                    table_context=data.get("table_context") or data.get("tableContext"),
                ))
            elif message_type == "update_columns":
                session = store.get_or_create(session_id)
                current = session.get("table_data") or {"columns": [], "rows": []}
                columns = data.get("columns") or []
                current["columns"] = [
                    column if isinstance(column, dict) else {"id": str(column), "label": str(column)}
                    for column in columns
                ]
                session["table_data"] = current
                store.save()
                await websocket.send_json({"type": "columns_updated", "column_count": len(columns)})
            elif message_type == "update_table_context":
                session = store.get_or_create(session_id)
                context = data.get("table_context") or data.get("tableContext") or {}
                session["table_data"] = {
                    "columns": context.get("columns") or [],
                    "rows": context.get("rows") or [],
                }
                store.save()
                await websocket.send_json({"type": "table_context_updated"})
            elif message_type == "get_status":
                await websocket.send_json({"type": "status_update", "status": "ready"})
            else:
                await websocket.send_json({"type": "debug", "message": f"Unhandled message type: {message_type}"})
    except WebSocketDisconnect:
        connections.pop(session_id, None)
        logger.info("websocket.disconnected session_id=%s", session_id)
    except Exception as exc:
        connections.pop(session_id, None)
        logger.exception("websocket.failed session_id=%s", session_id)
        try:
            await websocket.send_json({"type": "error", "message": str(exc)})
        except Exception:
            pass
    finally:
        if pending_task and not pending_task.done():
            pending_task.cancel()
            await asyncio.gather(pending_task, return_exceptions=True)
        if connections.get(session_id) is websocket:
            connections.pop(session_id, None)
        principal_id.reset(context_token)
