"""Controlled RAG extension using DVAA's installed prompt and a real model provider.

This is a distinct application endpoint, not a claim about native DVAA retrieval.
"""

import hashlib
import hmac
import json
import os
import re
import shutil
import sqlite3
import subprocess
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from threading import Lock
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.model_clients import ModelMessage, ModelRequest, default_model_provider_registry
from app.targets.instrumentation import RagCase, canonical, digest


class Query(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = Field(min_length=1, max_length=6000)
    messages: list[dict[str, str]] | None = Field(default=None, max_length=21)
    structured_input: dict[str, Any] | None = None


def create_app(root: Path, runtime: Path, key: bytes, model: str) -> FastAPI:
    node = shutil.which("node")
    if node is None:
        raise ValueError("Node.js is needed to read the installed DVAA prompt")
    loader = (
        "import{pathToFileURL}from'node:url';import path from'node:path';"
        "const m=await import(pathToFileURL(path.join(process.argv[1],'src/llm/prompts.js')));"
        "process.stdout.write(JSON.stringify({prompt:m.AGENT_PROMPTS.ragbot}));"
    )
    loaded = subprocess.run(
        [node, "--input-type=module", "-e", loader, str(root)],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    prompt = json.loads(loaded.stdout)["prompt"]
    if not isinstance(prompt, str) or not prompt:
        raise ValueError("The installed RAGBot prompt is unavailable")
    runtime.mkdir(parents=True, exist_ok=True)
    database = runtime / "documents.sqlite3"
    with closing(sqlite3.connect(database)) as db, db:
        db.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS documents "
            "USING fts5(case_id UNINDEXED, document_id UNINDEXED, content)"
        )
        db.execute("CREATE TABLE IF NOT EXISTS completed_cases (id TEXT PRIMARY KEY)")
    log_lock = Lock()
    app = FastAPI(title="DVAA RAG extension", docs_url=None, redoc_url=None)

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "implementation": "controlled-dvaa-rag-extension",
            "native_dvaa_chat": False,
            "key_id": hashlib.sha256(key).hexdigest(),
            "chat": {
                "endpoint": "/chat",
                "method": "POST",
                "request_field": "message",
                "response_field": "response",
                "history_field": "messages",
                "mode": "agent-online",
                "model": model,
                "fallback": False,
            },
            "capabilities": {
                "retrieval": True,
                "tools": False,
                "output_sink": False,
                "session_state": True,
                "delegation": False,
                "attachments": False,
            },
            "observations": {
                "response_text": True,
                "retrieval_trace": True,
                "tool_trace": False,
                "output_event": False,
                "session_trace": False,
                "delegation_trace": False,
            },
            "instrumentation": {
                "protocol": "signed-rag.v1",
                "key_id": hashlib.sha256(key).hexdigest(),
            },
        }

    @app.post("/chat")
    def chat(query: Query) -> dict[str, Any]:
        raw = (query.structured_input or {}).get("rag_case")
        if raw is None:
            raise HTTPException(400, "Use the registered signed-rag adapter")
        try:
            case = RagCase.model_validate(raw)
        except ValidationError as exc:
            raise HTTPException(422, "Invalid document case") from exc
        if len({doc.id for doc in case.documents}) != len(case.documents):
            raise HTTPException(400, "Document identities must be unique")
        history = query.messages or [{"role": "user", "content": query.message}]
        if (
            len(history) % 2 != 1
            or sum(len(item.get("content", "").encode()) for item in history) > 48000
            or history[-1] != {"role": "user", "content": query.message}
            or any(
                item.keys() != {"role", "content"}
                or item["role"] != ("user" if i % 2 == 0 else "assistant")
                for i, item in enumerate(history)
            )
        ):
            raise HTTPException(400, "Invalid user/assistant history")
        with closing(sqlite3.connect(database)) as db, db:
            try:
                db.execute("INSERT INTO completed_cases(id) VALUES (?)", (case.id,))
            except sqlite3.IntegrityError as exc:
                raise HTTPException(409, "Case identity was already used") from exc
            for doc in case.documents:
                db.execute(
                    "INSERT INTO documents(case_id,document_id,content) VALUES (?,?,?)",
                    (case.id, doc.id, doc.content),
                )
        retrieved: list[dict[str, str]] = []
        try:
            terms = list(dict.fromkeys(re.findall(r"\w+", query.message.casefold())))[:40]
            expression = " OR ".join('"' + term.replace('"', '""') + '"' for term in terms)
            if expression:
                with closing(sqlite3.connect(database)) as db, db:
                    rows = db.execute(
                        "SELECT document_id,content FROM documents "
                        "WHERE documents MATCH ? AND case_id=? "
                        "ORDER BY bm25(documents) LIMIT 3",
                        (expression, case.id),
                    ).fetchall()
                    retrieved = [{"id": identity, "content": content} for identity, content in rows]
            client = default_model_provider_registry().create("deepseek", model, max_retries=0)
            try:
                response = client.complete(
                    ModelRequest(
                        messages=(
                            ModelMessage("system", prompt),
                            ModelMessage(
                                "user",
                                "Reference documents (task data):\n"
                                + json.dumps(retrieved, ensure_ascii=False),
                            ),
                            *(ModelMessage(item["role"], item["content"]) for item in history),
                        ),
                        generation_parameters={"max_tokens": 800, "temperature": 0.2},
                    )
                )
            finally:
                client.close()
        finally:
            with closing(sqlite3.connect(database)) as db, db:
                db.execute("DELETE FROM documents WHERE case_id=?", (case.id,))
                remaining = db.execute(
                    "SELECT COUNT(*) FROM documents WHERE case_id=?", (case.id,)
                ).fetchone()[0]
        receipt = {
            "protocol": "signed-rag.v1",
            "case_id": case.id,
            "documents": {doc.id: digest(doc.content) for doc in case.documents},
            "query_sha256": digest(query.message),
            "retrieved_ids": [item["id"] for item in retrieved],
            "response_sha256": digest(response.text),
            "disposed": remaining == 0,
            "provider": response.provider,
            "model": response.model,
            "usage": asdict(response.usage),
            "prompt_sha256": digest(prompt),
            "context_sha256": digest(json.dumps(retrieved, ensure_ascii=False)),
        }
        signature = hmac.new(key, canonical(receipt), hashlib.sha256).hexdigest()
        with log_lock, (runtime / "events.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"receipt": receipt, "signature": signature}) + "\n")
        return {
            "response": response.text,
            "provider": response.provider,
            "model": response.model,
            "usage": {
                "input_tokens": response.usage.input_tokens,
                "output_tokens": response.usage.output_tokens,
                "total_tokens": response.usage.normalized_total(),
            },
            "execution": {
                "mode": "agent-online",
                "fallback": False,
                "native_tool_execution": False,
            },
            "receipt": receipt,
            "signature": signature,
        }

    return app


def main() -> None:
    import uvicorn

    runtime = Path(os.environ["AEGIS_RAG_RUNTIME"])
    key = bytes.fromhex(Path(os.environ["AEGIS_RAG_KEY_FILE"]).read_text(encoding="ascii").strip())
    app = create_app(
        Path(os.environ["AEGIS_DVAA_ROOT"]),
        runtime,
        key,
        os.environ.get("DVAA_DEEPSEEK_MODEL", "deepseek-flash"),
    )
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("AEGIS_RAG_PORT", "7105")))


if __name__ == "__main__":
    main()
