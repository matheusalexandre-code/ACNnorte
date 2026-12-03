# Desempenho da sincronização do caderno

Medição com Xano falso local e atraso de 0.8 s por requisição.

| Operação | Tempo (s) |
| --- | ---: |
| 10 campos do caderno (sequenciais) | 65.908 |
| Anexar uma foto | 7.438 |
| Salvar uma assinatura | 7.391 |
| Abrir a lista de visitas | 0.012 |
| Gerar o PDF e enviar ao Xano | 0.893 |
| **Total** | **81.642** |

- Campos do caderno: 10, média de **6.591 s** por campo (mín. 6.546 s, máx. 6.673 s).
- Medição feita em 2026-12-02 21:21:44.
