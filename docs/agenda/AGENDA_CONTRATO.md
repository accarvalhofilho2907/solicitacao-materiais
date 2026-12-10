# Agenda por equipe — contrato entre backend e frontend (SIGA)

Fonte da verdade do COMPORTAMENTO e da UI: o protótipo `programacao-encarregado.html`
(mesma pasta deste arquivo; publicado em https://claude.ai/artifact/EE2A2wxdBhXstFq7wzstAY).
O protótipo roda tudo em memória no navegador. O SIGA real persiste no banco. Este arquivo define
o que o servidor guarda e a API JSON. Idioma de tela e comentários: português.

## 1. Conceitos (iguais ao protótipo)

- **Equipe** (cadastro): nome, `leitura` ("" | "horimetro" | "km"), `fixa` (bool; atividade contínua, sem dias restantes),
  `empresa` (Fornecedor opcional, usada na imagem/WhatsApp por empresa), `maquina_id` (MaquinarioPesadoTerceiro opcional, para horímetro), `ordem`, `ativa`.
  Equipes iniciais (seed na 1ª abertura, só se a tabela estiver vazia): Solda, Pintura, Pá JCB (horimetro), Pá extra (horimetro),
  Retroescavadeira (horimetro), Motoniveladora (horimetro), Basculhante (km), Munck (km), Civil I, Civil II, Limpeza predial (fixa).
- **Bloco/atividade**: pertence a UMA equipe e fica numa lista ordenada (cadeia). Campos: `titulo`, `l` (dias úteis ocupados, ver 3),
  `lock` (data travada: começa em `s`), `s` (data ISO, só quando `lock`), `par` (extra no mesmo dia, não entra na cadeia nem empurra),
  `crit` (crítica: só destaque), `conj` (string que liga blocos de equipes que trabalham juntas; sem efeito de cascata nesta versão),
  `tm` ({"AAAA-MM-DD": {"ini":"07:00","fim":"17:00"}}), `sk` (lista de datas ISO em que a equipe NÃO trabalha nessa atividade; ver 3).
- **Fila sem data**: atividades sem equipe/data (`titulo`, `l` pode ser null = "dias a definir", `crit`, e pedido de remoção `rem`).
  Remover da fila exige motivo e APROVAÇÃO DO ADMIN: `rem = {m, por, em}`; Admin aprova (some da fila, vai para o histórico) ou recusa (volta ao normal).
- **Pausadas**: atividades tiradas da cadeia (`equipe_id`, `faltam`, `desde` data ISO, `crit`). Alerta vermelho a partir de 5 dias úteis parada.
- **Escala do dia** (`escala[data][equipe_id] = [colaborador_id,...]`): quem trabalha em cada equipe numa data PUBLICADA. A última escala publicada
  de cada equipe é o padrão do dia seguinte ("mesma da última vez").
- **Dia publicado**: rascunho no navegador; só ao "Publicar o dia" reflete na agenda e na tela do colaborador. Depois de publicado fica bloqueado;
  "Publicado · Editar" libera; cada publicação/republicação grava HISTÓRICO (quando, quem, linhas do que mudou).
- **Feriados** (tabela `Feriado` já existente) e **Férias/Ausência** (tabela `AusenciaColaborador` já existente) são editáveis na própria tela.
- Fuso: America/Sao_Paulo (GMT-3). O servidor roda em UTC: use `_hoje_brasil()` (já existe no projeto).

## 2. Calendário

`dias`: lista de datas ISO de DIAS ÚTEIS (segunda a sexta; feriado continua sendo uma coluna, marcada em `feriados`), começando 3 dias úteis
ANTES de hoje (ou antes, se existir atividade ativa com início anterior) e indo até hoje + 60 dias úteis. `hoje` = primeira data útil >= hoje (Brasília).
A tela mostra 10 colunas (2 semanas) no computador e 5 no celular; navega de 5 em 5 dias.

## 3. Algoritmo de posição (idêntico no JS e no Python — o servidor recalcula para sincronizar `AtividadeDia`)

Índices sobre `dias`. `HOL` = conjunto de índices de feriados.
```
nextWork(i): enquanto i em HOL: i++            ; retorna i
endOf(s,l):  i=s; n=0; enquanto n<l: se i não em HOL: n++ ; i++ ; retorna i   # fim EXCLUSIVO
lay(blocos da equipe, na ordem):
  c = ancora            # índice onde a cadeia começa (data de início do 1º bloco não travado; vem em equipe.ancora)
  para cada bloco x:
     se x.par: s=idx(x.s); e=endOf(s,x.l); (não altera c; nunca é conflito)
     senão:    s0 = nextWork( x.lock ? idx(x.s) : c ); conflito = x.lock e s0 < c ; e = endOf(s0, x.l); c = max(c, e)
```
Dias de trabalho de um bloco = datas em [s,e) que não são feriado e não estão em `sk`. `l` JÁ inclui os dias pulados (`sk`): quando o encarregado
marca "Sem atividade neste dia", `l += 1` e a data entra em `sk`; ao desfazer, `l -= 1` e sai de `sk`.
`curOf(equipe, data)` = bloco não-par que cobre a data (e a data não é feriado). Atividades do dia = todos os blocos (inclusive par) que cobrem a data.

## 4. Endpoints (todos em `/facilities/agenda/...`, JSON, CSRF via cabeçalho `X-CSRFToken`)

Permissões: ver = `_ver_programacao_required`. Alterar = Admin/Master ou `pode_criar_atividade` ou `eh_encarregado_campo`
(mesma regra de `programacao_nova`). Decidir remoção da fila e cadastro de equipes = só Admin/Master.

- `GET  /facilities/agenda` → página HTML (template `facilities/agenda.html`).
- `GET  /facilities/agenda/equipes` e POSTs → cadastro de equipes (HTML simples, só Admin/Master).
- `GET  /facilities/agenda/api/estado` → estado completo (JSON abaixo).
- `POST /facilities/agenda/api/salvar` → grava o estado da agenda.  Corpo: `{versao, equipes:[{id, ancora, blocos:[BLOCO]}], fila:[FILA], pausadas:[PAUSADA]}`.
  Resposta: `{ok:true, versao:N, ids:{"tmp-1": 123,...}}`. Se `versao` != atual: HTTP 409 `{ok:false, erro:"A agenda mudou em outro lugar. Recarregue."}`.
  Cada atividade aparece em exatamente uma lista (equipe / fila / pausadas). Ids novos vêm como string `"tmp-..."`.
- `POST /facilities/agenda/api/publicar` → `{versao, data, estado:{mesmo corpo de salvar}, equipes:[{equipe_id, itens:[{id, ini, fim}], pessoas:[colaborador_id]}], hist:{k, linhas:[...]}}`.
  Atômico: salva o estado, grava escala+horários do dia, grava histórico e sincroniza `AtividadeDia`. Resposta como salvar.
- `POST /facilities/agenda/api/ausencia` `{colaborador_id, tipo, ini, fim}` / `DELETE .../api/ausencia/<id>` (usa `AusenciaColaborador`).
- `POST /facilities/agenda/api/feriado` `{data, nome}` / `DELETE .../api/feriado/<id>` (usa `Feriado`). Alterar feriado ressincroniza os dias das atividades.
- `POST /facilities/agenda/api/fila/<id>/remocao` `{motivo}` (min. 5 caracteres) → marca pedido de remoção.
- `POST /facilities/agenda/api/fila/<id>/remocao/decidir` `{aprovar:true|false}` → só Admin/Master; grava no histórico de remoções.

### Estado (GET api/estado)
```json
{"versao":12,"hoje":"2026-12-10","dias":["2026-12-07"],"feriados":[{"id":3,"data":"2026-12-25","nome":"Natal"}],
 "equipes":[{"id":1,"nome":"Solda","leitura":"","fixa":false,"empresa":"TG Melo","ancora":"2026-12-07",
   "blocos":[{"id":10,"titulo":"Grade do portão D6","l":4,"lock":false,"s":null,"par":false,"crit":true,"conj":null,
              "tm":{"2026-12-10":{"ini":"07:00","fim":"17:00"}},"sk":[]}]}],
 "fila":[{"id":20,"titulo":"Trocar lâmpadas","l":null,"crit":false,"rem":null}],
 "pausadas":[{"id":30,"titulo":"Reboco baia","equipe_id":6,"faltam":2,"desde":"2026-12-01","crit":false}],
 "colaboradores":[{"id":1,"nome":"Alan S."}],
 "ausencias":[{"id":1,"colaborador_id":11,"tipo":"Férias","ini":"2026-12-07","fim":"2026-12-15"}],
 "escala":{"2026-12-10":{"1":[10,5,9]}},
 "padrao":{"1":[10,5,9]},
 "publicados":{"2026-12-10":{"hist":[{"k":"Publicação inicial","at":"10/12 14:32","who":"Jocir","linhas":["..."]}]}},
 "remocoes":[{"st":"Remoção aprovada","n":"...","m":"...","by":"...","at":"...","at2":"..."}],
 "eh_admin":true,"pode_editar":true,
 "links":{"aprovacao":"/facilities/aprovacao","preencher":"/facilities/preencher","rdo":"/facilities/rdo"}}
```
`ancora` por equipe = data do início do primeiro bloco não travado. `padrao` = última escala publicada por equipe.
`colaboradores` = colaboradores ativos que podem ser escalados (mesma lista usada ao criar atividade).

## 5. Integração com o que já existe (sem quebrar)

A agenda é um novo "planejador" sobre `AtividadeGrupo` / `AtividadeDia`. Preencher (colaborador), Aprovação e RDO continuam funcionando como hoje.
- Cada bloco = um `AtividadeGrupo` (novas colunas com prefixo `ag_`: equipe_id, ordem, travada, par, critica, conj, l, tm_json, sk_json, status
  'AGENDADA'|'FILA'|'PAUSADA', pausada_em, pedido de remoção, ancora) + `AtividadeDia` DERIVADOS do cálculo da seção 3.
  Sincronizar = criar/atualizar `AtividadeDia` futuros PENDENTES e apagar os futuros PENDENTES que saíram do cálculo. NUNCA mexer em dia já
  preenchido/aprovado/retificado/cancelado. `tipo` do grupo = FIXA se a equipe é fixa; `quilometragem_ativa`/`maquina_horimetro_id` vêm da equipe.
- `AtividadeDia` ganha `hora_inicio`/`hora_fim` (texto "07:00") vindos do dia publicado.
- Quem aparece para preencher: Colaborador presente na ESCALA PUBLICADA daquela data/equipe vê as atividades da equipe (além das que já via por `AtividadeColaborador`).
- Depois de uma aprovação com `dias_restantes` diferente do previsto, recalcular `l` do bloco (dias já executados + dias_restantes) e re-sincronizar a equipe
  (efeito cascata nas próximas). Atividade FIXA não reporta dias restantes (já é assim hoje).
- Atividade em Fila (sem data) usa `status_cadastro='INCOMPLETO'` e `ag_status='FILA'`; não gera `AtividadeDia`.
