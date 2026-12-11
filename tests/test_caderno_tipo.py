"""O caderno segue o equipamento escolhido: ruído → caderno de ruído."""

import pandas as pd
import pytest

import src.export_manager as export_manager
import src.storage_manager as storage
import src.xano_sync as xano_sync


@pytest.fixture()
def isolated_storage(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    monkeypatch.setattr(storage, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(storage, "CLIENTS_FILE", str(data_dir / "clients.json"))
    monkeypatch.setattr(storage, "VISITS_FILE", str(data_dir / "visits.json"))
    monkeypatch.setattr(storage, "PHOTOS_DIR", str(data_dir / "photos"))
    monkeypatch.setattr(export_manager, "EXPORTS_DIR", str(data_dir / "exports"))
    monkeypatch.setattr(xano_sync, "sync_enabled", lambda *args, **kwargs: False)
    storage.init_storage()
    return tmp_path


def _visit(caderno=None):
    ok, client_id, _ = storage.add_client(
        "Metalúrgica Teste", "12.345.678/0001-90", "Rua A, 1", "Resp", "11999999999", "a@b.com"
    )
    assert ok
    ok, visit_id, _ = storage.add_visit(
        client_id,
        "Cláudio Norte",
        "2026-12-10",
        status="Em Andamento",
        worker_name="Luiz",
        date_start="2026-12-10",
        date_end="2026-12-10",
        caderno_avaliacao=caderno or {},
    )
    assert ok
    return visit_id


def test_sem_equipamento_continua_caderno_quimico(isolated_storage):
    visit_id = _visit()
    visit = storage.load_visits()[visit_id]
    assert storage.caderno_tipo(visit) == storage.CADERNO_TIPO_QUIMICO


def test_equipamento_de_ruido_do_catalogo_abre_caderno_de_ruido(isolated_storage):
    visit_id = _visit()
    ok, _ = storage.save_visit_equipment(visit_id, ["CHR-2386"])
    assert ok
    visit = storage.load_visits()[visit_id]
    assert storage.caderno_tipo(visit) == storage.CADERNO_TIPO_RUIDO
    assert storage.CADERNO_TITULOS[storage.caderno_tipo(visit)].startswith(
        "Caderno de Avaliação de Ruído"
    )


def test_equipamento_de_ruido_digitado_abre_caderno_de_ruido(isolated_storage):
    visit_id = _visit()
    result = storage.add_manual_equipment(visit_id, "4120", "Chrompack")
    assert result[0]
    visit = storage.load_visits()[visit_id]
    assert storage.caderno_tipo(visit) == storage.CADERNO_TIPO_RUIDO


def test_equipamento_salvo_so_com_codigo_tambem_e_ruido(isolated_storage):
    # Visitas recuperadas do Xano podem trazer só o código do equipamento.
    visit = {
        "equipment": {
            "category": "Dosimetria de Ruído",
            "selected": [{"codigo": "INS-DOS-100X", "identificacao": "DOS-100X"}],
        }
    }
    assert storage.caderno_tipo(visit) == storage.CADERNO_TIPO_RUIDO


def test_remover_equipamento_volta_ao_caderno_quimico(isolated_storage):
    visit_id = _visit()
    storage.save_visit_equipment(visit_id, ["CHR-2386"])
    storage.save_visit_equipment(visit_id, [])
    visit = storage.load_visits()[visit_id]
    assert storage.caderno_tipo(visit) == storage.CADERNO_TIPO_QUIMICO


def test_pdf_e_excel_usam_o_caderno_de_ruido(isolated_storage):
    visit_id = _visit(
        {
            "empresa_avaliada": "Metalúrgica Teste",
            "data_amostragem": "2026-12-10",
            "funcionario": "Luiz",
            "calibrador": "Chrompack CR-514",
            "calibracao_inicial_db": "114,0",
            "resultado_lavg_db": "88,3",
            "resultado_dose_pct": "145",
        }
    )
    storage.save_visit_equipment(visit_id, ["CHR-2386"])

    pdf_path = export_manager.generate_pdf_report(visit_id)
    assert pdf_path
    from pypdf import PdfReader

    text = "".join(page.extract_text() or "" for page in PdfReader(pdf_path).pages)
    flat = " ".join(text.split())
    assert "Caderno de Avaliação de Ruído" in flat
    assert "Agentes Químicos" not in flat
    assert "88,3" in flat

    xlsx = export_manager.export_visits_to_excel()
    df = pd.read_excel(xlsx)
    row = df.iloc[0]
    assert row["Caderno - Tipo"].startswith("Caderno de Avaliação de Ruído")
    assert str(row["Ruído - Lavg/NEN (dB(A))"]) == "88,3"
