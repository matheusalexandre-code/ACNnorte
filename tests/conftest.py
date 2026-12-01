"""Configuração compartilhada dos testes.

Os testes não devem depender do arquivo ``.env`` real nem da conta Xano do
ambiente: a suíte cria seus próprios dados temporários e, quando precisa do
Xano, configura URL/token explicitamente e usa servidores falsos. Bloquear o
recarregamento do ``.env`` mantém a execução offline, rápida e determinística.
"""

import pytest

import src.xano_sync as xano_sync
from src.core.database import xano_client


@pytest.fixture(autouse=True)
def _disable_dotenv_reload(monkeypatch):
    monkeypatch.setattr(xano_client, "_load_env_file", lambda: None)
    monkeypatch.setattr(xano_sync, "_load_env_file", lambda: None)
