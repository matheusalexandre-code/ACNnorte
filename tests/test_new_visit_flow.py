"""Fluxo da Nova Visita enxuta que abre direto o Caderno de Avaliação."""

import os
from pathlib import Path

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

import src.auth_manager as auth
import src.export_manager as export_manager
import src.storage_manager as storage
import src.views.visits_view as visits_view
import src.xano_sync as xano_sync
from src.views.history_view import build_history_dataframe

MAIN_SCRIPT = str(Path(__file__).resolve().parents[1] / "src" / "main.py")

# PNG 1x1 válido, usado apenas para simular o desenho exportado pelo canvas.
_PNG_1X1 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
_SIGNATURE_DATA_URL = f"data:image/png;base64,{_PNG_1X1}"


@pytest.fixture()
def isolated_storage(tmp_path, monkeypatch):
    """Redireciona JSON, fotos e exports para um diretório temporário."""
    data_dir = tmp_path / "data"
    exports_dir = data_dir / "exports"
    auth_dir = tmp_path / "auth"
    monkeypatch.setattr(auth, "DATA_DIR", str(auth_dir))
    monkeypatch.setattr(auth, "USERS_FILE", str(auth_dir / "users.json"))
    monkeypatch.setattr(storage, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(storage, "CLIENTS_FILE", str(data_dir / "clients.json"))
    monkeypatch.setattr(storage, "VISITS_FILE", str(data_dir / "visits.json"))
    monkeypatch.setattr(storage, "PHOTOS_DIR", str(data_dir / "photos"))
    monkeypatch.setattr(export_manager, "EXPORTS_DIR", str(exports_dir))
    monkeypatch.delenv("XANO_BASE_URL", raising=False)
    # Os testes não devem depender da conta real do Xano (o .env é recarregado
    # a cada chamada de sync_enabled), evitando lentidão e limites de requisição.
    monkeypatch.setattr(xano_sync, "sync_enabled", lambda *args, **kwargs: False)
    auth.init_db()
    storage.init_storage()
    return tmp_path


def _authenticated_app():
    app = AppTest.from_file(MAIN_SCRIPT, default_timeout=60)
    app.session_state["authenticated"] = True
    app.session_state["username"] = "Ana.norte"
    app.session_state["user_id"] = "usr_ana_norte"
    app.session_state["user_role"] = "usuario"
    app.session_state["is_admin"] = False
    return app


def _create_client(name="Empresa Química"):
    ok, client_id, _ = storage.add_client(
        name,
        "12.345.678/0001-90",
        "Rua A, 100",
        "Responsável Técnico",
        "11999999999",
        "contato@empresa.com",
    )
    assert ok
    return client_id


def _start_visit_via_app(monkeypatch, worker="João da Silva", technician="Ana Avaliadora"):
    monkeypatch.setattr(visits_view, "photo_input", lambda *args, **kwargs: None)
    monkeypatch.setattr(visits_view, "signature_pad", lambda *args, **kwargs: None)

    app = _authenticated_app()
    app.session_state["current_page"] = "Nova Visita"
    app.session_state["visits_tab"] = "➕ Iniciar Visita"
    app.run()
    assert not app.exception, [error.value for error in app.exception]

    app.text_input(key="new_visit_technician").set_value(technician)
    app.text_input(key="new_visit_worker").set_value(worker)
    app.button(key="new_visit_start").click().run()
    assert not app.exception, [error.value for error in app.exception]
    return app


def _ready_visit(*, agente_quimico="Benzeno"):
    client_id = _create_client()
    caderno = {
        "empresa_avaliada": "Empresa Química",
        "agente_quimico": agente_quimico,
        "data_amostragem": "2026-11-30",
        "funcionario": "João da Silva",
        "avaliador": "Ana Avaliadora",
        "nome_avaliador": "Ana Avaliadora",
        "hora_inicial": "08:00",
    }
    ok, visit_id, _ = storage.add_visit(
        client_id,
        "Ana Avaliadora",
        "2026-11-30",
        status="Em Andamento",
        worker_name="João da Silva",
        date_start="2026-11-30",
        date_end="2026-11-30",
        horario="08:00",
        caderno_avaliacao=caderno,
    )
    assert ok
    storage.save_visit_signature(
        visit_id, "technical", name="João da Silva", data_url=_SIGNATURE_DATA_URL
    )
    storage.save_visit_signature(
        visit_id, "evaluator", name="Ana Avaliadora", data_url=_SIGNATURE_DATA_URL
    )
    return visit_id


def _open_caderno(app: AppTest, visit_id: str) -> AppTest:
    app.session_state["current_page"] = "Nova Visita"
    app.session_state["visits_tab"] = "✍️ Preencher Visita"
    app.session_state["active_visit_id"] = visit_id
    app.session_state[f"form_step_{visit_id}"] = visits_view.FILL_STEP_CADERNO
    app.run()
    assert not app.exception, [error.value for error in app.exception]
    return app


def test_iniciar_visita_cria_registro_com_caderno_pre_preenchido(
    isolated_storage, monkeypatch
):
    client_id = _create_client()
    app = _start_visit_via_app(monkeypatch)

    visits = storage.load_visits()
    assert len(visits) == 1
    visit_id, visit = next(iter(visits.items()))
    assert visit["client_id"] == client_id
    assert visit["client_name"] == "Empresa Química"
    assert visit["status"] == "Em Andamento"
    assert visit["visit_type"] == "Avaliação de agentes químicos"

    caderno = storage.get_caderno_avaliacao(visit)
    assert caderno["empresa_avaliada"] == "Empresa Química"
    assert caderno["avaliador"] == "Ana Avaliadora"
    assert caderno["nome_avaliador"] == "Ana Avaliadora"
    assert caderno["data_amostragem"] == visit["date_start"]
    assert caderno["hora_inicial"] == visit["horario"]
    assert caderno["funcionario"] == "João da Silva"

    assert app.session_state["active_visit_id"] == visit_id
    assert app.session_state[f"form_step_{visit_id}"] == visits_view.FILL_STEP_CADERNO
    assert app.session_state["visits_tab"] == "✍️ Preencher Visita"


def test_visita_iniciada_aparece_em_load_visits_e_no_historico(
    isolated_storage, monkeypatch
):
    _create_client()
    _start_visit_via_app(monkeypatch)

    visits = storage.load_visits()
    assert len(visits) == 1
    visit_id = next(iter(visits))
    assert visit_id in storage.load_visits()

    dataframe = build_history_dataframe(visits, storage.load_clients())
    assert visit_id in dataframe["ID"].tolist()
    row = dataframe[dataframe["ID"] == visit_id].iloc[0]
    assert row["Empresa"] == "Empresa Química"
    assert row["Status"] == "Em Andamento"

    history_app = _authenticated_app()
    history_app.session_state["current_page"] = "Histórico de Visitas"
    history_app.run()
    assert not history_app.exception, [error.value for error in history_app.exception]


def test_finaliza_sem_checklist_tecnico_e_sem_equipamentos(
    isolated_storage, monkeypatch
):
    visit_id = _ready_visit()
    visit = storage.load_visits()[visit_id]
    caderno = storage.get_caderno_avaliacao(visit)

    assert visit["forms"] == {}
    assert storage.get_visit_equipment(visit) == []
    assert visits_view._validate_caderno_required(caderno) == []
    assert storage.missing_signatures(visit) == []
    assert visits_view._finalization_problems(visit, caderno) == []

    monkeypatch.setattr(visits_view, "photo_input", lambda *args, **kwargs: None)
    monkeypatch.setattr(visits_view, "signature_pad", lambda *args, **kwargs: None)
    app = _open_caderno(_authenticated_app(), visit_id)

    app.button(key=f"finalize_caderno_{visit_id}").click().run()
    assert not app.exception, [error.value for error in app.exception]
    assert not app.error
    app.button(key=f"confirm_finalize_{visit_id}").click().run()
    assert not app.exception, [error.value for error in app.exception]
    assert storage.load_visits()[visit_id]["status"] == "Finalizada"


def test_nao_finaliza_sem_agente_quimico_e_cita_o_campo(isolated_storage, monkeypatch):
    visit_id = _ready_visit(agente_quimico="")
    visit = storage.load_visits()[visit_id]
    caderno = storage.get_caderno_avaliacao(visit)

    assert visits_view._validate_caderno_required(caderno) == ["Agente químico"]

    monkeypatch.setattr(visits_view, "photo_input", lambda *args, **kwargs: None)
    monkeypatch.setattr(visits_view, "signature_pad", lambda *args, **kwargs: None)
    app = _open_caderno(_authenticated_app(), visit_id)

    app.button(key=f"finalize_caderno_{visit_id}").click().run()
    assert not app.exception, [error.value for error in app.exception]
    assert any("Agente químico" in str(error.value) for error in app.error)
    assert not any(
        button.key == f"confirm_finalize_{visit_id}" for button in app.button
    )
    assert storage.load_visits()[visit_id]["status"] != "Finalizada"


def test_visita_antiga_abre_e_exporta_pdf_e_excel(isolated_storage, monkeypatch):
    client_id = _create_client()
    visits = storage.load_visits()
    visits["old1"] = {
        "id": "old1",
        "client_id": client_id,
        "client_name": "Empresa Química",
        "date": "2025-01-01",
        "technician": "Técnico Antigo",
        "status": "Em Andamento",
        "forms": {},
        "photos": [],
    }
    storage.save_visits(visits)

    monkeypatch.setattr(visits_view, "photo_input", lambda *args, **kwargs: None)
    monkeypatch.setattr(visits_view, "signature_pad", lambda *args, **kwargs: None)
    app = _open_caderno(_authenticated_app(), "old1")
    assert not app.exception, [error.value for error in app.exception]

    pdf_path = export_manager.generate_pdf_report("old1")
    assert pdf_path and os.path.isfile(pdf_path)

    xlsx_path = export_manager.export_visits_to_excel()
    assert xlsx_path and os.path.isfile(xlsx_path)
    dataframe = pd.read_excel(xlsx_path)
    assert "old1" in dataframe["ID Visita"].astype(str).tolist()


def test_nova_visita_renderiza_somente_campos_enxutos(isolated_storage):
    _create_client()
    app = _authenticated_app()
    app.session_state["current_page"] = "Nova Visita"
    app.session_state["visits_tab"] = "➕ Iniciar Visita"
    app.run()

    assert not app.exception, [error.value for error in app.exception]
    assert "Empresa cliente *" in [widget.label for widget in app.selectbox]
    text_labels = [widget.label for widget in app.text_input]
    assert "Técnico/Avaliador *" in text_labels
    assert "Funcionário avaliado (opcional)" in text_labels
    assert [widget.label for widget in app.date_input] == ["Data *"]
    assert [widget.label for widget in app.time_input] == ["Hora de início *"]
    assert any(
        button.key == "new_visit_start"
        and button.label == "▶️ Iniciar visita e abrir caderno"
        for button in app.button
    )

    old_labels = {
        "Checklist de Segurança do Trabalho",
        "Observações técnicas",
        "Observações gerais",
        "Enviar fotografias",
    }
    rendered_labels = {widget.label for widget in app.text_area}
    rendered_labels.update(widget.label for widget in app.selectbox)
    assert not (old_labels & rendered_labels)


def test_equipamento_de_ruido_abre_caderno_de_ruido_e_finaliza_sem_agente_quimico(
    isolated_storage, monkeypatch
):
    visit_id = _ready_visit(agente_quimico="")
    ok, _ = storage.save_visit_equipment(visit_id, ["CHR-2386"])
    assert ok
    visit = storage.load_visits()[visit_id]
    caderno = storage.get_caderno_avaliacao(visit)
    assert storage.caderno_tipo(visit) == storage.CADERNO_TIPO_RUIDO
    # No caderno de ruído o agente químico não é exigido.
    assert visits_view._finalization_problems(visit, caderno) == []

    monkeypatch.setattr(visits_view, "photo_input", lambda *args, **kwargs: None)
    monkeypatch.setattr(visits_view, "signature_pad", lambda *args, **kwargs: None)
    app = _open_caderno(_authenticated_app(), visit_id)

    page_text = " ".join(str(m.value) for m in app.markdown)
    assert "Caderno de Avaliação de Ruído" in page_text
    keys = {widget.key for widget in app.text_input}
    assert f"caderno_{visit_id}_calibrador" in keys
    assert f"caderno_{visit_id}_resultado_lavg_db" in keys
    assert f"caderno_{visit_id}_agente_quimico" not in keys

    app.text_input(key=f"caderno_{visit_id}_resultado_lavg_db").set_value("88,3").run()
    assert not app.exception, [error.value for error in app.exception]
    assert storage.get_caderno_avaliacao(storage.load_visits()[visit_id])["resultado_lavg_db"] == "88,3"

    app.button(key=f"finalize_caderno_{visit_id}").click().run()
    assert not app.exception, [error.value for error in app.exception]
    assert not app.error
    app.button(key=f"confirm_finalize_{visit_id}").click().run()
    assert not app.exception, [error.value for error in app.exception]
    assert storage.load_visits()[visit_id]["status"] == "Finalizada"


def test_sem_equipamento_de_ruido_continua_caderno_quimico(isolated_storage, monkeypatch):
    visit_id = _ready_visit()
    monkeypatch.setattr(visits_view, "photo_input", lambda *args, **kwargs: None)
    monkeypatch.setattr(visits_view, "signature_pad", lambda *args, **kwargs: None)
    app = _open_caderno(_authenticated_app(), visit_id)
    page_text = " ".join(str(m.value) for m in app.markdown)
    assert "Caderno de Avaliação de Agentes Químicos" in page_text
    keys = {widget.key for widget in app.text_input}
    assert f"caderno_{visit_id}_agente_quimico" in keys
    assert f"caderno_{visit_id}_calibrador" not in keys
