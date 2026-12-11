import base64
import copy
import os
import json
import tempfile
import threading
import uuid
from datetime import datetime


class StorageError(Exception):
    """Erro de persistência com mensagem segura para exibição ao usuário."""


# Serializa leituras/gravações locais e a mesclagem dos campos de controle
# feita pela fila de sincronização. O lock é reentrante porque as funções
# públicas chamam load/save internamente.
_DATA_LOCK = threading.RLock()
_JSON_CACHE: dict[str, tuple[tuple[int, int] | None, dict]] = {}
_PENDING_SYNC_VISITS: set[str] = set()
_PENDING_SYNC_CLIENTS: set[str] = set()


def _file_signature(path: str) -> tuple[int, int] | None:
    try:
        stat = os.stat(path)
        return (int(stat.st_mtime_ns), int(stat.st_size))
    except OSError:
        return None


def _load_json_cached(path: str, label: str) -> dict:
    """Lê o JSON do disco com cache em memória invalidado por mtime/tamanho."""
    with _DATA_LOCK:
        signature = _file_signature(path)
        cached = _JSON_CACHE.get(path)
        if cached is not None and cached[0] == signature:
            return copy.deepcopy(cached[1])
        data = _load_json_file(path, label)
        _JSON_CACHE[path] = (signature, copy.deepcopy(data))
        return copy.deepcopy(data)


def _invalidate_json_cache(path: str) -> None:
    with _DATA_LOCK:
        _JSON_CACHE.pop(path, None)


def _load_json_file(path: str, label: str) -> dict:
    """Carrega um arquivo JSON, falhando de forma explícita e amigável."""
    try:
        with open(path, "r", encoding="utf-8") as file:
            data = json.load(file)
    except FileNotFoundError:
        return {}
    except Exception as exc:
        raise StorageError(
            f"Não foi possível carregar {label}. "
            "O arquivo pode estar corrompido; contate o administrador."
        ) from exc
    if not isinstance(data, dict):
        raise StorageError(
            f"Não foi possível carregar {label}. O formato do arquivo é inválido."
        )
    return data


def _write_json_file(path: str, data: dict, label: str) -> None:
    """Grava JSON de forma atômica para não corromper dados existentes."""
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    with _DATA_LOCK:
        fd, temp_path = tempfile.mkstemp(prefix=".acn_", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(data, file, ensure_ascii=False, indent=4)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp_path, path)
            _invalidate_json_cache(path)
        except Exception as exc:
            try:
                os.remove(temp_path)
            except Exception:
                pass
            raise StorageError(
                f"Não foi possível salvar {label}. "
                "Verifique o espaço disponível e tente novamente."
            ) from exc


def _try_xano_sync_client(client: dict) -> dict:
    """Marca o cliente para envio em segundo plano (sem bloquear o fluxo local)."""
    try:
        from src.xano_sync import sync_enabled

        if sync_enabled() and client.get("id"):
            _PENDING_SYNC_CLIENTS.add(str(client["id"]))
    except Exception:
        pass
    return client


def _try_xano_sync_visit(visit: dict, visits: dict = None) -> dict:
    """Marca a visita para envio em segundo plano (sem bloquear o fluxo local)."""
    try:
        from src.xano_sync import sync_enabled

        if sync_enabled() and visit.get("id"):
            _PENDING_SYNC_VISITS.add(str(visit["id"]))
    except Exception:
        pass
    return visit


_CONTROL_VISIT_KEYS = (
    "xano_id",
    "xano_client_id",
    "xano_status",
    "xano_synced_at",
    "xano_payload_hash",
    "xano_finalize_pending",
    "pdf_report",
)
_CONTROL_FILE_KEYS = (
    "xano_id",
    "xano_image",
    "xano_uploaded_path",
    "xano_synced_at",
    "xano_caption_hash",
)


def _copy_control_keys(target: dict, source: dict, keys) -> None:
    for key in keys:
        if key in source:
            target[key] = copy.deepcopy(source[key])


def merge_visit_control_fields(visit_id: str, synced: dict) -> None:
    """Grava somente os campos de controle devolvidos pelo Xano.

    O registro é relido do disco e apenas os identificadores/metadados remotos
    são atualizados. O conteúdo que o técnico editou enquanto o envio estava em
    andamento é preservado.
    """
    if not isinstance(synced, dict):
        return
    with _DATA_LOCK:
        visits = load_visits()
        current = visits.get(str(visit_id))
        if not isinstance(current, dict):
            return
        _copy_control_keys(current, synced, _CONTROL_VISIT_KEYS)

        current_photos = current.get("photos") if isinstance(current.get("photos"), list) else []
        by_id = {
            str(photo.get("id")): photo
            for photo in current_photos
            if isinstance(photo, dict) and photo.get("id") is not None
        }
        for photo in synced.get("photos") or []:
            if not isinstance(photo, dict):
                continue
            target = by_id.get(str(photo.get("id")))
            if target is not None:
                _copy_control_keys(target, photo, _CONTROL_FILE_KEYS)

        worker = current.get("worker")
        synced_worker = synced.get("worker")
        if isinstance(worker, dict) and isinstance(synced_worker, dict):
            _copy_control_keys(worker, synced_worker, _CONTROL_FILE_KEYS)

        signatures = current.get("signatures")
        synced_signatures = synced.get("signatures")
        if isinstance(signatures, dict) and isinstance(synced_signatures, dict):
            for role, synced_info in synced_signatures.items():
                if isinstance(signatures.get(role), dict) and isinstance(synced_info, dict):
                    _copy_control_keys(signatures[role], synced_info, _CONTROL_FILE_KEYS)

        visits[str(visit_id)] = current
        save_visits(visits, merge_controls=False)


def merge_client_control_fields(clients: dict) -> None:
    """Grava somente os campos de controle dos clientes que o Xano confirmou."""
    if not isinstance(clients, dict) or not clients:
        return
    with _DATA_LOCK:
        current = load_clients()
        changed = False
        for client_id, synced in clients.items():
            target = current.get(str(client_id))
            if not isinstance(target, dict) or not isinstance(synced, dict):
                continue
            before = (target.get("xano_id"), target.get("xano_payload_hash"))
            _copy_control_keys(
                target,
                synced,
                ("xano_id", "xano_synced_at", "xano_payload_hash"),
            )
            if (target.get("xano_id"), target.get("xano_payload_hash")) != before:
                changed = True
        if changed:
            save_clients(current, merge_controls=False)


def merge_visit_media_paths(visit_id: str, materialized: dict) -> None:
    """Grava somente os caminhos locais baixados do Xano (fotos/assinaturas)."""
    if not isinstance(materialized, dict):
        return
    with _DATA_LOCK:
        visits = load_visits()
        current = visits.get(str(visit_id))
        if not isinstance(current, dict):
            return
        media_keys = ("path", "saved_filename", "xano_uploaded_path", "xano_image")
        current_photos = current.get("photos") if isinstance(current.get("photos"), list) else []
        by_id = {
            str(photo.get("id")): photo
            for photo in current_photos
            if isinstance(photo, dict) and photo.get("id") is not None
        }
        for photo in materialized.get("photos") or []:
            if not isinstance(photo, dict):
                continue
            target = by_id.get(str(photo.get("id")))
            if target is not None:
                _copy_control_keys(target, photo, media_keys)
        worker = current.get("worker")
        if isinstance(worker, dict) and isinstance(materialized.get("worker"), dict):
            _copy_control_keys(worker, materialized["worker"], ("photo_path",) + media_keys)
        signatures = current.get("signatures")
        if isinstance(signatures, dict) and isinstance(materialized.get("signatures"), dict):
            for role, info in materialized["signatures"].items():
                if isinstance(signatures.get(role), dict) and isinstance(info, dict):
                    _copy_control_keys(signatures[role], info, media_keys)
        visits[str(visit_id)] = current
        save_visits(visits, merge_controls=False)


