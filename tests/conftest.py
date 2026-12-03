"""Configuração compartilhada dos testes.

Os testes não devem depender do arquivo ``.env`` real nem da conta Xano do
ambiente: a suíte cria seus próprios dados temporários e, quando precisa do
Xano, configura URL/token explicitamente e usa servidores falsos. Bloquear o
recarregamento do ``.env`` mantém a execução offline, rápida e determinística.

Importante: alguns módulos (ex.: ``weather_service``) carregam o ``.env`` ao
serem importados. Sem a limpeza abaixo, as variáveis ``XANO_*`` da máquina do
desenvolvedor ligariam a sincronização e os testes gravariam clientes e
visitas falsos no Xano de produção.
"""

import pytest

import src.xano_sync as xano_sync
from src.core.database import xano_client

_XANO_ENV_KEYS = (
    "XANO_BASE_URL",
    "XANO_AUTH_TOKEN",
    "XANO_SERVICE_EMAIL",
    "XANO_SERVICE_PASSWORD",
)


@pytest.fixture(autouse=True)
def _disable_dotenv_reload(monkeypatch):
    monkeypatch.setattr(xano_client, "_load_env_file", lambda: None)
    monkeypatch.setattr(xano_sync, "_load_env_file", lambda: None)


@pytest.fixture(autouse=True)
def _isolate_from_real_xano(monkeypatch):
    """Garante que nenhum teste fale com o Xano real por acidente.

    Os testes que precisam do Xano definem as variáveis explicitamente (com
    ``monkeypatch.setenv``) e apontam para servidores falsos.
    """
    for key in _XANO_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(xano_sync, "_load_streamlit_secrets", lambda: None)
    xano_sync.invalidate_service_token()
    yield
    xano_sync.invalidate_service_token()


@pytest.fixture(autouse=True)
def _isolate_sync_queue(tmp_path):
    """Mantém a fila em memória e em disco isolada por teste.

    A thread automática fica desligada: cada teste controla quando quer drenar
    a fila (``sync_queue.flush``), evitando envios concorrentes no meio de uma
    asserção.
    """
    import src.sync_queue as sync_queue

    sync_queue.reset_for_tests(str(tmp_path / "sync_queue.json"), auto_start=False)
    yield
    sync_queue.reset_for_tests()
