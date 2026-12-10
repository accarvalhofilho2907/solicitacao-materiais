"""[10/12 agenda] AGENDA POR EQUIPE — planejador sobre AtividadeGrupo / AtividadeDia.

Contrato completo: AGENDA_CONTRATO.md (seção 3 = motor de posição, 4 = endpoints, 5 = integração).
Resumo das decisões de implementação:
  * O servidor guarda cada bloco como um AtividadeGrupo (colunas ag_*) e DERIVA os AtividadeDia a
    partir do mesmo algoritmo do protótipo (nextWork / endOf / lay). Dia preenchido, aprovado,
    retificado, cancelado (qualquer status != PENDENTE) NUNCA é alterado nem apagado.
  * Controle otimista: AgConfig.versao. Toda gravação estrutural confere/incrementa a versão (409).
  * Blocos que já terminaram antes do início da janela do calendário e estão no começo da cadeia
    ("prefixo oculto") não vão no estado; a âncora da equipe é avançada para o fim deles, de modo
    que a posição dos demais não muda. Eles permanecem no banco.
  * Atividades antigas (ag_equipe_id NULL) nunca são lidas nem alteradas por este módulo.
"""
import json
from bisect import bisect_left
from datetime import datetime, timedelta, timezone
from functools import wraps

from flask import Blueprint, jsonify, request, render_template, redirect, url_for, flash, abort
from flask_login import current_user

from .extensions import db
from .models import (AgEquipe, AgEscala, AgPublicacao, AgHistorico, AgRemocaoLog, AgConfig,
                     AtividadeGrupo, AtividadeDia, Feriado, AusenciaColaborador, Colaborador,
                     Fornecedor, MaquinarioPesadoTerceiro, RegistroHorimetro, RegistroQuilometragem)
from .facilities import (_tem_acesso_facilities, _ver_programacao_required, _hoje_brasil,
                         _marcar_autor)

agenda_bp = Blueprint("agenda", __name__, url_prefix="/facilities/agenda")

EQUIPES_INICIAIS = [
    ("Solda", "", False), ("Pintura", "", False), ("Pá JCB", "horimetro", False),
    ("Pá extra", "horimetro", False), ("Retroescavadeira", "horimetro", False),
    ("Motoniveladora", "horimetro", False), ("Basculhante", "km", False), ("Munck", "km", False),
    ("Civil I", "", False), ("Civil II", "", False), ("Limpeza predial", "", True),
]
DIAS_ANTES = 3       # colunas antes de "hoje"
DIAS_DEPOIS = 60     # dias úteis depois de "hoje"
STATUS_AG = ("AGENDADA", "FILA", "PAUSADA")


class ErroAgenda(Exception):
    def __init__(self, msg, codigo=400):
        super().__init__(msg)
        self.msg, self.codigo = msg, codigo


# ----------------------------------------------------------------------------
# Utilitários de data / texto
# ----------------------------------------------------------------------------

def _iso(d):
    return d.isoformat() if d else None