def ensure_visit_media_local(visit_id: str) -> dict:
    """Garante no disco os arquivos da visita (baixando do Xano se faltarem).

    Usado antes de gerar o PDF e ao exibir a galeria, quando as pastas locais
    estão vazias mas os arquivos estão no Xano.
    """
    visits = load_visits()
    visit = visits.get(visit_id)
    if not isinstance(visit, dict):
        return {}
    try:
        from src.xano_sync import materialize_visit_media

        if materialize_visit_media(visit, PHOTOS_DIR, get_worker_photos_dir(), get_signatures_dir()):
            merge_visit_media_paths(visit_id, visit)
            return load_visits().get(visit_id, visit)
    except Exception:
        pass
    return visit


def attach_report_to_visit(visit_id: str, pdf_path: str) -> dict | None:
    """Espera a fila da visita, envia o PDF e guarda a referência no Xano."""
    try:
        from src import sync_queue
        from src.xano_sync import sync_enabled

        if not sync_enabled():
            return None
        if not isinstance(load_visits().get(visit_id), dict):
            return None
        # A visita precisa existir no Xano antes do PDF. Se ainda não houver
        # internet, o PDF fica na fila e é enviado depois, sem ser perdido.
        visit_synced = sync_queue.flush_for_visit(
            visit_id, timeout=sync_queue.DEFAULT_FLUSH_TIMEOUT
        )
        sync_queue.enqueue_report(visit_id, pdf_path)
        if not visit_synced:
            return None
        if not sync_queue.flush_item(
            sync_queue.KIND_REPORT,
            visit_id,
            timeout=sync_queue.DEFAULT_FLUSH_TIMEOUT,
        ):
            return None
        visit = load_visits().get(visit_id) or {}
        info = visit.get("pdf_report")
        return info if isinstance(info, dict) else None
    except Exception:
        return None


def hydrate_from_xano() -> dict:
    """Recupera do Xano os clientes e as visitas que não existem no disco.

    No Streamlit Cloud os arquivos locais são apagados a cada reinício; esta
    função recompõe o armazenamento local a partir do Xano sem duplicar
    registros e sem reenviar nada. Também baixa as fotos, a foto do
    funcionário e as assinaturas. Devolve um resumo do que foi recuperado.
    """
    summary = {"clients": 0, "visits": 0, "media": 0, "enabled": False}
    try:
        from src.xano_sync import pull_clients, pull_visits, sync_enabled
    except Exception:
        return summary
    if not sync_enabled():
        return summary
    summary["enabled"] = True

    def _cnpj_key(value) -> str:
        return "".join(ch for ch in str(value or "") if ch.isdigit())

    # A rede pode demorar. Busca primeiro e só então relê o disco para mesclar,
    # sem sobrescrever um cliente/visita que o técnico criou nesse intervalo.
    remote_clients = pull_clients()
    remote_visits = pull_visits()

    with _DATA_LOCK:
        clients = load_clients()
        by_xano = {
            int(c["xano_id"]): cid for cid, c in clients.items()
            if isinstance(c, dict) and str(c.get("xano_id") or "").isdigit()
        }
        by_cnpj = {
            _cnpj_key(c.get("cnpj")): cid for cid, c in clients.items()
            if isinstance(c, dict) and _cnpj_key(c.get("cnpj"))
        }
        clients_changed = False
        for remote in remote_clients:
            rid = int(remote["xano_id"])
            if rid in by_xano:
                continue
            existing = by_cnpj.get(_cnpj_key(remote.get("cnpj"))) if _cnpj_key(remote.get("cnpj")) else None
            if existing:
                clients[existing]["xano_id"] = rid
                by_xano[rid] = existing
                clients_changed = True
                continue
            clients[remote["id"]] = remote
            by_xano[rid] = remote["id"]
            summary["clients"] += 1
            clients_changed = True
        if clients_changed:
            save_clients(clients)

        visits = load_visits()
        known_xano = {
            int(v["xano_id"]) for v in visits.values()
            if isinstance(v, dict) and str(v.get("xano_id") or "").isdigit()
        }
        visits_changed = False
        for remote_visit in remote_visits:
            xano_id = remote_visit.get("xano_id")
            if xano_id is None or int(xano_id) in known_xano:
                continue
            local_id = str(remote_visit.get("id") or f"xano_{xano_id}")
            if local_id in visits:
                continue
            # O id de cliente salvo na visita pode ser de um armazenamento antigo.
            if remote_visit.get("client_id") not in clients:
                mapped = by_xano.get(int(remote_visit.get("xano_client_id") or 0))
                if mapped:
                    remote_visit["client_id"] = mapped
            client = clients.get(remote_visit.get("client_id")) or {}
            if client and not remote_visit.get("client_name"):
                remote_visit["client_name"] = client.get("name", "")
            # Os arquivos são baixados sob demanda (galeria ou PDF), não na abertura.
            visits[local_id] = remote_visit
            known_xano.add(int(xano_id))
            summary["visits"] += 1
            visits_changed = True
        if visits_changed:
            save_visits(visits)
    return summary


def _try_xano_delete_client(client: dict) -> bool:
    """Enfileira e espera a desativação do cliente no Xano (até 30 s)."""
    try:
        from src import sync_queue
        from src.xano_sync import sync_enabled

        if not sync_enabled() or not isinstance(client, dict) or not client.get("id"):
            return True
        sync_queue.enqueue_client_delete(str(client["id"]), dict(client))
        return sync_queue.flush_item(
            sync_queue.KIND_CLIENT_DELETE,
            str(client["id"]),
            timeout=sync_queue.DEFAULT_FLUSH_TIMEOUT,
        )
    except Exception:
        return False


def _try_xano_delete_photo(photo: dict, visit_id: str | None = None) -> bool:
    """Enfileira e espera a exclusão da fotografia no Xano (até 30 s)."""
    try:
        from src import sync_queue
        from src.xano_sync import sync_enabled

        if not sync_enabled() or not isinstance(photo, dict):
            return True
        if not photo.get("xano_id"):
            return True
        sync_queue.enqueue_photo_delete(
            str(photo.get("id") or photo.get("xano_id")),
            photo.get("xano_id"),
            visit_id=visit_id,
        )
        if visit_id:
            return sync_queue.flush_for_visit(
                str(visit_id), timeout=sync_queue.DEFAULT_FLUSH_TIMEOUT
            )
        return sync_queue.flush_item(
            sync_queue.KIND_PHOTO_DELETE,
            str(photo.get("id") or photo.get("xano_id")),
            timeout=sync_queue.DEFAULT_FLUSH_TIMEOUT,
        )
    except Exception:
        return False


from src.equipment_catalog import (
    DEFAULT_CATEGORY,
    equipment_by_code,
    equipment_label,
    is_manual_code,
    manual_equipment,
    normalize_equipment_codes,
)

DATA_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "data"))
CLIENTS_FILE = os.path.join(DATA_DIR, "clients.json")
VISITS_FILE = os.path.join(DATA_DIR, "visits.json")
PHOTOS_DIR = os.path.join(DATA_DIR, "photos")

SIGNATURE_ROLES = ("technical", "evaluator")
SIGNATURE_LABELS = {
    "technical": "Responsável Técnico",
    "evaluator": "Avaliador",
}
SIGNATURE_MAX_BYTES = 2 * 1024 * 1024  # 2 MB por assinatura

EQUIPMENT_CATEGORY = DEFAULT_CATEGORY


def get_worker_photos_dir() -> str:
    """Retorna e cria o diretório de fotografias dos funcionários."""
    path = os.path.join(PHOTOS_DIR, "workers")
    os.makedirs(path, exist_ok=True)
    return path


def get_signatures_dir() -> str:
    """Retorna e cria o diretório das assinaturas digitais."""
    path = os.path.join(PHOTOS_DIR, "signatures")
    os.makedirs(path, exist_ok=True)
    return path


def _empty_signature() -> dict:
    return {"name": "", "path": "", "filename": "", "signed_at": ""}


def _ensure_signatures(visit: dict) -> dict:
    signatures = visit.get("signatures")
    if not isinstance(signatures, dict):
        signatures = {}
    for role in SIGNATURE_ROLES:
        current = signatures.get(role)
        if not isinstance(current, dict):
            current = {}
        signatures[role] = {**_empty_signature(), **current}
    visit["signatures"] = signatures
    return signatures


