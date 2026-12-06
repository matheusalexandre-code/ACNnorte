import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from urllib.parse import parse_qs, urlparse

import pytest

import src.storage_manager as storage
import src.sync_queue as sync_queue
import src.xano_sync as xano_sync


class MockXanoDB:
    def __init__(self):
        self.clients = {}
        self.visits = {}
        self.photos = {}
        self.files = {}
        self.users = {}
        self.requests = []
        self.report_unsupported = False
        self.finalize_fails = False
        self._cid = 1
        self._vid = 1
        self._pid = 1
        self._uid = 100
        self.lock = threading.Lock()

    def reset(self):
        with self.lock:
            self.clients.clear()
            self.visits.clear()
            self.photos.clear()
            self.files.clear()
            self.users.clear()
            self.requests.clear()
            self.report_unsupported = False
            self.finalize_fails = False
            self._cid = 1
            self._vid = 1
            self._pid = 1
            self._uid = 100


DB = MockXanoDB()


def _json(handler, status, payload):
    body = json.dumps(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _read_json_body(handler):
    length = int(handler.headers.get("Content-Length") or 0)
    raw = handler.rfile.read(length) if length else b""
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return {}


def _parse_multipart(handler):
    ctype = handler.headers.get("Content-Type") or ""
    if "multipart/form-data" not in ctype:
        return {}, {}
    # boundary
    boundary = None
    for part in ctype.split(";"):
        part = part.strip()
        if part.startswith("boundary="):
            boundary = part.split("=", 1)[1].strip().strip('"')
    if not boundary:
        return {}, {}
    length = int(handler.headers.get("Content-Length") or 0)
    raw = handler.rfile.read(length) if length else b""
    sep = ("--" + boundary).encode()
    fields = {}
    files = {}
    for chunk in raw.split(sep):
        if not chunk or chunk in (b"--\r\n", b"--", b"\r\n"):
            continue
        chunk = chunk.strip(b"\r\n")
        if chunk == b"--":
            continue
        header_blob, _, content = chunk.partition(b"\r\n\r\n")
        if not _:
            continue
        content = content.rstrip(b"\r\n")
        headers = header_blob.decode("utf-8", errors="ignore")
        name = None
        filename = None
        for line in headers.split("\r\n"):
            if line.lower().startswith("content-disposition"):
                for item in line.split(";"):
                    item = item.strip()
                    if item.startswith("name="):
                        name = item.split("=", 1)[1].strip().strip('"')
                    if item.startswith("filename="):
                        filename = item.split("=", 1)[1].strip().strip('"')
        if name is None:
            continue
        if filename is not None:
            files[name] = {"filename": filename, "content": content}
        else:
            fields[name] = content.decode("utf-8", errors="ignore")
    return fields, files


class Handler(BaseHTTPRequestHandler):
    server_version = "MockXano/1.0"

    def log_message(self, format, *args):
        return

    def _auth_ok(self):
        auth = self.headers.get("Authorization") or ""
        return auth.startswith("Bearer ") and len(auth) > 7

    def do_GET(self):
        parsed = urlparse(self.path)
        with DB.lock:
            DB.requests.append(("GET", parsed.path))
        if parsed.path.startswith("/vault/"):
            # Arquivos públicos (como o storage do Xano): sem autenticação.
            with DB.lock:
                content = DB.files.get(parsed.path)
            if content is None:
                return _json(self, 404, {"message": "Arquivo não encontrado"})
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return
        if not self._auth_ok():
            return _json(self, 401, {"message": "Unauthorized"})
        path = parsed.path.rstrip("/")
        qs = parse_qs(parsed.query)
        if path.endswith("/users"):
            with DB.lock:
                items = list(DB.users.values())
            return _json(self, 200, {"items": items, "curPage": 1, "nextPage": None, "pageTotal": 1})
        # /clients
        if path.endswith("/clients"):
            with DB.lock:
                items = list(DB.clients.values())
            return _json(self, 200, {"items": items, "curPage": 1, "nextPage": None, "pageTotal": 1})
        # /clients/{id}
        if "/clients/" in path:
            try:
                cid = int(path.rsplit("/", 1)[-1])
            except Exception:
                return _json(self, 404, {"message": "Not found"})
            with DB.lock:
                client = DB.clients.get(cid)
                if not client:
                    return _json(self, 404, {"message": "Cliente não encontrado"})
                visits = [v for v in DB.visits.values() if v.get("client_id") == cid]
            return _json(self, 200, {"client": client, "visits": visits})
        # /visits
        if path.endswith("/visits"):
            with DB.lock:
                items = list(DB.visits.values())
            client_id = qs.get("client_id", [None])[0]
            if client_id is not None:
                try:
                    items = [v for v in items if int(v.get("client_id")) == int(client_id)]
                except Exception:
                    pass
            return _json(self, 200, {"items": items, "curPage": 1, "nextPage": None, "pageTotal": 1})
        # /visits/{id}
        if "/visits/" in path:
            try:
                vid = int(path.rsplit("/", 1)[-1])
            except Exception:
                return _json(self, 404, {"message": "Not found"})
            with DB.lock:
                visit = DB.visits.get(vid)
                if not visit:
                    return _json(self, 404, {"message": "Visita não encontrada"})
                photos = [p for p in DB.photos.values() if p.get("visit_id") == vid]
            return _json(self, 200, {"visit": dict(visit), "photos": photos})
        # /photos
        if path.endswith("/photos"):
            visit_id = qs.get("visit_id", [None])[0]
            with DB.lock:
                items = list(DB.photos.values())
            if visit_id is not None:
                try:
                    items = [p for p in items if int(p.get("visit_id")) == int(visit_id)]
                except Exception:
                    pass
            return _json(self, 200, {"items": items, "curPage": 1, "nextPage": None, "pageTotal": 1})
        return _json(self, 404, {"message": "Not found"})

    def do_POST(self):
        with DB.lock:
            DB.requests.append(("POST", urlparse(self.path).path))
        if not self._auth_ok():
            return _json(self, 401, {"message": "Unauthorized"})
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")
        ctype = self.headers.get("Content-Type") or ""
        if "multipart/form-data" in ctype:
            body, files = _parse_multipart(self)
        else:
            body = _read_json_body(self)
            files = {}

        if path.endswith("/finalize") and "/visits/" in path:
            vid = int(path.split("/visits/", 1)[1].split("/", 1)[0])
            if DB.finalize_fails:
                return _json(self, 500, {"code": "ERROR_FATAL", "message": "O checklist de EPI precisa estar preenchido antes de finalizar."})
            with DB.lock:
                visit = DB.visits.get(vid)
                if not visit:
                    return _json(self, 404, {"message": "Visita não encontrada"})
                visit["status"] = "finalizado"
            return _json(self, 200, dict(visit))

        if path.endswith("/clients"):
            with DB.lock:
                cid = DB._cid
                DB._cid += 1
                record = {"id": cid, "active": True, **body}
                DB.clients[cid] = record
            return _json(self, 200, record)

        if path.endswith("/visits"):
            with DB.lock:
                client_id = int(body.get("client_id"))
                if client_id not in DB.clients:
                    return _json(self, 404, {"message": "Cliente não encontrado"})
                vid = DB._vid
                DB._vid += 1
                record = {
                    "id": vid,
                    "created_at": "2026-11-12T00:00:00Z",
                    "updated_at": "2026-11-12T00:00:00Z",
                    "client_id": client_id,
                    "user_id": body.get("user_id"),
                    "status": body.get("status", "rascunho"),
                    "visit_date": body.get("visit_date"),
                    "current_step": body.get("current_step", 1),
                    "checklist_epi": body.get("checklist_epi", {}),
                    "checklist_condicoes_gerais": body.get("checklist_condicoes_gerais", {}),
                    "checklist_incendio": body.get("checklist_incendio", {}),
                    "checklist_maquinas": body.get("checklist_maquinas", {}),
                    "checklist_documentacao": body.get("checklist_documentacao", {}),
                    "general_observations": body.get("general_observations", ""),
                }
                DB.visits[vid] = record
            return _json(self, 200, dict(record))

        if path.endswith("/photos"):
            visit_id = int(body.get("visit_id"))
            with DB.lock:
                if visit_id not in DB.visits:
                    return _json(self, 404, {"message": "Visita não encontrada"})
                pid = DB._pid
                DB._pid += 1
                image = files.get("image") or {}
                vault_path = f"/vault/{pid}_{image.get('filename','foto.jpg')}"
                DB.files[vault_path] = image.get("content", b"")
                record = {
                    "id": pid,
                    "visit_id": visit_id,
                    "caption": body.get("caption", ""),
                    "display_order": int(body.get("display_order") or 0),
                    "image": {
                        "path": vault_path,
                        "name": image.get("filename", "foto.jpg"),
                        "type": "image",
                        "size": len(image.get("content", b"")),
                        "mime": "image/png",
                    },
                }
                DB.photos[pid] = record
            return _json(self, 200, record)

        if path.endswith("/report") and "/visits/" in path:
            vid = int(path.split("/visits/", 1)[1].split("/", 1)[0])
            if DB.report_unsupported:
                # Resposta real do plano gratuito do Xano para anexos PDF.
                return _json(self, 403, {"code": "ERROR_CODE_ACCESS_DENIED", "message": "Not supported. Please upgrade your Xano instance."})
            report = files.get("report") or {}
            with DB.lock:
                visit = DB.visits.get(vid)
                if not visit:
                    return _json(self, 404, {"message": "Visita não encontrada"})
                vault_path = f"/vault/report_{vid}_{report.get('filename', 'relatorio.pdf')}"
                DB.files[vault_path] = report.get("content", b"")
                visit["pdf_report_url"] = {
                    "path": vault_path,
                    "name": report.get("filename", "relatorio.pdf"),
                    "type": "pdf",
                    "size": len(report.get("content", b"")),
                    "mime": "application/pdf",
                }
            return _json(self, 200, {"id": vid, "pdf_report_url": visit["pdf_report_url"]})

        if path.endswith("/auth/signup"):
            with DB.lock:
                if any(u["email"] == body.get("email") for u in DB.users.values()):
                    return _json(self, 400, {"message": "Já existe um usuário com este e-mail."})
                uid = DB._uid
                DB._uid += 1
                record = {
                    "id": uid,
                    "name": body.get("name"),
                    "email": body.get("email"),
                    "role": body.get("role", "usuario"),
                    "status": "ativo",
                }
                DB.users[uid] = record
            return _json(self, 200, dict(record))

        return _json(self, 404, {"message": "Not found"})

    def do_PATCH(self):
        with DB.lock:
            DB.requests.append(("PATCH", urlparse(self.path).path))
        if not self._auth_ok():
            return _json(self, 401, {"message": "Unauthorized"})
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")
        ctype = self.headers.get("Content-Type") or ""
        if "multipart/form-data" in ctype:
            body, patch_files = _parse_multipart(self)
        else:
            body = _read_json_body(self)
            patch_files = {}

        if path.endswith("/status") and "/users/" in path:
            uid = int(path.split("/users/", 1)[1].split("/", 1)[0])
            with DB.lock:
                user = DB.users.get(uid)
                if not user:
                    return _json(self, 404, {"message": "Usuário não encontrado"})
                user["status"] = body.get("status", user["status"])
            return _json(self, 200, dict(user))

        if "/clients/" in path:
            cid = int(path.rsplit("/", 1)[-1])
            with DB.lock:
                client = DB.clients.get(cid)
                if not client:
                    return _json(self, 404, {"message": "Cliente não encontrado"})
                client.update(body)
                DB.clients[cid] = client
            return _json(self, 200, dict(client))

        if "/visits/" in path and not path.endswith("/finalize"):
            vid = int(path.rsplit("/", 1)[-1])
            with DB.lock:
                visit = DB.visits.get(vid)
                if not visit:
                    return _json(self, 404, {"message": "Visita não encontrada"})
                if visit.get("status") == "finalizado":
                    return _json(self, 400, {"message": "Visita finalizada não pode ser editada."})
                visit.update(body)
                visit["updated_at"] = "2026-11-12T01:00:00Z"
                DB.visits[vid] = visit
            return _json(self, 200, dict(visit))

        if "/photos/" in path:
            pid = int(path.rsplit("/", 1)[-1])
            with DB.lock:
                photo = DB.photos.get(pid)
                if not photo:
                    return _json(self, 404, {"message": "Fotografia não encontrada"})
                photo.update({k: v for k, v in body.items() if k in ("caption", "display_order")})
                image = patch_files.get("image")
                if image:
                    DB.files.pop((photo.get("image") or {}).get("path"), None)
                    vault_path = f"/vault/{pid}_v{len(DB.files) + 2}_{image.get('filename', 'foto.jpg')}"
                    DB.files[vault_path] = image.get("content", b"")
                    photo["image"] = {
                        "path": vault_path,
                        "name": image.get("filename", "foto.jpg"),
                        "type": "image",
                        "size": len(image.get("content", b"")),
                        "mime": "image/png",
                    }
                DB.photos[pid] = photo
            return _json(self, 200, dict(photo))

        return _json(self, 404, {"message": "Not found"})


    def do_DELETE(self):
        with DB.lock:
            DB.requests.append(("DELETE", urlparse(self.path).path))
        if not self._auth_ok():
            return _json(self, 401, {"message": "Unauthorized"})
        path = urlparse(self.path).path.rstrip("/")
        if "/photos/" in path:
            pid = int(path.rsplit("/", 1)[-1])
            with DB.lock:
                photo = DB.photos.pop(pid, None)
                if photo:
                    DB.files.pop((photo.get("image") or {}).get("path"), None)
            if not photo:
                return _json(self, 404, {"message": "Fotografia não encontrada"})
            return _json(self, 200, {"success": True})
        return _json(self, 404, {"message": "Not found"})


@pytest.fixture(scope="module")
def mock_xano_server():
    DB.reset()
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}/api:acnnorte"
    yield base
    server.shutdown()
    server.server_close()


