"""Testes de campo da fila de sincronização (Passos 6 e 7).

Reaproveitam o servidor Xano falso de ``test_xano_sync.py``. A fila roda em
modo manual (``auto_start=False`` no conftest) e cada teste decide quando
drenar, para as asserções serem determinísticas.
"""

import time
from pathlib import Path

import pytest

import src.storage_manager as storage
import src.sync_queue as sync_queue
import src.xano_sync as xano_sync
from test_xano_sync import DB, Handler, _flush, _seed_visit


@pytest.fixture(scope="module")
def mock_xano_server():
    import threading
    from http.server import ThreadingHTTPServer

    DB.reset()
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{port}/api:acnnorte"
    server.shutdown()
    server.server_close()


@pytest.fixture()
def xano_env(mock_xano_server, monkeypatch):
    monkeypatch.setenv("XANO_BASE_URL", mock_xano_server)
    monkeypatch.setenv("XANO_AUTH_TOKEN", "")
    monkeypatch.setattr(xano_sync, "_session_token", lambda: "test-token")
    monkeypatch.setattr(xano_sync, "_session_user_id", lambda: 1)
    DB.reset()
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


def _requests(method=None, contains=None):
    with DB.lock:
        items = list(DB.requests)
    if method:
        items = [item for item in items if item[0] == method]
    if contains:
        items = [item for item in items if contains in item[1]]
    return items


def test_field_save_is_fast_even_when_xano_is_slow(xano_env, local_store, monkeypatch):
    """Salvar um campo não espera o HTTP: só grava no disco e enfileira."""
    _cid, vid = _seed_visit(local_store)
    before = len(DB.requests)

    def _slow_sync(*args, **kwargs):
        time.sleep(0.8)
        return args[0]

    monkeypatch.setattr(xano_sync, "sync_visit", _slow_sync)

    started = time.perf_counter()
    ok, _ = storage.update_visit(
        vid, {"epi": {"ok": "Sim"}}, "Observação rápida", "Conclusão", "Em Andamento"
    )
    elapsed = time.perf_counter() - started

    assert ok
    assert elapsed < 0.3, f"salvar levou {elapsed:.3f}s"
    assert len(DB.requests) == before, "o salvamento não pode falar com o Xano"
    assert sync_queue.pending_count() >= 1


def test_ten_edits_generate_at_most_two_visit_sends(xano_env, local_store):
    _cid, vid = _seed_visit(local_store)
    with DB.lock:
        DB.requests.clear()

    for index in range(10):
        ok, _ = storage.update_visit(
            vid,
            {"epi": {"ok": "Sim"}},
            f"Edição {index}",
            "Conclusão",
            "Em Andamento",
        )
        assert ok

    _flush()

    visit_posts = _requests("POST", "/visits")
    visit_patches = [
        item for item in _requests("PATCH", "/visits/") if "/photos/" not in item[1]
    ]
    assert len(visit_posts) + len(visit_patches) <= 2
    assert sync_queue.pending_count() == 0


def test_offline_save_survives_restart_and_sends_when_back(
    xano_env, local_store, monkeypatch
):
    _cid, vid = _seed_visit(local_store)
    original_sync = xano_sync.sync_visit
    queue_path = sync_queue.queue_path()

    def _offline(*args, **kwargs):
        raise ConnectionError("sem internet")

    monkeypatch.setattr(xano_sync, "sync_visit", _offline)
    ok, _ = storage.update_visit(
        vid, {"epi": {"ok": "Offline"}}, "Editado sem internet", "Conc", "Em Andamento"
    )
    assert ok
    assert not sync_queue.flush_all(timeout=1.0)
    assert sync_queue.pending_count() == 1

    # "Reinicia o processo": recarrega a fila do mesmo arquivo em disco.
    sync_queue.reset_for_tests(queue_path, auto_start=False)
    assert sync_queue.pending_count() == 1

    monkeypatch.setattr(xano_sync, "sync_visit", original_sync)
    assert sync_queue.flush_all(timeout=30)
    assert sync_queue.pending_count() == 0

    visit = storage.load_visits()[vid]
    with xano_sync._client("test-token") as client:
        remote = client.get(f"/visits/{int(visit['xano_id'])}")
    _, ext = xano_sync._unpack_observations(remote["visit"]["general_observations"])
    assert ext.get("observations") == "Editado sem internet"


def test_edit_during_send_is_not_overwritten(xano_env, local_store, monkeypatch):
    _cid, vid = _seed_visit(local_store)
    original_sync = xano_sync.sync_visit
    state = {"edited": False}
    # Primeira edição já enfileirada; a segunda acontece durante o envio.
    ok, _ = storage.update_visit(
        vid, {"epi": {"ok": "Sim"}}, "Primeira edição", "Conc", "Em Andamento"
    )
    assert ok

    def _sync_with_concurrent_edit(local_visit, *args, **kwargs):
        if not state["edited"]:
            state["edited"] = True
            ok, _ = storage.update_visit(
                vid,
                {"epi": {"ok": "Sim"}},
                "Editado durante o envio",
                "Conc",
                "Em Andamento",
            )
            assert ok
        return original_sync(local_visit, *args, **kwargs)

    monkeypatch.setattr(xano_sync, "sync_visit", _sync_with_concurrent_edit)
    _flush()

    visit = storage.load_visits()[vid]
    assert visit["observations"] == "Editado durante o envio"
    with xano_sync._client("test-token") as client:
        remote = client.get(f"/visits/{int(visit['xano_id'])}")
    _, ext = xano_sync._unpack_observations(remote["visit"]["general_observations"])
    assert ext.get("observations") == "Editado durante o envio"