def init_storage():
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(PHOTOS_DIR, exist_ok=True)
    get_worker_photos_dir()
    get_signatures_dir()
    if not os.path.exists(CLIENTS_FILE):
        _write_json_file(CLIENTS_FILE, {}, "os dados de clientes")
    if not os.path.exists(VISITS_FILE):
        _write_json_file(VISITS_FILE, {}, "os dados de visitas")

def _merge_control_record(incoming: dict, disk: dict) -> None:
    """Preserva no registro sendo salvo os campos de controle mais recentes."""
    if not isinstance(incoming, dict) or not isinstance(disk, dict):
        return
    _copy_control_keys(incoming, disk, _CONTROL_VISIT_KEYS)
    disk_photos = disk.get("photos") if isinstance(disk.get("photos"), list) else []
    incoming_photos = incoming.get("photos") if isinstance(incoming.get("photos"), list) else []
    by_id = {
        str(photo.get("id")): photo
        for photo in incoming_photos
        if isinstance(photo, dict) and photo.get("id") is not None
    }
    for photo in disk_photos:
        if not isinstance(photo, dict):
            continue
        target = by_id.get(str(photo.get("id")))
        if target is not None:
            _copy_control_keys(target, photo, _CONTROL_FILE_KEYS)
    for key in ("worker",):
        if isinstance(incoming.get(key), dict) and isinstance(disk.get(key), dict):
            _copy_control_keys(incoming[key], disk[key], _CONTROL_FILE_KEYS)
    if isinstance(incoming.get("signatures"), dict) and isinstance(disk.get("signatures"), dict):
        for role, info in disk["signatures"].items():
            if isinstance(incoming["signatures"].get(role), dict) and isinstance(info, dict):
                _copy_control_keys(incoming["signatures"][role], info, _CONTROL_FILE_KEYS)


def _merge_client_controls_from_disk(clients: dict) -> None:
    try:
        disk = _load_json_file(CLIENTS_FILE, "os dados de clientes")
    except Exception:
        return
    for client_id, record in clients.items():
        disk_record = disk.get(client_id)
        if isinstance(record, dict) and isinstance(disk_record, dict):
            _copy_control_keys(
                record,
                disk_record,
                ("xano_id", "xano_synced_at", "xano_payload_hash"),
            )


def load_clients() -> dict:
    init_storage()
    return _load_json_cached(CLIENTS_FILE, "os dados de clientes")

def save_clients(clients: dict, *, merge_controls: bool = True):
    with _DATA_LOCK:
        if merge_controls:
            _merge_client_controls_from_disk(clients)
        _write_json_file(CLIENTS_FILE, clients, "os dados de clientes")
        pending = [
            client_id
            for client_id in list(_PENDING_SYNC_CLIENTS)
            if str(client_id) in {str(key) for key in clients}
        ]
        _PENDING_SYNC_CLIENTS.difference_update(pending)
    if pending:
        try:
            from src import sync_queue
            from src.xano_sync import sync_enabled

            if sync_enabled():
                for client_id in pending:
                    sync_queue.enqueue_client(str(client_id))
        except Exception:
            pass

def load_visits() -> dict:
    init_storage()
    return _load_json_cached(VISITS_FILE, "os dados de visitas")

def save_visits(visits: dict, *, merge_controls: bool = True):
    with _DATA_LOCK:
        if merge_controls:
            try:
                disk = _load_json_file(VISITS_FILE, "os dados de visitas")
            except Exception:
                disk = {}
            # Não descarta uma visita que a recuperação em segundo plano acabou
            # de trazer do Xano enquanto o técnico salvava outra tela.
            for visit_id, disk_record in disk.items():
                visits.setdefault(visit_id, disk_record)
            for visit_id, record in visits.items():
                disk_record = disk.get(visit_id)
                if isinstance(record, dict) and isinstance(disk_record, dict):
                    _merge_control_record(record, disk_record)
        _write_json_file(VISITS_FILE, visits, "os dados de visitas")
        pending = [
            visit_id
            for visit_id in list(_PENDING_SYNC_VISITS)
            if str(visit_id) in {str(key) for key in visits}
        ]
        _PENDING_SYNC_VISITS.difference_update(pending)
    if pending:
        try:
            from src import sync_queue
            from src.xano_sync import sync_enabled

            if sync_enabled():
                for visit_id in pending:
                    sync_queue.enqueue_visit(str(visit_id))
        except Exception:
            pass

