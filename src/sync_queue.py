"""Fila persistente de sincronização com o Xano.

O caderno salva sempre primeiro no disco local. Cada alteração entra nesta fila
(``data/sync_queue.json``) e uma única thread trabalhadora envia os itens em
segundo plano, com debounce e novas tentativas. Nada é descartado enquanto o
Xano não confirmar.

A fila guarda apenas o necessário para reencontrar o registro local: tipo,
identificador local, tentativas e o último erro. No momento do envio a versão
mais recente do disco é lida — assim, várias edições seguidas da mesma visita
viram um único envio com o conteúdo final.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import uuid
import copy
from datetime import datetime
from typing import Any

DEBOUNCE_SECONDS = 3.0
RETRY_DELAYS = (5.0, 15.0, 60.0, 120.0)
DEFAULT_FLUSH_TIMEOUT = 30.0
MAX_ERROR_LENGTH = 600

# Tipos usados pela aplicação.
KIND_VISIT = "visit"
KIND_CLIENT = "client"
KIND_CLIENT_DELETE = "client_delete"
KIND_PHOTO_DELETE = "photo_delete"
KIND_USER = "user"
KIND_REPORT = "report"

_lock = threading.RLock()
_condition = threading.Condition(_lock)
_process_lock = threading.Lock()
_worker: threading.Thread | None = None
_worker_stop = threading.Event()
_auto_start = True
_processing = False
_current_item_id: str | None = None
_state_path: str | None = None
_path_override: str | None = None
_state: dict[str, Any] = {
    "version": 1,
    "items": [],
    "last_success_at": "",
    "last_attempt_at": "",
    "last_error": "",
}


def _now() -> float:
    return time.time()


def _iso(timestamp: float | None = None) -> str:
    return datetime.fromtimestamp(timestamp or _now()).strftime("%Y-%m-%d %H:%M:%S")


def queue_path() -> str:
    """Caminho atual da fila (acompanha ``storage_manager.DATA_DIR``)."""
    if _path_override:
        return _path_override
    from src import storage_manager

    return os.path.join(storage_manager.DATA_DIR, "sync_queue.json")


def set_queue_path(path: str | None) -> None:
    """Define um caminho explícito (usado pelos testes) ou volta ao padrão."""
    global _path_override
    with _condition:
        _path_override = str(path) if path else None
        _state_path = None
        _state.clear()
        _state.update(
            {
                "version": 1,
                "items": [],
                "last_success_at": "",
                "last_attempt_at": "",
                "last_error": "",
            }
        )
        _condition.notify_all()


def set_auto_start(value: bool) -> None:
    """Liga/desliga a thread automática (os testes desligam)."""
    global _auto_start
    with _condition:
        _auto_start = bool(value)
        if not _auto_start:
            _condition.notify_all()


def _empty_state() -> dict[str, Any]:
    return {
        "version": 1,
        "items": [],
        "last_success_at": "",
        "last_attempt_at": "",
        "last_error": "",
    }


def _load_locked() -> None:
    global _state_path, _state
    path = queue_path()
    if _state_path == path:
        return
    _state_path = path
    if not os.path.exists(path):
        _state = _empty_state()
        return
    try:
        with open(path, "r", encoding="utf-8") as file:
            data = json.load(file)
    except Exception:
        # Arquivo corrompido não pode impedir o app de abrir. A fila antiga é
        # preservada como .corrompido para diagnóstico, sem apagar dados locais.
        try:
            os.replace(path, path + ".corrompido")
        except Exception:
            pass
        _state = _empty_state()
        return
    if not isinstance(data, dict):
        _state = _empty_state()
        return
    data.setdefault("version", 1)
    data.setdefault("items", [])
    data.setdefault("last_success_at", "")
    data.setdefault("last_attempt_at", "")
    data.setdefault("last_error", "")
    if not isinstance(data["items"], list):
        data["items"] = []
    _state = data


def _write_locked() -> None:
    path = queue_path()
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=".acn_queue_", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(_state, file, ensure_ascii=False, indent=2)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp_path, path)
    except Exception:
        try:
            os.remove(temp_path)
        except Exception:
            pass
        raise


def _matching(
    item: dict[str, Any],
    kind: str | None = None,
    local_id: str | None = None,
    action: str | None = None,
) -> bool:
    if kind is not None and item.get("kind") != kind:
        return False
    if local_id is not None and str(item.get("local_id")) != str(local_id):
        return False
    if action is not None and item.get("action", "") != action:
        return False
    return True


def _visit_related(item: dict[str, Any], visit_id: str) -> bool:
    if _matching(item, KIND_VISIT, visit_id):
        return True
    payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
    if item.get("kind") in (KIND_REPORT, KIND_PHOTO_DELETE):
        return str(payload.get("visit_id") or item.get("local_id")) == str(visit_id)
    return False


def _retry_delay(attempts: int) -> float:
    if attempts <= 1:
        return RETRY_DELAYS[0]
    if attempts == 2:
        return RETRY_DELAYS[1]
    if attempts == 3:
        return RETRY_DELAYS[2]
    return RETRY_DELAYS[3]


def enqueue(
    kind: str,
    local_id: str,
    *,
    payload: dict[str, Any] | None = None,
    action: str = "",
    debounce: float = DEBOUNCE_SECONDS,
) -> dict[str, Any] | None:
    """Adiciona/atualiza um item na fila e devolve o item persistido."""
    if not kind or local_id is None:
        return None
    with _condition:
        _load_locked()
        now = _now()
        existing = next(
            (
                item
                for item in _state["items"]
                if _matching(item, kind, str(local_id), action)
            ),
            None,
        )
        if existing is not None:
            if payload is not None:
                existing["payload"] = payload
            existing["generation"] = int(existing.get("generation", 1)) + 1
            existing["updated_at"] = now
            if int(existing.get("attempts", 0)) == 0:
                existing["next_attempt_at"] = now + max(0.0, debounce)
            else:
                existing["next_attempt_at"] = max(
                    float(existing.get("next_attempt_at") or 0), now + max(0.0, debounce)
                )
            item = existing
        else:
            item = {
                "id": uuid.uuid4().hex,
                "kind": kind,
                "local_id": str(local_id),
                "action": action,
                "payload": payload or {},
                "attempts": 0,
                "generation": 1,
                "enqueued_at": now,
                "updated_at": now,
                "next_attempt_at": now + max(0.0, debounce),
                "last_error": "",
            }
            _state["items"].append(item)
        _write_locked()
        _condition.notify_all()
    if _auto_start:
        ensure_worker()
    return item


def enqueue_visit(visit_id: str) -> dict[str, Any] | None:
    return enqueue(KIND_VISIT, visit_id)


def enqueue_client(client_id: str) -> dict[str, Any] | None:
    return enqueue(KIND_CLIENT, client_id)


def enqueue_client_delete(client_id: str, client: dict[str, Any]) -> dict[str, Any] | None:
    return enqueue(
        KIND_CLIENT_DELETE,
        client_id,
        payload={"client": dict(client)},
        debounce=0.0,
    )


def enqueue_photo_delete(
    photo_id: str, xano_id: Any, visit_id: str | None = None
) -> dict[str, Any] | None:
    return enqueue(
        KIND_PHOTO_DELETE,
        photo_id,
        payload={"xano_id": xano_id, "visit_id": visit_id or ""},
        debounce=0.0,
    )


def enqueue_user_push() -> dict[str, Any] | None:
    return enqueue(KIND_USER, "users", action="push")


def enqueue_user_block(xano_user_id: Any) -> dict[str, Any] | None:
    return enqueue(
        KIND_USER,
        str(xano_user_id),
        action="block",
        payload={"xano_user_id": xano_user_id},
        debounce=0.0,
    )


def enqueue_report(visit_id: str, pdf_path: str) -> dict[str, Any] | None:
    return enqueue(
        KIND_REPORT,
        visit_id,
        payload={"visit_id": visit_id, "path": pdf_path},
        debounce=0.0,
    )


def _process_visit(item: dict[str, Any]) -> None:
    from src import storage_manager
    import src.xano_sync as xano_sync

    visit_id = str(item.get("local_id"))
    visit = storage_manager.load_visits().get(visit_id)
    if not isinstance(visit, dict):
        return  # removida localmente: não há mais o que enviar
    clients = storage_manager.load_clients()
    working = dict(visit)
    try:
        synced = xano_sync.sync_visit(
            working, local_clients=clients, raise_on_error=True
        )
    except Exception:
        # Mesmo com erro depois da criação (ex.: foto), guarda o id que o Xano
        # devolveu. Sem isso, a próxima tentativa criava a visita de novo.
        if working.get("xano_id"):
            storage_manager.merge_client_control_fields(clients)
            storage_manager.merge_visit_control_fields(visit_id, working)
        raise
    if not synced.get("xano_id"):
        raise RuntimeError("visita ainda sem cliente/registro no Xano")
    storage_manager.merge_client_control_fields(clients)
    storage_manager.merge_visit_control_fields(visit_id, synced)


def _process_client(item: dict[str, Any]) -> None:
    from src import storage_manager
    import src.xano_sync as xano_sync

    client_id = str(item.get("local_id"))
    client = storage_manager.load_clients().get(client_id)
    if not isinstance(client, dict):
        return
    synced = xano_sync.sync_client(dict(client), raise_on_error=True)
    if not synced.get("xano_id"):
        raise RuntimeError("cliente sem registro no Xano")
    storage_manager.merge_client_control_fields({client_id: synced})


def _process_client_delete(item: dict[str, Any]) -> None:
    import src.xano_sync as xano_sync

    payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
    client = payload.get("client") if isinstance(payload.get("client"), dict) else {}
    if not client:
        return
    ok = xano_sync.delete_client(dict(client), raise_on_error=True)
    if not ok and client.get("xano_id"):
        raise RuntimeError("exclusão do cliente ainda não confirmada pelo Xano")


def _process_photo_delete(item: dict[str, Any]) -> None:
    import src.xano_sync as xano_sync

    payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
    photo = {"id": item.get("local_id"), "xano_id": payload.get("xano_id")}
    if not photo.get("xano_id"):
        return
    ok = xano_sync.delete_photo(photo, raise_on_error=True)
    if not ok:
        raise RuntimeError("exclusão da foto ainda não confirmada pelo Xano")


def _process_user(item: dict[str, Any]) -> None:
    action = item.get("action") or "push"
    if action == "block":
        import src.xano_sync as xano_sync

        payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
        if not xano_sync.block_app_user(payload.get("xano_user_id"), raise_on_error=True):
            raise RuntimeError("bloqueio do usuário ainda não confirmado pelo Xano")
        return
    from src import auth_manager

    auth_manager.sync_users_to_xano_now()


def _process_report(item: dict[str, Any]) -> None:
    from src import storage_manager
    import src.xano_sync as xano_sync

    payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
    visit_id = str(payload.get("visit_id") or item.get("local_id"))
    path = str(payload.get("path") or "")
    visit = storage_manager.load_visits().get(visit_id)
    if not isinstance(visit, dict):
        return
    if not path or not os.path.exists(path):
        raise RuntimeError("arquivo do PDF não encontrado no aparelho")
    info = xano_sync.upload_visit_report(visit, path)
    if not isinstance(info, dict):
        raise RuntimeError("envio do PDF ainda não confirmado pelo Xano")
    storage_manager.merge_visit_control_fields(visit_id, {"pdf_report": info})


def _handle_item(item: dict[str, Any]) -> None:
    kind = item.get("kind")
    if kind == KIND_VISIT:
        _process_visit(item)
    elif kind == KIND_CLIENT:
        _process_client(item)
    elif kind == KIND_CLIENT_DELETE:
        _process_client_delete(item)
    elif kind == KIND_PHOTO_DELETE:
        _process_photo_delete(item)
    elif kind == KIND_USER:
        _process_user(item)
    elif kind == KIND_REPORT:
        _process_report(item)
    else:
        raise RuntimeError(f"tipo de sincronização desconhecido: {kind}")


def _process_item(item: dict[str, Any]) -> None:
    global _processing, _current_item_id
    # Copia o item: uma edição concorrente atualiza o mesmo objeto em _state e
    # não pode mascarar a mudança de geração.
    item = copy.deepcopy(item)
    with _process_lock:
        with _condition:
            _processing = True
            _current_item_id = item.get("id")
            _condition.notify_all()
        error: Exception | None = None
        try:
            _handle_item(item)
        except Exception as exc:  # noqa: BLE001 - a fila precisa sobreviver a tudo
            error = exc
        with _condition:
            _load_locked()
            current = next(
                (candidate for candidate in _state["items"] if candidate.get("id") == item.get("id")),
                None,
            )
            if current is not None:
                now = _now()
                if error is None:
                    if int(current.get("generation", 1)) == int(item.get("generation", 1)):
                        _state["items"] = [
                            candidate
                            for candidate in _state["items"]
                            if candidate.get("id") != item.get("id")
                        ]
                        _state["last_success_at"] = _iso(now)
                        _state["last_error"] = ""
                    else:
                        # Chegou uma edição enquanto o envio estava em curso:
                        # mantém o item para enviar a versão mais recente.
                        current["next_attempt_at"] = now + DEBOUNCE_SECONDS
                else:
                    attempts = int(current.get("attempts", 0)) + 1
                    current["attempts"] = attempts
                    current["last_error"] = str(error)[:MAX_ERROR_LENGTH]
                    _state["last_error"] = str(error)[:MAX_ERROR_LENGTH]
                    _state["last_attempt_at"] = _iso(now)
                    if int(current.get("generation", 1)) != int(item.get("generation", 1)):
                        current["next_attempt_at"] = now + DEBOUNCE_SECONDS
                    else:
                        current["next_attempt_at"] = now + _retry_delay(attempts)
            _state["last_attempt_at"] = _iso()
            try:
                _write_locked()
            except Exception:
                pass
            _processing = False
            _current_item_id = None
            _condition.notify_all()


def _worker_loop() -> None:
    while not _worker_stop.is_set():
        with _condition:
            _load_locked()
            now = _now()
            due = [
                item
                for item in _state["items"]
                if float(item.get("next_attempt_at") or 0) <= now
            ]
            if not due:
                if not _state["items"]:
                    _condition.wait(1.0)
                    continue
                next_at = min(
                    float(item.get("next_attempt_at") or 0)
                    for item in _state["items"]
                )
                _condition.wait(min(max(next_at - now, 0.05), 1.0))
                continue
            due.sort(key=lambda item: (item.get("next_attempt_at", 0), item.get("enqueued_at", 0)))
            item = due[0]
        _process_item(item)


def ensure_worker() -> None:
    """Garante a thread única de envio (quando o modo automático está ligado)."""
    global _worker
    if not _auto_start:
        return
    with _condition:
        if _worker is not None and _worker.is_alive():
            return
        _worker_stop.clear()
        _worker = threading.Thread(
            target=_worker_loop, name="acn-sync-queue", daemon=True
        )
        _worker.start()


def stop_worker(timeout: float = 2.0) -> None:
    global _worker
    _worker_stop.set()
    with _condition:
        _condition.notify_all()
    worker = _worker
    if worker is not None and worker.is_alive():
        worker.join(timeout=timeout)
    _worker = None


def reset_for_tests(path: str | None = None, auto_start: bool = False) -> None:
    """Reinicia o estado em memória (usado pelos testes)."""
    global _processing, _current_item_id, _state, _state_path, _path_override
    stop_worker()
    with _condition:
        _processing = False
        _current_item_id = None
        _state_path = None
        _path_override = str(path) if path else None
        _state = _empty_state()
        set_auto_start(auto_start)


def _select_for_flush(
    kind: str | None, local_id: str | None, action: str | None, visit_id: str | None
) -> dict[str, Any] | None:
    now = _now()
    candidates = []
    for item in _state["items"]:
        if visit_id is not None:
            if not _visit_related(item, visit_id):
                continue
        elif not _matching(item, kind, local_id, action):
            continue
        if float(item.get("next_attempt_at") or 0) <= now:
            candidates.append(item)
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item.get("next_attempt_at", 0), item.get("enqueued_at", 0)))
    return candidates[0]


def _has_matching(
    kind: str | None, local_id: str | None, action: str | None, visit_id: str | None
) -> bool:
    for item in _state["items"]:
        if visit_id is not None:
            if _visit_related(item, visit_id):
                return True
        elif _matching(item, kind, local_id, action):
            return True
    return False


def flush(
    *,
    kind: str | None = None,
    local_id: str | None = None,
    action: str | None = None,
    visit_id: str | None = None,
    timeout: float = DEFAULT_FLUSH_TIMEOUT,
) -> bool:
    """Força o envio dos itens indicados e espera até esvaziar.

    Devolve ``True`` quando não restou pendência relacionada dentro do prazo.
    """
    deadline = _now() + max(0.0, timeout)
    with _condition:
        _load_locked()
        now = _now()
        for item in _state["items"]:
            related = (
                _visit_related(item, visit_id)
                if visit_id is not None
                else _matching(item, kind, local_id, action)
            )
            if related:
                item["next_attempt_at"] = now
        _condition.notify_all()
    if _auto_start:
        ensure_worker()
    while True:
        with _condition:
            if not _has_matching(kind, local_id, action, visit_id):
                return True
            if _now() >= deadline:
                return False
            if not _auto_start:
                item = _select_for_flush(kind, local_id, action, visit_id)
            else:
                item = None
        if item is not None:
            _process_item(item)
        else:
            time.sleep(0.05)


def flush_all(timeout: float = DEFAULT_FLUSH_TIMEOUT) -> bool:
    return flush(timeout=timeout)


def flush_for_visit(visit_id: str, timeout: float = DEFAULT_FLUSH_TIMEOUT) -> bool:
    return flush(visit_id=str(visit_id), timeout=timeout)


def flush_item(
    kind: str,
    local_id: str,
    timeout: float = DEFAULT_FLUSH_TIMEOUT,
    action: str | None = None,
) -> bool:
    return flush(kind=kind, local_id=str(local_id), action=action, timeout=timeout)


def retry_now() -> None:
    """Zera a espera de todos os itens e acorda o envio automático."""
    with _condition:
        _load_locked()
        now = _now()
        for item in _state["items"]:
            item["next_attempt_at"] = now
        _write_locked()
        _condition.notify_all()
    if _auto_start:
        ensure_worker()


def pending_count() -> int:
    with _condition:
        _load_locked()
        return len(_state["items"])


def pending_for_visit(visit_id: str) -> int:
    with _condition:
        _load_locked()
        return sum(1 for item in _state["items"] if _visit_related(item, visit_id))


def pending_for_item(kind: str, local_id: str, action: str | None = None) -> int:
    with _condition:
        _load_locked()
        return sum(
            1 for item in _state["items"] if _matching(item, kind, local_id, action)
        )


def snapshot() -> dict[str, Any]:
    """Resumo para o indicador visual (não inclui payloads)."""
    with _condition:
        _load_locked()
        items = [dict(item) for item in _state["items"]]
        oldest = min(
            (float(item.get("enqueued_at") or 0) for item in items), default=None
        )
        return {
            "pending": len(items),
            "processing": bool(_processing),
            "oldest_pending_at": oldest,
            "last_success_at": str(_state.get("last_success_at") or ""),
            "last_attempt_at": str(_state.get("last_attempt_at") or ""),
            "last_error": str(_state.get("last_error") or ""),
            "items": items,
        }


def item_age_seconds(snapshot_data: dict[str, Any] | None = None) -> float:
    data = snapshot_data or snapshot()
    oldest = data.get("oldest_pending_at")
    if not oldest:
        return 0.0
    return max(0.0, _now() - float(oldest))


__all__ = [
    "DEBOUNCE_SECONDS",
    "DEFAULT_FLUSH_TIMEOUT",
    "KIND_CLIENT",
    "KIND_CLIENT_DELETE",
    "KIND_PHOTO_DELETE",
    "KIND_REPORT",
    "KIND_USER",
    "KIND_VISIT",
    "RETRY_DELAYS",
    "enqueue",
    "enqueue_client",
    "enqueue_client_delete",
    "enqueue_photo_delete",
    "enqueue_report",
    "enqueue_user_block",
    "enqueue_user_push",
    "enqueue_visit",
    "ensure_worker",
    "flush",
    "flush_all",
    "flush_for_visit",
    "flush_item",
    "item_age_seconds",
    "pending_count",
    "pending_for_item",
    "pending_for_visit",
    "queue_path",
    "reset_for_tests",
    "retry_now",
    "set_auto_start",
    "set_queue_path",
    "snapshot",
    "stop_worker",
]
