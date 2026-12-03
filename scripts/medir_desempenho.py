"""Mede os tempos das operações do caderno em campo.

O script usa um armazenamento temporário (nada de ``data/`` real) e um Xano
falso, local, com 0,8 s de atraso por requisição — o mesmo mock usado pelos
testes em ``tests/test_xano_sync.py``. Nenhuma chamada sai para o Xano real.

Uso (na raiz do projeto):

    python scripts/medir_desempenho.py

O resultado é impresso e também gravado em
``docs/desempenho-sincronizacao.md`` (seção "Medição atual").
"""

from __future__ import annotations

import importlib.util
import json
import os
import statistics
import sys
import tempfile
import threading
import time
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# O mock dos testes é a fonte única do "Xano falso" (evita duplicar handlers).
TESTS_DIR = ROOT / "tests"
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))


def _carregar_mock():
    spec = importlib.util.spec_from_file_location(
        "acn_mock_xano", TESTS_DIR / "test_xano_sync.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def _iniciar_xano_falso(mock, atraso: float):
    class SlowHandler(mock.Handler):
        """Handler do mock com atraso fixo por requisição."""

        def _aguardar(self):
            time.sleep(atraso)

        def do_GET(self):  # noqa: N802 (nome exigido pelo BaseHTTPRequestHandler)
            self._aguardar()
            return super().do_GET()

        def do_POST(self):  # noqa: N802
            self._aguardar()
            return super().do_POST()

        def do_PATCH(self):  # noqa: N802
            self._aguardar()
            return super().do_PATCH()

        def do_DELETE(self):  # noqa: N802
            self._aguardar()
            return super().do_DELETE()

    mock.DB.reset()
    server = ThreadingHTTPServer(("127.0.0.1", 0), SlowHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, f"http://127.0.0.1:{server.server_address[1]}/api:acnnorte"


def _configurar_isolamento(base_url: str, data_dir: str):
    import src.core.database.xano_client as xano_client
    import src.storage_manager as storage
    import src.xano_sync as xano_sync

    os.environ["XANO_BASE_URL"] = base_url
    os.environ["XANO_AUTH_TOKEN"] = ""
    for key in ("XANO_SERVICE_EMAIL", "XANO_SERVICE_PASSWORD"):
        os.environ.pop(key, None)

    xano_client._load_env_file = lambda: None
    xano_sync._load_env_file = lambda: None
    xano_sync._load_streamlit_secrets = lambda: None
    xano_sync._session_token = lambda: "test-token"
    xano_sync._session_user_id = lambda: 1
    xano_sync.invalidate_service_token()

    storage.DATA_DIR = data_dir
    storage.CLIENTS_FILE = os.path.join(data_dir, "clients.json")
    storage.VISITS_FILE = os.path.join(data_dir, "visits.json")
    storage.PHOTOS_DIR = os.path.join(data_dir, "photos")
    storage.init_storage()

    # O export_manager lê DATA_DIR/EXPORTS_DIR no momento do import.
    import src.export_manager as export_manager

    export_manager.DATA_DIR = data_dir
    export_manager.EXPORTS_DIR = os.path.join(data_dir, "exports")


def _png_valido(cor=(20, 120, 60)) -> bytes:
    """PNG pequeno e válido (reportlab/Pillow conseguem abrir)."""
    from io import BytesIO

    from PIL import Image

    buffer = BytesIO()
    Image.new("RGB", (16, 16), cor).save(buffer, format="PNG")
    return buffer.getvalue()


def _semear(storage):
    import base64

    ok, cid, _ = storage.add_client(
        "Empresa Campo", "12.345.678/0001-90", "Rua X", "Resp", "1199", "x@e.com"
    )
    assert ok, "falha ao criar cliente de medição"
    ok, vid, _ = storage.add_visit(
        cid,
        "Técnico",
        "2026-12-02",
        status="Em Andamento",
        date_start="2026-12-02",
        date_end="2026-12-02",
    )
    assert ok, "falha ao criar visita de medição"

    png = _png_valido()
    storage.save_worker_photo(vid, png, "funcionario.png")
    storage.update_worker_info(vid, "João Silva")
    storage.save_visit_signature(
        vid,
        "technical",
        data_url="data:image/png;base64," + base64.b64encode(png).decode(),
        name="Responsável Técnico",
    )
    storage.save_visit_signature(
        vid,
        "evaluator",
        data_url="data:image/png;base64," + base64.b64encode(png).decode(),
        name="Avaliador",
    )
    return cid, vid, png


def _medir(rotulo: str, funcao):
    inicio = time.perf_counter()
    resultado = funcao()
    decorrido = time.perf_counter() - inicio
    return {"operacao": rotulo, "segundos": round(decorrido, 3), "resultado": resultado}


def main() -> int:
    atraso = float(os.environ.get("ACN_ATRASO_XANO", "0.8"))
    mock = _carregar_mock()
    server, _thread, base_url = _iniciar_xano_falso(mock, atraso)
    linhas: list[dict] = []
    try:
        with tempfile.TemporaryDirectory(prefix="acn_medicao_") as data_dir:
            _configurar_isolamento(base_url, data_dir)
            import src.storage_manager as storage
            import src.export_manager as export_manager

            _cid, vid, png = _semear(storage)

            # 1) Dez campos do caderno salvos em sequência (autosave por campo).
            def _dez_campos():
                campos = list(storage.get_caderno_avaliacao({}).keys())[:10]
                tempos = []
                for indice, campo in enumerate(campos, start=1):
                    inicio = time.perf_counter()
                    ok, _ = storage.update_visit(
                        vid,
                        {},
                        "",
                        "",
                        "Em Andamento",
                        caderno_avaliacao={campo: f"valor {indice}"},
                    )
                    tempos.append(time.perf_counter() - inicio)
                    assert ok, f"falha ao salvar campo {campo}"
                return {
                    "campos": len(campos),
                    "total_s": round(sum(tempos), 3),
                    "media_por_campo_s": round(statistics.fmean(tempos), 3),
                    "min_s": round(min(tempos), 3),
                    "max_s": round(max(tempos), 3),
                }

            linhas.append(_medir("10 campos do caderno (sequenciais)", _dez_campos))

            # 2) Anexar uma foto.
            def _anexar_foto():
                ok, _ = storage.add_photo_to_visit(
                    vid,
                    png,
                    "foto.png",
                    "Foto de medição",
                    horario="08:30",
                    equipment_label="Chrompack 2386",
                )
                assert ok, "falha ao anexar foto"
                return "foto anexada"

            linhas.append(_medir("Anexar uma foto", _anexar_foto))

            # 3) Salvar uma assinatura (a segunda, para forçar envio de arquivo).
            def _salvar_assinatura():
                import base64

                ok, _ = storage.save_visit_signature(
                    vid,
                    "evaluator",
                    data_url="data:image/png;base64,"
                    + base64.b64encode(_png_valido((10, 80, 140))).decode(),
                    name="Avaliador 2",
                )
                assert ok, "falha ao salvar assinatura"
                return "assinatura salva"

            linhas.append(_medir("Salvar uma assinatura", _salvar_assinatura))

            # 4) Abrir a lista de visitas (leitura local do armazenamento).
            def _abrir_lista():
                visits = storage.load_visits()
                itens = [
                    {
                        "id": v_id,
                        "cliente": v.get("client_name", ""),
                        "status": v.get("status", ""),
                    }
                    for v_id, v in visits.items()
                ]
                return f"{len(itens)} visita(s)"

            linhas.append(_medir("Abrir a lista de visitas", _abrir_lista))

            # 5) Gerar o PDF (inclui o envio para visits.pdf_report_url).
            def _gerar_pdf():
                caminho = export_manager.generate_pdf_report(vid)
                assert caminho and os.path.exists(caminho), "PDF não gerado"
                return os.path.basename(caminho)

            # Antes de gerar, garante que a visita está finalizada (pré-requisito
            # de negócio do relatório) sem medir essa etapa.
            storage.update_visit(
                vid,
                {},
                "",
                "",
                "Finalizada",
                caderno_avaliacao={
                    "empresa_avaliada": "Empresa Campo",
                    "agente_quimico": "Ruído",
                    "data_amostragem": "2026-12-02",
                    "funcionario": "João Silva",
                },
            )
            linhas.append(_medir("Gerar o PDF e enviar ao Xano", _gerar_pdf))

            total = round(sum(item["segundos"] for item in linhas), 3)
            resumo = {
                "quando": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "atraso_por_requisicao_s": atraso,
                "total_s": total,
                "operacoes": linhas,
            }
            print(json.dumps(resumo, ensure_ascii=False, indent=2))
            _gravar_tabela(resumo)
    finally:
        server.shutdown()
        server.server_close()
    return 0


def _gravar_tabela(resumo: dict) -> None:
    docs = ROOT / "docs"
    docs.mkdir(exist_ok=True)
    destino = docs / "desempenho-sincronizacao.md"
    linhas_md = [
        "# Desempenho da sincronização do caderno",
        "",
        "Medição com Xano falso local e atraso de "
        f"{resumo['atraso_por_requisicao_s']:.1f} s por requisição.",
        "",
        "| Operação | Tempo (s) |",
        "| --- | ---: |",
    ]
    for item in resumo["operacoes"]:
        linhas_md.append(f"| {item['operacao']} | {item['segundos']:.3f} |")
    linhas_md.append(f"| **Total** | **{resumo['total_s']:.3f}** |")
    detalhes = resumo["operacoes"][0]["resultado"]
    linhas_md += [
        "",
        f"- Campos do caderno: {detalhes['campos']}, "
        f"média de **{detalhes['media_por_campo_s']:.3f} s** por campo "
        f"(mín. {detalhes['min_s']:.3f} s, máx. {detalhes['max_s']:.3f} s).",
        f"- Medição feita em {resumo['quando']}.",
        "",
    ]
    destino.write_text("\n".join(linhas_md), encoding="utf-8")
    print(f"\nTabela gravada em {destino}")


if __name__ == "__main__":
    raise SystemExit(main())