@pytest.fixture()
def xano_env(mock_xano_server, monkeypatch):
    monkeypatch.setenv("XANO_BASE_URL", mock_xano_server)
    monkeypatch.setenv("XANO_AUTH_TOKEN", "")
    monkeypatch.setattr(xano_sync, "_session_token", lambda: "test-token")
    monkeypatch.setattr(xano_sync, "_session_user_id", lambda: 1)
    yield
    DB.reset()


@pytest.fixture()
def local_store(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    monkeypatch.setattr(storage, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(storage, "CLIENTS_FILE", str(data_dir / "clients.json"))
    monkeypatch.setattr(storage, "VISITS_FILE", str(data_dir / "visits.json"))
    monkeypatch.setattr(storage, "PHOTOS_DIR", str(data_dir / "photos"))
    storage.init_storage()
    yield data_dir


def _flush():
    """Drena a fila em segundo plano de forma determinística no teste."""
    assert sync_queue.flush_all(timeout=30), sync_queue.snapshot()


def _seed_visit(local_store):
    ok, cid, _ = storage.add_client("Empresa Xano", "12.345.678/0001-90", "Rua X", "Resp", "1199", "x@e.com")
    assert ok
    ok, vid, _ = storage.add_visit(cid, "Técnico", "2026-11-10", status="Em Andamento", date_start="2026-11-10", date_end="2026-11-11")
    assert ok
    # worker
    png = (b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    storage.save_worker_photo(vid, png, "worker.png")
    storage.update_worker_info(vid, "João Silva")
    # equipment/measurement
    storage.save_visit_equipment(vid, ["CHR-2386"])
    storage.update_visit_measurement(vid, "CHR-2386", horario="08:30")
    # weather
    storage.save_visit_weather(vid, 27.5, 60.0, internal_temperature_c=24.0, source="Manual", captured_at="2026-11-10 08:00:00", city="Manaus")
    # form/conclusions
    storage.update_visit(vid, {"epi": {"ok": "Sim"}}, "Obs local", "Conclusões", "Em Andamento")
    # photo
    storage.add_photo_to_visit(vid, png, "foto.png", "Legenda", horario="08:30", equipment_label="Chrompack 2386", equipment_code="CHR-2386", observations="Obs foto")
    _flush()
    return cid, vid


def test_sync_create_and_persist_client_visit_photo(xano_env, local_store):
    _cid, vid = _seed_visit(local_store)
    visit = storage.load_visits()[vid]

    # IDs remotos atribuídos sem duplicar
    assert visit.get("xano_id"), "visita deve ter xano_id após sincronização"
    assert visit.get("xano_synced_at")
    photo = visit["photos"][0]
    assert photo.get("xano_id"), "foto deve ter xano_id após upload"

    # Confirma persistência no "banco" Xano (consulta direta)
    with xano_sync._client("test-token") as client:
        remote = client.get(f"/visits/{int(visit['xano_id'])}")
    assert isinstance(remote, dict)
    rv = remote.get("visit") or remote
    assert rv.get("id") == visit["xano_id"]
    obs, ext = xano_sync._unpack_observations(rv.get("general_observations"))
    assert obs == "Obs local"
    assert ext.get("technician") == "Técnico"
    assert ext.get("date_start") == "2026-11-10"
    assert ext.get("worker", {}).get("name") == "João Silva"
    assert ext.get("weather", {}).get("source") == "Manual"
    assert (ext.get("equipment", {}).get("selected") or []), "equipamentos devem persistir"
    assert (ext.get("measurements") or []), "medições devem persistir"
    assert ext.get("forms", {}).get("epi") == {"ok": "Sim"}
    assert remote.get("photos"), "fotos devem estar vinculadas à visita no Xano"


def test_sync_update_and_query(xano_env, local_store):
    _cid, vid = _seed_visit(local_store)
    visit = storage.load_visits()[vid]
    xid = visit["xano_id"]

    ok, _ = storage.update_visit(vid, {"epi": {"ok": "Atualizado"}}, "Obs atualizada", "Conc", "Em Andamento")
    assert ok
    _flush()

    with xano_sync._client("test-token") as client:
        remote = client.get(f"/visits/{int(xid)}")
        listing = client.get("/visits", params={"client_id": remote["visit"]["client_id"]})
    rv = remote.get("visit") or remote
    _, ext = xano_sync._unpack_observations(rv.get("general_observations"))
    assert ext.get("forms", {}).get("epi") == {"ok": "Atualizado"}
    assert ext.get("observations") == "Obs atualizada"
    items = listing.get("items") if isinstance(listing, dict) else listing
    assert any(int(it.get("id", -1)) == int(xid) for it in (items or []))


def test_sync_no_duplicates_on_repeated_saves(xano_env, local_store):
    cid, vid = _seed_visit(local_store)
    visit = storage.load_visits()[vid]
    xid = visit["xano_id"]
    # salva novamente (dispara sync)
    storage.update_visit(vid, {"epi": {"ok": "Sim"}}, "Obs local", "Conclusões", "Em Andamento")
    storage.save_visit_weather(vid, 28.0, 55.0, source="Manual")
    _flush()
    visit2 = storage.load_visits()[vid]
    assert visit2["xano_id"] == xid

    with xano_sync._client("test-token") as client:
        visits = client.get("/visits")
        photos = client.get("/photos", params={"visit_id": xid})
    vitems = visits.get("items") if isinstance(visits, dict) else visits
    pitems = photos.get("items") if isinstance(photos, dict) else photos
    assert sum(1 for it in vitems if int(it.get("id", -1)) == int(xid)) == 1
    visit_files = [p for p in pitems if int(p.get("visit_id", -1)) == int(xid)]
    kinds = [xano_sync._unpack_caption(p.get("caption"))[1].get("kind", "photo") for p in visit_files]
    # Uma foto da visita e uma foto do funcionário: salvar de novo não duplica.
    assert kinds.count("photo") == 1
    assert kinds.count("worker") <= 1
    # cliente também não duplica
    citems = client.get("/clients").get("items") if False else None
    with xano_sync._client("test-token") as client:
        clients = client.get("/clients").get("items", [])
    assert sum(1 for c in clients if c.get("name") == "Empresa Xano") == 1


def test_recovery_pull_from_xano(xano_env, local_store):
    _cid, vid = _seed_visit(local_store)
    visit = storage.load_visits()[vid]
    xid = int(visit["xano_id"])

    recovered = xano_sync.fetch_visit(xid)
    assert recovered is not None
    local = xano_sync._remote_visit_to_local(recovered)
    assert str(local.get("xano_id")) == str(xid)
    assert local.get("technician") == "Técnico"
    assert local.get("worker", {}).get("name") == "João Silva"
    assert (local.get("equipment", {}).get("selected") or [])
    assert local.get("weather", {}).get("source") == "Manual"
    assert local.get("photos"), "fotos vinculadas devem ser recuperáveis"


def test_local_mode_without_xano(local_store, monkeypatch):
    monkeypatch.setenv("XANO_BASE_URL", "")
    monkeypatch.setattr(xano_sync, "_session_token", lambda: "")
    ok, cid, _ = storage.add_client("Empresa Local", "00", "R", "R", "1", "a@b.com")
    assert ok
    ok, vid, _ = storage.add_visit(cid, "Técnico", "2026-11-10")
    assert ok
    visit = storage.load_visits()[vid]
    assert not visit.get("xano_id")
    assert storage.load_clients()[cid].get("xano_id") in (None, "")


# ---------------------------------------------------------------------------
# Arquivos (foto do funcionário, assinaturas, substituição), PDF, recuperação
# e usuários
# ---------------------------------------------------------------------------
import base64

PNG_A = b"\x89PNG\r\n\x1a\n" + b"\x01" * 40
PNG_B = b"\x89PNG\r\n\x1a\n" + b"\x02" * 48
SIG_DATA_URL = "data:image/png;base64," + base64.b64encode(PNG_A).decode()


def _remote_files_of(visit_xano_id):
    with DB.lock:
        items = [dict(p) for p in DB.photos.values() if int(p.get("visit_id")) == int(visit_xano_id)]
    result = {}
    for item in items:
        _desc, meta = xano_sync._unpack_caption(item.get("caption"))
        key = meta.get("kind", "photo")
        if key == "signature":
            key = f"signature:{meta.get('role')}"
        result.setdefault(key, []).append(item)
    return result


def test_worker_photo_and_signatures_are_uploaded(xano_env, local_store):
    _cid, vid = _seed_visit(local_store)
    ok, _ = storage.save_visit_signature(vid, "technical", data_url=SIG_DATA_URL, name="Cláudio")
    assert ok
    _flush()
    visit = storage.load_visits()[vid]
    remote = _remote_files_of(visit["xano_id"])

    assert len(remote.get("photo", [])) == 1
    assert len(remote.get("worker", [])) == 1
    assert len(remote.get("signature:technical", [])) == 1
    assert visit["worker"].get("xano_id")
    assert visit["signatures"]["technical"].get("xano_id")


def test_replacing_photo_updates_the_image_in_xano(xano_env, local_store):
    _cid, vid = _seed_visit(local_store)
    visit = storage.load_visits()[vid]
    photo = visit["photos"][0]
    old_xano_id = photo["xano_id"]
    old_path = DB.photos[old_xano_id]["image"]["path"]

    ok, _ = storage.replace_photo_in_visit(vid, photo["id"], PNG_B, "nova.png", "Legenda nova")
    assert ok, "a substituição deve funcionar"
    _flush()

    visit = storage.load_visits()[vid]
    new_photo = visit["photos"][0]
    assert new_photo["xano_id"] == old_xano_id, "deve reaproveitar o mesmo registro"
    remote_image = DB.photos[old_xano_id]["image"]
    assert remote_image["path"] != old_path
    assert DB.files[remote_image["path"]] == PNG_B
    assert len(_remote_files_of(visit["xano_id"]).get("photo", [])) == 1


def test_removing_worker_photo_deletes_it_in_xano(xano_env, local_store):
    _cid, vid = _seed_visit(local_store)
    visit = storage.load_visits()[vid]
    assert _remote_files_of(visit["xano_id"]).get("worker")

    ok, _ = storage.remove_worker_photo(vid)
    assert ok
    _flush()
    visit = storage.load_visits()[vid]
    assert not _remote_files_of(visit["xano_id"]).get("worker")
    assert not visit["worker"].get("xano_id")


def test_pdf_report_is_saved_in_xano(xano_env, local_store, tmp_path):
    _cid, vid = _seed_visit(local_store)
    pdf = tmp_path / "Relatorio.pdf"
    pdf.write_bytes(b"%PDF-1.4 teste")

    info = storage.attach_report_to_visit(vid, str(pdf))
    assert info and info["url"].endswith("Relatorio.pdf")

    visit = storage.load_visits()[vid]
    assert visit["pdf_report"]["xano_file"]["path"] == info["xano_file"]["path"]
    assert DB.files[info["xano_file"]["path"]] == b"%PDF-1.4 teste"
    remote = DB.visits[int(visit["xano_id"])]
    assert remote["pdf_report_url"]["name"] == "Relatorio.pdf"


def test_pdf_report_on_free_plan_stays_local_and_does_not_block_queue(xano_env, local_store, tmp_path, monkeypatch):
    monkeypatch.setattr(xano_sync, "_REPORT_UPLOAD_UNSUPPORTED", False)
    DB.report_unsupported = True
    _cid, vid = _seed_visit(local_store)
    pdf = tmp_path / "Relatorio.pdf"
    pdf.write_bytes(b"%PDF-1.4 teste")

    info = storage.attach_report_to_visit(vid, str(pdf))
    assert info and info["stored"] == "local"
    assert sync_queue.pending_count() == 0

    visit = storage.load_visits()[vid]
    assert visit["pdf_report"]["stored"] == "local"
    assert not xano_sync.report_upload_supported()

    # Um segundo PDF não chama mais o Xano: nada de repetir a cada 2 minutos.
    before = sum(1 for r in DB.requests if str(r).endswith("/report") or "/report" in str(r))
    storage.attach_report_to_visit(vid, str(pdf))
    after = sum(1 for r in DB.requests if str(r).endswith("/report") or "/report" in str(r))
    assert after == before
    assert sync_queue.pending_count() == 0


def test_finalize_refused_by_xano_does_not_duplicate_visit(xano_env, local_store):
    DB.finalize_fails = True
    _cid, vid = _seed_visit(local_store)
    ok, _ = storage.set_visit_status(vid, "Finalizada")
    assert ok
    _flush()
    # A fila esvazia (não fica tentando a cada poucos minutos)...
    assert sync_queue.pending_count() == 0
    visit = storage.load_visits()[vid]
    assert visit.get("xano_id")
    assert visit.get("xano_finalize_pending") is True
    # ... e nenhuma visita foi criada de novo no Xano.
    storage.update_visit(vid, {"epi": {"ok": "Não"}}, "Obs 2", "Conclusões", "Finalizada")
    _flush()
    assert len(DB.visits) == 1
    assert sync_queue.pending_count() == 0


def test_xano_client_retries_when_rate_limited(monkeypatch):
    from src.core.database import xano_client as xc

    calls = []

    class _Resp:
        def __init__(self, status):
            self.status_code = status
            self.headers = {"Retry-After": "0"}
            self.content = b'{"ok": true}' if status == 200 else b'{"message": "Too many requests"}'
            self.text = self.content.decode()

        def json(self):
            return json.loads(self.content)

    class _Session:
        def request(self, **kwargs):
            calls.append(kwargs["url"])
            return _Resp(429 if len(calls) < 3 else 200)

        def close(self):
            pass

    monkeypatch.setattr(xc.time, "sleep", lambda _s: None)
    client = xc.XanoClient(base_url="https://exemplo.invalid/api:x", session=_Session())
    assert client.get("/visits/1") == {"ok": True}
    assert len(calls) == 3


def test_hydrate_restores_clients_visits_and_files_after_restart(xano_env, local_store, tmp_path, monkeypatch):
    _cid, vid = _seed_visit(local_store)
    storage.save_visit_signature(vid, "evaluator", data_url=SIG_DATA_URL, name="Avaliadora")
    _flush()
    original = storage.load_visits()[vid]

    # Simula o reinício do servidor: disco novo e vazio.
    fresh = tmp_path / "reiniciado"
    monkeypatch.setattr(storage, "DATA_DIR", str(fresh))
    monkeypatch.setattr(storage, "CLIENTS_FILE", str(fresh / "clients.json"))
    monkeypatch.setattr(storage, "VISITS_FILE", str(fresh / "visits.json"))
    monkeypatch.setattr(storage, "PHOTOS_DIR", str(fresh / "photos"))
    storage.init_storage()
    assert storage.load_visits() == {}

    summary = storage.hydrate_from_xano()
    assert summary["clients"] == 1
    assert summary["visits"] == 1

    clients = storage.load_clients()
    visits = storage.load_visits()
    restored = visits[original["id"]]
    assert restored["client_id"] in clients
    assert clients[restored["client_id"]]["name"] == "Empresa Xano"
    assert restored["caderno_avaliacao"] == original["caderno_avaliacao"]

    # Os binários são baixados sob demanda (galeria/PDF), não na abertura.
    assert summary["media"] == 0
    storage.ensure_visit_media_local(original["id"])
    restored = storage.load_visits()[original["id"]]
    photo_path = restored["photos"][0]["path"]
    assert photo_path.startswith(str(fresh)) and open(photo_path, "rb").read()
    assert open(restored["worker"]["photo_path"], "rb").read()
    assert open(restored["signatures"]["evaluator"]["path"], "rb").read() == PNG_A

    # Rodar de novo não duplica nada e não reenvia arquivos.
    files_before = len(DB.photos)
    again = storage.hydrate_from_xano()
    assert again["clients"] == 0 and again["visits"] == 0
    storage.update_visit(original["id"], {"epi": {"ok": "Sim"}}, "Obs", "Conc", "Em Andamento")
    _flush()
    assert len(DB.photos) == files_before


def test_hydrate_without_xano_does_nothing(local_store, monkeypatch):
    summary = storage.hydrate_from_xano()
    assert summary == {"clients": 0, "visits": 0, "media": 0, "enabled": False}


@pytest.fixture()
def users_file(tmp_path, monkeypatch):
    import src.auth_manager as auth

    monkeypatch.setattr(auth, "DATA_DIR", str(tmp_path / "auth"))
    monkeypatch.setattr(auth, "USERS_FILE", str(tmp_path / "auth" / "users.json"))
    return auth


def test_app_users_are_mirrored_in_xano(xano_env, users_file):
    auth = users_file
    ok, _ = auth.add_user("Técnico Novo")
    assert ok
    _flush()

    emails = {u["email"]: u for u in DB.users.values()}
    assert xano_sync.app_user_email("usr_ana_norte") in emails
    new_email = xano_sync.app_user_email(auth.load_users()["Técnico Novo"]["user_id"])
    assert emails[new_email]["status"] == "ativo"
    assert emails[xano_sync.app_user_email("usr_claudio_norte")]["role"] == "administrador"

    ok, _ = auth.toggle_user_status("Técnico Novo")
    assert ok
    _flush()
    assert emails[new_email]["status"] == "bloqueado"

    ok, _ = auth.toggle_user_status("Técnico Novo")
    _flush()
    ok, _ = auth.delete_user("Técnico Novo")
    assert ok
    _flush()
    assert DB.users[emails[new_email]["id"]]["status"] == "bloqueado"


def test_users_are_restored_after_restart(xano_env, users_file, tmp_path, monkeypatch):
    auth = users_file
    auth.add_user("Maria Campo")
    _flush()
    assert any(u["name"] == "Maria Campo" for u in DB.users.values())

    # Disco novo: só os usuários iniciais existem localmente.
    monkeypatch.setattr(auth, "DATA_DIR", str(tmp_path / "novo"))
    monkeypatch.setattr(auth, "USERS_FILE", str(tmp_path / "novo" / "users.json"))
    assert "Maria Campo" not in auth.load_users()

    summary = auth.sync_users_with_xano()
    assert summary["restored"] == 1
    users = auth.load_users()
    assert users["Maria Campo"]["active"] is True
    assert users["Maria Campo"]["xano_user_id"]
    assert sum(1 for u in DB.users.values() if u["name"] == "Maria Campo") == 1


def test_resigning_replaces_signature_image_in_same_record(xano_env, local_store):
    _cid, vid = _seed_visit(local_store)
    storage.save_visit_signature(vid, "technical", data_url=SIG_DATA_URL, name="Cláudio")
    _flush()
    visit = storage.load_visits()[vid]
    sig_id = visit["signatures"]["technical"]["xano_id"]

    time.sleep(0.01)
    new_sig = "data:image/png;base64," + base64.b64encode(PNG_B).decode()
    ok, _ = storage.save_visit_signature(vid, "technical", data_url=new_sig)
    assert ok
    _flush()
    visit = storage.load_visits()[vid]
    assert visit["signatures"]["technical"]["xano_id"] == sig_id
    assert DB.files[DB.photos[sig_id]["image"]["path"]] == PNG_B
    assert len(_remote_files_of(visit["xano_id"]).get("signature:technical", [])) == 1