def _parse_data(v, campo="data"):
    try:
        return datetime.strptime(str(v)[:10], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        raise ErroAgenda(f"Data inválida em '{campo}'.")


def _primeiro_util(d):
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


def _menos_uteis(d, n):
    while n > 0:
        d -= timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
    return d


def _fmt_dt(dt):
    """datetime (UTC, naive) -> 'dd/mm HH:MM' no horário de Brasília."""
    if not dt:
        return ""
    from zoneinfo import ZoneInfo
    return dt.replace(tzinfo=timezone.utc).astimezone(ZoneInfo("America/Sao_Paulo")).strftime("%d/%m %H:%M")


def _abrev(nome):
    p = (nome or "").split()
    return nome if len(p) < 2 else f"{p[0]} {p[-1][0].upper()}."


def _json_load(txt, padrao):
    try:
        v = json.loads(txt) if txt else padrao
        return v if isinstance(v, type(padrao)) else padrao
    except ValueError:
        return padrao


def _nome_atual():
    from .almox import _colab_sessao
    if current_user.is_authenticated:
        return getattr(current_user, "nome", None) or "—"
    c = _colab_sessao()
    return c.nome if c else "—"


def _eh_admin():
    from .almox import _colab_sessao
    if current_user.is_authenticated and (getattr(current_user, "is_admin", False)
                                          or getattr(current_user, "is_master", False)):
        return True
    c = _colab_sessao()
    return bool(c and (getattr(c, "is_admin", False) or getattr(c, "is_master", False)))


def _pode_editar():
    return _tem_acesso_facilities("pode_criar_atividade") or _tem_acesso_facilities("eh_encarregado_campo")


def _api(nivel="ver"):
    """Decorador das rotas JSON: 401/403 em JSON (não redireciona). nivel: ver | editar | admin."""
    def deco(f):
        @wraps(f)
        def w(*a, **k):
            from .almox import _colab_sessao
            if not current_user.is_authenticated and not _colab_sessao():
                return jsonify(ok=False, erro="Faça login para continuar."), 401
            if not _tem_acesso_facilities("pode_ver_programacao"):
                return jsonify(ok=False, erro="Sem permissão."), 403
            if nivel == "editar" and not _pode_editar():
                return jsonify(ok=False, erro="Sem permissão para alterar a agenda."), 403
            if nivel == "admin" and not _eh_admin():
                return jsonify(ok=False, erro="Só o Admin pode fazer isso."), 403
            try:
                return f(*a, **k)
            except ErroAgenda as e:
                db.session.rollback()
                return jsonify(ok=False, erro=e.msg), e.codigo
        return w
    return deco


# ----------------------------------------------------------------------------
# Calendário e motor de posição (seção 3 do contrato — idêntico ao JS)
# ----------------------------------------------------------------------------

class Cal:
    """Lista de dias úteis (seg-sex) que cresce sob demanda. Feriado continua sendo uma coluna."""

    def __init__(self, ini, feriados):
        self.hol = set(feriados)
        self.dates = []
        self._prox = ini
        self._grow()

    def _grow(self):
        d = _primeiro_util(self._prox)
        self.dates.append(d)
        self._prox = d + timedelta(days=1)

    def ensure(self, i):
        while len(self.dates) <= i:
            self._grow()

    def is_hol(self, i):
        self.ensure(i)
        return self.dates[i] in self.hol

    def idx_of(self, d):
        """Índice da primeira coluna com data >= d."""
        if d <= self.dates[0]:
            return 0
        while self.dates[-1] < d:
            self._grow()
        return bisect_left(self.dates, d)

    def next_work(self, i):
        while self.is_hol(i):
            i += 1
        return i

    def end_of(self, s, l):
        """Fim EXCLUSIVO: percorre a partir de s contando l dias não-feriado."""
        i, n = s, 0
        while n < l:
            if not self.is_hol(i):
                n += 1
            i += 1
        return i


def lay(cal, blocos, ancora_idx, leff=None):
    """blocos: objetos com .ag_par, .ag_travada, .ag_s, .ag_l (na ordem da equipe).
    Retorna [(bloco, s, e, conflito)] em índices do calendário. leff(bloco, s0) resolve l nulo
    (atividade fixa) sem mexer no algoritmo."""
    c = ancora_idx
    out = []
    for x in blocos:
        def L(s0, x=x):
            if x.ag_l is None:
                return leff(x, s0) if leff else 1
            return max(0, int(x.ag_l))
        if x.ag_par:
            s = cal.idx_of(x.ag_s) if x.ag_s else ancora_idx
            out.append((x, s, cal.end_of(s, L(s)), False))
        else:
            s0 = cal.next_work(cal.idx_of(x.ag_s) if (x.ag_travada and x.ag_s) else c)
            cf = bool(x.ag_travada) and s0 < c
            e = cal.end_of(s0, L(s0))
            c = max(c, e)
            out.append((x, s0, e, cf))
    return out


def dias_trabalho(cal, x, s, e):
    """Datas (date) em [s,e) que não são feriado e não estão em sk."""
    sk = set(_json_load(x.ag_sk_json, []))
    return [cal.dates[i] for i in range(s, e) if not cal.is_hol(i) and cal.dates[i].isoformat() not in sk]


class Calculo:
    """Resultado do layout de todas as equipes sobre um calendário único."""

    def __init__(self, hoje):
        self.hoje = hoje
        self.feriados = {f.data for f in Feriado.query.filter_by(ativo=True).all()}
        grupos = (AtividadeGrupo.query
                  .filter(AtividadeGrupo.ag_status == "AGENDADA", AtividadeGrupo.ag_equipe_id.isnot(None))
                  .order_by(AtividadeGrupo.ag_equipe_id, AtividadeGrupo.ag_ordem, AtividadeGrupo.id).all())
        self.hoje_util = _primeiro_util(hoje)
        self.ws0_data = _menos_uteis(self.hoje_util, DIAS_ANTES)
        ini = min([self.ws0_data] + [g.ag_ancora for g in grupos if g.ag_ancora]
                  + [g.ag_s for g in grupos if g.ag_s])
        self.cal = Cal(ini, self.feriados)
        self.hoje_idx = self.cal.idx_of(self.hoje_util)
        self.ws0 = self.cal.idx_of(self.ws0_data)
        self.fim_idx = self.hoje_idx + DIAS_DEPOIS
        self.cal.ensure(self.fim_idx)
        self.equipes = {}   # eid -> dict(ancora_idx, res, ocultos, c_ocultos)
        por_eq = {}
        for g in grupos:
            por_eq.setdefault(g.ag_equipe_id, []).append(g)
        for eid, lst in por_eq.items():
            anc = lst[0].ag_ancora or self.hoje_util
            a_idx = self.cal.idx_of(anc)
            res = lay(self.cal, lst, a_idx, self._leff)
            # prefixo oculto: blocos iniciais já terminados antes da janela
            n = 0
            for (_, s, e, _) in res:
                if e <= self.ws0:
                    n += 1
                else:
                    break
            c_after = a_idx
            for (x, s, e, _) in res[:n]:
                if not x.ag_par:
                    c_after = max(c_after, e)
            self.equipes[eid] = dict(ancora_idx=a_idx, res=res, ocultos=n, c_ocultos=c_after)
        # início da janela mostrada
        ws = self.ws0
        for d in self.equipes.values():
            vis = d["res"][d["ocultos"]:]
            if vis:
                ws = min([ws, d["c_ocultos"] if d["ocultos"] else d["ancora_idx"]] + [s for (_, s, _, _) in vis])
        self.ws = max(0, ws)

    def _leff(self, x, s0):
        """Fixa sem l: ocupa até o fim do horizonte da agenda."""
        return max(1, self.fim_idx - s0 + 1)

    def datas_bloco(self, x, s, e):
        return dias_trabalho(self.cal, x, s, e)


# ----------------------------------------------------------------------------
# Config / versão (controle otimista)
# ----------------------------------------------------------------------------

def _cfg():
    c = db.session.get(AgConfig, 1)
    if c is None:
        c = AgConfig(id=1, versao=1)
        db.session.add(c)
        db.session.flush()
    return c


def _versao():
    return _cfg().versao


def _exigir_versao(v):
    """Confere e já incrementa (UPDATE condicional: seguro contra duas gravações simultâneas)."""
    try:
        v = int(v)
    except (TypeError, ValueError):
        raise ErroAgenda("Versão da agenda não informada. Recarregue.", 400)
    cfg = _cfg()
    n = AgConfig.query.filter_by(id=1, versao=v).update({"versao": v + 1}, synchronize_session=False)
    if n != 1:
        raise ErroAgenda("A agenda mudou em outro lugar. Recarregue.", 409)
    db.session.expire(cfg)
    return v + 1


def _bump():
    cfg = _cfg()
    AgConfig.query.filter_by(id=1).update({"versao": AgConfig.versao + 1}, synchronize_session=False)
    db.session.expire(cfg)
    return cfg.versao


def _seed_equipes():
    if AgEquipe.query.count() == 0:
        for i, (nome, leitura, fixa) in enumerate(EQUIPES_INICIAIS, start=1):
            db.session.add(AgEquipe(nome=nome, leitura=leitura, fixa=fixa, ordem=i, ativa=True))
    _cfg()
    db.session.commit()


# ----------------------------------------------------------------------------
# Sincronização das AtividadeDia (seção 5)
# ----------------------------------------------------------------------------

def _tem_registro_leitura(dia_ids):
    dia_ids = [i for i in dia_ids if i]
    if not dia_ids:
        return False
    return bool(RegistroHorimetro.query.filter(RegistroHorimetro.dia_id.in_(dia_ids)).first()
                or RegistroQuilometragem.query.filter(RegistroQuilometragem.dia_id.in_(dia_ids)).first())


def _limpar_dias_futuros(g, hoje):
    """Apaga os dias FUTUROS e PENDENTES do grupo (nunca os demais)."""
    for d in list(g.dias):
        if d.status == "PENDENTE" and d.data >= hoje and not _tem_registro_leitura([d.id]):
            db.session.delete(d)


def sync_equipes(equipe_ids=None, calculo=None):
    """Recalcula posição + cria/atualiza/apaga AtividadeDia futuros PENDENTES das equipes."""
    hoje = _hoje_brasil()
    db.session.flush()
    calc = calculo or Calculo(hoje)
    pub = {p.data for p in AgPublicacao.query.all()}
    equipes = {e.id: e for e in AgEquipe.query.all()}
    for eid, info in calc.equipes.items():
        if equipe_ids is not None and eid not in equipe_ids:
            continue
        eq = equipes.get(eid)
        if eq is None:
            continue
        for (g, s, e, _cf) in info["res"]:
            datas = calc.datas_bloco(g, s, e)
            g.data_inicio = calc.cal.dates[s]
            g.tipo = "FIXA" if eq.fixa else "NORMAL"
            g.duracao_dias_uteis = 1 if eq.fixa else max(1, g.ag_l or 1)   # [10/12] nunca None: coluna NOT NULL em produção
            g.quilometragem_ativa = (eq.leitura == "km")
            g.maquina_horimetro_id = eq.maquina_id if eq.leitura == "horimetro" else None
            g.encerrada = False
            tm = _json_load(g.ag_tm_json, {})
            desejadas = set(datas)
            existentes = {d.data: d for d in g.dias}
            mantidos = set()
            for d in list(g.dias):
                if d.data in desejadas or d.status != "PENDENTE" or d.data < hoje:
                    mantidos.add(d)
                elif _tem_registro_leitura([d.id]):
                    mantidos.add(d)
                else:
                    db.session.delete(d)
            for dt in datas:
                d = existentes.get(dt)
                if d is None:
                    if dt < hoje and dt not in pub:
                        continue
                    d = AtividadeDia(grupo=g, data=dt, ordem=0, meta_percentual=100, status="PENDENTE")
                    db.session.add(d)
                    mantidos.add(d)
                if d.status != "PENDENTE":
                    continue   # NUNCA mexer em dia já preenchido/aprovado/retificado/cancelado
                t = tm.get(dt.isoformat())
                if t:
                    d.hora_inicio, d.hora_fim = t.get("ini"), t.get("fim")
                if not eq.fixa:
                    d.dias_restantes_esperado = sum(1 for x in datas if x > dt)
            for i, d in enumerate(sorted(mantidos, key=lambda z: z.data), start=1):
                if d.ordem != i:
                    d.ordem = i
    db.session.flush()


# ----------------------------------------------------------------------------
# Aplicação do estado enviado pelo front (salvar / publicar)
# ----------------------------------------------------------------------------

def _hora_ok(v):
    v = str(v or "")
    try:
        datetime.strptime(v, "%H:%M")
        return v
    except ValueError:
        raise ErroAgenda("Horário inválido (use HH:MM).")


def _limpar_campos_ag(g):
    g.ag_travada = False
    g.ag_s = None
    g.ag_par = False
    g.ag_conj = None
    g.ag_tm_json = None
    g.ag_sk_json = None
    g.ag_ancora = None
    g.ag_pausada_em = None


def _limpar_remocao(g):
    g.ag_rem_motivo = g.ag_rem_por = g.ag_rem_em = None


def _remover_grupo(g, hoje):
    """Apaga o grupo se nunca foi executado; senão só o tira da agenda (ARQUIVADA)."""
    ids = [d.id for d in g.dias]
    if any(d.status != "PENDENTE" for d in g.dias) or _tem_registro_leitura(ids):
        _limpar_dias_futuros(g, hoje)
        g.ag_status = "ARQUIVADA"
        g.ag_equipe_id = None
        g.ag_ordem = None
    else:
        db.session.delete(g)


def aplicar_estado(est, calc):
    """Grava no banco o estado {equipes, fila, pausadas}. Devolve o mapa tmp-id -> id real.
    NÃO faz commit nem sincroniza (quem chama faz)."""
    if not isinstance(est, dict):
        raise ErroAgenda("Estado da agenda ausente.")
    hoje = _hoje_brasil()
    existentes = {g.id: g for g in AtividadeGrupo.query.filter(AtividadeGrupo.ag_status.in_(STATUS_AG)).all()}
    equipes = {e.id: e for e in AgEquipe.query.all()}
    novos, vistos = {}, set()
    todos_ocultos = set()
    for info in calc.equipes.values():
        todos_ocultos |= {x.id for (x, *_r) in info["res"][:info["ocultos"]]}

    def resolver(raw):
        raw = str(raw)
        if raw.startswith("tmp-"):
            if raw in novos:
                raise ErroAgenda("Atividade repetida no estado.")
            g = AtividadeGrupo(titulo="(sem título)", data_inicio=hoje, tipo="NORMAL",
                               duracao_dias_uteis=1)   # [10/12] o Postgres de produção ainda tem NOT NULL nesta coluna
            _marcar_autor(g, "criado_por")
            db.session.add(g)
            novos[raw] = g
            return g
        try:
            gid = int(raw)
        except ValueError:
            raise ErroAgenda("Identificador de atividade inválido.")
        if gid in vistos:
            raise ErroAgenda("Atividade repetida no estado.")
        g = existentes.get(gid)
        if g is None:
            raise ErroAgenda(f"Atividade {gid} não existe mais na agenda. Recarregue.", 409)
        vistos.add(gid)
        return g

    def titulo(b):
        return (str(b.get("titulo") or "").strip() or "(sem título)")[:200]

    def inteiro(v, minimo=0, padrao=None):
        if v is None or v == "":
            return padrao
        try:
            return max(minimo, int(v))
        except (TypeError, ValueError):
            raise ErroAgenda("Número inválido.")

    equipes_tocadas = set()
    for eq in est.get("equipes") or []:
        try:
            eid = int(eq.get("id"))
        except (TypeError, ValueError):
            raise ErroAgenda("Equipe inválida.")
        eqm = equipes.get(eid)
        if eqm is None:
            raise ErroAgenda("Equipe inexistente. Recarregue.", 409)
        equipes_tocadas.add(eid)
        info = calc.equipes.get(eid)
        oc_blocos = [x for (x, *_r) in info["res"][:info["ocultos"]]] if info else []
        if oc_blocos:   # prefixo oculto preservado: mantém a âncora original da cadeia
            ancora = oc_blocos[0].ag_ancora or calc.hoje_util
            base = max((x.ag_ordem or 0) for x in oc_blocos) + 1
        else:
            ancora = _parse_data(eq["ancora"], "ancora") if eq.get("ancora") else calc.hoje_util
            base = 1
        for i, b in enumerate(eq.get("blocos") or []):
            g = resolver(b.get("id"))
            if g.ag_status != "AGENDADA":
                g.status_cadastro = "COMPLETO"   # veio da fila / pausada / é novo
            g.titulo = titulo(b)
            g.ag_status = "AGENDADA"
            g.ag_equipe_id = eid
            g.ag_ordem = base + i
            g.ag_travada = bool(b.get("lock"))
            g.ag_s = _parse_data(b.get("s"), "s") if g.ag_travada else None
            if g.ag_travada and not g.ag_s:
                raise ErroAgenda("Atividade com data travada precisa da data.")
            g.ag_par = bool(b.get("par"))
            g.ag_critica = bool(b.get("crit"))
            g.ag_conj = (str(b["conj"])[:80] if b.get("conj") else None)
            g.ag_l = inteiro(b.get("l"), 0, None if eqm.fixa else 1)
            tm = {}
            for k, v in (b.get("tm") or {}).items():
                tm[_parse_data(k, "tm").isoformat()] = {"ini": _hora_ok(v.get("ini")), "fim": _hora_ok(v.get("fim"))}
            g.ag_tm_json = json.dumps(tm) if tm else None
            sk = sorted({_parse_data(k, "sk").isoformat() for k in (b.get("sk") or [])})
            g.ag_sk_json = json.dumps(sk) if sk else None
            g.ag_ancora = ancora
            g.ag_pausada_em = None
            _limpar_remocao(g)

    for i, b in enumerate(est.get("fila") or []):
        g = resolver(b.get("id"))
        if g.ag_status == "AGENDADA":
            _limpar_dias_futuros(g, hoje)
        g.titulo = titulo(b)
        g.ag_status = "FILA"
        g.ag_equipe_id = None
        g.ag_ordem = i + 1
        g.ag_l = inteiro(b.get("l"), 1, None)
        g.ag_critica = bool(b.get("crit"))
        _limpar_campos_ag(g)
        g.status_cadastro = "INCOMPLETO"   # fila: sem data, não gera AtividadeDia
        # o pedido de remoção é controlado só pelos endpoints próprios (preserva o que está no banco)

    for i, b in enumerate(est.get("pausadas") or []):
        g = resolver(b.get("id"))
        if g.ag_status == "AGENDADA":
            _limpar_dias_futuros(g, hoje)
        eid = inteiro(b.get("equipe_id"), 1, None)
        if eid is not None and eid not in equipes:
            raise ErroAgenda("Equipe inexistente. Recarregue.", 409)
        g.titulo = titulo(b)
        g.ag_status = "PAUSADA"
        g.ag_equipe_id = eid
        g.ag_ordem = None
        g.ag_l = inteiro(b.get("faltam"), 0, 0)
        g.ag_critica = bool(b.get("crit"))
        _limpar_campos_ag(g)
        g.ag_pausada_em = _parse_data(b["desde"], "desde") if b.get("desde") else hoje
        _limpar_remocao(g)
        g.status_cadastro = "COMPLETO"

    # o que existia e não veio no payload sai da agenda (salvo prefixo oculto e equipes não enviadas)
    for gid, g in existentes.items():
        if gid in vistos or gid in todos_ocultos:
            continue
        if g.ag_status == "AGENDADA" and g.ag_equipe_id not in equipes_tocadas:
            continue
        if g.ag_status == "FILA" and "fila" not in est:
            continue
        if g.ag_status == "PAUSADA" and "pausadas" not in est:
            continue
        _remover_grupo(g, hoje)
    db.session.flush()
    return {k: g.id for k, g in novos.items()}


def _aplicar_e_sincronizar(est):
    calc = Calculo(_hoje_brasil())
    ids = aplicar_estado(est, calc)
    sync_equipes()
    return ids


# ----------------------------------------------------------------------------
# Estado (GET api/estado)
# ----------------------------------------------------------------------------

def _nome_forn(f):
    if not f:
        return None
    return getattr(f, "nome", None) or f.nome_fantasia or f.razao_social


def montar_estado():
    hoje = _hoje_brasil()
    calc = Calculo(hoje)
    cal = calc.cal
    dias = cal.dates[calc.ws:calc.fim_idx + 1]
    ws_data, fim_data = dias[0], dias[-1]
    equipes_json = []
    for eq in AgEquipe.query.filter_by(ativa=True).order_by(AgEquipe.ordem, AgEquipe.id).all():
        info = calc.equipes.get(eq.id)
        blocos, ancora = [], calc.hoje_util
        if info:
            vis = info["res"][info["ocultos"]:]
            ancora = cal.dates[info["c_ocultos"]] if info["ocultos"] else cal.dates[info["ancora_idx"]]
            for (g, s, e, cf) in vis:
                blocos.append({"id": g.id, "titulo": g.titulo, "l": g.ag_l, "lock": bool(g.ag_travada),
                               "s": _iso(g.ag_s) if g.ag_travada else None, "par": bool(g.ag_par),
                               "crit": bool(g.ag_critica), "conj": g.ag_conj,
                               "tm": _json_load(g.ag_tm_json, {}), "sk": _json_load(g.ag_sk_json, [])})
        equipes_json.append({"id": eq.id, "nome": eq.nome, "leitura": eq.leitura or "", "fixa": bool(eq.fixa),
                             "empresa": _nome_forn(eq.fornecedor), "ancora": ancora.isoformat(), "blocos": blocos})
    fila = []
    for g in (AtividadeGrupo.query.filter_by(ag_status="FILA")
              .order_by(AtividadeGrupo.ag_ordem, AtividadeGrupo.id).all()):
        rem = ({"m": g.ag_rem_motivo, "por": g.ag_rem_por, "em": _fmt_dt(g.ag_rem_em)}
               if g.ag_rem_motivo else None)
        fila.append({"id": g.id, "titulo": g.titulo, "l": g.ag_l, "crit": bool(g.ag_critica), "rem": rem})
    pausadas = [{"id": g.id, "titulo": g.titulo, "equipe_id": g.ag_equipe_id, "faltam": g.ag_l or 0,
                 "desde": _iso(g.ag_pausada_em), "crit": bool(g.ag_critica)}
                for g in AtividadeGrupo.query.filter_by(ag_status="PAUSADA").order_by(AtividadeGrupo.id).all()]
    colabs = [{"id": c.id, "nome": _abrev(c.nome), "nome_completo": c.nome}
              for c in Colaborador.query.filter_by(ativo=True).order_by(Colaborador.nome).all()]
    ausencias = [{"id": a.id, "colaborador_id": a.colaborador_id, "tipo": a.motivo,
                  "ini": a.data_inicio.isoformat(), "fim": (a.data_retorno - timedelta(days=1)).isoformat()}
                 for a in AusenciaColaborador.query.filter(AusenciaColaborador.data_retorno > ws_data).all()]
    escala = {}
    for r in AgEscala.query.filter(AgEscala.data >= ws_data).all():
        escala.setdefault(r.data.isoformat(), {}).setdefault(str(r.equipe_id), []).append(r.colaborador_id)
    ultima = {}   # equipe -> (data, [ids]) da última escala publicada
    for r in AgEscala.query.order_by(AgEscala.data).all():
        if r.equipe_id not in ultima or ultima[r.equipe_id][0] != r.data:
            ultima[r.equipe_id] = (r.data, [])
        ultima[r.equipe_id][1].append(r.colaborador_id)
    padrao = {str(k): v[1] for k, v in ultima.items()}
    publicados = {}
    for p in AgPublicacao.query.filter(AgPublicacao.data >= ws_data).all():
        hs = AgHistorico.query.filter_by(data=p.data).order_by(AgHistorico.id.desc()).all()
        publicados[p.data.isoformat()] = {"hist": [{"k": h.tipo, "at": _fmt_dt(h.em), "who": h.por_nome,
                                                    "linhas": _json_load(h.linhas_json, [])} for h in hs]}
    return {
        "versao": _versao(), "hoje": calc.hoje_util.isoformat(), "dias": [d.isoformat() for d in dias],
        "feriados": [{"id": f.id, "data": f.data.isoformat(), "nome": f.nome}
                     for f in Feriado.query.filter(Feriado.ativo == True, Feriado.data >= ws_data,  # noqa: E712
                                                   Feriado.data <= fim_data).order_by(Feriado.data).all()],
        "equipes": equipes_json, "fila": fila, "pausadas": pausadas, "colaboradores": colabs,
        "ausencias": ausencias, "escala": escala, "padrao": padrao, "publicados": publicados,
        "remocoes": _remocoes_json(), "eh_admin": _eh_admin(), "pode_editar": _pode_editar(),
        "links": {"aprovacao": url_for("facilities.aprovacao"), "preencher": url_for("facilities.preencher_escolher"),
                  "rdo": url_for("facilities.rdo")},
    }


def _remocoes_json():
    return [{"st": r.status, "n": r.titulo, "m": r.motivo, "by": r.pedido_por, "at": _fmt_dt(r.pedido_em),
             "at2": _fmt_dt(r.decidido_em), "dec": r.decidido_por}
            for r in AgRemocaoLog.query.order_by(AgRemocaoLog.id.desc()).limit(50).all()]


# ----------------------------------------------------------------------------
# Integração com Preencher / Aprovação (usado por facilities.py)
# ----------------------------------------------------------------------------

def dias_da_escala(colab_ids, data=None):
    """AtividadeDia das equipes em que algum dos colaboradores está na escala PUBLICADA da data."""
    if not colab_ids:
        return []
    q = (AtividadeDia.query
         .join(AtividadeGrupo, AtividadeGrupo.id == AtividadeDia.grupo_id)
         .join(AgEscala, db.and_(AgEscala.data == AtividadeDia.data,
                                 AgEscala.equipe_id == AtividadeGrupo.ag_equipe_id))
         .filter(AgEscala.colaborador_id.in_(list(colab_ids)), AtividadeGrupo.ag_status == "AGENDADA"))
    if data is not None:
        q = q.filter(AtividadeDia.data == data)
    return list({d.id: d for d in q.all()}.values())


def dia_escalado(dia, colab_ids):
    g = dia.grupo
    if not colab_ids or not g.ag_equipe_id or g.ag_status != "AGENDADA":
        return False
    return AgEscala.query.filter(AgEscala.data == dia.data, AgEscala.equipe_id == g.ag_equipe_id,
                                 AgEscala.colaborador_id.in_(list(colab_ids))).first() is not None


def recalcular_apos_aprovacao(dia):
    """Depois de aprovar um dia com dias_restantes diferente do previsto: ag_l = dias já executados
    + dias pulados (sk) + dias_restantes, e re-sincroniza a equipe (cascata nas próximas)."""
    g = dia.grupo
    if not g.ag_equipe_id or g.ag_status != "AGENDADA" or g.eh_fixa or dia.dias_restantes is None:
        return False
    calc = Calculo(_hoje_brasil())
    info = calc.equipes.get(g.ag_equipe_id)
    prev = None
    if info:
        for (x, s, e, _cf) in info["res"]:
            if x.id == g.id:
                prev = sum(1 for d in calc.datas_bloco(x, s, e) if d > dia.data)
    if prev is not None and prev == dia.dias_restantes:
        return False
    executados = sum(1 for d in g.dias
                     if d.data <= dia.data and d.status in ("APROVADA", "AGUARDANDO_APROVACAO") and not d.nao_executada)
    novo_l = executados + len(_json_load(g.ag_sk_json, [])) + dia.dias_restantes
    if novo_l == g.ag_l:
        return False
    g.ag_l = novo_l
    db.session.flush()
    sync_equipes({g.ag_equipe_id})
    _bump()
    db.session.commit()
    return True


# ----------------------------------------------------------------------------
# Rotas
# ----------------------------------------------------------------------------

@agenda_bp.route("", methods=["GET"])
@_ver_programacao_required
def index():
    _seed_equipes()
    return render_template("facilities/agenda.html", pode_editar=_pode_editar(), eh_admin=_eh_admin(),
                           api_base=url_for("agenda.index").rstrip("/"),
                           url_estado=url_for("agenda.api_estado"))


@agenda_bp.route("/api/estado", methods=["GET"])
@_api("ver")
def api_estado():
    _seed_equipes()
    return jsonify(montar_estado())


@agenda_bp.route("/api/salvar", methods=["POST"])
@_api("editar")
def api_salvar():
    body = request.get_json(silent=True) or {}
    nova = _exigir_versao(body.get("versao"))
    ids = _aplicar_e_sincronizar(body)
    db.session.commit()
    return jsonify(ok=True, versao=nova, ids=ids)


@agenda_bp.route("/api/publicar", methods=["POST"])
@_api("editar")
def api_publicar():
    body = request.get_json(silent=True) or {}
    nova = _exigir_versao(body.get("versao"))
    dia = _parse_data(body.get("data"))
    estado = body.get("estado")
    ids = aplicar_estado(estado, Calculo(_hoje_brasil())) if estado is not None else {}

    def real(v):
        v = str(v)
        return ids.get(v) if v.startswith("tmp-") else (int(v) if v.isdigit() else None)

    ja_publicado = AgPublicacao.query.filter_by(data=dia).first()
    AgEscala.query.filter_by(data=dia).delete(synchronize_session=False)
    validos = {e.id for e in AgEquipe.query.all()}
    colab_ok = {c.id for c in Colaborador.query.filter_by(ativo=True).all()}
    n_itens = n_pessoas = 0
    for eqp in body.get("equipes") or []:
        try:
            eid = int(eqp.get("equipe_id"))
        except (TypeError, ValueError):
            raise ErroAgenda("Equipe inválida.")
        if eid not in validos:
            raise ErroAgenda("Equipe inexistente. Recarregue.", 409)
        for cid in sorted({int(c) for c in (eqp.get("pessoas") or []) if str(c).isdigit()}):
            if cid in colab_ok:
                db.session.add(AgEscala(data=dia, equipe_id=eid, colaborador_id=cid))
                n_pessoas += 1
        for it in eqp.get("itens") or []:
            gid = real(it.get("id"))
            g = db.session.get(AtividadeGrupo, gid) if gid else None
            if g is None or g.ag_status != "AGENDADA":
                continue
            tm = _json_load(g.ag_tm_json, {})
            tm[dia.isoformat()] = {"ini": _hora_ok(it.get("ini")), "fim": _hora_ok(it.get("fim"))}
            g.ag_tm_json = json.dumps(tm)
            n_itens += 1
    if ja_publicado:
        ja_publicado.publicado_em, ja_publicado.por_nome = datetime.utcnow(), _nome_atual()
    else:
        db.session.add(AgPublicacao(data=dia, publicado_em=datetime.utcnow(), por_nome=_nome_atual()))
    h = body.get("hist") or {}
    linhas = [str(x)[:500] for x in (h.get("linhas") or [])][:100]
    if not linhas:
        linhas = [f"{n_itens} atividade(s) e {n_pessoas} pessoa(s)."]
    db.session.add(AgHistorico(data=dia, em=datetime.utcnow(), por_nome=_nome_atual(),
                               tipo=str(h.get("k") or ("Republicação" if ja_publicado else "Publicação inicial"))[:60],
                               linhas_json=json.dumps(linhas, ensure_ascii=False)))
    db.session.flush()
    sync_equipes()
    db.session.commit()
    return jsonify(ok=True, versao=nova, ids=ids)


# ---- ausência -------------------------------------------------------------

@agenda_bp.route("/api/ausencia", methods=["POST"])
@_api("editar")
def api_ausencia_nova():
    b = request.get_json(silent=True) or {}
    try:
        cid = int(b.get("colaborador_id"))
    except (TypeError, ValueError):
        raise ErroAgenda("Colaborador inválido.")
    if db.session.get(Colaborador, cid) is None:
        raise ErroAgenda("Colaborador inexistente.")
    ini, fim = _parse_data(b.get("ini"), "ini"), _parse_data(b.get("fim"), "fim")
    if fim < ini:
        raise ErroAgenda("O fim da ausência não pode ser antes do início.")
    uteis = sum(1 for i in range((fim - ini).days + 1) if (ini + timedelta(days=i)).weekday() < 5)
    a = AusenciaColaborador(colaborador_id=cid, motivo=(str(b.get("tipo") or "").strip() or "Ausência")[:200],
                            data_inicio=ini, dias_uteis=uteis or 1, data_retorno=fim + timedelta(days=1))
    _marcar_autor(a, "criado_por")
    db.session.add(a)
    db.session.flush()
    sync_equipes()
    db.session.commit()
    return jsonify(ok=True, id=a.id, versao=_versao())


@agenda_bp.route("/api/ausencia/<int:aid>", methods=["DELETE"])
@_api("editar")
def api_ausencia_remover(aid):
    a = db.session.get(AusenciaColaborador, aid)
    if a is None:
        raise ErroAgenda("Ausência não encontrada.", 404)
    db.session.delete(a)
    db.session.flush()
    sync_equipes()
    db.session.commit()
    return jsonify(ok=True, versao=_versao())


# ---- feriado --------------------------------------------------------------

@agenda_bp.route("/api/feriado", methods=["POST"])
@_api("editar")
def api_feriado_novo():
    b = request.get_json(silent=True) or {}
    d = _parse_data(b.get("data"))
    nome = (str(b.get("nome") or "").strip() or "Feriado")[:160]
    f = Feriado.query.filter_by(data=d).first()
    if f and f.ativo:
        raise ErroAgenda("Já existe um feriado nessa data.", 409)
    if f:
        f.ativo, f.nome = True, nome
    else:
        f = Feriado(data=d, nome=nome, ativo=True)
        db.session.add(f)
    db.session.flush()
    fid = f.id
    sync_equipes()
    nova = _bump()
    db.session.commit()
    return jsonify(ok=True, id=fid, versao=nova)


@agenda_bp.route("/api/feriado/<int:fid>", methods=["DELETE"])
@_api("editar")
def api_feriado_remover(fid):
    f = db.session.get(Feriado, fid)
    if f is None:
        raise ErroAgenda("Feriado não encontrado.", 404)
    db.session.delete(f)
    db.session.flush()
    sync_equipes()
    nova = _bump()
    db.session.commit()
    return jsonify(ok=True, versao=nova)


# ---- fila: remoção com aprovação do Admin ----------------------------------

def _grupo_fila(gid):
    g = db.session.get(AtividadeGrupo, gid)
    if g is None or g.ag_status != "FILA":
        raise ErroAgenda("Atividade não está na fila.", 404)
    return g


@agenda_bp.route("/api/fila/<int:gid>/remocao", methods=["POST"])
@_api("editar")
def api_fila_remocao(gid):
    g = _grupo_fila(gid)
    motivo = str((request.get_json(silent=True) or {}).get("motivo") or "").strip()
    if len(motivo) < 5:
        raise ErroAgenda("Informe o motivo da remoção (mínimo de 5 caracteres).")
    if g.ag_rem_motivo:
        raise ErroAgenda("Já existe um pedido de remoção aguardando o Admin.", 409)
    g.ag_rem_motivo, g.ag_rem_por, g.ag_rem_em = motivo, _nome_atual(), datetime.utcnow()
    db.session.commit()
    return jsonify(ok=True, versao=_versao(),
                   rem={"m": g.ag_rem_motivo, "por": g.ag_rem_por, "em": _fmt_dt(g.ag_rem_em)})


@agenda_bp.route("/api/fila/<int:gid>/remocao/decidir", methods=["POST"])
@_api("admin")
def api_fila_remocao_decidir(gid):
    g = _grupo_fila(gid)
    if not g.ag_rem_motivo:
        raise ErroAgenda("Não há pedido de remoção para esta atividade.")
    aprovar = bool((request.get_json(silent=True) or {}).get("aprovar"))
    db.session.add(AgRemocaoLog(grupo_id=g.id, titulo=g.titulo, motivo=g.ag_rem_motivo, pedido_por=g.ag_rem_por,
                                pedido_em=g.ag_rem_em, decidido_por=_nome_atual(), decidido_em=datetime.utcnow(),
                                status="Remoção aprovada" if aprovar else "Remoção recusada"))
    if aprovar:
        db.session.delete(g)   # fila nunca tem AtividadeDia; fica só o log
    else:
        _limpar_remocao(g)
    db.session.flush()
    nova = _bump() if aprovar else _versao()
    db.session.commit()
    return jsonify(ok=True, versao=nova, remocoes=_remocoes_json())


# ---- cadastro de equipes (HTML, só Admin/Master) ---------------------------

def _admin_pagina(f):
    @wraps(f)
    def w(*a, **k):
        from .almox import _colab_sessao
        if not current_user.is_authenticated and not _colab_sessao():
            return redirect(url_for("auth.login"))
        if not _eh_admin():
            abort(403)
        return f(*a, **k)
    return w


@agenda_bp.route("/equipes", methods=["GET", "POST"])
@_admin_pagina
def equipes():
    _seed_equipes()
    if request.method == "POST":
        acao = request.form.get("acao")
        nome = (request.form.get("nome") or "").strip()
        leitura = request.form.get("leitura") or ""
        if leitura not in ("", "horimetro", "km"):
            leitura = ""

        def _int(nome_campo):
            v = request.form.get(nome_campo) or ""
            return int(v) if v.isdigit() else None

        if acao in ("criar", "editar"):
            if not nome:
                flash("Informe o nome da equipe.", "danger")
                return redirect(url_for("agenda.equipes"))
            if acao == "criar":
                mx = db.session.query(db.func.max(AgEquipe.ordem)).scalar() or 0
                eq = AgEquipe(ordem=mx + 1, ativa=True)
                db.session.add(eq)
            else:
                eq = db.session.get(AgEquipe, _int("id") or 0)
                if eq is None:
                    abort(404)
                if request.form.get("ordem", "").lstrip("-").isdigit():
                    eq.ordem = int(request.form["ordem"])
            eq.nome, eq.leitura = nome[:120], leitura
            eq.fixa = request.form.get("fixa") == "1"
            eq.fornecedor_id, eq.maquina_id = _int("fornecedor_id"), _int("maquina_id")
            db.session.flush()
            sync_equipes({eq.id})
            _bump()
            db.session.commit()
            flash("Equipe salva.", "success")
        elif acao == "ativar":
            eq = db.session.get(AgEquipe, _int("id") or 0) or abort(404)
            ativar = request.form.get("ativa") == "1"
            if not ativar and AtividadeGrupo.query.filter(AtividadeGrupo.ag_equipe_id == eq.id,
                                                          AtividadeGrupo.ag_status.in_(("AGENDADA", "PAUSADA"))).first():
                flash("Essa equipe ainda tem atividades na agenda. Mova ou remova antes de desativar.", "danger")
            else:
                eq.ativa = ativar
                _bump()
                db.session.commit()
                flash("Equipe ativada." if ativar else "Equipe desativada.", "success")
        return redirect(url_for("agenda.equipes"))
    return render_template("facilities/agenda_equipes.html",
                           equipes=AgEquipe.query.order_by(AgEquipe.ordem, AgEquipe.id).all(),
                           fornecedores=Fornecedor.query.filter_by(ativo=True).order_by(Fornecedor.nome).all(),
                           maquinas=MaquinarioPesadoTerceiro.query.filter_by(ativo=True)
                           .order_by(MaquinarioPesadoTerceiro.nome).all())