def test_finalize_and_pdf_wait_for_the_queue(xano_env, local_store, tmp_path):
    _cid, vid = _seed_visit(local_store)

    # Edição ainda não enviada: finalizar deve esperar e enviar tudo.
    storage.update_visit(
        vid, {"epi": {"ok": "Sim"}}, "Antes de finalizar", "Conc", "Em Andamento"
    )
    ok, message = storage.set_visit_status(vid, "Finalizada")
    assert ok
    assert "Finalizada" in message
    assert sync_queue.pending_count() == 0

    visit = storage.load_visits()[vid]
    assert visit["status"] == "Finalizada"
    with xano_sync._client("test-token") as client:
        remote = client.get(f"/visits/{int(visit['xano_id'])}")
    assert remote["visit"]["status"] == "finalizado"
    _, ext = xano_sync._unpack_observations(remote["visit"]["general_observations"])
    assert ext.get("observations") == "Antes de finalizar"

    # Nova edição pendente e então PDF: attach_report também drena a visita.
    pdf = tmp_path / "Relatorio.pdf"
    pdf.write_bytes(b"%PDF-1.4 teste")
    info = storage.attach_report_to_visit(vid, str(pdf))
    assert info and info["url"].endswith("Relatorio.pdf")
    assert sync_queue.pending_count() == 0


def test_bootstrap_does_not_hydrate_while_local_changes_are_pending(
    xano_env, local_store, monkeypatch
):
    """A recuperação inicial nunca roda por cima de uma edição ainda não enviada."""
    import src.main as main_module
    import src.storage_manager as storage_module
    import src.auth_manager as auth_module

    called = {"hydrate": 0, "users": 0}
    monkeypatch.setattr(xano_sync, "sync_enabled", lambda *args, **kwargs: True)
    monkeypatch.setattr(
        storage_module,
        "hydrate_from_xano",
        lambda: called.__setitem__("hydrate", called["hydrate"] + 1),
    )
    monkeypatch.setattr(
        auth_module,
        "sync_users_with_xano",
        lambda: called.__setitem__("users", called["users"] + 1),
    )
    monkeypatch.setattr(sync_queue, "pending_count", lambda: 1)
    monkeypatch.setattr(sync_queue, "flush_all", lambda timeout=30: False)

    with main_module._XANO_BOOTSTRAP_LOCK:
        main_module._XANO_BOOTSTRAP_STATE = "idle"
        main_module._XANO_BOOTSTRAP_ERROR = ""
    try:
        main_module._bootstrap_worker()
        assert called == {"hydrate": 0, "users": 0}
        assert main_module.bootstrap_status()["state"] == "pending"
    finally:
        with main_module._XANO_BOOTSTRAP_LOCK:
            main_module._XANO_BOOTSTRAP_STATE = "idle"
            main_module._XANO_BOOTSTRAP_ERROR = ""


def test_unchanged_visit_caption_and_client_do_not_call_xano(xano_env, local_store):
    cid, vid = _seed_visit(local_store)
    visit = storage.load_visits()[vid]
    photos = visit["photos"]
    with DB.lock:
        DB.requests.clear()

    # Mesmo conteúdo da visita (sem mudar legenda nem cliente).
    ok, _ = storage.update_visit(
        vid,
        visit["forms"],
        visit.get("observations", ""),
        visit.get("conclusions", ""),
        visit.get("status", "Em Andamento"),
    )
    assert ok
    ok, _ = storage.update_client(
        cid,
        storage.load_clients()[cid]["name"],
        storage.load_clients()[cid]["cnpj"],
        storage.load_clients()[cid]["address"],
        storage.load_clients()[cid]["responsible"],
        storage.load_clients()[cid]["phone"],
        storage.load_clients()[cid]["email"],
    )
    assert ok
    _flush()

    visit = storage.load_visits()[vid]
    assert not _requests("PATCH", "/visits/"), (
        "payload igual não deve gerar PATCH; hash local="
        f"{visit.get('xano_payload_hash')} atual={xano_sync._visit_payload_hash(xano_sync._visit_patch_payload(visit))}"
    )
    assert not _requests("PATCH", "/photos/"), "legenda igual não deve gerar PATCH"
    assert not _requests("GET", "/clients"), "cliente igual não deve gerar GET"
    assert not _requests("PATCH", "/clients/"), "cliente igual não deve gerar PATCH"
    assert photos and photos[0].get("xano_id")
