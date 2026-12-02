"""Garante que a suíte de testes nunca sincroniza com o Xano real."""

import src.xano_sync as xano_sync


def test_sync_is_disabled_by_default_in_tests():
    # Mesmo que a máquina tenha um .env com credenciais reais, o conftest
    # remove as variáveis XANO_* antes de cada teste.
    assert xano_sync.sync_enabled() is False
    assert xano_sync.service_account_configured() is False
