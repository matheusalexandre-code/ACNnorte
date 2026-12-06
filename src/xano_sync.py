"""Integração e sincronização das visitas do ACNnorte com o backend Xano.

Este módulo reaproveita os endpoints e tabelas existentes do API group
``ACNnorte`` (``/clients``, ``/visits``, ``/photos``) sem criar estruturas
duplicadas. Os dados estendidos do aplicativo (datas de início/término,
funcionário, equipamentos/medições, formulário completo, clima, assinaturas e
metadados de fotografias) são persistidos de forma aditiva em campos JSON/texto
já existentes:

- ``visits.general_observations``: envelope JSON versionado com todos os dados
  estendidos da visita (``_acn_ext_v1``) e a observação textual legível.
- ``visits.checklist_*``: espelho das seções do formulário para compatibilidade
  com o schema atual do Xano.
- ``photos.caption``: envelope JSON com legenda e metadados estendidos da foto.

Cada registro local recebe o identificador remoto em ``xano_id`` (e mapeamentos
auxiliares) para evitar duplicação e permitir consulta/atualização/recuperação.
A sincronização é tolerante a falhas: na ausência de configuração, rede ou
token, o armazenamento local continua funcional.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from typing import Any, Callable, Iterable, Mapping

from src.core.database.xano_client import XanoClient, XanoError, _load_env_file

EXT_KEY = "_acn_ext_v1"
OBS_KEY = "_acn_obs"
CAPTION_KEY = "_acn_cap"
PHOTO_META_KEY = "_acn_meta"
XANO_PAGE_SIZE = 100

CHECKLIST_FIELDS = (
    "checklist_epi",
    "checklist_condicoes_gerais",
    "checklist_incendio",
    "checklist_maquinas",
    "checklist_documentacao",
)

# Mapeamento das seções locais do formulário técnico para os checklists do Xano.
FORM_TO_CHECKLIST = {
    "epi": "checklist_epi",
    "condicoes_gerais": "checklist_condicoes_gerais",
    "incendio": "checklist_incendio",
    "maquinas": "checklist_maquinas",
    "documentacao": "checklist_documentacao",
}

LOCAL_TO_XANO_STATUS = {
    "rascunho": "rascunho",
    "em andamento": "rascunho",
    "em_andamento": "rascunho",
    "draft": "rascunho",
    "finalizada": "finalizado",
    "finalizado": "finalizado",
    "concluida": "finalizado",
    "concluída": "finalizado",
}
XANO_TO_LOCAL_STATUS = {
    "rascunho": "Em Andamento",
    "finalizado": "Finalizada",
}


def _log(message: str) -> None:
    try:
        print(f"[xano_sync] {message}")
    except Exception:
        pass


def _payload_hash(payload: Any) -> str:
    """Hash estável do conteúdo enviado, usado para evitar PATCH repetido."""
    try:
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:
        raw = repr(payload)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _session_token() -> str:
    """Obtém o token do Xano da sessão Streamlit (quando disponível)."""
    try:
        import streamlit as st  # type: ignore

        token = st.session_state.get("xano_token")
        return str(token).strip() if token else ""
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Conta de serviço
# ---------------------------------------------------------------------------
# O login do aplicativo é feito apenas pela seleção do nome, sem senha, e por
# isso nenhum token do Xano é obtido por usuário. Para que a sincronização
# funcione, o aplicativo se autentica no Xano com uma conta de serviço,
# configurada em ``XANO_SERVICE_EMAIL`` e ``XANO_SERVICE_PASSWORD`` (arquivo
# ``.env`` ou secrets do Streamlit Cloud). O token (válido por 24 h no Xano) é
# guardado em memória e renovado automaticamente antes de expirar ou após um
# erro 401. ``XANO_AUTH_TOKEN`` continua aceito como token fixo de reserva.

SERVICE_TOKEN_TTL_SECONDS = 20 * 60 * 60  # renova antes das 24 h do Xano
_SECRET_KEYS = (
    "XANO_BASE_URL",
    "XANO_AUTH_TOKEN",
    "XANO_SERVICE_EMAIL",
    "XANO_SERVICE_PASSWORD",
)
_service_cache: dict[str, Any] = {"token": "", "user_id": None, "expires_at": 0.0}
_service_lock = threading.Lock()


def _load_streamlit_secrets() -> None:
    """Carrega o ``.env`` e copia as chaves do Xano de ``st.secrets``, se faltarem."""
    try:
        _load_env_file()
    except Exception:
        pass
    try:
        import streamlit as st  # type: ignore

        for key in _SECRET_KEYS:
            if os.getenv(key):
                continue
            try:
                value = st.secrets.get(key)
            except Exception:
                return  # sem arquivo de secrets: nada a carregar
            if value:
                os.environ[key] = str(value)
    except Exception:
        return


def _service_credentials() -> tuple[str, str]:
    _load_streamlit_secrets()
    email = (os.getenv("XANO_SERVICE_EMAIL", "") or "").strip().lower()
    password = os.getenv("XANO_SERVICE_PASSWORD", "") or ""
    return email, password


def service_account_configured() -> bool:
    """Indica se há conta de serviço ou token fixo configurado no ambiente."""
    email, password = _service_credentials()
    static_token = (os.getenv("XANO_AUTH_TOKEN", "") or "").strip()
    return bool((email and password) or static_token)


def invalidate_service_token() -> None:
    """Descarta o token de serviço em cache (usado após um 401)."""
    with _service_lock:
        _service_cache.update({"token": "", "user_id": None, "expires_at": 0.0})


def _service_token(force_refresh: bool = False) -> str:
    """Token da conta de serviço, com login automático e cache em memória."""
    email, password = _service_credentials()
    if not (email and password):
        return (os.getenv("XANO_AUTH_TOKEN", "") or "").strip()

    with _service_lock:
        now = time.time()
        if (
            not force_refresh
            and _service_cache["token"]
            and now < float(_service_cache["expires_at"])
        ):
            return str(_service_cache["token"])
        try:
            with XanoClient(token="") as client:
                data = client.post("/auth/login", {"email": email, "password": password})
        except Exception as exc:
            _log(f"falha no login da conta de serviço do Xano: {exc}")
            return (os.getenv("XANO_AUTH_TOKEN", "") or "").strip()

        token = data.get("authToken") if isinstance(data, Mapping) else None
        if not isinstance(token, str) or not token.strip():
            _log("login da conta de serviço não retornou authToken")
            return (os.getenv("XANO_AUTH_TOKEN", "") or "").strip()

        user = data.get("user") if isinstance(data.get("user"), Mapping) else {}
        user_id = user.get("id") if isinstance(user, Mapping) else None
        _service_cache.update(
            {
                "token": token.strip(),
                "user_id": int(user_id) if user_id is not None else None,
                "expires_at": now + SERVICE_TOKEN_TTL_SECONDS,
            }
        )
        return str(_service_cache["token"])


def _resolve_token(token: str | None = None) -> str:
    """Prioridade: token explícito > token da sessão > conta de serviço."""
    return (token or _session_token() or _service_token() or "").strip()


def _session_user_id() -> int | None:
    try:
        import streamlit as st  # type: ignore

        user = st.session_state.get("xano_user") or {}
        if isinstance(user, Mapping) and user.get("id") is not None:
            return int(user["id"])
    except Exception:
        pass
    # Sem login por usuário no Xano, a visita é registrada pela conta de serviço.
    user_id = _service_cache.get("user_id")
    return int(user_id) if user_id is not None else None


def sync_enabled(token: str | None = None) -> bool:
    """Indica se há configuração mínima para sincronizar com o Xano.

    Não faz chamadas HTTP: basta haver URL e algum meio de autenticação
    (token explícito, token da sessão ou conta de serviço configurada).
    """
    _load_streamlit_secrets()
    base_url = (os.getenv("XANO_BASE_URL", "") or "").strip()
    has_auth = bool((token or "").strip() or _session_token() or service_account_configured())
    return bool(base_url and has_auth)


def _client(token: str | None = None) -> XanoClient:
    resolved = _resolve_token(token) or None
    return XanoClient(token=resolved)


def _handle_auth_error(exc: Exception) -> None:
    """Após um 401, força novo login da conta de serviço na próxima chamada."""
    if isinstance(exc, XanoError) and exc.status_code == 401:
        invalidate_service_token()


def _safe_json_loads(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return json.loads(text)
        except Exception:
            return None
    return None


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _normalize_cnpj(value: str) -> str:
    return re.sub(r"\D", "", str(value or ""))


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value)


def _to_date(value: Any) -> str:
    text = _as_text(value).strip()
    if not text:
        return ""
    # Aceita "YYYY-MM-DD" ou "YYYY-MM-DD HH:MM:SS"
    if " " in text:
        text = text.split(" ", 1)[0]
    if "T" in text:
        text = text.split("T", 1)[0]
    return text


def _xano_status(local_status: Any) -> str:
    key = _as_text(local_status).strip().lower()
    return LOCAL_TO_XANO_STATUS.get(key, "rascunho")


def _local_status(xano_status: Any, ext: Mapping[str, Any] | None = None) -> str:
    if isinstance(ext, Mapping):
        stored = ext.get("status_local")
        if stored:
            return str(stored)
    key = _as_text(xano_status).strip().lower()
    return XANO_TO_LOCAL_STATUS.get(key, "Em Andamento")


def _checklist_payload(value: Any) -> dict:
    if isinstance(value, dict):
        return value
    parsed = _safe_json_loads(value)
    if isinstance(parsed, dict):
        return parsed
    return {}


def _pack_observations(observations: Any, ext: Mapping[str, Any]) -> str:
    # Sempre grava envelope quando há dados estendidos, preservando texto.
    payload = {OBS_KEY: _as_text(observations), EXT_KEY: dict(ext)}
    return _json_dumps(payload)


def _visit_payload_hash(payload: Mapping[str, Any]) -> str:
    """Hash do payload da visita, ignorando apenas metadados voláteis."""
    clone = copy.deepcopy(dict(payload))
    text, ext = _unpack_observations(clone.get("general_observations"))
    if ext:
        ext.pop("local_updated_at", None)
        ext.pop("synced_at", None)
        photos = ext.get("photos")
        if isinstance(photos, list):
            for photo in photos:
                if isinstance(photo, dict):
                    # O id remoto da foto muda durante o próprio envio e não
                    # representa edição do técnico.
                    photo.pop("xano_id", None)
        clone["general_observations"] = _pack_observations(text, ext)
    return _payload_hash(clone)


def _unpack_observations(value: Any) -> tuple[str, dict[str, Any]]:
    parsed = _safe_json_loads(value)
    if isinstance(parsed, dict) and EXT_KEY in parsed:
        obs = parsed.get(OBS_KEY, "")
        ext = parsed.get(EXT_KEY)
        return _as_text(obs), (dict(ext) if isinstance(ext, Mapping) else {})
    # Texto simples legado
    if isinstance(value, str):
        return value, {}
    return _as_text(value), {}


def _build_ext_payload(visit: Mapping[str, Any]) -> dict[str, Any]:
    """Extrai todos os dados estendidos da visita para persistência no Xano."""
    forms = visit.get("forms") if isinstance(visit.get("forms"), dict) else {}
    worker = visit.get("worker") if isinstance(visit.get("worker"), dict) else {}
    weather = visit.get("weather") if isinstance(visit.get("weather"), dict) else {}
    signatures = visit.get("signatures") if isinstance(visit.get("signatures"), dict) else {}
    equipment = visit.get("equipment") if isinstance(visit.get("equipment"), dict) else {}
    measurements = visit.get("measurements") if isinstance(visit.get("measurements"), list) else []
    photos = visit.get("photos") if isinstance(visit.get("photos"), list) else []

    # Metadados de assinaturas (nome/data/arquivo local) sem mover arquivos binários
    # para o campo de texto; os PNGs permanecem no armazenamento local.
    sig_meta: dict[str, Any] = {}
    for role, info in signatures.items():
        if not isinstance(info, dict):
            continue
        sig_meta[str(role)] = {
            "name": _as_text(info.get("name")).strip(),
            "filename": _as_text(info.get("filename")).strip(),
            "signed_at": _as_text(info.get("signed_at")).strip(),
            "local_path": _as_text(info.get("path")).strip(),
            "has_image": bool(info.get("path")),
        }

    # Mapa local_photo_id -> metadados/xano para recuperação sem duplicar upload.
    photos_meta = []
    for photo in photos:
        if not isinstance(photo, dict):
            continue
        photos_meta.append(
            {
                "local_id": _as_text(photo.get("id")),
                "xano_id": photo.get("xano_id"),
                "description": _as_text(photo.get("description")),
                "observations": _as_text(photo.get("observations")),
                "horario": _as_text(photo.get("horario")),
                "equipment_code": _as_text(photo.get("equipment_code")),
                "equipment_label": _as_text(photo.get("equipment_label")),
                "identificacao_registro": _as_text(photo.get("identificacao_registro")),
                "uploaded_at": _as_text(photo.get("uploaded_at")),
                "local_path": _as_text(photo.get("path")),
                "filename": _as_text(photo.get("filename")),
            }
        )

    ext = {
        "version": 1,
        "local_id": _as_text(visit.get("id")),
        "status_local": _as_text(visit.get("status")),
        "date": _to_date(visit.get("date")),
        "date_start": _to_date(visit.get("date_start") or visit.get("date")),
        "date_end": _to_date(visit.get("date_end") or visit.get("date_start") or visit.get("date")),
        "horario": _as_text(visit.get("horario")).strip(),
        "technician": _as_text(visit.get("technician")).strip(),
        "client_name": _as_text(visit.get("client_name")).strip(),
        "worker": {
            "name": _as_text(worker.get("name") or visit.get("worker_name")).strip(),
            "photo_path": _as_text(worker.get("photo_path") or visit.get("worker_photo")).strip(),
            "photo_filename": _as_text(worker.get("photo_filename")).strip(),
        },
        "equipment": equipment,
        "measurements": measurements,
        "weather": weather,
        "signatures": sig_meta,
        "forms": forms,
        # Checklist SST e suas observações individuais trafegam no envelope
        # existente, sem exigir campos/endpoints novos no Xano.
        "sst_checklist": visit.get("sst_checklist") if isinstance(visit.get("sst_checklist"), dict) else {},
        "sst_observations": visit.get("sst_observations") if isinstance(visit.get("sst_observations"), dict) else {},
        "caderno_avaliacao": visit.get("caderno_avaliacao") if isinstance(visit.get("caderno_avaliacao"), dict) else {},
        "conclusions": _as_text(visit.get("conclusions")),
        "observations": _as_text(visit.get("observations")),
        "photos": photos_meta,
        "local_updated_at": _as_text(visit.get("updated_at")),
        # Determinístico: o hash não pode mudar apenas porque o envio ocorreu.
        "synced_at": _as_text(visit.get("updated_at")),
    }
    return ext


def _build_checklists(visit: Mapping[str, Any]) -> dict[str, dict]:
    forms = visit.get("forms") if isinstance(visit.get("forms"), dict) else {}
    result: dict[str, dict] = {}
    for local_key, checklist_field in FORM_TO_CHECKLIST.items():
        section = forms.get(local_key)
        result[checklist_field] = _checklist_payload(section)
    # Garante presença de todos os campos esperados pelo Xano.
    for field in CHECKLIST_FIELDS:
        result.setdefault(field, {})
    return result


# ---------------------------------------------------------------------------
# Paginação / busca
# ---------------------------------------------------------------------------

def _iter_pages(client: XanoClient, path: str, params: dict[str, Any]) -> Iterable[list[dict]]:
    page = 1
    while True:
        query = dict(params)
        query["page"] = page
        query["per_page"] = XANO_PAGE_SIZE
        data = client.get(path, params=query)
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            items = [item for item in data["items"] if isinstance(item, dict)]
            yield items
            next_page = data.get("nextPage")
            if next_page:
                page = int(next_page)
                continue
            cur = data.get("curPage") or data.get("page") or page
            page_total = data.get("pageTotal") or data.get("total_pages")
            if page_total and int(cur) < int(page_total):
                page = int(cur) + 1
                continue
            if len(items) >= XANO_PAGE_SIZE and not page_total:
                page += 1
                continue
            return
        if isinstance(data, list):
            items = [item for item in data if isinstance(item, dict)]
            yield items
            if len(items) >= XANO_PAGE_SIZE:
                page += 1
                continue
            return
        return


def _list_all(client: XanoClient, path: str, params: dict[str, Any] | None = None) -> list[dict]:
    items: list[dict] = []
    for chunk in _iter_pages(client, path, dict(params or {})):
        items.extend(chunk)
    return items


# ---------------------------------------------------------------------------
# Clientes
# ---------------------------------------------------------------------------

def _client_payload(local: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "name": _as_text(local.get("name")).strip(),
        "cnpj": _as_text(local.get("cnpj")).strip(),
        "responsible_person": _as_text(local.get("responsible")).strip(),
        "phone": _as_text(local.get("phone")).strip(),
        "email": _as_text(local.get("email")).strip(),
        "address": _as_text(local.get("address")).strip(),
    }


def find_remote_client(client: XanoClient, local: Mapping[str, Any]) -> dict | None:
    """Localiza cliente remoto por xano_id ou por CNPJ/nome para evitar duplicatas."""
    xano_id = local.get("xano_id")
    if xano_id:
        try:
            data = client.get(f"/clients/{int(xano_id)}")
            if isinstance(data, dict):
                # GET /clients/{id} retorna {client, visits}
                if isinstance(data.get("client"), dict):
                    return data["client"]
                if data.get("id") is not None:
                    return data
        except XanoError:
            pass

    target_cnpj = _normalize_cnpj(local.get("cnpj"))
    target_name = _as_text(local.get("name")).strip().lower()
    try:
        remotes = _list_all(client, "/clients")
    except XanoError:
        return None
    for remote in remotes:
        r_cnpj = _normalize_cnpj(remote.get("cnpj"))
        r_name = _as_text(remote.get("name")).strip().lower()
        if target_cnpj and r_cnpj and target_cnpj == r_cnpj:
            return remote
        if target_name and r_name and target_name == r_name and (not target_cnpj or not r_cnpj):
            return remote
    return None


def sync_client(
    local_client: dict,
    client: XanoClient | None = None,
    token: str | None = None,
    *,
    raise_on_error: bool = False,
) -> dict:
    """Cria/atualiza o cliente no Xano e devolve o registro local atualizado.

    Quando o cliente já tem ``xano_id`` e o payload não mudou, nem GET nem
    PATCH são feitos. Com payload alterado, o PATCH é direto; só recria se o
    registro remoto responder 404.
    """
    owns = client is None
    if owns:
        if not sync_enabled(token):
            return local_client
        client = _client(token)
    assert client is not None
    try:
        payload = _client_payload(local_client)
        payload_hash = _payload_hash(payload)
        xano_id = local_client.get("xano_id")
        if xano_id and local_client.get("xano_payload_hash") == payload_hash:
            local_client["xano_id"] = int(xano_id)
            return local_client

        if xano_id:
            try:
                remote = client.patch(f"/clients/{int(xano_id)}", payload)
            except XanoError as exc:
                if exc.status_code != 404:
                    raise
                remote = client.post("/clients", payload)
        else:
            existing = find_remote_client(client, local_client)
            if existing and existing.get("id") is not None:
                remote = client.patch(f"/clients/{int(existing['id'])}", payload)
            else:
                remote = client.post("/clients", payload)

        if isinstance(remote, dict) and isinstance(remote.get("client"), dict):
            remote = remote["client"]
        if isinstance(remote, dict) and remote.get("id") is not None:
            local_client["xano_id"] = int(remote["id"])
            local_client["xano_synced_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            local_client["xano_payload_hash"] = payload_hash
            return local_client
        if raise_on_error:
            raise RuntimeError("cliente sem id devolvido pelo Xano")
    except Exception as exc:
        _handle_auth_error(exc)
        _log(f"falha ao sincronizar cliente {local_client.get('id')}: {exc}")
        if raise_on_error:
            raise
    finally:
        if owns:
            try:
                client.close()
            except Exception:
                pass
    return local_client


def delete_client(
    local_client: Mapping[str, Any],
    client: XanoClient | None = None,
    token: str | None = None,
    *,
    raise_on_error: bool = False,
) -> bool:
    """Desativa o cliente no Xano (exclusão lógica), sem duplicar registros."""
    owns = client is None
    if owns:
        if not sync_enabled(token):
            return False
        client = _client(token)
    assert client is not None
    try:
        xano_id = local_client.get("xano_id")
        if not xano_id:
            existing = find_remote_client(client, local_client)
            xano_id = (existing or {}).get("id")
        if xano_id:
            client.delete(f"/clients/{int(xano_id)}")
            return True
    except XanoError as exc:
        if exc.status_code == 404:
            return True
        _log(f"falha ao desativar cliente {local_client.get('id')}: {exc}")
        if raise_on_error:
            raise
    except Exception as exc:
        _log(f"falha ao desativar cliente {local_client.get('id')}: {exc}")
        if raise_on_error:
            raise
    finally:
        if owns:
            try:
                client.close()
            except Exception:
                pass
    return False


# ---------------------------------------------------------------------------
# Visitas
# ---------------------------------------------------------------------------

def _visit_create_payload(local: Mapping[str, Any], xano_client_id: int, xano_user_id: int | None) -> dict[str, Any]:
    visit_date = _to_date(local.get("date_start") or local.get("date")) or datetime.now().strftime("%Y-%m-%d")
    payload: dict[str, Any] = {
        "client_id": int(xano_client_id),
        "visit_date": visit_date,
    }
    if xano_user_id is not None:
        payload["user_id"] = int(xano_user_id)
    return payload


def _visit_patch_payload(local: Mapping[str, Any]) -> dict[str, Any]:
    ext = _build_ext_payload(local)
    observations = local.get("observations", "")
    payload: dict[str, Any] = {
        "general_observations": _pack_observations(observations, ext),
        "visit_date": _to_date(local.get("date_start") or local.get("date")) or datetime.now().strftime("%Y-%m-%d"),
    }
    # current_step 1-6 (Xano); mapeia progresso local de forma conservadora.
    status = _xano_status(local.get("status"))
    payload["current_step"] = 6 if status == "finalizado" else max(1, min(6, int(local.get("xano_step") or 1)))
    payload.update(_build_checklists(local))
    return payload


def _is_finalized_remote(remote: Mapping[str, Any] | None) -> bool:
    if not isinstance(remote, Mapping):
        return False
    return _as_text(remote.get("status")).strip().lower() == "finalizado"


def _finalize_visit_remote(client: XanoClient, xano_visit_id: int) -> bool:
    """Finaliza a visita no Xano usando o endpoint documentado (best-effort)."""
    try:
        data = client.get(f"/visits/{int(xano_visit_id)}")
        remote = data.get("visit") if isinstance(data, dict) and isinstance(data.get("visit"), dict) else data
        if _is_finalized_remote(remote):
            return True
        client.post(f"/visits/{int(xano_visit_id)}/finalize")
        return True
    except Exception as exc:
        _log(f"falha ao finalizar visita {xano_visit_id} no Xano: {exc}")
        return False


def sync_visit(
    local_visit: dict,
    client: XanoClient | None = None,
    token: str | None = None,
    local_clients: dict | None = None,
    *,
    raise_on_error: bool = False,
) -> dict:
    """Cria/atualiza a visita no Xano sem duplicar registros.

    Com ``xano_id`` já conhecido, o PATCH é direto e só acontece quando o hash
    do payload mudou. Se o PATCH responder 404, a visita é recriada. O GET
    prévio deixou de ser necessário no caminho normal.
    """
    owns = client is None
    if owns:
        if not sync_enabled(token):
            return local_visit
        client = _client(token)
    assert client is not None
    try:
        client_id_local = _as_text(local_visit.get("client_id"))
        xano_client_id = local_visit.get("xano_client_id")
        xano_visit_id = local_visit.get("xano_id")

        # Cliente próprio já tem fila separada. Só sincroniza aqui quando a
        # visita ainda não conhece o id remoto do cliente.
        if not xano_client_id and local_clients is not None and client_id_local in local_clients:
            local_clients[client_id_local] = sync_client(
                local_clients[client_id_local],
                client=client,
                raise_on_error=raise_on_error,
            )
            xano_client_id = local_clients[client_id_local].get("xano_id")

        if not xano_client_id and not xano_visit_id:
            # Tenta resolver pelo nome salvo na visita (caminho de criação).
            try:
                remotes = _list_all(client, "/clients")
                target_name = _as_text(local_visit.get("client_name")).strip().lower()
                for remote in remotes:
                    if _as_text(remote.get("name")).strip().lower() == target_name:
                        xano_client_id = remote.get("id")
                        break
            except Exception:
                xano_client_id = None

        if not xano_client_id and not xano_visit_id:
            message = f"visita {local_visit.get('id')}: cliente Xano não resolvido; sincronização adiada"
            _log(message)
            if raise_on_error:
                raise RuntimeError(message)
            return local_visit

        payload = _visit_patch_payload(local_visit)
        payload_hash = _visit_payload_hash(payload)
        remote: dict | None = None

        if xano_visit_id:
            if local_visit.get("xano_payload_hash") != payload_hash:
                try:
                    patched = client.patch(f"/visits/{int(xano_visit_id)}", payload)
                    if isinstance(patched, dict):
                        remote = patched.get("visit") if isinstance(patched.get("visit"), dict) else patched
                    local_visit["xano_payload_hash"] = payload_hash
                except XanoError as exc:
                    if exc.status_code == 404:
                        if not xano_client_id:
                            raise
                        create_payload = _visit_create_payload(
                            local_visit, int(xano_client_id), _session_user_id()
                        )
                        created = client.post("/visits", create_payload)
                        recreated = False
                        if isinstance(created, dict):
                            remote = created.get("visit") if isinstance(created.get("visit"), dict) else created
                            if remote.get("id") is not None:
                                local_visit["xano_id"] = int(remote["id"])
                                xano_visit_id = local_visit["xano_id"]
                                patched = client.patch(f"/visits/{int(xano_visit_id)}", payload)
                                if isinstance(patched, dict):
                                    remote = patched.get("visit") if isinstance(patched.get("visit"), dict) else patched
                                local_visit["xano_payload_hash"] = payload_hash
                                recreated = True
                        if not recreated:
                            raise RuntimeError(
                                "Xano não devolveu id ao recriar a visita"
                            )
                    elif exc.status_code == 400:
                        # Pode ser visita já finalizada no Xano. Um GET pontual
                        # apenas neste erro atualiza o estado sem custo normal.
                        data = client.get(f"/visits/{int(xano_visit_id)}")
                        if isinstance(data, dict):
                            remote = data.get("visit") if isinstance(data.get("visit"), dict) else data
                        if not _is_finalized_remote(remote):
                            raise
                    else:
                        raise
        else:
            create_payload = _visit_create_payload(
                local_visit, int(xano_client_id), _session_user_id()
            )
            created = client.post("/visits", create_payload)
            if isinstance(created, dict):
                remote = created.get("visit") if isinstance(created.get("visit"), dict) else created
                if remote.get("id") is not None:
                    local_visit["xano_id"] = int(remote["id"])
                    xano_visit_id = local_visit["xano_id"]
                    patched = client.patch(f"/visits/{int(xano_visit_id)}", payload)
                    if isinstance(patched, dict):
                        remote = patched.get("visit") if isinstance(patched.get("visit"), dict) else patched
                    local_visit["xano_payload_hash"] = payload_hash

        if not xano_visit_id:
            message = f"visita {local_visit.get('id')}: Xano não devolveu id"
            _log(message)
            if raise_on_error:
                raise RuntimeError(message)
            return local_visit

        if xano_client_id:
            local_visit["xano_client_id"] = int(xano_client_id)

        if isinstance(remote, dict) and remote.get("status") is not None:
            local_visit["xano_status"] = _as_text(remote.get("status"))

        # Finalização é uma transição explícita no Xano.
        # Se o Xano recusar (ex.: checklists do Xano vazios), os dados da visita
        # já estão salvos; só a etiqueta "finalizado" fica pendente. Não é um
        # erro que trave a fila: repetir a cada poucos minutos não muda nada e,
        # antes, fazia a visita ser criada de novo (duplicada).
        if _xano_status(local_visit.get("status")) == "finalizado":
            if _finalize_visit_remote(client, int(xano_visit_id)):
                local_visit["xano_status"] = "finalizado"
                local_visit["xano_finalize_pending"] = False
            else:
                local_visit["xano_finalize_pending"] = True

        sync_visit_photos(
            local_visit, client=client, raise_on_error=raise_on_error
        )
        local_visit["xano_synced_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    except Exception as exc:
        _handle_auth_error(exc)
        _log(f"falha ao sincronizar visita {local_visit.get('id')}: {exc}")
        if raise_on_error:
            raise
    finally:
        if owns:
            try:
                client.close()
            except Exception:
                pass
    return local_visit


# ---------------------------------------------------------------------------
# Fotos
# ---------------------------------------------------------------------------

def _photo_caption(description: Any, meta: Mapping[str, Any]) -> str:
    payload = {CAPTION_KEY: _as_text(description), PHOTO_META_KEY: dict(meta)}
    return _json_dumps(payload)


def _unpack_caption(value: Any) -> tuple[str, dict[str, Any]]:
    parsed = _safe_json_loads(value)
    if isinstance(parsed, dict) and PHOTO_META_KEY in parsed:
        return _as_text(parsed.get(CAPTION_KEY)), dict(parsed.get(PHOTO_META_KEY) or {})
    if isinstance(value, str):
        return value, {}
    return _as_text(value), {}


def _photo_meta(local_photo: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "local_id": _as_text(local_photo.get("id")),
        "horario": _as_text(local_photo.get("horario")),
        "equipment_code": _as_text(local_photo.get("equipment_code")),
        "equipment_label": _as_text(local_photo.get("equipment_label")),
        "identificacao_registro": _as_text(local_photo.get("identificacao_registro")),
        "observations": _as_text(local_photo.get("observations")),
        "uploaded_at": _as_text(local_photo.get("uploaded_at")),
        "filename": _as_text(local_photo.get("filename") or local_photo.get("saved_filename")),
    }


# Tipos de arquivo enviados para a tabela ``photos`` do Xano. Todos usam o
# mesmo endpoint; o tipo fica registrado nos metadados da legenda.
MEDIA_KIND_PHOTO = "photo"
MEDIA_KIND_WORKER = "worker"
MEDIA_KIND_SIGNATURE = "signature"


def _media_items(local_visit: dict) -> list[dict]:
    """Lista os arquivos da visita que devem existir no Xano.

    Cada item aponta para o dicionário local (``target``) onde ficam
    ``xano_id``, ``xano_image`` e ``xano_uploaded_path``.
    """
    items: list[dict] = []
    photos = local_visit.get("photos")
    if isinstance(photos, list):
        for photo in photos:
            if not isinstance(photo, dict):
                continue
            meta = _photo_meta(photo)
            meta["kind"] = MEDIA_KIND_PHOTO
            items.append(
                {
                    "target": photo,
                    "path": _as_text(photo.get("path")),
                    "filename": _as_text(photo.get("filename") or photo.get("saved_filename")),
                    "description": photo.get("description"),
                    "meta": meta,
                    "display_order": photo.get("display_order", 0) or 0,
                }
            )

    worker = local_visit.get("worker")
    if not isinstance(worker, dict):
        worker = {}
        if local_visit.get("worker_photo"):
            local_visit["worker"] = worker
    worker_path = _as_text(worker.get("photo_path") or local_visit.get("worker_photo"))
    if worker_path or worker.get("xano_id"):
        items.append(
            {
                "target": worker,
                "path": worker_path,
                "filename": _as_text(worker.get("photo_filename")) or os.path.basename(worker_path),
                "description": "Foto do funcionário",
                "meta": {
                    "kind": MEDIA_KIND_WORKER,
                    "name": _as_text(worker.get("name") or local_visit.get("worker_name")),
                    "filename": _as_text(worker.get("photo_filename")),
                },
                "display_order": 0,
            }
        )

    signatures = local_visit.get("signatures")
    if isinstance(signatures, dict):
        for role, info in signatures.items():
            if not isinstance(info, dict):
                continue
            sig_path = _as_text(info.get("path"))
            if not sig_path and not info.get("xano_id"):
                continue
            items.append(
                {
                    "target": info,
                    "path": sig_path,
                    "filename": _as_text(info.get("filename")) or os.path.basename(sig_path),
                    "description": f"Assinatura ({role})",
                    "meta": {
                        "kind": MEDIA_KIND_SIGNATURE,
                        "role": str(role),
                        "name": _as_text(info.get("name")),
                        "signed_at": _as_text(info.get("signed_at")),
                        "filename": _as_text(info.get("filename")),
                    },
                    "display_order": 0,
                }
            )
    return items


def _file_fingerprint(path: str) -> str:
    """Identifica a versão de um arquivo (caminho, data e tamanho).

    Assinaturas regravadas usam o mesmo nome de arquivo; comparar só o caminho
    não detectaria a troca.
    """
    try:
        stat = os.stat(path)
        return f"{path}|{int(stat.st_mtime_ns)}|{stat.st_size}"
    except OSError:
        return ""


def _clear_remote_refs(target: dict) -> None:
    for key in (
        "xano_id",
        "xano_image",
        "xano_uploaded_path",
        "xano_synced_at",
        "xano_caption_hash",
    ):
        target[key] = None


def sync_visit_photos(
    local_visit: dict, client: XanoClient, *, raise_on_error: bool = False
) -> None:
    """Garante no Xano as fotos, a foto do funcionário e as assinaturas da visita.

    - arquivo novo: envia (POST /photos);
    - arquivo substituído: reenvia a imagem no mesmo registro (PATCH);
    - arquivo removido localmente: exclui no Xano;
    - legenda/ordem: PATCH só quando o hash muda;
    - a listagem remota só é feita quando algum arquivo mudou.
    """
    xano_visit_id = local_visit.get("xano_id")
    if not xano_visit_id:
        return

    media_items = _media_items(local_visit)
    needs_remote_list = False
    for media in media_items:
        target = media["target"]
        local_path = media["path"]
        has_file = bool(local_path) and os.path.exists(local_path)
        if not has_file:
            if target.get("xano_id") and _as_text(target.get("xano_uploaded_path")) and not local_path:
                needs_remote_list = True
            continue
        fingerprint = _file_fingerprint(local_path)
        uploaded_path = _as_text(target.get("xano_uploaded_path"))
        if not target.get("xano_id") or uploaded_path not in (fingerprint, local_path):
            needs_remote_list = True

    remote_by_id: dict[int, dict] = {}
    if needs_remote_list:
        try:
            for item in _list_all(client, "/photos", {"visit_id": int(xano_visit_id)}):
                if item.get("id") is not None:
                    remote_by_id[int(item["id"])] = item
        except Exception as exc:
            _log(f"não foi possível listar fotos remotas da visita {xano_visit_id}: {exc}")

    errors: list[str] = []
    for media in media_items:
        target = media["target"]
        local_path = media["path"]
        xano_id = target.get("xano_id")
        uploaded_path = _as_text(target.get("xano_uploaded_path"))
        caption = _photo_caption(media["description"], media["meta"])
        order = str(media["display_order"])
        caption_hash = _payload_hash({"caption": caption, "order": order})
        try:
            has_file = bool(local_path) and os.path.exists(local_path)
            if not has_file:
                if xano_id and uploaded_path and not local_path:
                    # Removido localmente depois de enviado: remove no Xano.
                    try:
                        client.delete(f"/photos/{int(xano_id)}")
                    except XanoError as exc:
                        if exc.status_code != 404:
                            raise
                    _clear_remote_refs(target)
                continue

            fingerprint = _file_fingerprint(local_path)
            file_changed = not xano_id or uploaded_path not in (fingerprint, local_path)
            if not file_changed:
                if target.get("xano_caption_hash") != caption_hash:
                    client.patch(
                        f"/photos/{int(xano_id)}",
                        data={"caption": caption, "display_order": order},
                    )
                    target["xano_caption_hash"] = caption_hash
                continue

            known_remote = bool(xano_id) and (
                not remote_by_id or int(xano_id) in remote_by_id
            )
            filename = media["filename"] or os.path.basename(local_path) or "arquivo.png"
            with open(local_path, "rb") as fh:
                files = {"image": (filename, fh, "application/octet-stream")}
                if known_remote:
                    # Arquivo substituído: troca a imagem no mesmo registro.
                    result = client.patch(
                        f"/photos/{int(xano_id)}",
                        data={"caption": caption, "display_order": order},
                        files=files,
                    )
                else:
                    result = client.post(
                        "/photos",
                        data={
                            "visit_id": str(int(xano_visit_id)),
                            "caption": caption,
                            "display_order": order,
                        },
                        files=files,
                    )
            if isinstance(result, dict) and isinstance(result.get("photo"), dict):
                result = result["photo"]
            if isinstance(result, dict) and result.get("id") is not None:
                target["xano_id"] = int(result["id"])
                if isinstance(result.get("image"), dict):
                    target["xano_image"] = result["image"]
                target["xano_uploaded_path"] = fingerprint
                target["xano_synced_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                target["xano_caption_hash"] = caption_hash
        except Exception as exc:
            _handle_auth_error(exc)
            message = (
                f"falha ao sincronizar arquivo ({media['meta'].get('kind')}) "
                f"da visita {xano_visit_id}: {exc}"
            )
            _log(message)
            errors.append(message)
    if errors and raise_on_error:
        raise RuntimeError(errors[0])


def delete_photo(
    local_photo: Mapping[str, Any],
    client: XanoClient | None = None,
    token: str | None = None,
    *,
    raise_on_error: bool = False,
) -> bool:
    """Remove no Xano a fotografia já excluída localmente."""
    owns = client is None
    if owns:
        if not sync_enabled(token):
            return False
        client = _client(token)
    assert client is not None
    try:
        xano_id = local_photo.get("xano_id")
        if xano_id:
            client.delete(f"/photos/{int(xano_id)}")
            return True
    except XanoError as exc:
        if exc.status_code == 404:
            return True
        _log(f"falha ao excluir foto {local_photo.get('id')} no Xano: {exc}")
        if raise_on_error:
            raise
    except Exception as exc:
        _log(f"falha ao excluir foto {local_photo.get('id')} no Xano: {exc}")
        if raise_on_error:
            raise
    finally:
        if owns:
            try:
                client.close()
            except Exception:
                pass
    return False


# ---------------------------------------------------------------------------
# Recuperação (Xano -> local)
# ---------------------------------------------------------------------------

def _xano_timestamp_text(value: Any) -> str:
    """O Xano guarda datas como milissegundos; o app usa "AAAA-MM-DD HH:MM:SS"."""
    if value in (None, ""):
        return ""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return _as_text(value)
    if number > 10_000_000_000:  # milissegundos
        number /= 1000.0
    try:
        return datetime.fromtimestamp(number).strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return _as_text(value)


def _remote_visit_to_local(remote: Mapping[str, Any], existing: dict | None = None) -> dict:
    visit_data = remote.get("visit") if isinstance(remote.get("visit"), dict) else remote
    photos_remote = remote.get("photos") if isinstance(remote.get("photos"), list) else []
    observations_text, ext = _unpack_observations(visit_data.get("general_observations"))

    local = copy.deepcopy(existing) if isinstance(existing, dict) else {}
    local_id = ext.get("local_id") or local.get("id") or f"xano_{visit_data.get('id')}"
    local["id"] = str(local_id)
    local["xano_id"] = visit_data.get("id")
    local["xano_client_id"] = visit_data.get("client_id")
    local["xano_status"] = _as_text(visit_data.get("status"))
    local["client_id"] = _as_text(local.get("client_id") or ext.get("client_id") or "")
    local["client_name"] = _as_text(ext.get("client_name") or local.get("client_name") or "")
    local["date"] = _to_date(ext.get("date") or visit_data.get("visit_date"))
    local["date_start"] = _to_date(ext.get("date_start") or local["date"])
    local["date_end"] = _to_date(ext.get("date_end") or local["date_start"])
    local["horario"] = _as_text(ext.get("horario") or local.get("horario") or "")
    local["technician"] = _as_text(ext.get("technician") or local.get("technician") or "")
    local["status"] = _local_status(visit_data.get("status"), ext)
    local["worker"] = ext.get("worker") or local.get("worker") or {"name": "", "photo_path": "", "photo_filename": ""}
    local["worker_name"] = _as_text((local.get("worker") or {}).get("name") or local.get("worker_name") or "")
    local["forms"] = ext.get("forms") or local.get("forms") or {}
    # Se não houver forms estendidos, tenta reconstruir dos checklists.
    if not local["forms"]:
        rebuilt = {}
        for local_key, checklist_field in FORM_TO_CHECKLIST.items():
            value = visit_data.get(checklist_field)
            if isinstance(value, dict) and value:
                rebuilt[local_key] = value
        if rebuilt:
            local["forms"] = rebuilt
    ext_sst_answers = ext.get("sst_checklist")
    if isinstance(ext_sst_answers, dict) and ext_sst_answers:
        local["sst_checklist"] = dict(ext_sst_answers)
    elif not isinstance(local.get("sst_checklist"), dict):
        local["sst_checklist"] = {}
    ext_sst_obs = ext.get("sst_observations")
    current_sst_obs = (
        local.get("sst_observations") if isinstance(local.get("sst_observations"), dict) else {}
    )
    if isinstance(ext_sst_obs, dict):
        merged_sst_obs = dict(current_sst_obs)
        merged_sst_obs.update(ext_sst_obs)
        local["sst_observations"] = merged_sst_obs
    else:
        local["sst_observations"] = current_sst_obs
    ext_caderno = ext.get("caderno_avaliacao")
    if isinstance(ext_caderno, dict) and ext_caderno:
        current_caderno = local.get("caderno_avaliacao") if isinstance(local.get("caderno_avaliacao"), dict) else {}
        merged_caderno = dict(current_caderno)
        merged_caderno.update(ext_caderno)
        local["caderno_avaliacao"] = merged_caderno
    elif "caderno_avaliacao" not in local or not isinstance(local.get("caderno_avaliacao"), dict):
        local["caderno_avaliacao"] = {}
    local["observations"] = observations_text if observations_text else _as_text(ext.get("observations") or "")
    local["conclusions"] = _as_text(ext.get("conclusions") or local.get("conclusions") or "")
    local["equipment"] = ext.get("equipment") or local.get("equipment") or {"category": "", "selected": []}
    local["measurements"] = ext.get("measurements") or local.get("measurements") or []
    local["weather"] = ext.get("weather") or local.get("weather") or {}
    # Assinaturas: recupera metadados (nome/horário) do envelope; arquivo local preservado se existir.
    ext_sigs = ext.get("signatures") if isinstance(ext.get("signatures"), dict) else {}
    sigs = local.get("signatures") if isinstance(local.get("signatures"), dict) else {}
    for role, meta in ext_sigs.items():
        if not isinstance(meta, dict):
            continue
        cur = sigs.get(role) if isinstance(sigs.get(role), dict) else {}
        cur = dict(cur)
        cur["name"] = _as_text(meta.get("name") or cur.get("name") or "")
        if meta.get("signed_at") and not cur.get("signed_at"):
            cur["signed_at"] = _as_text(meta.get("signed_at"))
        sigs[role] = cur
    local["signatures"] = sigs

    # Fotos: preserva locais e mescla metadados remotos. Foto do funcionário e
    # assinaturas também ficam na tabela photos, identificadas por "kind".
    local_photos = local.get("photos") if isinstance(local.get("photos"), list) else []
    by_xano = {int(p.get("xano_id")): p for p in local_photos if isinstance(p, dict) and p.get("xano_id")}
    for rp in photos_remote:
        if not isinstance(rp, dict) or rp.get("id") is None:
            continue
        rid = int(rp["id"])
        desc, meta = _unpack_caption(rp.get("caption"))
        kind = _as_text(meta.get("kind")) or MEDIA_KIND_PHOTO
        if kind == MEDIA_KIND_WORKER:
            worker = local.get("worker") if isinstance(local.get("worker"), dict) else {}
            worker = dict(worker)
            worker["xano_id"] = rid
            if isinstance(rp.get("image"), dict):
                worker["xano_image"] = rp["image"]
            if meta.get("filename") and not worker.get("photo_filename"):
                worker["photo_filename"] = meta.get("filename")
            worker.setdefault("photo_path", "")
            local["worker"] = worker
            continue
        if kind == MEDIA_KIND_SIGNATURE:
            role = _as_text(meta.get("role"))
            if not role:
                continue
            signatures = local.get("signatures") if isinstance(local.get("signatures"), dict) else {}
            info = dict(signatures.get(role) or {}) if isinstance(signatures.get(role), dict) else {}
            info["xano_id"] = rid
            if isinstance(rp.get("image"), dict):
                info["xano_image"] = rp["image"]
            for key in ("name", "signed_at", "filename"):
                if meta.get(key) and not info.get(key):
                    info[key] = meta.get(key)
            info.setdefault("path", "")
            signatures[role] = info
            local["signatures"] = signatures
            continue
        target = by_xano.get(rid)
        if not target:
            # Foto conhecida apenas no Xano: registra referência remota.
            target = {"id": meta.get("local_id") or f"xano_photo_{rid}", "path": ""}
            local_photos.append(target)
            by_xano[rid] = target
        target["xano_id"] = rid
        if isinstance(rp.get("image"), dict):
            target["xano_image"] = rp["image"]
        if desc and not target.get("description"):
            target["description"] = desc
        for k in ("horario", "equipment_code", "equipment_label", "identificacao_registro", "observations", "uploaded_at", "filename"):
            if meta.get(k) and not target.get(k):
                target[k] = meta.get(k)
    local["photos"] = local_photos
    report = visit_data.get("pdf_report_url")
    if isinstance(report, dict) and report:
        local["pdf_report"] = {"xano_file": report, "url": remote_file_url(report)}
    local["xano_synced_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    local.setdefault("created_at", _xano_timestamp_text(visit_data.get("created_at")))
    local["updated_at"] = (
        _as_text(ext.get("local_updated_at"))
        or _xano_timestamp_text(visit_data.get("updated_at"))
        or _as_text(local.get("updated_at") or "")
    )
    return local


def fetch_visit(xano_visit_id: int, client: XanoClient | None = None, token: str | None = None) -> dict | None:
    """Recupera uma visita do Xano (GET /visits/{id}) com suas fotos."""
    owns = client is None
    if owns:
        if not sync_enabled(token):
            return None
        client = _client(token)
    assert client is not None
    try:
        data = client.get(f"/visits/{int(xano_visit_id)}")
        if isinstance(data, dict):
            return data
        return None
    except Exception as exc:
        _log(f"falha ao recuperar visita {xano_visit_id}: {exc}")
        return None
    finally:
        if owns:
            try:
                client.close()
            except Exception:
                pass


def pull_visits(token: str | None = None) -> list[dict]:
    """Consulta visitas no Xano e retorna representações locais recuperadas.

    A lista de resumos é sequencial; os detalhes são buscados em paralelo (no
    máximo 4 por vez) para a abertura do app não ficar lenta.
    """
    if not sync_enabled(token):
        return []
    summaries: list[dict] = []
    with _client(token) as client:
        try:
            summaries = _list_all(client, "/visits")
        except Exception as exc:
            _log(f"falha ao listar visitas no Xano: {exc}")
            return []

    def _fetch(vid) -> tuple[int, dict | None]:
        try:
            with _client(token) as detail_client:
                detail = detail_client.get(f"/visits/{int(vid)}")
            if isinstance(detail, dict):
                return int(vid), _remote_visit_to_local(detail)
        except Exception as exc:
            _log(f"falha ao recuperar visita {vid}: {exc}")
        return int(vid), None

    indexed: dict[int, dict] = {}
    ids = [
        summary.get("id")
        for summary in summaries
        if isinstance(summary, dict) and summary.get("id") is not None
    ]
    if ids:
        # Poucas por vez: o plano gratuito do Xano limita requisições por segundo.
        with ThreadPoolExecutor(max_workers=min(2, len(ids))) as executor:
            futures = [executor.submit(_fetch, vid) for vid in ids]
            for future in as_completed(futures):
                try:
                    vid, local = future.result()
                except Exception as exc:
                    _log(f"falha ao recuperar detalhe de visita: {exc}")
                    continue
                if local is not None:
                    indexed[vid] = local
    return [indexed[vid] for vid in ids if vid in indexed]


# ---------------------------------------------------------------------------
# Arquivos remotos (download), relatório PDF, clientes e usuários
# ---------------------------------------------------------------------------

def _instance_origin() -> str:
    """Origem da instância Xano (ex.: https://x8ki-...xano.io) a partir da URL da API."""
    from urllib.parse import urlparse

    _load_streamlit_secrets()
    base = (os.getenv("XANO_BASE_URL", "") or "").strip()
    parsed = urlparse(base)
    if not parsed.scheme or not parsed.netloc:
        return ""
    return f"{parsed.scheme}://{parsed.netloc}"


def remote_file_url(meta: Mapping[str, Any] | None) -> str:
    """URL pública de um arquivo salvo no Xano (imagem ou anexo)."""
    if not isinstance(meta, Mapping):
        return ""
    url = _as_text(meta.get("url")).strip()
    if url:
        return url
    path = _as_text(meta.get("path")).strip()
    if not path:
        return ""
    if path.startswith("http://") or path.startswith("https://"):
        return path
    origin = _instance_origin()
    if not origin:
        return ""
    return origin + (path if path.startswith("/") else "/" + path)


def download_remote_file(meta: Mapping[str, Any] | None, dest_dir: str, filename: str = "") -> str:
    """Baixa um arquivo público do Xano para ``dest_dir`` e devolve o caminho local."""
    import requests

    url = remote_file_url(meta)
    if not url:
        return ""
    name = filename or _as_text((meta or {}).get("name")) or os.path.basename(url.split("?", 1)[0])
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._") or "arquivo"
    os.makedirs(dest_dir, exist_ok=True)
    path = os.path.join(dest_dir, name)
    if os.path.exists(path) and os.path.getsize(path) > 0:
        return path
    try:
        response = requests.get(url, timeout=30)
        if response.status_code != 200 or not response.content:
            _log(f"download de {url} falhou: HTTP {response.status_code}")
            return ""
        with open(path, "wb") as fh:
            fh.write(response.content)
        return path
    except Exception as exc:
        _log(f"download de {url} falhou: {exc}")
        return ""


def materialize_visit_media(local_visit: dict, photos_dir: str, worker_dir: str, signatures_dir: str) -> bool:
    """Baixa do Xano os arquivos da visita que não existem no disco.

    Usado ao recuperar dados depois de um reinício e antes de gerar o PDF.
    Devolve ``True`` quando algum caminho local foi preenchido.
    """
    changed = False
    visit_key = re.sub(r"[^A-Za-z0-9_-]+", "_", _as_text(local_visit.get("id")) or "visita")

    photos = local_visit.get("photos") if isinstance(local_visit.get("photos"), list) else []
    for index, photo in enumerate(photos):
        if not isinstance(photo, dict) or not isinstance(photo.get("xano_image"), dict):
            continue
        path = _as_text(photo.get("path"))
        if path and os.path.exists(path):
            continue
        original = _as_text(photo.get("filename") or photo.get("xano_image", {}).get("name")) or "foto.jpg"
        ext = os.path.splitext(original)[1] or ".jpg"
        name = f"{visit_key}_{_as_text(photo.get('id')) or index}{ext}"
        new_path = download_remote_file(photo["xano_image"], photos_dir, name)
        if new_path:
            photo["path"] = new_path
            photo["saved_filename"] = os.path.basename(new_path)
            photo["xano_uploaded_path"] = _file_fingerprint(new_path)
            changed = True

    worker = local_visit.get("worker")
    if isinstance(worker, dict) and isinstance(worker.get("xano_image"), dict):
        path = _as_text(worker.get("photo_path"))
        if not (path and os.path.exists(path)):
            original = _as_text(worker.get("photo_filename") or worker["xano_image"].get("name")) or "funcionario.jpg"
            ext = os.path.splitext(original)[1] or ".jpg"
            new_path = download_remote_file(worker["xano_image"], worker_dir, f"{visit_key}_worker{ext}")
            if new_path:
                worker["photo_path"] = new_path
                worker["xano_uploaded_path"] = _file_fingerprint(new_path)
                changed = True

    signatures = local_visit.get("signatures")
    if isinstance(signatures, dict):
        for role, info in signatures.items():
            if not isinstance(info, dict) or not isinstance(info.get("xano_image"), dict):
                continue
            path = _as_text(info.get("path"))
            if path and os.path.exists(path):
                continue
            role_key = re.sub(r"[^A-Za-z0-9_-]+", "_", str(role))
            new_path = download_remote_file(info["xano_image"], signatures_dir, f"{visit_key}_{role_key}.png")
            if new_path:
                info["path"] = new_path
                info["xano_uploaded_path"] = _file_fingerprint(new_path)
                changed = True
    return changed


# O plano gratuito do Xano não guarda anexos que não sejam imagem: o envio do
# PDF responde "Not supported. Please upgrade your Xano instance.". Nesse caso
# o PDF fica só no aparelho (ele pode ser gerado de novo a partir dos dados e
# das fotos, que estão no Xano) e o envio não é repetido sem fim.
_REPORT_UPLOAD_UNSUPPORTED = False
_UNSUPPORTED_MARKERS = ("not supported", "upgrade your xano")


def _is_unsupported_plan_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    return any(marker in text for marker in _UNSUPPORTED_MARKERS)


def _local_only_report(pdf_path: str) -> dict:
    return {
        "stored": "local",
        "reason": "O plano atual do Xano não aceita arquivos PDF; o relatório pode ser gerado de novo pelo app.",
        "uploaded_at": "",
        "filename": os.path.basename(pdf_path or ""),
    }


def report_upload_supported() -> bool:
    return not _REPORT_UPLOAD_UNSUPPORTED


def upload_visit_report(local_visit: Mapping[str, Any], pdf_path: str, token: str | None = None) -> dict | None:
    """Envia o PDF do relatório para o Xano (campo visits.pdf_report_url).

    Se o plano do Xano não aceitar PDF, devolve um registro ``stored=local``
    para que a fila não tente de novo a cada poucos minutos.
    """
    global _REPORT_UPLOAD_UNSUPPORTED
    xano_visit_id = local_visit.get("xano_id") if isinstance(local_visit, Mapping) else None
    if not xano_visit_id or not pdf_path or not os.path.exists(pdf_path):
        return None
    if _REPORT_UPLOAD_UNSUPPORTED:
        return _local_only_report(pdf_path)
    if not sync_enabled(token):
        return None
    try:
        with _client(token) as client, open(pdf_path, "rb") as fh:
            files = {"report": (os.path.basename(pdf_path), fh, "application/pdf")}
            result = client.post(f"/visits/{int(xano_visit_id)}/report", data={}, files=files)
        report = result.get("pdf_report_url") if isinstance(result, dict) else None
        if isinstance(report, dict):
            return {
                "xano_file": report,
                "url": remote_file_url(report),
                "uploaded_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "filename": os.path.basename(pdf_path),
            }
    except Exception as exc:
        if _is_unsupported_plan_error(exc):
            _REPORT_UPLOAD_UNSUPPORTED = True
            _log(
                "o plano do Xano não aceita PDF; os relatórios ficam no aparelho "
                "e podem ser gerados de novo a partir dos dados salvos no Xano"
            )
            return _local_only_report(pdf_path)
        _handle_auth_error(exc)
        _log(f"falha ao enviar o PDF da visita {local_visit.get('id')}: {exc}")
    return None


def pull_clients(token: str | None = None) -> list[dict]:
    """Lista os clientes ativos do Xano no formato local."""
    if not sync_enabled(token):
        return []
    try:
        with _client(token) as client:
            remotes = _list_all(client, "/clients")
    except Exception as exc:
        _handle_auth_error(exc)
        _log(f"falha ao listar clientes no Xano: {exc}")
        return []
    result = []
    for remote in remotes:
        if not isinstance(remote, dict) or remote.get("id") is None:
            continue
        if remote.get("active") is False:
            continue
        rid = int(remote["id"])
        result.append(
            {
                "id": f"xano_{rid}",
                "xano_id": rid,
                "name": _as_text(remote.get("name")).strip(),
                "cnpj": _as_text(remote.get("cnpj")).strip(),
                "address": _as_text(remote.get("address")).strip(),
                "responsible": _as_text(remote.get("responsible_person")).strip(),
                "phone": _as_text(remote.get("phone")).strip(),
                "email": _as_text(remote.get("email")).strip(),
                "created_at": _xano_timestamp_text(remote.get("created_at")),
                "xano_synced_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
        )
    return result


# Usuários do aplicativo (login por nome) espelhados na tabela users do Xano.
# Usam um e-mail técnico neste domínio; a senha é aleatória e nunca usada.
APP_USER_EMAIL_DOMAIN = "usuarios.acnnorte.com.br"


def app_user_email(user_id: str) -> str:
    local = re.sub(r"[^a-z0-9._-]+", ".", _as_text(user_id).lower()).strip(".") or "usuario"
    return f"{local}@{APP_USER_EMAIL_DOMAIN}"


def _list_remote_app_users(client: XanoClient) -> list[dict]:
    return [
        item for item in _list_all(client, "/users")
        if isinstance(item, dict) and _as_text(item.get("email")).lower().endswith("@" + APP_USER_EMAIL_DOMAIN)
    ]


def push_app_users(
    users: dict, token: str | None = None, *, raise_on_error: bool = False
) -> dict:
    """Garante no Xano um registro para cada usuário do aplicativo.

    Atualiza ``xano_user_id`` nos registros locais e o status (ativo/bloqueado).
    Exige que a conta de serviço tenha o papel "administrador" no Xano; sem
    isso, registra o motivo no log e não altera nada.
    """
    if not sync_enabled(token) or not isinstance(users, dict):
        return users
    import secrets

    try:
        with _client(token) as client:
            remote_by_email = {
                _as_text(item.get("email")).lower(): item
                for item in _list_remote_app_users(client)
            }
            for record in users.values():
                if not isinstance(record, dict):
                    continue
                email = app_user_email(record.get("user_id") or record.get("name"))
                wanted_status = "ativo" if record.get("active", True) else "bloqueado"
                remote = remote_by_email.get(email)
                if remote is None:
                    created = client.post(
                        "/auth/signup",
                        {
                            "name": _as_text(record.get("name")),
                            "email": email,
                            "password": secrets.token_urlsafe(24),
                            "role": "administrador" if record.get("is_admin") else "usuario",
                        },
                    )
                    if isinstance(created, dict) and created.get("id") is not None:
                        remote = created
                        remote_by_email[email] = created
                if remote is None or remote.get("id") is None:
                    continue
                record["xano_user_id"] = int(remote["id"])
                if _as_text(remote.get("status")) != wanted_status:
                    client.patch(
                        f"/users/{int(remote['id'])}/status",
                        {"status": wanted_status},
                    )
    except Exception as exc:
        _handle_auth_error(exc)
        _log(
            "falha ao sincronizar usuários do app com o Xano "
            f"(a conta de serviço precisa ser administrador): {exc}"
        )
        if raise_on_error:
            raise
    return users


def block_app_user(
    xano_user_id, token: str | None = None, *, raise_on_error: bool = False
) -> bool:
    """Bloqueia no Xano um usuário removido do aplicativo."""
    if not xano_user_id or not sync_enabled(token):
        return False
    try:
        with _client(token) as client:
            client.patch(f"/users/{int(xano_user_id)}/status", {"status": "bloqueado"})
        return True
    except Exception as exc:
        _handle_auth_error(exc)
        _log(f"falha ao bloquear o usuário {xano_user_id} no Xano: {exc}")
        if raise_on_error:
            raise
        return False


def pull_app_users(token: str | None = None) -> list[dict]:
    """Usuários do aplicativo cadastrados no Xano (somente os ativos)."""
    if not sync_enabled(token):
        return []
    try:
        with _client(token) as client:
            remotes = _list_remote_app_users(client)
    except Exception as exc:
        _handle_auth_error(exc)
        _log(f"falha ao listar usuários do app no Xano: {exc}")
        return []
    return [
        {
            "name": _as_text(item.get("name")).strip(),
            "is_admin": _as_text(item.get("role")) == "administrador",
            "active": True,
            "xano_user_id": int(item["id"]),
        }
        for item in remotes
        if item.get("id") is not None and _as_text(item.get("status")) == "ativo" and _as_text(item.get("name")).strip()
    ]


def test_persistence(token: str | None = None) -> dict[str, Any]:
    """Executa criação, consulta, atualização e recuperação reais no Xano.

    Requer credenciais válidas (token). Retorna um relatório com evidências de
    que os registros foram efetivamente persistidos no banco de dados.
    """
    if not sync_enabled(token):
        return {
            "ok": False,
            "reason": "Xano não configurado ou token ausente.",
            "steps": {},
        }

    steps: dict[str, Any] = {}
    ok = True
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    with _client(token) as client:
        # 1) Criar cliente
        try:
            created_client = client.post(
                "/clients",
                {
                    "name": f"ACN Sync Test {stamp}",
                    "cnpj": f"{stamp[-8:]}000190",
                    "responsible_person": "Teste Integração",
                    "phone": "000",
                    "email": f"sync{stamp}@example.invalid",
                    "address": "Endereço Teste",
                },
            )
            cid = int(created_client["id"])
            steps["create_client"] = {"ok": True, "id": cid}
        except Exception as exc:
            steps["create_client"] = {"ok": False, "error": str(exc)}
            return {"ok": False, "steps": steps}

        # 2) Criar visita
        try:
            visit_date = datetime.now().strftime("%Y-%m-%d")
            created_visit = client.post(
                "/visits",
                {"client_id": cid, "visit_date": visit_date},
            )
            vid = int(created_visit["id"])
            steps["create_visit"] = {"ok": True, "id": vid}
        except Exception as exc:
            steps["create_visit"] = {"ok": False, "error": str(exc)}
            ok = False
            vid = None

        # 3) Atualizar visita (PATCH) com envelope estendido
        if vid:
            try:
                ext = {
                    EXT_KEY: {
                        "version": 1,
                        "local_id": f"test_{stamp}",
                        "status_local": "Em Andamento",
                        "date_start": visit_date,
                        "date_end": visit_date,
                        "technician": "Técnico Teste",
                        "equipment": {"category": "Dosimetria de Ruído", "selected": [{"codigo": "CHR-2386", "identificacao": "2386"}]},
                        "measurements": [{"id": "meas_CHR-2386", "equipment_code": "CHR-2386", "horario": "08:30", "identificacao_registro": "08:30 — Chrompack 2386"}],
                        "weather": {"temperature_c": 25.0, "source": "Manual"},
                        "worker": {"name": "Funcionário Teste"},
                        "forms": {"epi": {"ok": True}},
                        "conclusions": "Conclusão teste",
                        "synced_at": stamp,
                    },
                    OBS_KEY: "Observação teste",
                }
                patched = client.patch(
                    f"/visits/{vid}",
                    {
                        "general_observations": _json_dumps(ext),
                        "checklist_epi": {"ok": True},
                        "checklist_condicoes_gerais": {"ok": True},
                        "checklist_incendio": {"ok": True},
                        "checklist_maquinas": {"ok": True},
                        "checklist_documentacao": {"ok": True},
                        "current_step": 2,
                    },
                )
                steps["update_visit"] = {"ok": True, "updated_at": (patched or {}).get("updated_at")}
            except Exception as exc:
                steps["update_visit"] = {"ok": False, "error": str(exc)}
                ok = False

        # 4) Consultar/recuperar visita (GET) e confirmar persistência do envelope
        if vid:
            try:
                fetched = client.get(f"/visits/{vid}")
                visit_obj = fetched.get("visit") if isinstance(fetched, dict) and isinstance(fetched.get("visit"), dict) else fetched
                raw = (visit_obj or {}).get("general_observations")
                _, ext_back = _unpack_observations(raw)
                persisted = bool(ext_back) and ext_back.get("technician") == "Técnico Teste"
                steps["fetch_visit"] = {
                    "ok": bool(persisted),
                    "id": vid,
                    "has_ext": bool(ext_back),
                    "technician": ext_back.get("technician"),
                    "equipment_persisted": bool((ext_back.get("equipment") or {}).get("selected")),
                }
                if not persisted:
                    ok = False
            except Exception as exc:
                steps["fetch_visit"] = {"ok": False, "error": str(exc)}
                ok = False

        # 5) Consultar listagem
        try:
            listing = client.get("/visits", params={"client_id": cid, "page": 1, "per_page": 10})
            items = listing.get("items") if isinstance(listing, dict) else listing
            found = any(isinstance(it, dict) and int(it.get("id", -1)) == int(vid or -1) for it in (items or []))
            steps["query_visits"] = {"ok": found, "found": found}
            if not found:
                ok = False
        except Exception as exc:
            steps["query_visits"] = {"ok": False, "error": str(exc)}
            ok = False

        # 6) Upload/consulta de foto (se possível)
        if vid:
            try:
                from PIL import Image

                with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
                    tmp_path = tmp.name
                try:
                    Image.new("RGB", (2, 2), (10, 120, 60)).save(tmp_path, format="PNG")
                    caption = _photo_caption("Foto teste", {"local_id": "p_test", "horario": "08:30", "equipment_label": "Chrompack 2386"})
                    with open(tmp_path, "rb") as fh:
                        created_photo = client.post(
                            "/photos",
                            data={"visit_id": str(vid), "caption": caption, "display_order": "0"},
                            files={"image": ("teste.png", fh, "image/png")},
                        )
                    pid = int(created_photo["id"])
                    fetched_photos = client.get("/photos", params={"visit_id": vid})
                    pitems = fetched_photos.get("items") if isinstance(fetched_photos, dict) else fetched_photos
                    pfound = any(isinstance(it, dict) and int(it.get("id", -1)) == pid for it in (pitems or []))
                    steps["photo_upload_and_query"] = {"ok": pfound, "photo_id": pid, "found": pfound}
                    if not pfound:
                        ok = False
                finally:
                    try:
                        os.unlink(tmp_path)
                    except Exception:
                        pass
            except Exception as exc:
                steps["photo_upload_and_query"] = {"ok": False, "error": str(exc)}
                ok = False

    return {"ok": ok, "steps": steps, "client_id": locals().get("cid"), "visit_id": locals().get("vid")}


__all__ = [
    "EXT_KEY",
    "delete_client",
    "delete_photo",
    "fetch_visit",
    "pull_visits",
    "pull_clients",
    "pull_app_users",
    "push_app_users",
    "block_app_user",
    "upload_visit_report",
    "materialize_visit_media",
    "remote_file_url",
    "sync_client",
    "sync_enabled",
    "service_account_configured",
    "invalidate_service_token",
    "sync_visit",
    "test_persistence",
]