def add_client(name: str, cnpj: str, address: str, responsible: str, phone: str, email: str):
    clients = load_clients()
    client_id = str(uuid.uuid4())[:8]
    client = {
        "id": client_id,
        "name": name.strip(),
        "cnpj": cnpj.strip(),
        "address": address.strip(),
        "responsible": responsible.strip(),
        "phone": phone.strip(),
        "email": email.strip(),
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    client = _try_xano_sync_client(client)
    clients[client_id] = client
    try:
        save_clients(clients)
    except StorageError as exc:
        return False, None, str(exc)
    return True, client_id, "Cliente cadastrado com sucesso."

def update_client(client_id: str, name: str, cnpj: str, address: str, responsible: str, phone: str, email: str):
    clients = load_clients()
    if client_id not in clients:
        return False, "Cliente não encontrado."
    clients[client_id].update({
        "name": name.strip(),
        "cnpj": cnpj.strip(),
        "address": address.strip(),
        "responsible": responsible.strip(),
        "phone": phone.strip(),
        "email": email.strip()
    })
    clients[client_id] = _try_xano_sync_client(clients[client_id])
    try:
        save_clients(clients)
    except StorageError as exc:
        return False, str(exc)
    return True, "Cliente atualizado com sucesso."

def delete_client(client_id: str):
    clients = load_clients()
    if client_id not in clients:
        return False, "Cliente não encontrado."
    removed_client = dict(clients[client_id])
    del clients[client_id]
    try:
        save_clients(clients)
    except StorageError as exc:
        return False, str(exc)
    if _try_xano_delete_client(removed_client):
        return True, "Cliente removido com sucesso."
    return True, (
        "Cliente removido neste aparelho. A exclusão será enviada ao servidor "
        "quando houver internet."
    )

def _default_caderno_avaliacao() -> dict:
    """Estrutura padrão do Caderno de Avaliação de Agentes Químicos."""
    return {
        # Bloco A — Identificação da empresa
        "empresa_avaliada": "",
        "unidade": "",
        "estado": "",
        # Bloco B — Agente químico e amostragem
        "agente_quimico": "",
        "data_amostragem": "",
        "identificacao_amostra": "",
        "hora_inicial": "",
        "hora_final": "",
        "vazao_l_min": "",
        "temperatura_amostragem": "",
        # Bloco C — Identificação do trabalhador
        "setor": "",
        "funcionario": "",
        "funcao": "",
        "matricula": "",
        # Bloco D — Atividades desenvolvidas
        "atividades_desenvolvidas": "",
        # Bloco E — Equipamentos de proteção
        "epi": "",
        "epc": "",
        # Bloco F — Observações
        "obs": "",
        # Bloco G — Responsáveis e avaliador
        "responsavel_funcionario": "",
        "nome_responsavel": "",
        "avaliador": "",
        "nome_avaliador": "",
        # Caderno de Ruído (dosimetria) — usado quando a visita tem
        # equipamento de ruído selecionado. Os campos comuns acima
        # (empresa, data, horários, funcionário, EPI...) são compartilhados.
        "calibrador": "",
        "calibracao_inicial_db": "",
        "calibracao_final_db": "",
        "criterio_referencia_db": "",
        "nivel_limiar_db": "",
        "incremento_duplicacao": "",
        "resultado_lavg_db": "",
        "resultado_dose_pct": "",
        "fontes_ruido": "",
        "protetor_auricular": "",
    }


CADERNO_TIPO_QUIMICO = "quimico"
CADERNO_TIPO_RUIDO = "ruido"
CADERNO_TITULOS = {
    CADERNO_TIPO_QUIMICO: "Caderno de Avaliação de Agentes Químicos",
    CADERNO_TIPO_RUIDO: "Caderno de Avaliação de Ruído (Dosimetria)",
}


def _is_noise_category(category) -> bool:
    text = str(category or "").strip().lower()
    return "ruído" in text or "ruido" in text


def caderno_tipo(visit: dict) -> str:
    """Define qual caderno a visita usa a partir dos equipamentos escolhidos.

    Equipamento de ruído selecionado (do catálogo ou digitado) → caderno de
    ruído. Sem equipamento de ruído → caderno de agentes químicos.
    """
    selected = get_visit_equipment(visit)
    if not selected:
        return CADERNO_TIPO_QUIMICO
    equipment = visit.get("equipment") if isinstance(visit, dict) else None
    visit_category = equipment.get("category") if isinstance(equipment, dict) else ""
    by_code = equipment_by_code()
    for item in selected:
        category = (
            item.get("categoria")
            or (by_code.get(str(item.get("codigo") or "")) or {}).get("categoria")
            or visit_category
            or DEFAULT_CATEGORY
        )
        if _is_noise_category(category):
            return CADERNO_TIPO_RUIDO
    return CADERNO_TIPO_QUIMICO


def get_caderno_avaliacao(visit: dict) -> dict:
    """Retorna o caderno de avaliação mesclado aos padrões (compatível com visitas antigas)."""
    if not isinstance(visit, dict):
        return _default_caderno_avaliacao()
    caderno = visit.get("caderno_avaliacao")
    if not isinstance(caderno, dict):
        caderno = {}
    merged = _default_caderno_avaliacao()
    merged.update(caderno)
    return merged


def add_visit(
    client_id: str,
    technician: str,
    date: str,
    status: str = "Rascunho",
    worker_name: str = "",
    date_start: str = "",
    date_end: str = "",
    horario: str = "",
    *,
    visit_type: str = "",
    objective: str = "",
    company_details: dict = None,
    sst_checklist: dict = None,
    sst_observations: dict = None,
    technical_observations: dict = None,
    caderno_avaliacao: dict = None,
):
    clients = load_clients()
    if client_id not in clients:
        return False, None, "Cliente não encontrado."

    visits = load_visits()
    visit_id = str(uuid.uuid4())[:8]
    client_name = clients[client_id]["name"]
    clean_worker = worker_name.strip()
    start = str(date_start or date or "").strip()
    end = str(date_end or start or "").strip()
    clean_horario = str(horario or "").strip()
    caderno = _default_caderno_avaliacao()
    if isinstance(caderno_avaliacao, dict):
        caderno.update(caderno_avaliacao)

    visit = {
        "id": visit_id,
        "client_id": client_id,
        "client_name": client_name,
        # Campo legado: mantém a data principal da visita.
        "date": start or str(date or ""),
        "date_start": start,
        "date_end": end,
        "horario": clean_horario,
        "technician": technician,
        "status": status,  # "Rascunho", "Em Andamento", "Finalizada"
        # Campos ampliados do cadastro (opcionais e compatíveis com visitas antigas).
        "visit_type": str(visit_type or "").strip(),
        "objective": str(objective or "").strip(),
        "company_details": company_details if isinstance(company_details, dict) else {},
        "sst_checklist": sst_checklist if isinstance(sst_checklist, dict) else {},
        # Observações individuais por tópico do checklist SST (compatível com
        # visitas antigas, que não possuem este campo).
        "sst_observations": (
            sst_observations if isinstance(sst_observations, dict) else {}
        ),
        "technical_observations": (
            technical_observations if isinstance(technical_observations, dict) else {}
        ),
        "worker": {
            "name": clean_worker,
            "photo_path": "",
            "photo_filename": "",
        },
        "worker_name": clean_worker,
        "worker_photo": "",
        "forms": {},
        "observations": "",
        "conclusions": "",
        "caderno_avaliacao": caderno,
        "weather": {
            # Temperatura externa (clima) capturada pela localização.
            "temperature_c": None,
            # Temperatura interna medida com termômetro na empresa (opcional).
            "internal_temperature_c": None,
            "humidity_pct": None,
            "description": "",
            "city": "",
            "latitude": None,
            "longitude": None,
            "source": "",
            "captured_at": "",
        },
        "signatures": {
            role: _empty_signature() for role in SIGNATURE_ROLES
        },
        "equipment": {
            "category": EQUIPMENT_CATEGORY,
            "selected": [],
        },
        "measurements": [],
        "photos": [],
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    visit = _try_xano_sync_visit(visit)
    visits[visit_id] = visit
    try:
        save_visits(visits)
    except StorageError as exc:
        return False, None, str(exc)
    return True, visit_id, "Visita iniciada com sucesso."

def update_visit(
    visit_id: str,
    forms: dict,
    observations: str,
    conclusions: str,
    status: str,
    worker: dict = None,
    *,
    client_id: str = None,
    technician: str = None,
    date: str = None,
    date_start: str = None,
    date_end: str = None,
    horario: str = None,
    caderno_avaliacao: dict = None,
    sst_observations: dict = None,
    sst_checklist: dict = None,
    technical_observations: dict = None,
):
    visits = load_visits()
    if visit_id not in visits:
        return False, "Visita não encontrada."

    previous_status = visits[visit_id].get("status")
    visits[visit_id]["forms"] = forms
    visits[visit_id]["observations"] = observations
    visits[visit_id]["conclusions"] = conclusions
    visits[visit_id]["status"] = status
    if worker is not None:
        if not isinstance(visits[visit_id].get("worker"), dict):
            visits[visit_id]["worker"] = {}
        visits[visit_id]["worker"].update(worker)
        if "name" in worker:
            visits[visit_id]["worker_name"] = str(worker["name"]).strip()
        if "photo_path" in worker:
            visits[visit_id]["worker_photo"] = worker["photo_path"]

    if client_id is not None:
        clients = load_clients()
        client = clients.get(str(client_id))
        if client is None:
            return False, "Cliente não encontrado."
        visits[visit_id]["client_id"] = str(client_id)
        visits[visit_id]["client_name"] = client.get("name", "")

    if technician is not None:
        visits[visit_id]["technician"] = str(technician).strip()

    if date_start is not None or date is not None:
        start = str(date_start if date_start is not None else date or "").strip()
        if start:
            visits[visit_id]["date_start"] = start
            visits[visit_id]["date"] = start
    if date_end is not None:
        visits[visit_id]["date_end"] = str(date_end or "").strip()

    if horario is not None:
        visits[visit_id]["horario"] = str(horario or "").strip()

    if caderno_avaliacao is not None:
        current = visits[visit_id].get("caderno_avaliacao")
        if not isinstance(current, dict):
            current = _default_caderno_avaliacao()
        if isinstance(caderno_avaliacao, dict):
            current.update(caderno_avaliacao)
        visits[visit_id]["caderno_avaliacao"] = current

    # Mescla por tópico: uma atualização parcial nunca apaga observações de
    # outros tópicos nem altera as respostas do checklist.
    if sst_observations is not None:
        current_obs = visits[visit_id].get("sst_observations")
        if not isinstance(current_obs, dict):
            current_obs = {}
        if isinstance(sst_observations, dict):
            for topic_key, value in sst_observations.items():
                current_obs[str(topic_key)] = "" if value is None else str(value)
        visits[visit_id]["sst_observations"] = current_obs

    # Respostas do checklist SST (Conforme/Não conforme/Não aplicável). A
    # mesclagem mantém as respostas existentes e permite atualizar uma ou mais.
    if sst_checklist is not None:
        current_answers = visits[visit_id].get("sst_checklist")
        if not isinstance(current_answers, dict):
            current_answers = {}
        if isinstance(sst_checklist, dict):
            for item_key, value in sst_checklist.items():
                current_answers[str(item_key)] = (
                    "" if value is None else str(value)
                )
        visits[visit_id]["sst_checklist"] = current_answers

    # Observações técnicas (6 campos preservados da antiga Nova Visita).
    if technical_observations is not None:
        current_technical = visits[visit_id].get("technical_observations")
        if not isinstance(current_technical, dict):
            current_technical = {}
        if isinstance(technical_observations, dict):
            for field_key, value in technical_observations.items():
                current_technical[str(field_key)] = (
                    "" if value is None else str(value)
                )
        visits[visit_id]["technical_observations"] = current_technical

    visits[visit_id]["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    visits[visit_id] = _try_xano_sync_visit(visits[visit_id], visits)
    try:
        save_visits(visits)
    except StorageError as exc:
        return False, str(exc)
    if previous_status != "Finalizada" and status == "Finalizada":
        return True, _finalize_sync_message(visit_id)
    return True, "Visita salva com sucesso."


def _finalize_sync_message(visit_id: str) -> str:
    """Espera o envio da visita finalizada e devolve a mensagem ao técnico."""
    try:
        from src import sync_queue

        flushed = sync_queue.flush_for_visit(
            visit_id, timeout=sync_queue.DEFAULT_FLUSH_TIMEOUT
        )
        pending = sync_queue.pending_for_visit(visit_id)
    except Exception:
        flushed = False
        pending = 0
    if not flushed or pending:
        return (
            "Visita finalizada neste aparelho. O envio ao servidor ficou pendente "
            "e será retomado automaticamente quando houver internet."
        )
    return "Status atualizado para Finalizada e enviado ao servidor."


VISIT_STATUSES = ("Rascunho", "Em Andamento", "Finalizada")


def set_visit_status(visit_id: str, status: str) -> tuple[bool, str]:
    """Atualiza apenas o status da visita, preservando todo o restante do registro."""
    clean_status = str(status or "").strip()
    if clean_status not in VISIT_STATUSES:
        return False, "Status inválido."
    visits = load_visits()
    if visit_id not in visits:
        return False, "Visita não encontrada."
    previous_status = visits[visit_id].get("status")
    visits[visit_id]["status"] = clean_status
    visits[visit_id]["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    visits[visit_id] = _try_xano_sync_visit(visits[visit_id], visits)
    try:
        save_visits(visits)
    except StorageError as exc:
        return False, str(exc)
    if previous_status != "Finalizada" and clean_status == "Finalizada":
        return True, _finalize_sync_message(visit_id)
    return True, f"Status atualizado para {clean_status}."


def save_visit_weather(
    visit_id: str,
    temperature_c,
    humidity_pct=None,
    *,
    internal_temperature_c=None,
    description: str = "",
    city: str = "",
    latitude=None,
    longitude=None,
    source: str = "Manual",
    captured_at: str = None,
) -> tuple[bool, str]:
    """Salva a temperatura externa/interna, a umidade e a origem do dado."""
    visits = load_visits()
    if visit_id not in visits:
        return False, "Visita não encontrada."

    def _to_float(value, digits=1):
        if value is None or value == "":
            return None
        try:
            return round(float(value), digits)
        except (TypeError, ValueError):
            return None

    def _to_coord(value):
        if value is None or value == "":
            return None
        try:
            return round(float(value), 6)
        except (TypeError, ValueError):
            return None

    weather = visits[visit_id].get("weather")
    if not isinstance(weather, dict):
        weather = {}

    weather.update(
        {
            "temperature_c": _to_float(temperature_c),
            "internal_temperature_c": _to_float(internal_temperature_c),
            "humidity_pct": _to_float(humidity_pct),
            "description": str(description or "").strip(),
            "city": str(city or "").strip(),
            "latitude": _to_coord(latitude),
            "longitude": _to_coord(longitude),
            "source": str(source or "Manual").strip(),
            "captured_at": captured_at
            or datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
    )
    visits[visit_id]["weather"] = weather
    visits[visit_id]["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    visits[visit_id] = _try_xano_sync_visit(visits[visit_id])
    try:
        save_visits(visits)
    except StorageError as exc:
        return False, str(exc)
    return True, "Temperatura e umidade salvas com sucesso."


# ---------------------------------------------------------------------------
# Equipamentos de Dosimetria de Ruído e medições vinculadas
# ---------------------------------------------------------------------------
def _measurement_for_equipment(item: dict, created_at: str = "") -> dict:
    """Cria o registro de medição correspondente a um equipamento."""
    code = str(item.get("codigo") or "").strip()
    identification = str(item.get("identificacao") or "")
    brand = str(item.get("marca") or "")
    label = f"{brand} {identification}".strip() or identification
    return {
        "id": f"meas_{code}" if code else "",
        "category": str(item.get("categoria") or EQUIPMENT_CATEGORY),
        "equipment_code": code,
        "equipment_brand": brand,
        "equipment_model": str(item.get("modelo") or ""),
        "equipment_identification": identification,
        "horario": str(item.get("horario") or ""),
        "identificacao_registro": str(item.get("identificacao_registro") or label),
        "created_at": created_at,
    }


def _normalise_identification(value) -> str:
    """Normaliza identificações antigas para comparação (ex.: 03440 -> 3440)."""
    text = str(value or "").strip().upper()
    if text.isdigit():
        return text.lstrip("0") or "0"
    return text


def _ensure_equipment(visit: dict) -> dict:
    equipment = visit.get("equipment")
    if not isinstance(equipment, dict):
        equipment = {}
    selected = equipment.get("selected")
    if not isinstance(selected, list):
        selected = []
    equipment["category"] = str(equipment.get("category") or EQUIPMENT_CATEGORY)
    equipment["selected"] = [
        dict(item) for item in selected if isinstance(item, dict)
    ]
    visit["equipment"] = equipment
    return equipment


def _ensure_measurements(visit: dict) -> list[dict]:
    measurements = visit.get("measurements")
    if not isinstance(measurements, list):
        measurements = []
    visit["measurements"] = [
        dict(item) for item in measurements if isinstance(item, dict)
    ]
    return visit["measurements"]


def get_visit_equipment(visit: dict) -> list[dict]:
    """Retorna os equipamentos selecionados na visita.

    O campo aditivo ``equipment.selected`` é a fonte de verdade. Visitas antigas
    que ainda usam ``devices`` são lidas como compatibilidade, sem alterar o
    registro até que o técnico salve uma nova seleção.
    """
    if not isinstance(visit, dict):
        return []

    equipment = visit.get("equipment")
    if isinstance(equipment, dict) and isinstance(equipment.get("selected"), list):
        return [
            dict(item)
            for item in equipment["selected"]
            if isinstance(item, dict)
        ]

    devices = visit.get("devices")
    if not isinstance(devices, list):
        return []

    by_code = equipment_by_code()
    by_identification = {
        _normalise_identification(item["identificacao"]): item
        for item in by_code.values()
    }
    result: list[dict] = []
    seen: set[str] = set()
    for device in devices:
        if not isinstance(device, dict):
            continue
        match = by_code.get(str(device.get("codigo") or ""))
        if match is None:
            for key in ("identificacao", "num_equipamento", "num_serie"):
                match = by_identification.get(
                    _normalise_identification(device.get(key))
                )
                if match:
                    break
        if match and match["codigo"] not in seen:
            result.append(dict(match))
            seen.add(match["codigo"])

    catalog_order = {code: index for index, code in enumerate(by_code)}
    result.sort(key=lambda item: catalog_order.get(item["codigo"], len(by_code)))
    return result


def first_pending_visit_step(visit: dict) -> int:
    """Primeira etapa pendente do preenchimento de uma visita.

    Etapas: 0 = identificação, 1 = equipamentos, 2 = caderno de avaliação.
    Esta é a única fonte da regra, usada tanto pela lista de visitas quanto
    pelo histórico de clientes (que antes usava índices de seções do formulário).
    """
    if not isinstance(visit, dict):
        return 0
    if not str(visit.get("client_id") or "").strip():
        return 0
    if not str(visit.get("date_start") or visit.get("date") or "").strip():
        return 0
    if not get_visit_equipment(visit):
        return 1
    return 2


def get_visit_measurements(visit: dict) -> list[dict]:
    """Retorna as medições vinculadas aos equipamentos da visita."""
    if not isinstance(visit, dict):
        return []

    measurements = visit.get("measurements")
    if isinstance(measurements, list):
        return [dict(item) for item in measurements if isinstance(item, dict)]

    return [
        _measurement_for_equipment(item, str(item.get("created_at") or ""))
        for item in get_visit_equipment(visit)
    ]


def save_visit_equipment(visit_id: str, codes) -> tuple[bool, str]:
    """Salva a seleção de equipamentos e sincroniza as medições vinculadas.

    ``codes`` aceita uma lista de códigos internos ou de registros de
    equipamento. Códigos fora do catálogo são rejeitados para que nenhuma
    opção não fornecida pela equipe seja gravada.
    """
    visits = load_visits()
    if visit_id not in visits:
        return False, "Visita não encontrada."

    visit = visits[visit_id]
    # Equipamentos digitados manualmente já gravados na visita, para que a
    # seleção possa ser refeita apenas pelos códigos (ex.: ao clicar no botão).
    stored_manual = {
        str(item.get("codigo")): item
        for item in get_visit_equipment(visit)
        if is_manual_code(item.get("codigo"))
    }

    raw_codes = []
    manual_items: list[dict] = []
    seen_manual: set[str] = set()
    for code in codes or []:
        if isinstance(code, dict):
            code_value = str(code.get("codigo") or "").strip()
            if is_manual_code(code_value) or code.get("manual"):
                try:
                    item = manual_equipment(code.get("identificacao"), code.get("marca"))
                except ValueError as exc:
                    return False, str(exc)
                if item["codigo"] not in seen_manual:
                    manual_items.append(item)
                    seen_manual.add(item["codigo"])
                continue
            raw_codes.append(code_value)
        elif is_manual_code(code):
            stored = stored_manual.get(str(code))
            if stored is None:
                return False, f"Equipamento não encontrado na visita: {code}."
            item = {
                key: stored.get(key)
                for key in ("codigo", "categoria", "marca", "modelo", "identificacao")
            }
            item["modelo"] = str(item.get("modelo") or "")
            item["manual"] = True
            if item["codigo"] not in seen_manual:
                manual_items.append(item)
                seen_manual.add(item["codigo"])
        else:
            raw_codes.append(code)

    try:
        selected_items = normalize_equipment_codes(raw_codes) + manual_items
    except ValueError as exc:
        return False, str(exc)

    equipment = _ensure_equipment(visit)
    measurements = _ensure_measurements(visit)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    existing = {
        str(measurement.get("equipment_code")): measurement
        for measurement in measurements
        if measurement.get("equipment_code")
    }

    selected_records = []
    synced_measurements = []
    for item in selected_items:
        code = item["codigo"]
        measurement = existing.get(code)
        if measurement is None:
            measurement = _measurement_for_equipment(item, now)
        else:
            measurement = dict(measurement)
            measurement.update(
                {
                    "category": item["categoria"],
                    "equipment_brand": item["marca"],
                    "equipment_model": item["modelo"],
                    "equipment_identification": item["identificacao"],
                }
            )
            measurement.setdefault(
                "identificacao_registro",
                _measurement_for_equipment(item).get("identificacao_registro", ""),
            )
        measurement.setdefault("id", f"meas_{code}")
        measurement.setdefault("created_at", now)
        measurement.setdefault("horario", "")
        synced_measurements.append(measurement)
        selected_records.append(
            {
                **item,
                "horario": str(measurement.get("horario") or ""),
                "identificacao_registro": str(
                    measurement.get("identificacao_registro") or ""
                ),
                "measurement_id": measurement["id"],
            }
        )

    equipment["category"] = EQUIPMENT_CATEGORY
    equipment["selected"] = selected_records
    visit["equipment"] = equipment
    visit["measurements"] = synced_measurements
    visit["updated_at"] = now
    visits[visit_id] = _try_xano_sync_visit(visit, visits)
    try:
        save_visits(visits)
    except StorageError as exc:
        return False, str(exc)
    return True, "Equipamentos da visita atualizados com sucesso."


def add_manual_equipment(visit_id: str, identificacao, marca: str = "Outro") -> tuple[bool, str]:
    """Adiciona à visita um equipamento digitado pelo técnico.

    Mantém todos os equipamentos já selecionados e cria a medição vinculada,
    como acontece com os equipamentos do catálogo.
    """
    visits = load_visits()
    if visit_id not in visits:
        return False, "Visita não encontrada."
    try:
        item = manual_equipment(identificacao, marca)
    except ValueError as exc:
        return False, str(exc)

    current = get_visit_equipment(visits[visit_id])
    if any(str(existing.get("codigo")) == item["codigo"] for existing in current):
        return False, f"O equipamento {equipment_label(item)} já foi adicionado nesta visita."

    selection = [str(existing.get("codigo")) for existing in current if existing.get("codigo")]
    selection.append(item)
    ok, message = save_visit_equipment(visit_id, selection)
    if ok:
        return True, f"Equipamento {equipment_label(item)} adicionado."
    return False, message


def visit_equipment_labels(visit: dict) -> list[str]:
    """Rótulos dos equipamentos selecionados, na ordem do catálogo."""
    return [equipment_label(item) for item in get_visit_equipment(visit)]


def visit_measurement_labels(visit: dict) -> list[str]:
    """Identificadores legíveis das medições vinculadas."""
    labels = []
    for measurement in get_visit_measurements(visit):
        label = str(
            measurement.get("identificacao_registro")
            or measurement.get("id")
            or ""
        ).strip()
        if label:
            labels.append(label)
    return labels


def update_visit_measurement(visit_id: str, equipment_code: str, **fields) -> tuple[bool, str]:
    """Atualiza campos de uma medição vinculada a um equipamento."""
    visits = load_visits()
    if visit_id not in visits:
        return False, "Visita não encontrada."

    visit = visits[visit_id]
    equipment = _ensure_equipment(visit)
    measurements = _ensure_measurements(visit)
    found = False
    for measurement in measurements:
        if str(measurement.get("equipment_code")) != str(equipment_code):
            continue
        found = True
        for key, value in fields.items():
            if value is None:
                continue
            measurement[key] = value
        horario = str(measurement.get("horario") or "").strip()
        brand = str(measurement.get("equipment_brand") or "").strip()
        ident = str(measurement.get("equipment_identification") or "").strip()
        base = f"{brand} {ident}".strip() or ident
        if horario:
            measurement["identificacao_registro"] = f"{horario} — {base}"
        else:
            measurement["identificacao_registro"] = base
        break

    if not found:
        return False, "Medição não encontrada para o equipamento informado."

    # Sincroniza horário/identificação nos itens selecionados.
    by_code = {
        str(measurement.get("equipment_code")): measurement
        for measurement in measurements
    }
    selected = []
    for item in equipment.get("selected", []):
        code = str(item.get("codigo") or "")
        measurement = by_code.get(code)
        if measurement:
            item = dict(item)
            item["horario"] = measurement.get("horario", "")
            item["identificacao_registro"] = measurement.get(
                "identificacao_registro", ""
            )
        selected.append(item)
    equipment["selected"] = selected
    visit["measurements"] = measurements
    visit["equipment"] = equipment
    visit["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    visits[visit_id] = _try_xano_sync_visit(visit, visits)
    try:
        save_visits(visits)
    except StorageError as exc:
        return False, str(exc)
    return True, "Medição atualizada com sucesso."


def missing_equipment(visit: dict) -> list[str]:
    """Lista pendências de equipamentos obrigatórios para finalizar."""
    if get_visit_equipment(visit):
        return []
    return ["Pelo menos um equipamento de Dosimetria de Ruído"]


def _decode_png_data_url(data_url: str) -> bytes:
    """Decodifica um data URL PNG e valida o tamanho máximo aceito."""
    prefix = "data:image/png;base64,"
    if not isinstance(data_url, str) or not data_url.startswith(prefix):
        raise ValueError("Formato de assinatura inválido.")
    encoded = data_url[len(prefix):]
    if not encoded:
        raise ValueError("Assinatura vazia.")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except Exception as exc:
        raise ValueError("Não foi possível decodificar a assinatura.") from exc
    if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("O arquivo da assinatura não é um PNG válido.")
    if len(raw) > SIGNATURE_MAX_BYTES:
        raise ValueError("A assinatura excede o tamanho máximo permitido.")
    return raw


def save_visit_signature(
    visit_id: str,
    role: str,
    *,
    data_url: str = None,
    name: str = None,
) -> tuple[bool, str]:
    """Salva o nome e/ou a imagem da assinatura vinculada à visita.

    ``data_url`` vazio remove a assinatura (usado pelo botão "Limpar").
    ``name`` pode ser atualizado separadamente, preservando a imagem.
    """
    if role not in SIGNATURE_ROLES:
        return False, "Tipo de assinatura inválido."

    visits = load_visits()
    if visit_id not in visits:
        return False, "Visita não encontrada."

    visit = visits[visit_id]
    signatures = _ensure_signatures(visit)
    signature = signatures[role]
    changed = False

    if name is not None:
        clean_name = str(name).strip()
        if signature.get("name") != clean_name:
            signature["name"] = clean_name
            changed = True

    if data_url is not None:
        old_path = signature.get("path")
        if not data_url:
            preserved_name = (
                str(name).strip()
                if name is not None
                else str(signature.get("name") or "").strip()
            )
            signature.update(_empty_signature())
            signature["name"] = preserved_name
            if old_path and os.path.exists(old_path):
                try:
                    os.remove(old_path)
                except Exception:
                    pass
            changed = True
        else:
            try:
                raw = _decode_png_data_url(data_url)
            except ValueError as exc:
                return False, str(exc)

            signatures_dir = get_signatures_dir()
            filename = f"{visit_id}_{role}.png"
            saved_path = os.path.join(signatures_dir, filename)
            try:
                with open(saved_path, "wb") as file:
                    file.write(raw)
            except Exception as exc:
                return False, f"Erro ao salvar assinatura: {exc}"

            signature.update(
                {
                    "path": saved_path,
                    "filename": filename,
                    "signed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                }
            )
            changed = True

    if changed:
        visit["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        # Envia a assinatura (imagem) e o nome ao Xano.
        visits[visit_id] = _try_xano_sync_visit(visit)
        try:
            save_visits(visits)
        except StorageError as exc:
            return False, str(exc)
    return True, "Assinatura salva com sucesso."


def remove_visit_signature(visit_id: str, role: str) -> tuple[bool, str]:
    """Remove a imagem da assinatura, mantendo o nome informado."""
    if role not in SIGNATURE_ROLES:
        return False, "Tipo de assinatura inválido."

    visits = load_visits()
    if visit_id not in visits:
        return False, "Visita não encontrada."

    signatures = _ensure_signatures(visits[visit_id])
    signature = signatures[role]
    old_path = signature.get("path")
    preserved_name = str(signature.get("name") or "").strip()
    signature.update(_empty_signature())
    signature["name"] = preserved_name
    if old_path and os.path.exists(old_path):
        try:
            os.remove(old_path)
        except Exception:
            pass
    visits[visit_id]["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    visits[visit_id] = _try_xano_sync_visit(visits[visit_id])
    try:
        save_visits(visits)
    except StorageError as exc:
        return False, str(exc)
    return True, "Assinatura removida com sucesso."


def visit_has_signature(visit: dict, role: str) -> bool:
    """Informa se a assinatura tem nome e arquivo de imagem existente."""
    signatures = visit.get("signatures") if isinstance(visit, dict) else None
    if not isinstance(signatures, dict):
        return False
    signature = signatures.get(role)
    if not isinstance(signature, dict):
        return False
    name = str(signature.get("name") or "").strip()
    path = signature.get("path")
    return bool(name and path and os.path.exists(path))


def missing_signatures(visit: dict) -> list[str]:
    """Lista os rótulos das assinaturas obrigatórias ainda pendentes."""
    return [
        SIGNATURE_LABELS[role]
        for role in SIGNATURE_ROLES
        if not visit_has_signature(visit, role)
    ]


def _prepare_photo_bytes(
    file_bytes: bytes,
    filename: str,
    *,
    validate_photo: bool = False,
) -> tuple[bytes, str]:
    """Normaliza uma foto para JPEG e corrige a orientação EXIF.

    A validação estrita é usada pelos campos novos de captura. Sem ela, o
    comportamento legado é preservado para chamadas antigas que gravam bytes
    arbitrários (importações e testes históricos).
    """
    try:
        from src.components.photo_capture.photo_capture import (
            PhotoValidationError,
            normalize_photo_bytes,
        )
    except Exception as exc:
        if validate_photo:
            raise ValueError(
                "Não foi possível carregar o validador de imagens."
            ) from exc
        return file_bytes, filename

    try:
        normalized = normalize_photo_bytes(file_bytes)
    except PhotoValidationError as exc:
        if validate_photo:
            raise ValueError(str(exc)) from exc
        return file_bytes, filename
    except Exception as exc:
        if validate_photo:
            raise ValueError(
                "Não foi possível validar a imagem enviada. Tente novamente."
            ) from exc
        return file_bytes, filename

    base = os.path.splitext(str(filename or "foto"))[0].strip() or "foto"
    return normalized, f"{base}.jpg"


def save_worker_photo(
    visit_id: str,
    file_bytes: bytes,
    filename: str,
    *,
    validate_photo: bool = False,
) -> tuple[bool, str, str]:
    """Salva ou substitui a fotografia do funcionário associada à visita.

    Quando ``validate_photo`` é verdadeiro, a imagem precisa ser JPG, PNG ou
    WEBP válida, com até 10 MB, e é convertida para JPEG antes da gravação.
    """
    visits = load_visits()
    if visit_id not in visits:
        return False, "", "Visita não encontrada."

    try:
        file_bytes, filename = _prepare_photo_bytes(
            file_bytes, filename, validate_photo=validate_photo
        )
    except ValueError as exc:
        return False, "", str(exc)

    workers_dir = get_worker_photos_dir()
    ext = os.path.splitext(filename)[1].lower() or ".jpg"
    if ext not in [".jpg", ".jpeg", ".png", ".webp"]:
        ext = ".jpg"

    saved_filename = f"worker_{visit_id}_{str(uuid.uuid4())[:8]}{ext}"
    saved_path = os.path.join(workers_dir, saved_filename)

    worker_data = visits[visit_id].get("worker")
    old_path = worker_data.get("photo_path") if isinstance(worker_data, dict) else None
    if not old_path and visits[visit_id].get("worker_photo"):
        old_path = visits[visit_id].get("worker_photo")

    try:
        with open(saved_path, "wb") as f:
            f.write(file_bytes)
    except Exception as e:
        return False, "", f"Erro ao salvar fotografia: {e}"

    if old_path and os.path.exists(old_path) and old_path != saved_path:
        try:
            os.remove(old_path)
        except Exception:
            pass

    if not isinstance(visits[visit_id].get("worker"), dict):
        visits[visit_id]["worker"] = {}

    visits[visit_id]["worker"]["photo_path"] = saved_path
    visits[visit_id]["worker"]["photo_filename"] = saved_filename
    visits[visit_id]["worker_photo"] = saved_path
    visits[visit_id]["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    visits[visit_id] = _try_xano_sync_visit(visits[visit_id])
    try:
        save_visits(visits)
    except StorageError as exc:
        return False, "", str(exc)
    return True, saved_path, "Foto do funcionário salva com sucesso."


def remove_worker_photo(visit_id: str) -> tuple[bool, str]:
    """Remove a fotografia do funcionário da visita e do disco."""
    visits = load_visits()
    if visit_id not in visits:
        return False, "Visita não encontrada."

    worker_data = visits[visit_id].get("worker")
    old_path = worker_data.get("photo_path") if isinstance(worker_data, dict) else None
    if not old_path and visits[visit_id].get("worker_photo"):
        old_path = visits[visit_id].get("worker_photo")

    if old_path and os.path.exists(old_path):
        try:
            os.remove(old_path)
        except Exception:
            pass

    if isinstance(visits[visit_id].get("worker"), dict):
        visits[visit_id]["worker"]["photo_path"] = ""
        visits[visit_id]["worker"]["photo_filename"] = ""
    visits[visit_id]["worker_photo"] = ""
    visits[visit_id]["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    visits[visit_id] = _try_xano_sync_visit(visits[visit_id])
    try:
        save_visits(visits)
    except StorageError as exc:
        return False, str(exc)
    try:
        from src import sync_queue
        from src.xano_sync import sync_enabled

        if sync_enabled():
            synced = sync_queue.flush_for_visit(
                visit_id, timeout=sync_queue.DEFAULT_FLUSH_TIMEOUT
            )
            if not synced:
                return True, (
                    "Foto do funcionário removida neste aparelho. A exclusão "
                    "será enviada ao servidor quando houver internet."
                )
    except Exception:
        pass
    return True, "Foto do funcionário removida com sucesso."


def update_worker_info(visit_id: str, name: str) -> tuple[bool, str]:
    """Atualiza a identificação do funcionário responsável na visita."""
    visits = load_visits()
    if visit_id not in visits:
        return False, "Visita não encontrada."

    if not isinstance(visits[visit_id].get("worker"), dict):
        visits[visit_id]["worker"] = {}

    clean_name = name.strip()
    visits[visit_id]["worker"]["name"] = clean_name
    visits[visit_id]["worker_name"] = clean_name
    visits[visit_id]["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    visits[visit_id] = _try_xano_sync_visit(visits[visit_id])
    try:
        save_visits(visits)
    except StorageError as exc:
        return False, str(exc)
    return True, "Identificação do funcionário atualizada com sucesso."

def _photo_registro(horario: str, equipment_label: str, identificacao_registro: str = "") -> str:
    horario = str(horario or "").strip()
    equipment_label = str(equipment_label or "").strip()
    if horario and equipment_label:
        return f"{horario} — {equipment_label}"
    if horario and identificacao_registro:
        # tenta preservar identificação existente se já vier no padrão
        return str(identificacao_registro).strip() or horario
    if equipment_label:
        return equipment_label
    return str(identificacao_registro or "").strip()


def add_photo_to_visit(
    visit_id: str,
    file_bytes: bytes,
    filename: str,
    description: str,
    *,
    equipment_code: str = "",
    identificacao_registro: str = "",
    horario: str = "",
    equipment_label: str = "",
    observations: str = "",
    validate_photo: bool = False,
):
    visits = load_visits()
    if visit_id not in visits:
        return False, "Visita não encontrada."

    try:
        file_bytes, filename = _prepare_photo_bytes(
            file_bytes, filename, validate_photo=validate_photo
        )
    except ValueError as exc:
        return False, str(exc)

    photo_id = str(uuid.uuid4())[:8]
    ext = os.path.splitext(filename)[1] or ".jpg"
    saved_filename = f"{visit_id}_{photo_id}{ext}"
    saved_path = os.path.join(PHOTOS_DIR, saved_filename)

    with open(saved_path, "wb") as f:
        f.write(file_bytes)

    # Espelhamento opcional em storage/photos (não altera o caminho oficial).
    try:
        from src.storage_bridge import mirror_file

        mirror_file(saved_path, "photos")
    except Exception:
        pass

    registro = _photo_registro(horario, equipment_label, identificacao_registro)
    photo_record = {
        "id": photo_id,
        "filename": filename,
        "path": saved_path,
        "saved_filename": saved_filename,
        "description": str(description or "").strip(),
        "observations": str(observations or "").strip(),
        "horario": str(horario or "").strip(),
        "equipment_code": str(equipment_code or ""),
        "equipment_label": str(equipment_label or "").strip(),
        "identificacao_registro": registro,
        "uploaded_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }

    visits[visit_id].setdefault("photos", []).append(photo_record)
    visits[visit_id]["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    visits[visit_id] = _try_xano_sync_visit(visits[visit_id])
    try:
        save_visits(visits)
    except StorageError as exc:
        return False, str(exc)
    return True, "Fotografia anexada com sucesso."

def replace_photo_in_visit(
    visit_id: str,
    photo_id: str,
    file_bytes: bytes,
    filename: str,
    description: str,
    *,
    equipment_code: str = None,
    identificacao_registro: str = None,
    horario: str = None,
    equipment_label: str = None,
    observations: str = None,
    validate_photo: bool = False,
):
    """Substitui uma fotografia existente, mantendo o histórico da visita."""
    visits = load_visits()
    if visit_id not in visits:
        return False, "Visita não encontrada."

    photos = visits[visit_id].get("photos", [])
    target = next((p for p in photos if p["id"] == photo_id), None)
    if target is None:
        return False, "Fotografia não encontrada."

    try:
        file_bytes, filename = _prepare_photo_bytes(
            file_bytes, filename, validate_photo=validate_photo
        )
    except ValueError as exc:
        return False, str(exc)

    new_photo_id = str(uuid.uuid4())[:8]
    ext = os.path.splitext(filename)[1] or ".jpg"
    saved_filename = f"{visit_id}_{new_photo_id}{ext}"
    saved_path = os.path.join(PHOTOS_DIR, saved_filename)

    with open(saved_path, "wb") as f:
        f.write(file_bytes)

    old_path = target.get("path")
    target.update(
        {
            "id": new_photo_id,
            "filename": filename,
            "path": saved_path,
            "saved_filename": saved_filename,
            "description": str(description or "").strip(),
            "uploaded_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
    )
    if observations is not None:
        target["observations"] = str(observations or "").strip()
    if equipment_code is not None:
        target["equipment_code"] = str(equipment_code or "")
    if horario is not None:
        target["horario"] = str(horario or "").strip()
    if equipment_label is not None:
        target["equipment_label"] = str(equipment_label or "").strip()
    if identificacao_registro is not None or horario is not None or equipment_label is not None:
        target["identificacao_registro"] = _photo_registro(
            target.get("horario", ""),
            target.get("equipment_label", ""),
            identificacao_registro if identificacao_registro is not None else target.get("identificacao_registro", ""),
        )

    visits[visit_id]["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    visits[visit_id] = _try_xano_sync_visit(visits[visit_id])
    try:
        save_visits(visits)
    except StorageError as exc:
        return False, str(exc)

    if old_path and os.path.exists(old_path):
        try:
            os.remove(old_path)
        except Exception:
            pass

    return True, "Fotografia substituída com sucesso."


def update_photo_in_visit(
    visit_id: str,
    photo_id: str,
    *,
    description: str = None,
    observations: str = None,
    horario: str = None,
    equipment_code: str = None,
    equipment_label: str = None,
    identificacao_registro: str = None,
):
    """Atualiza legenda, observações e identificação de uma fotografia."""
    visits = load_visits()
    if visit_id not in visits:
        return False, "Visita não encontrada."

    photos = visits[visit_id].get("photos", [])
    target = next((p for p in photos if p["id"] == photo_id), None)
    if target is None:
        return False, "Fotografia não encontrada."

    if description is not None:
        target["description"] = str(description or "").strip()
    if observations is not None:
        target["observations"] = str(observations or "").strip()
    if equipment_code is not None:
        target["equipment_code"] = str(equipment_code or "")
    if horario is not None:
        target["horario"] = str(horario or "").strip()
    if equipment_label is not None:
        target["equipment_label"] = str(equipment_label or "").strip()
    if (
        identificacao_registro is not None
        or horario is not None
        or equipment_label is not None
    ):
        target["identificacao_registro"] = _photo_registro(
            target.get("horario", ""),
            target.get("equipment_label", ""),
            identificacao_registro if identificacao_registro is not None else target.get("identificacao_registro", ""),
        )

    visits[visit_id]["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    visits[visit_id] = _try_xano_sync_visit(visits[visit_id])
    try:
        save_visits(visits)
    except StorageError as exc:
        return False, str(exc)
    return True, "Fotografia atualizada com sucesso."


def remove_photo_from_visit(visit_id: str, photo_id: str):
    visits = load_visits()
    if visit_id not in visits:
        return False, "Visita não encontrada."

    photos = visits[visit_id].get("photos", [])
    updated_photos = []
    removed_photo = None
    for p in photos:
        if p["id"] == photo_id:
            removed_photo = dict(p)
            try:
                if os.path.exists(p.get("path", "")):
                    os.remove(p["path"])
            except Exception:
                pass
        else:
            updated_photos.append(p)

    visits[visit_id]["photos"] = updated_photos
    visits[visit_id]["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    visits[visit_id] = _try_xano_sync_visit(visits[visit_id])
    try:
        save_visits(visits)
    except StorageError as exc:
        return False, str(exc)
    if removed_photo:
        if not _try_xano_delete_photo(removed_photo, visit_id=visit_id):
            return True, (
                "Fotografia removida neste aparelho. A exclusão será enviada "
                "ao servidor quando houver internet."
            )
    return True, "Fotografia removida com sucesso."
