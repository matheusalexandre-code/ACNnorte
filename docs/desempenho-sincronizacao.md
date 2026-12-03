# Desempenho da sincronização do caderno

Medição com Xano falso local e atraso de 0.8 s por requisição.

## Antes (envio síncrono)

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

## Depois (fila local + envio em segundo plano)

| Operação | Tempo (s) |
| --- | ---: |
| 10 campos do caderno (sequenciais) | 0.251 |
| Anexar uma foto | 0.025 |
| Salvar uma assinatura | 0.028 |
| Abrir a lista de visitas | 0.022 |
| Gerar o PDF e enviar ao Xano | 0.937 |
| **Total** | **1.263** |

- Campos do caderno: 10, média de **0.025 s** por campo (mín. 0.019 s, máx. 0.033 s).
- Medição feita em 2026-12-02 21:54:25.

## Leitura dos números

- O salvamento de campo caiu de **6.591 s** para **0.025 s** por campo (cerca de 264 vezes mais rápido), abaixo da meta de 0.1 s.
- Foto e assinatura também não esperam mais o servidor: o arquivo é gravado no aparelho e enviado pela fila.
- O PDF continua esperando o envio da visita e do próprio PDF, por isso permanece na ordem de 1 s com o Xano lento.
- O total medido caiu de **81.642 s** para **1.263 s**.
