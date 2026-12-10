"""SIGA / Facilities — motor genérico de checklist e inspeção.

[M2] O checklist roda sobre itens de MATERIAL (ProdutoAlmox) já existentes no sistema,
de forma genérica por tipo (sem diferenciar unidade física). Não há vínculo fixo entre
um item de material e um modelo de checklist: na hora de executar, a pessoa escolhe
livremente QUAL material está inspecionando e QUAL modelo de checklist usar. O próprio
modelo comporta um "cabeçalho" de dados livres (marca, nº de série, etc.), guardado em
ExecucaoChecklist.cabecalho_json, sem travar nada no cadastro do material.

Só o Admin/Master (ou quem tiver a tarefa fac_gerir_modelos) cria e edita MODELOS de
checklist. A regra de bloqueio (Impeditivo / Atenção / Temporário com promoção automática
por prazo) está descrita em detalhe nos comentários de app/models.py, junto aos modelos.
"""
import json
from datetime import date, datetime, timedelta
from functools import wraps

from flask import Blueprint, render_template, redirect, url_for, request, flash, abort, current_app
from flask_login import login_required, current_user

from .extensions import db
from .storage import salvar_imagem
from .models import (ModeloChecklist, ItemChecklist, ProdutoAlmox, ExecucaoChecklist,
                     ItemFalhaAberta, Planta, Colaborador, Fornecedor, Predio, Feriado,
                     AtividadeGrupo, AtividadeColaborador, AtividadeDia, RegistroPreenchimento,
                     EncarregadoEmpresa, RelatorioDiarioObra, RDOMaoDeObra, RDOEquipamento,
                     EquipamentoTerceiro, MaquinarioPesadoTerceiro, RegistroHorimetro,
                     RegistroQuilometragem, RDOEmpresa,
                     HistoricoRetificacao, AusenciaColaborador,
                     UNIDADES_DURACAO_DIAS_UTEIS, OPCOES_RECORRENCIA)

facilities_bp = Blueprint("facilities", __name__, url_prefix="/facilities")


def _promover_falhas_vencidas():
    try:
        vencidas = (ItemFalhaAberta.query
                   .filter(ItemFalhaAberta.status == "ATENCAO",
                          ItemFalhaAberta.prazo_final.isnot(None),
                          ItemFalhaAberta.prazo_final < date.today())
                   .all())
        for f in vencidas:
            f.status = "IMPEDITIVO"
            f.promovido_em = datetime.utcnow()
        if vencidas:
            db.session.commit()
    except Exception:
        db.session.rollback()


def _logado_required(f):
    """[fix] Para as telas de PREENCHER: não exige nenhuma tarefa de perfil — qualquer
    Colaborador (mesmo "Colaborador Diverso" sem tarefas de Facilities atribuídas) que esteja
    de fato participando de uma atividade pode preencher a própria %. A rota em si já filtra
    pelo colaborador certo; aqui só barra quem não está logado de jeito nenhum."""
    @wraps(f)
    def w(*a, **k):
        from .almox import _colab_sessao
        if current_user.is_authenticated or _colab_sessao():
            return f(*a, **k)
        return redirect(url_for("auth.login"))
    return w


def _tem_acesso_facilities(prop_generica):
    """[fix] Checa a permissão tanto para quem está logado NORMALMENTE (current_user — que
    pode ser Usuario OU Colaborador, já que Colaborador também é UserMixin e pode logar pelo
    site, não só via QR de campo) quanto para quem está numa sessão de campo via QR
    (_colab_sessao()). Antes só a segunda era checada, deixando qualquer Encarregado/
    Colaborador logado pelo site normal sempre barrado, mesmo com a tarefa certa.
    Admin e Master sempre têm acesso a tudo em Facilities."""
    from .almox import _colab_sessao
    if current_user.is_authenticated:
        if getattr(current_user, "is_admin", False) or getattr(current_user, "is_master", False):
            return True
        if getattr(current_user, prop_generica, False):
            return True
    colab = _colab_sessao()
    if colab and getattr(colab, prop_generica, False):
        return True
    return False


def _gerir_required(f):
    @wraps(f)
    def w(*a, **k):
        from .almox import _colab_sessao
        if _tem_acesso_facilities("pode_facilities_gerir"):
            return f(*a, **k)
        if not current_user.is_authenticated and not _colab_sessao():
            return redirect(url_for("auth.login"))
        abort(403)
    return w


def _ver_required(f):
    @wraps(f)
    def w(*a, **k):
        from .almox import _colab_sessao
        if _tem_acesso_facilities("pode_facilities"):
            return f(*a, **k)
        if not current_user.is_authenticated and not _colab_sessao():
            return redirect(url_for("auth.login"))
        abort(403)
    return w


def _ver_programacao_required(f):
    """[fix] A tela de PROGRAMAÇÃO GERAL (calendário/lista de TODAS as atividades) é uma
    visão de GESTÃO — não é o mesmo que "preencher a minha atividade". Um Colaborador comum
    não deveria enxergar a agenda inteira da empresa, só a própria (via /preencher). Só
    Admin/Master/Encarregado de Campo ou quem tiver a tarefa fac_ver_programacao acessam aqui."""
    @wraps(f)
    def w(*a, **k):
        from .almox import _colab_sessao
        if _tem_acesso_facilities("pode_ver_programacao"):
            return f(*a, **k)
        if not current_user.is_authenticated and not _colab_sessao():
            return redirect(url_for("auth.login"))
        abort(403)
    return w


def _rdo_required(f):
    """RDO é um documento de gestão (mão de obra, clima, % média do dia) — um Colaborador
    Diverso comum não deve ter acesso, só Admin/Master/Encarregado ou quem tiver fac_rdo."""
    @wraps(f)
    def w(*a, **k):
        from .almox import _colab_sessao
        if _tem_acesso_facilities("pode_rdo"):
            return f(*a, **k)
        if not current_user.is_authenticated and not _colab_sessao():
            return redirect(url_for("auth.login"))
        abort(403)
    return w


def _inspecionar_required(f):
    @wraps(f)
    def w(*a, **k):
        from .almox import _colab_sessao
        if _tem_acesso_facilities("pode_facilities_inspecionar"):
            return f(*a, **k)
        if not current_user.is_authenticated and not _colab_sessao():
            return redirect(url_for("auth.login"))
        abort(403)
    return w


def _quem_executou():
    from .almox import _colab_sessao
    if current_user.is_authenticated:
        return current_user.id, None
    colab = _colab_sessao()
    return None, (colab.id if colab else None)


def _plantas_ctx():
    from .almox import _plantas_para_cadastro, _plantas_permitidas_ids
    return _plantas_para_cadastro(), _plantas_permitidas_ids()


def _materiais_disp(ids_permitidas):
    q = ProdutoAlmox.query.filter_by(ativo=True)
    if ids_permitidas:
        q = q.filter(db.or_(ProdutoAlmox.planta_id.in_(ids_permitidas), ProdutoAlmox.planta_id.is_(None)))
    return q.order_by(ProdutoAlmox.nome).all()


@facilities_bp.route("/modelos")
@_gerir_required
def modelos():
    itens = ModeloChecklist.query.order_by(ModeloChecklist.nome).all()
    return render_template("facilities/modelos.html", itens=itens)


@facilities_bp.route("/modelos/novo", methods=["GET", "POST"])
@_gerir_required
def modelo_novo():
    if request.method == "GET":
        return render_template("facilities/modelo_form.html", modelo=None)
    nome = (request.form.get("nome") or "").strip()
    if not nome:
        flash("Informe o nome do modelo.", "danger")
        return redirect(url_for("facilities.modelo_novo"))
    modelo = ModeloChecklist(nome=nome, descricao=(request.form.get("descricao") or "").strip())
    _marcar_autor(modelo, "criado_por")
    db.session.add(modelo)
    db.session.commit()
    _salvar_itens_do_form(modelo, request.form)
    flash("Modelo de checklist criado.", "success")
    return redirect(url_for("facilities.modelos"))


@facilities_bp.route("/modelos/<int:mid>/editar", methods=["GET", "POST"])
@_gerir_required
def modelo_editar(mid):
    modelo = db.session.get(ModeloChecklist, mid) or abort(404)
    if request.method == "GET":
        return render_template("facilities/modelo_form.html", modelo=modelo)
    modelo.nome = (request.form.get("nome") or modelo.nome).strip()
    modelo.descricao = (request.form.get("descricao") or "").strip()
    _salvar_itens_do_form(modelo, request.form, substituir=True)
    db.session.commit()
    flash("Modelo atualizado.", "success")
    return redirect(url_for("facilities.modelos"))


def _salvar_itens_do_form(modelo, form, substituir=False):
    if substituir:
        ItemChecklist.query.filter_by(modelo_id=modelo.id).delete()
    textos = request.form.getlist("item_texto")
    tipos = request.form.getlist("item_tipo")
    prazos = request.form.getlist("item_prazo")
    for i, texto in enumerate(textos):
        texto = (texto or "").strip()
        if not texto:
            continue
        tipo = tipos[i] if i < len(tipos) else "ATENCAO"
        if tipo not in ("IMPEDITIVO", "ATENCAO", "TEMPORARIO"):
            tipo = "ATENCAO"
        prazo = None
        if tipo == "TEMPORARIO":
            try:
                prazo = int(prazos[i]) if i < len(prazos) and prazos[i] else None
            except (ValueError, IndexError):
                prazo = None
            if not prazo or prazo < 1:
                prazo = 7
        db.session.add(ItemChecklist(modelo_id=modelo.id, texto=texto, tipo=tipo,
                                     prazo_dias=prazo, ordem=i))
    db.session.commit()


@facilities_bp.route("/inspecionar", methods=["GET", "POST"])
@_inspecionar_required
def inspecionar():
    _promover_falhas_vencidas()
    plantas_disp, ids_permitidas = _plantas_ctx()

    if request.method == "GET":
        produto_id = request.args.get("produto_id")
        modelo_id = request.args.get("modelo_id")
        if not produto_id or not modelo_id:
            materiais = _materiais_disp(ids_permitidas)
            modelos_disp = ModeloChecklist.query.filter_by(ativo=True).order_by(ModeloChecklist.nome).all()
            return render_template("facilities/inspecionar_escolher.html",
                                   materiais=materiais, modelos_disp=modelos_disp)
        produto = db.session.get(ProdutoAlmox, int(produto_id)) or abort(404)
        modelo = db.session.get(ModeloChecklist, int(modelo_id)) or abort(404)
        falhas_abertas = {f.item_checklist_id: f for f in
                          ItemFalhaAberta.query.filter_by(produto_id=produto.id)
                          .filter(ItemFalhaAberta.status.in_(["ATENCAO", "IMPEDITIVO"])).all()}
        return render_template("facilities/inspecionar.html", produto=produto, modelo=modelo,
                               falhas_abertas=falhas_abertas, hoje=date.today())

    produto_id = int(request.form.get("produto_id"))
    modelo_id = int(request.form.get("modelo_id"))
    produto = db.session.get(ProdutoAlmox, produto_id) or abort(404)
    modelo = db.session.get(ModeloChecklist, modelo_id) or abort(404)

    falhas_abertas = {f.item_checklist_id: f for f in
                      ItemFalhaAberta.query.filter_by(produto_id=produto.id)
                      .filter(ItemFalhaAberta.status.in_(["ATENCAO", "IMPEDITIVO"])).all()}

    usuario_id, colaborador_id = _quem_executou()
    tem_impeditivo_bloqueando = False
    respostas = {}
    for item in modelo.itens:
        resp = request.form.get(f"resposta_{item.id}")
        respostas[item.id] = resp
        falha_existente = falhas_abertas.get(item.id)

        if resp == "falha":
            if item.tipo == "IMPEDITIVO":
                tem_impeditivo_bloqueando = True
            elif item.tipo == "TEMPORARIO":
                if not falha_existente:
                    prazo_final = date.today() + timedelta(days=item.prazo_dias or 7)
                    db.session.add(ItemFalhaAberta(produto_id=produto.id, item_checklist_id=item.id,
                                                   prazo_final=prazo_final, status="ATENCAO"))
                elif falha_existente.status == "IMPEDITIVO":
                    tem_impeditivo_bloqueando = True
        else:
            if falha_existente and falha_existente.status in ("ATENCAO", "IMPEDITIVO"):
                falha_existente.status = "RESOLVIDO"
                falha_existente.resolvido_em = datetime.utcnow()

    if tem_impeditivo_bloqueando:
        db.session.rollback()
        flash("Checklist NÃO gerado: há item(ns) impeditivo(s) reprovado(s). Resolva antes de continuar.", "danger")
        return redirect(url_for("facilities.inspecionar", produto_id=produto_id, modelo_id=modelo_id))

    cabecalho = {k[len("cab_"):]: v for k, v in request.form.items() if k.startswith("cab_") and v}
    resultado = "OK"
    if any(v == "falha" for v in respostas.values()):
        resultado = "ATENCAO"
    fotos, fotos_fallback_local = _salvar_fotos("fotos", maximo=4)
    if fotos_fallback_local:
        flash("⚠️ Atenção: as fotos foram salvas num armazenamento temporário (Cloudinary indisponível no momento) — "
              "podem se perder no próximo deploy. Avise o administrador.", "warning")
    execucao = ExecucaoChecklist(produto_id=produto.id, modelo_id=modelo.id,
                                 planta_id=produto.planta_id,
                                 executado_por_usuario_id=usuario_id,
                                 executado_por_colaborador_id=colaborador_id,
                                 resultado_geral=resultado,
                                 respostas_json=json.dumps(respostas),
                                 cabecalho_json=json.dumps(cabecalho) if cabecalho else None,
                                 fotos_json=json.dumps(fotos) if fotos else None,
                                 observacoes=(request.form.get("observacoes") or "").strip())
    db.session.add(execucao)
    db.session.commit()
    flash("Checklist registrado.", "success")
    return redirect(url_for("facilities.inspecionar"))


def _agora_brasil():
    """[fix 23/09] O servidor (Render) roda em UTC, não no horário de Brasília — usar
    datetime.now()/date.today() direto faz o sistema achar que é um dia (ou uma hora)
    diferente do que realmente é no Brasil, causando bugs como o Resumo Diário achando
    que ainda não são 14h quando já são (ou o contrário). Este helper centraliza a
    conversão pro fuso correto (America/Sao_Paulo, UTC-3, sem horário de verão desde
    2019) usando zoneinfo (nativo do Python 3.9+, sem dependência nova)."""
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("America/Sao_Paulo"))


def _hoje_brasil():
    """[fix 23/09] date.today() no fuso do Brasil, não no fuso do servidor (UTC)."""
    return _agora_brasil().date()


def _dia_util(d):
    """True se d (date) não é sábado, domingo, nem feriado cadastrado ativo."""
    if d.weekday() >= 5:
        return False
    return Feriado.query.filter_by(data=d, ativo=True).first() is None


def _gerar_dias_uteis(data_inicio, quantidade):
    """[v3] Gera `quantidade` datas úteis a partir de data_inicio (inclusive), pulando
    sábado/domingo/feriados. Retorna lista de date, em ordem."""
    datas = []
    d = data_inicio
    while len(datas) < quantidade:
        if _dia_util(d):
            datas.append(d)
        d = d + timedelta(days=1)
    return datas


def _garantir_dias_fixa_ate(data_alvo):
    """[23/09] Atividade FIXA não tem duração — os dias são gerados SOB DEMANDA. Chamado
    sempre que uma tela (Programação, Preencher) é aberta numa data: para cada atividade
    FIXA ativa (não encerrada) cujo último AtividadeDia gerado é anterior a data_alvo, gera
    os dias úteis que faltam até lá (preenchendo a lacuna de uma vez, mesmo pulando várias
    semanas — cobre o caso de "pular pra daqui 90 dias e a atividade já aparecer")."""
    grupos_fixa_ativos = AtividadeGrupo.query.filter_by(tipo="FIXA", encerrada=False).all()
    for grupo in grupos_fixa_ativos:
        if grupo.ag_equipe_id:
            continue  # [10/12 agenda] atividade da Agenda: os dias são sincronizados por app/agenda.py
        ultimo_dia = max(grupo.dias, key=lambda d: d.data) if grupo.dias else None
        proxima_data = (ultimo_dia.data + timedelta(days=1)) if ultimo_dia else grupo.data_inicio
        ultima_ordem = ultimo_dia.ordem if ultimo_dia else 0
        novas_datas = []
        d = proxima_data
        while d <= data_alvo:
            if _dia_util(d):
                novas_datas.append(d)
            d += timedelta(days=1)
        for i, nova_data in enumerate(novas_datas, start=1):
            db.session.add(AtividadeDia(grupo_id=grupo.id, data=nova_data, ordem=ultima_ordem + i,
                                        meta_percentual=100, status="PENDENTE"))
        if novas_datas:
            db.session.commit()


def _calcular_media_ponderada_dia(dias_do_dia):
    """[19/09] Média ponderada de progresso do dia, usando "dias restantes" em vez da % antiga.
    Para cada atividade NORMAL com dias_restantes já informado: progresso_estimado =
    1 - (dias_restantes / duracao_total_da_atividade) — ex.: atividade de 4 dias com 1 dia
    restante = 1 - 1/4 = 75%. Pondera pela duração de cada atividade (uma atividade maior
    "pesa" mais no cálculo do dia). Atividades FIXA (sem progresso) e NORMAL sem
    dias_restantes ainda informado ficam DE FORA do cálculo (não têm progresso pra contar)."""
    soma_pond = 0.0
    soma_pesos = 0.0
    for d in dias_do_dia:
        if d.grupo.eh_fixa or d.dias_restantes is None:
            continue
        duracao = d.grupo.duracao_dias_uteis or 1
        progresso = max(0.0, min(1.0, 1 - (d.dias_restantes / duracao)))
        soma_pond += progresso * duracao
        soma_pesos += duracao
    if not soma_pesos:
        return None
    return round((soma_pond / soma_pesos) * 100, 1)


def _checar_conflito_colaborador(colaborador_id, data_inicio, datas_novas, ignorar_grupo_id=None):
    """[v3] Verifica se o colaborador já tem AtividadeDia em qualquer uma das datas da
    atividade nova (overlap por range). Retorna lista de (grupo, dias_conflitantes)."""
    ids_dia = {d for d in datas_novas}
    q = (AtividadeDia.query
         .join(AtividadeColaborador, AtividadeColaborador.grupo_id == AtividadeDia.grupo_id)
         .filter(AtividadeColaborador.colaborador_id == colaborador_id,
                 AtividadeDia.data.in_(ids_dia)))
    if ignorar_grupo_id:
        q = q.filter(AtividadeDia.grupo_id != ignorar_grupo_id)
    dias = q.all()
    if not dias:
        return None
    grupo = dias[0].grupo
    return {"grupo": grupo, "dias": [d.data for d in dias]}


def _remover_particulas_sobrenome(nome_completo):
    """[v3] Formata "Nome Sobrenome" para o resumo diário: pega o primeiro nome + o
    restante, ignorando que partículas soltas (de/da/do/dos/das) NÃO contam como o
    "corte" do sobrenome — ex.: "João da Costa Filho" -> "João da Costa" (3 palavras,
    a partícula "da" fica junto do sobrenome seguinte, não corta ali)."""
    partes = (nome_completo or "").strip().split()
    if len(partes) <= 2:
        return nome_completo
    particulas = {"de", "da", "do", "das", "dos"}
    saida = [partes[0]]
    i = 1
    while i < len(partes) and len(saida) < 3:
        saida.append(partes[i])
        if partes[i].lower() not in particulas:
            break
        i += 1
    return " ".join(saida)


def _colaboradores_disp_por_empresa(fornecedor_id):
    q = Colaborador.query.filter_by(ativo=True)
    if fornecedor_id:
        forn = db.session.get(Fornecedor, int(fornecedor_id))
        if forn:
            q = q.filter(db.func.upper(Colaborador.empresa) == (forn.nome or "").upper())
    return q.order_by(Colaborador.nome).all()


def _salvar_fotos(campo_form, maximo=4):
    """[v3] Salva até `maximo` fotos enviadas no campo `campo_form` do request (usa o mesmo
    salvar_imagem() já usado pelo resto do sistema — Cloudinary se CLOUDINARY_URL estiver
    configurado, senão cai no disco local do Render, que é volátil). Devolve uma lista de
    URLs (para gravar como JSON em fotos_json / fotos_antes_json).
    [fix 22/09] Antes, se o Cloudinary falhasse silenciosamente (credencial errada, fora do
    ar, etc.), a foto caía pro disco local sem NINGUÉM perceber — o colaborador via "salvo
    com sucesso" e só descobria dias depois, no RDO, que a foto tinha sumido (disco do
    Render não é persistente). Agora, se qualquer foto cair no fallback local, isso fica
    registrado para o chamador poder avisar a pessoa NA HORA."""
    arquivos = request.files.getlist(campo_form)[:maximo]
    urls = []
    caiu_no_fallback_local = False
    for arq in arquivos:
        if not arq or not arq.filename:
            continue
        url = salvar_imagem(arq)
        if url:
            urls.append(url)
            if url.startswith("/uploads/"):
                caiu_no_fallback_local = True
    return urls, caiu_no_fallback_local


def _marcar_autor(obj, prefixo_campo):
    """[fix CRÍTICO 23/09] Helper GENÉRICO pro mesmo padrão de bug que já apareceu em vários
    lugares (AtividadeDia.aprovado_por, AtividadeGrupo.criado_por, RelatorioDiarioObra.
    criado_por, ModeloChecklist.criado_por): sempre que o "autor" de uma ação é gravado numa
    FK ÚNICA pra usuarios.id, isso quebra com ForeignKeyViolation quando quem faz a ação é
    um Colaborador (Encarregado logado normalmente pelo site, não via QR) — o ID dele existe
    na tabela de COLABORADORES, não na de usuários.
    Define obj.<prefixo>_usuario_id OU obj.<prefixo>_colaborador_id (nunca os dois), a partir
    de quem está de fato logado agora (current_user ou sessão de QR). Uso:
        _marcar_autor(grupo, "criado_por")   -> grupo.criado_por_usuario_id / _colaborador_id
        _marcar_autor(rdo, "criado_por")     -> rdo.criado_por_usuario_id / _colaborador_id
    """
    from .almox import _colab_sessao
    campo_usuario = f"{prefixo_campo}_usuario_id"
    campo_colaborador = f"{prefixo_campo}_colaborador_id"
    if current_user.is_authenticated and isinstance(current_user, Colaborador):
        setattr(obj, campo_colaborador, current_user.id)
        setattr(obj, campo_usuario, None)
    elif current_user.is_authenticated:
        setattr(obj, campo_usuario, current_user.id)
        setattr(obj, campo_colaborador, None)
    else:
        colab = _colab_sessao()
        if colab:
            setattr(obj, campo_colaborador, colab.id)
            setattr(obj, campo_usuario, None)


def _marcar_aprovado_por(dia):
    """[fix crítico 22/09] Marca dia.aprovado_por_usuario_id OU aprovado_por_colaborador_id
    (nunca os dois) — current_user pode ser um Usuario (Admin/staff) OU um Colaborador
    (Encarregado logado normalmente pelo site). Usar current_user.id direto numa FK única
    pra usuarios.id quebrava (violação de integridade) sempre que quem aprovava era um
    Colaborador, já que o ID dele não existe na tabela de usuários."""
    _marcar_autor(dia, "aprovado_por")


def _quem_preencheu():
    """[fix crítico] Retorna (colaborador_id, usuario_id) — só um dos dois preenchido.
    ANTES: assumia que current_user.is_authenticated só podia ser um Usuario (admin/staff),
    então um Colaborador logado NORMALMENTE (login do site, sem QR) caía sempre no ramo
    errado — colab_id ficava None mesmo ele sendo um Colaborador de verdade. Isso quebrava
    o filtro de "minhas atividades" (nunca encontrava nada, mesmo participando) e a
    validação de segurança (eh_participante nunca era True), causando Forbidden e a tela
    aparentando mostrar TODAS as atividades (o filtro com colab_id=None não filtrava nada
    corretamente em alguns pontos)."""
    from .almox import _colab_sessao
    if current_user.is_authenticated and isinstance(current_user, Colaborador):
        return current_user.id, None
    if current_user.is_authenticated:
        return None, current_user.id
    colab = _colab_sessao()
    return (colab.id if colab else None), None


def _colaboradores_ids_visiveis_preencher(colab_id):
    """[item 9] Um Encarregado de Campo é "como se fosse parte da equipe" em TODA atividade das
    empresas que ele supervisiona — não só nas que ele mesmo foi adicionado como participante.
    Retorna a lista de colaborador_id cujas atividades devem aparecer em Preencher: o próprio
    colab_id, mais todos os colaboradores ATIVOS das empresas que ele é Encarregado (se houver)."""
    if not colab_id:
        return []
    colab = db.session.get(Colaborador, colab_id)
    if not colab:
        return [colab_id]
    ids = {colab_id}
    empresas = {e.nome_fantasia or e.razao_social for e in colab.empresas_encarregado}
    if empresas:
        outros = Colaborador.query.filter(Colaborador.empresa.in_(empresas), Colaborador.ativo == True).all()
        ids.update(c.id for c in outros)
    return list(ids)


# ============================================================================
# CADASTRO GERAL TERCEIRO (22/09) — Equipamentos Terceiro + Maquinário Pesado Terceiro
# ============================================================================

@facilities_bp.route("/cadastro-terceiro/equipamentos", methods=["GET", "POST"])
@_gerir_required
def equipamentos_terceiro():
    plantas_disp, ids_permitidas = _plantas_ctx()
    fornecedores_disp = Fornecedor.query.filter_by(ativo=True).order_by(Fornecedor.nome_fantasia).all()
    if request.method == "POST":
        nome = (request.form.get("nome") or "").strip()
        planta_id = request.form.get("planta_id") or None
        fornecedor_id = request.form.get("fornecedor_id") or None
        if not nome:
            flash("Informe o nome do equipamento.", "danger")
        else:
            db.session.add(EquipamentoTerceiro(nome=nome, planta_id=int(planta_id) if planta_id else None,
                                               fornecedor_id=int(fornecedor_id) if fornecedor_id else None))
            db.session.commit()
            flash("Equipamento terceiro cadastrado.", "success")
        return redirect(url_for("facilities.equipamentos_terceiro"))
    itens = EquipamentoTerceiro.query.filter_by(ativo=True).order_by(EquipamentoTerceiro.nome).all()
    return render_template("facilities/equipamentos_terceiro.html", itens=itens, plantas_disp=plantas_disp,
                           fornecedores_disp=fornecedores_disp)


@facilities_bp.route("/cadastro-terceiro/maquinario-pesado", methods=["GET", "POST"])
@_gerir_required
def maquinario_pesado_terceiro():
    plantas_disp, ids_permitidas = _plantas_ctx()
    fornecedores_disp = Fornecedor.query.filter_by(ativo=True).order_by(Fornecedor.nome_fantasia).all()
    if request.method == "POST":
        nome = (request.form.get("nome") or "").strip()
        planta_id = request.form.get("planta_id") or None
        fornecedor_id = request.form.get("fornecedor_padrao_id") or None
        if not nome:
            flash("Informe o nome da máquina.", "danger")
        else:
            db.session.add(MaquinarioPesadoTerceiro(nome=nome, planta_id=int(planta_id) if planta_id else None,
                                                     fornecedor_padrao_id=int(fornecedor_id) if fornecedor_id else None))
            db.session.commit()
            flash("Máquina cadastrada.", "success")
        return redirect(url_for("facilities.maquinario_pesado_terceiro"))
    itens = MaquinarioPesadoTerceiro.query.filter_by(ativo=True).order_by(MaquinarioPesadoTerceiro.nome).all()
    return render_template("facilities/maquinario_pesado_terceiro.html", itens=itens, plantas_disp=plantas_disp,
                           fornecedores_disp=fornecedores_disp)


# ============================================================================
# PRÉDIO (cadastro novo — Cadastro > Plantas, Armazéns e Localizadores)
# ============================================================================

@facilities_bp.route("/predios", methods=["GET", "POST"])
@_gerir_required
def predios():
    plantas_disp, ids_permitidas = _plantas_ctx()
    if request.method == "POST":
        nome = (request.form.get("nome") or "").strip()
        planta_id = request.form.get("planta_id") or None
        if not nome:
            flash("Informe o nome do prédio.", "danger")
        else:
            db.session.add(Predio(nome=nome, planta_id=int(planta_id) if planta_id else None))
            db.session.commit()
            flash("Edificação cadastrada.", "success")
        return redirect(url_for("facilities.predios"))
    itens = Predio.query.filter_by(ativo=True).order_by(Predio.nome).all()
    return render_template("facilities/predios.html", itens=itens, plantas_disp=plantas_disp)


# ============================================================================
# PROGRAMAÇÃO DE ATIVIDADES v3
# ============================================================================

@facilities_bp.route("/programacao", methods=["GET"])
@_ver_programacao_required
def programacao():
    _promover_falhas_vencidas()
    plantas_disp, ids_permitidas = _plantas_ctx()

    # [fix] datas selecionadas: agora aceita MULTIPLAS (?datas=2026-09-17&datas=2026-09-18),
    # acumulando ao clicar em vez de substituir a selecao anterior.
    # [03/12 #61] a filtragem por dia agora é CLIENT-SIDE (sem recarregar): a rota renderiza a
    # janela inteira (14 dias) e o JS filtra por data-dia. `datas`/`data` na URL (links antigos)
    # só definem a seleção INICIAL; sem eles, vêm TODOS os dias da janela selecionados.
    datas_sel_str = request.args.getlist("datas") or ([request.args.get("data")] if request.args.get("data") else [])
    datas_sel = []
    for s in datas_sel_str:
        try:
            datas_sel.append(datetime.strptime(s, "%Y-%m-%d").date())
        except ValueError:
            continue

    # [fix] navegação de semana INDEPENDENTE da data selecionada — offset explícito (?semana=N),
    # não mais calculado a partir do dia clicado (senão clicar num dia "pulava" a janela do calendário).
    try:
        offset_semanas = int(request.args.get("semana") or 0)
    except ValueError:
        offset_semanas = 0
    hoje = date.today()
    inicio_janela = hoje - timedelta(days=hoje.weekday()) + timedelta(weeks=offset_semanas)
    fim_janela = inicio_janela + timedelta(days=13)

    # [23/09] garante que atividades FIXA ativas já tenham dias gerados até a data mais
    # distante que esta tela pode mostrar (fim da janela do calendário, ou a data selecionada
    # mais distante, o que for maior) — cobre o caso de "pular pra daqui 90 dias".
    if not datas_sel:
        datas_sel = [inicio_janela + timedelta(days=i) for i in range(14)]
    _garantir_dias_fixa_ate(max(fim_janela, max(datas_sel)))

    # [03/12 #61] carrega a janela inteira (mais qualquer data de ?datas= fora dela)
    ini_q, fim_q = min(inicio_janela, min(datas_sel)), max(fim_janela, max(datas_sel))
    q = AtividadeDia.query.filter(AtividadeDia.data >= ini_q, AtividadeDia.data <= fim_q)
    if ids_permitidas:
        q = q.join(AtividadeGrupo).filter(db.or_(AtividadeGrupo.planta_id.in_(ids_permitidas),
                                                  AtividadeGrupo.planta_id.is_(None)))
    dias = q.order_by(AtividadeDia.data, AtividadeDia.ordem).all()

    n_incompletas = AtividadeGrupo.query.filter_by(status_cadastro="INCOMPLETO").count()

    # contagem + TÍTULOS de atividades por dia, pra tooltip customizado (14 dias a partir da
    # janela) — [fix] excluindo CANCELADAS, que não deveriam aparecer nem contar no resumo.
    contagem = {}
    for i in range(14):
        d = inicio_janela + timedelta(days=i)
        qc = AtividadeDia.query.filter(AtividadeDia.data == d, AtividadeDia.status != "CANCELADA")
        if ids_permitidas:
            qc = qc.join(AtividadeGrupo).filter(db.or_(AtividadeGrupo.planta_id.in_(ids_permitidas),
                                                        AtividadeGrupo.planta_id.is_(None)))
        titulos = [x.grupo.titulo for x in qc.all()]
        contagem[d.isoformat()] = titulos

    # [23/09 segunda leva] <select> de semanas — complementa os botões Avançar/Voltar,
    # permitindo pular direto pra uma semana específica sem clicar várias vezes. Janela de
    # -12 a +12 semanas a partir de hoje (suficiente pra navegação normal do dia a dia).
    semana_atual_inicio = hoje - timedelta(days=hoje.weekday())
    opcoes_semanas = []
    for off in range(-12, 13):
        ini = semana_atual_inicio + timedelta(weeks=off)
        fim = ini + timedelta(days=13)
        opcoes_semanas.append({"offset": off, "label": f"{ini.strftime('%d/%m')} a {fim.strftime('%d/%m/%Y')}"})

    empresas_disp = Fornecedor.query.filter_by(ativo=True).order_by(Fornecedor.nome).all()

    return render_template("facilities/programacao.html", dias=dias,
                           datas_sel=[d.isoformat() for d in datas_sel],
                           offset_semanas=offset_semanas, inicio_janela=inicio_janela,
                           fim_janela=fim_janela, opcoes_semanas=opcoes_semanas,
                           n_incompletas=n_incompletas, contagem_json=json.dumps(contagem),
                           empresas_disp=empresas_disp, hoje=date.today())


@facilities_bp.route("/programacao/nova", methods=["GET", "POST"])
@_ver_required
def programacao_nova():
    # [fix] mesmo padrão de bug corrigido em outras rotas: a checagem só olhava a sessão de
    # QR (_colab_sessao), nunca current_user quando é um Colaborador logado normalmente pelo
    # site — por isso o Encarregado (ou qualquer Colaborador) sempre caía em Forbidden aqui.
    # Além disso, ser Encarregado de Campo já libera criar atividade (é papel de gestão).
    pode_criar = _tem_acesso_facilities("pode_criar_atividade") or _tem_acesso_facilities("eh_encarregado_campo")
    if not pode_criar:
        abort(403)
    plantas_disp, ids_permitidas = _plantas_ctx()

    if request.method == "GET":
        materiais = ProdutoAlmox.query.filter_by(ativo=True).order_by(ProdutoAlmox.nome).all()
        predios_disp = Predio.query.filter_by(ativo=True).order_by(Predio.nome).all()
        empresas_disp = Fornecedor.query.filter_by(ativo=True).order_by(Fornecedor.nome).all()
        maquinas_disp = MaquinarioPesadoTerceiro.query.filter_by(ativo=True).order_by(MaquinarioPesadoTerceiro.nome).all()
        return render_template("facilities/programacao_nova.html", plantas_disp=plantas_disp,
                               materiais=materiais, predios_disp=predios_disp, empresas_disp=empresas_disp,
                               maquinas_disp=maquinas_disp, opcoes_recorrencia=OPCOES_RECORRENCIA)

    titulo = (request.form.get("titulo") or "").strip()
    tipo_atividade = request.form.get("tipo_atividade") or "NORMAL"
    if tipo_atividade not in ("NORMAL", "FIXA"):
        tipo_atividade = "NORMAL"
    tem_horimetro = request.form.get("tem_horimetro") == "1"
    maquina_horimetro_id = request.form.get("maquina_horimetro_id") or None
    if not tem_horimetro:
        maquina_horimetro_id = None
    quilometragem_ativa = request.form.get("quilometragem_ativa") == "1"  # [25/09 terceira leva]
    # [03/12 #57] Horímetro e Quilometragem são mutuamente exclusivos — o front já impede,
    # mas valida também no back (rejeita com flash em vez de priorizar um dos dois).
    if tem_horimetro and quilometragem_ativa:
        flash("Horímetro e Quilometragem de viagens são mutuamente exclusivos — marque apenas um dos dois.", "danger")
        return redirect(url_for("facilities.programacao_nova"))
    data_inicio_str = request.form.get("data_inicio")
    unidade = request.form.get("unidade_duracao") or "dias"
    if not titulo or not data_inicio_str:
        flash("Informe ao menos título e data de início (pode completar o restante depois).", "warning")
    try:
        data_inicio = datetime.strptime(data_inicio_str, "%Y-%m-%d").date() if data_inicio_str else date.today()
    except ValueError:
        data_inicio = date.today()

    duracao = UNIDADES_DURACAO_DIAS_UTEIS.get(unidade)
    if duracao is None:  # "dias" manual
        try:
            duracao = max(1, int(request.form.get("duracao_dias_uteis") or 1))
        except ValueError:
            duracao = 1

    recorrencia = request.form.get("recorrencia_dias") or None
    recorrencia = int(recorrencia) if recorrencia and recorrencia.isdigit() else None
    if recorrencia is not None and recorrencia < duracao:
        recorrencia = None  # trava de segurança: nunca aceita recorrência menor que a duração

    planta_id = request.form.get("planta_id") or None
    if planta_id:
        ids_ok = {p.id for p in plantas_disp}
        if int(planta_id) not in ids_ok:
            planta_id = None
    predio_id = request.form.get("predio_id") or None
    produto_id = request.form.get("produto_id") or None

    faltando_campo = not (titulo and data_inicio_str and planta_id and predio_id)
    fotos_antes, fotos_antes_fallback_local = _salvar_fotos("fotos_antes", maximo=4)
    if fotos_antes_fallback_local:
        flash("⚠️ Atenção: as fotos foram salvas num armazenamento temporário (Cloudinary indisponível no momento) — "
              "podem se perder no próximo deploy. Avise o administrador.", "warning")

    grupo = AtividadeGrupo(titulo=titulo or "(sem título)", descricao=(request.form.get("descricao") or "").strip(),
                           tipo=tipo_atividade, data_inicio=data_inicio, unidade_duracao=unidade, duracao_dias_uteis=duracao,
                           recorrencia_dias=recorrencia, planta_id=int(planta_id) if planta_id else None,
                           predio_id=int(predio_id) if predio_id else None,
                           produto_id=int(produto_id) if produto_id else None,
                           fotos_antes_json=json.dumps(fotos_antes) if fotos_antes else None,
                           status_cadastro="INCOMPLETO" if faltando_campo else "COMPLETO",
                           maquina_horimetro_id=int(maquina_horimetro_id) if maquina_horimetro_id else None,
                           quilometragem_ativa=quilometragem_ativa)
    _marcar_autor(grupo, "criado_por")
    db.session.add(grupo)
    db.session.commit()

    # colaboradores: o PRIMEIRO da lista = responsável
    colaboradores_ids = request.form.getlist("colaborador_id")
    conflitos = []
    # [23/09] Para FIXA (contínua, sem duração), a checagem de conflito e a geração inicial
    # usam uma janela curta (14 dias úteis) em vez da "duração" — o resto é gerado sob demanda
    # depois, por _garantir_dias_fixa_ate().
    duracao_para_conflito = 14 if tipo_atividade == "FIXA" else duracao
    for i, cid in enumerate(colaboradores_ids):
        if not cid:
            continue
        cid = int(cid)
        datas_novas = _gerar_dias_uteis(data_inicio, duracao_para_conflito)
        conflito = _checar_conflito_colaborador(cid, data_inicio, datas_novas, ignorar_grupo_id=grupo.id)
        if conflito:
            conflitos.append({"colaborador_id": cid, "grupo_titulo": conflito["grupo"].titulo,
                              "grupo_id": conflito["grupo"].id, "dias": [d.isoformat() for d in conflito["dias"]]})
        db.session.add(AtividadeColaborador(grupo_id=grupo.id, colaborador_id=cid, eh_responsavel=(i == 0)))
    db.session.commit()

    if tipo_atividade == "FIXA":
        # [23/09] Atividade FIXA: sem "duração" — gera uma janela inicial de 14 dias úteis
        # (o resto continua sendo gerado sob demanda enquanto ela não for encerrada).
        datas = _gerar_dias_uteis(data_inicio, 14)
        for i, d in enumerate(datas, start=1):
            db.session.add(AtividadeDia(grupo_id=grupo.id, data=d, ordem=i, meta_percentual=100, status="PENDENTE"))
        db.session.commit()
        if conflitos:
            flash(f"Atividade fixa criada, mas {len(conflitos)} colaborador(es) já têm outra atividade nesse período — "
                  f"revise na tela de detalhes.", "warning")
        else:
            flash("Atividade fixa programada — roda todo dia até ser encerrada.", "success")
        return redirect(url_for("facilities.programacao"))

    # gera as linhas (AtividadeDia) — meta_percentual mantido só por compatibilidade histórica
    # (não usado na lógica nova de "dias restantes" pra atividade NORMAL)
    datas = _gerar_dias_uteis(data_inicio, duracao)
    for i, d in enumerate(datas, start=1):
        meta = round(i / duracao * 100)
        # [19/09] esperado no dia i = quantos dias uteis faltam apos aquele dia, segundo o
        # PLANO ORIGINAL (duracao - i) — usado só pra comparar contra o 1o report real.
        esperado_inicial = duracao - i
        db.session.add(AtividadeDia(grupo_id=grupo.id, data=d, ordem=i, meta_percentual=meta,
                                    dias_restantes_esperado=esperado_inicial, status="PENDENTE"))
    db.session.commit()

    if conflitos:
        flash(f"Atividade criada, mas {len(conflitos)} colaborador(es) já têm outra atividade nesse período — "
              f"revise na tela de detalhes.", "warning")
    else:
        flash("Atividade programada e dividida em {} dia(s).".format(duracao), "success")
    return redirect(url_for("facilities.programacao"))


@facilities_bp.route("/atividade/<int:grupo_id>", methods=["GET", "POST"])
@_ver_required
def atividade_detalhe(grupo_id):
    """Tela de detalhe de uma AtividadeGrupo — Admin/Master/Encarregado de Campo veem tudo e
    podem editar QUALQUER campo (não só quando incompleta) e gerenciar colaboradores. Um
    Colaborador comum participante só vê os próprios dias e o botão de preencher a %."""
    from .almox import _colab_sessao
    grupo = db.session.get(AtividadeGrupo, grupo_id) or abort(404)
    colab = _colab_sessao()
    eh_gestor = (
        (current_user.is_authenticated and (getattr(current_user, "is_admin", False)
            or getattr(current_user, "is_master", False)
            or getattr(current_user, "eh_encarregado_campo", False)))
        or getattr(colab, "eh_encarregado_campo", False)
    )
    colab_atual_id = colab.id if colab else (current_user.id if (current_user.is_authenticated and isinstance(current_user, Colaborador)) else None)
    eh_participante = colab_atual_id and any(ac.colaborador_id == colab_atual_id for ac in grupo.colaboradores)
    if not eh_gestor and not eh_participante:
        abort(403)

    if request.method == "POST":
        if not eh_gestor:
            abort(403)
        acao = request.form.get("acao", "salvar")

        if acao == "reprogramar_geral":
            # [item 3] Reprogramação GERAL (diferente do botão por linha, que reprograma só
            # aquele dia): pergunta o escopo (tudo / a partir de hoje) e recalcula as datas dos
            # dias afetados a partir da nova data, em dias úteis — mesma lógica de
            # reprogramar_dia(escopo="todas_restantes"), mas disparada do topo da tela.
            motivo = (request.form.get("motivo_reprogramar_geral") or "").strip()
            nova_data_str = request.form.get("nova_data_geral")
            escopo_reprog = request.form.get("escopo_reprogramar", "tudo")
            if not motivo or not nova_data_str:
                flash("Informe a nova data e o motivo da reprogramação.", "danger")
                return redirect(url_for("facilities.atividade_detalhe", grupo_id=grupo.id))
            nova_data_ini = datetime.strptime(nova_data_str, "%Y-%m-%d").date()
            hoje = date.today()
            dias_afetados = sorted([d for d in grupo.dias if d.status != "APROVADA"
                                    and (escopo_reprog == "tudo" or d.data >= hoje)],
                                   key=lambda d: d.ordem)
            if not dias_afetados:
                flash("Não há dias para reprogramar (todos já aprovados ou fora do escopo).", "warning")
                return redirect(url_for("facilities.atividade_detalhe", grupo_id=grupo.id))
            novas_datas = _gerar_dias_uteis(nova_data_ini, len(dias_afetados))
            avisos = []
            for ac in grupo.colaboradores:
                conflito = _checar_conflito_colaborador(ac.colaborador_id, novas_datas[0], novas_datas,
                                                        ignorar_grupo_id=grupo.id)
                if conflito:
                    avisos.append(f"{ac.colaborador.nome} já tem outra atividade ('{conflito['grupo'].titulo}') "
                                  f"em {', '.join(d.strftime('%d/%m') for d in conflito['dias'])}")
            for d, nova_d in zip(dias_afetados, novas_datas):
                d.reprogramado_de = d.data
                d.data = nova_d
                d.motivo_reprogramacao = motivo
            db.session.commit()
            msg = f"{len(dias_afetados)} dia(s) reprogramado(s) a partir de {nova_data_ini.strftime('%d/%m/%Y')}."
            if avisos:
                msg += " ⚠️ Conflito de agenda: " + "; ".join(avisos)
            flash(msg, "warning" if avisos else "success")
            return redirect(url_for("facilities.atividade_detalhe", grupo_id=grupo.id))

        if acao == "encerrar_fixa":
            # [23/09] Só relevante pra atividade FIXA (contínua, sem fim definido): marca
            # encerrada=True, o que para a geração automática de novos dias
            # (_garantir_dias_fixa_ate ignora grupos com encerrada=True). Os dias já
            # existentes continuam no histórico normalmente.
            if not grupo.eh_fixa:
                flash("Só atividades fixas podem ser encerradas por aqui.", "danger")
                return redirect(url_for("facilities.atividade_detalhe", grupo_id=grupo.id))
            grupo.encerrada = True
            grupo.encerrada_em = datetime.utcnow()
            db.session.commit()
            flash("Atividade fixa encerrada — não serão gerados novos dias.", "success")
            return redirect(url_for("facilities.programacao"))

        if acao == "cancelar":
            motivo = (request.form.get("motivo_cancelamento") or "").strip()
            escopo = request.form.get("escopo_cancelamento", "tudo")
            if not motivo:
                flash("Informe o motivo do cancelamento.", "danger")
                return redirect(url_for("facilities.atividade_detalhe", grupo_id=grupo.id))
            hoje = date.today()
            for d in grupo.dias:
                if d.status == "APROVADA":
                    continue
                # [item novo] escopo "tudo" cancela todos os dias não aprovados; "a_partir_hoje"
                # preserva os dias já passados/de hoje que não sejam cancelados (deixa o
                # histórico de dias anteriores intocado, só interrompe o que ainda vem pela frente)
                if escopo == "a_partir_hoje" and d.data < hoje:
                    continue
                d.status = "CANCELADA"
            grupo.motivo_cancelamento = motivo
            db.session.commit()
            flash("Atividade cancelada.", "success")
            return redirect(url_for("facilities.programacao"))

        if acao == "cancelar_dia":
            dia_id = request.form.get("dia_id")
            motivo = (request.form.get("motivo_dia") or "").strip()
            if not dia_id or not motivo:
                flash("Informe o motivo do cancelamento deste dia.", "danger")
                return redirect(url_for("facilities.atividade_detalhe", grupo_id=grupo.id))
            d = db.session.get(AtividadeDia, int(dia_id))
            if d and d.grupo_id == grupo.id and d.status != "APROVADA":
                d.status = "CANCELADA"
                d.motivo_reprogramacao = f"[cancelado] {motivo}"
                db.session.commit()
                flash(f"Dia {d.ordem} cancelado.", "success")
            return redirect(url_for("facilities.atividade_detalhe", grupo_id=grupo.id))

        if acao == "duplicar":
            # [item novo] Duplica a atividade INTEIRA (novo AtividadeGrupo com os mesmos
            # colaboradores/planta/prédio) a partir de uma nova data de início, OU duplica
            # SÓ UM DIA/recorrência específica (vira uma atividade avulsa de 1 dia).
            escopo_dup = request.form.get("escopo_duplicar", "atividade_inteira")
            nova_data_str = request.form.get("nova_data_duplicar")
            if not nova_data_str:
                flash("Informe a data de início da cópia.", "danger")
                return redirect(url_for("facilities.atividade_detalhe", grupo_id=grupo.id))
            nova_data_ini = datetime.strptime(nova_data_str, "%Y-%m-%d").date()

            if escopo_dup == "somente_dia":
                dia_ref_id = request.form.get("dia_ref_id")
                duracao_nova = 1
            else:
                duracao_nova = grupo.duracao_dias_uteis

            novo_grupo = AtividadeGrupo(
                titulo=grupo.titulo + " (cópia)", descricao=grupo.descricao,
                data_inicio=nova_data_ini, unidade_duracao="dias", duracao_dias_uteis=duracao_nova,
                recorrencia_dias=grupo.recorrencia_dias, planta_id=grupo.planta_id,
                predio_id=grupo.predio_id, produto_id=grupo.produto_id, status_cadastro="COMPLETO")
            _marcar_autor(novo_grupo, "criado_por")
            db.session.add(novo_grupo)
            db.session.commit()
            for ac in grupo.colaboradores:
                db.session.add(AtividadeColaborador(grupo_id=novo_grupo.id, colaborador_id=ac.colaborador_id,
                                                    eh_responsavel=ac.eh_responsavel))
            datas_novas = _gerar_dias_uteis(nova_data_ini, duracao_nova)
            for i, d in enumerate(datas_novas, start=1):
                meta = round(i / duracao_nova * 100)
                db.session.add(AtividadeDia(grupo_id=novo_grupo.id, data=d, ordem=i, meta_percentual=meta, status="PENDENTE"))
            db.session.commit()
            flash("Atividade duplicada com sucesso.", "success")
            return redirect(url_for("facilities.atividade_detalhe", grupo_id=novo_grupo.id))

        if acao == "adicionar_colaborador":
            colaborador_id = request.form.get("novo_colaborador_id")
            if colaborador_id:
                ja_existe = any(ac.colaborador_id == int(colaborador_id) for ac in grupo.colaboradores)
                if not ja_existe:
                    db.session.add(AtividadeColaborador(grupo_id=grupo.id, colaborador_id=int(colaborador_id),
                                                        eh_responsavel=not grupo.colaboradores))
                    db.session.commit()
                    flash("Colaborador adicionado.", "success")
            return redirect(url_for("facilities.atividade_detalhe", grupo_id=grupo.id))

        if acao == "remover_colaborador":
            ac_id = request.form.get("ac_id")
            if ac_id:
                AtividadeColaborador.query.filter_by(id=int(ac_id), grupo_id=grupo.id).delete()
                db.session.commit()
                flash("Colaborador removido.", "success")
            return redirect(url_for("facilities.atividade_detalhe", grupo_id=grupo.id))

        # acao == "salvar" (completar/editar os campos principais) — [fix] agora disponível
        # SEMPRE para o gestor, não só quando o cadastro está incompleto.
        plantas_disp, ids_permitidas = _plantas_ctx()
        planta_id = request.form.get("planta_id") or None
        if planta_id:
            ids_ok = {p.id for p in plantas_disp}
            if int(planta_id) not in ids_ok:
                planta_id = None
        grupo.titulo = (request.form.get("titulo") or grupo.titulo).strip()
        grupo.descricao = (request.form.get("descricao") or grupo.descricao or "").strip()
        grupo.planta_id = int(planta_id) if planta_id else None
        predio_id = request.form.get("predio_id") or None
        grupo.predio_id = int(predio_id) if predio_id else None
        # completo só se os campos essenciais estiverem todos preenchidos agora
        grupo.status_cadastro = "COMPLETO" if (grupo.titulo and grupo.planta_id and grupo.predio_id) else "INCOMPLETO"
        db.session.commit()
        flash("Atividade atualizada." + ("" if grupo.status_cadastro == "COMPLETO" else " Ainda falta completar algum campo."), "success")
        return redirect(url_for("facilities.atividade_detalhe", grupo_id=grupo.id))

    dias = sorted(grupo.dias, key=lambda d: d.ordem)
    plantas_disp = predios_disp = colaboradores_disp = None
    if eh_gestor:
        plantas_disp, _ids = _plantas_ctx()
        predios_disp = Predio.query.filter_by(ativo=True).order_by(Predio.nome).all()
        ja_na_atividade = {ac.colaborador_id for ac in grupo.colaboradores}
        colaboradores_disp = (Colaborador.query.filter_by(ativo=True)
                              .filter(~Colaborador.id.in_(ja_na_atividade) if ja_na_atividade else True)
                              .order_by(Colaborador.nome).all())
    return render_template("facilities/atividade_detalhe.html", grupo=grupo, dias=dias,
                           eh_gestor=eh_gestor, colab_atual=colab, hoje=date.today(),
                           plantas_disp=plantas_disp, predios_disp=predios_disp,
                           colaboradores_disp=colaboradores_disp)


@facilities_bp.route("/programacao/conflito/<int:grupo_antigo_id>/resolver", methods=["POST"])
@_ver_required
def resolver_conflito(grupo_antigo_id):
    """Aplica a decisão do usuário sobre um conflito de agenda: manter nas duas (nada a
    fazer), retirar da anterior, ou reprogramar a anterior para outra data (com motivo)."""
    acao = request.form.get("acao")
    colaborador_id = int(request.form.get("colaborador_id"))
    if acao == "retirar_anterior":
        AtividadeColaborador.query.filter_by(grupo_id=grupo_antigo_id, colaborador_id=colaborador_id).delete()
        db.session.commit()
        flash("Colaborador removido da atividade anterior.", "success")
    elif acao == "reprogramar_anterior":
        nova_data = request.form.get("nova_data")
        motivo = (request.form.get("motivo") or "").strip()
        if not nova_data or not motivo:
            flash("Informe a nova data e o motivo da reprogramação.", "danger")
            return redirect(url_for("facilities.programacao"))
        grupo = db.session.get(AtividadeGrupo, grupo_antigo_id) or abort(404)
        nova_data_d = datetime.strptime(nova_data, "%Y-%m-%d").date()
        novas_datas = _gerar_dias_uteis(nova_data_d, grupo.duracao_dias_uteis)
        for dia, nova_d in zip(grupo.dias, novas_datas):
            dia.reprogramado_de = dia.data
            dia.motivo_reprogramacao = motivo
            dia.data = nova_d
        grupo.data_inicio = nova_data_d
        db.session.commit()
        flash("Atividade reprogramada.", "success")
    else:
        flash("Mantido nas duas atividades.", "success")
    return redirect(url_for("facilities.programacao"))


@facilities_bp.route("/programacao/colaboradores-por-empresa/<int:fornecedor_id>")
@_ver_required
def colaboradores_por_empresa(fornecedor_id):
    from flask import jsonify
    itens = _colaboradores_disp_por_empresa(fornecedor_id)
    return jsonify(colaboradores=[{"id": c.id, "nome": c.nome} for c in itens])


@facilities_bp.route("/programacao/ausencia", methods=["POST"])
@_ver_required
def ausencia_nova():
    """[23/09 segunda leva] Cadastro de Ausência/Férias — faltava a TELA de criação (o modelo
    AusenciaColaborador já existia e já era usado só pra EXIBIR ausentes no Resumo Diário).
    Campos obrigatórios (pedido do Antonio): Empresa (só usada pra filtrar o colaborador no
    form — não gravada aqui, já que AusenciaColaborador não tem esse campo), Colaborador,
    Dia de saída, Dia de retorno. dias_uteis calculado a partir do intervalo (não pedido
    explicitamente, mas o campo é NOT NULL no modelo)."""
    colaborador_id = request.form.get("colaborador_id")
    data_saida_str = request.form.get("data_saida")
    data_retorno_str = request.form.get("data_retorno")
    motivo = (request.form.get("motivo") or "").strip() or "Férias/Ausência"
    if not colaborador_id or not data_saida_str or not data_retorno_str:
        flash("Empresa, Colaborador, Dia de saída e Dia de retorno são obrigatórios.", "danger")
        return redirect(request.referrer or url_for("facilities.programacao"))
    try:
        data_saida = datetime.strptime(data_saida_str, "%Y-%m-%d").date()
        data_retorno = datetime.strptime(data_retorno_str, "%Y-%m-%d").date()
    except ValueError:
        flash("Data inválida.", "danger")
        return redirect(request.referrer or url_for("facilities.programacao"))
    if data_retorno <= data_saida:
        flash("O dia de retorno deve ser depois do dia de saída.", "danger")
        return redirect(request.referrer or url_for("facilities.programacao"))
    dias_uteis = sum(1 for i in range((data_retorno - data_saida).days) if _dia_util(data_saida + timedelta(days=i)))
    aus = AusenciaColaborador(colaborador_id=int(colaborador_id), motivo=motivo,
                              data_inicio=data_saida, dias_uteis=dias_uteis or 1,
                              data_retorno=data_retorno)
    _marcar_autor(aus, "criado_por")
    db.session.add(aus)
    db.session.commit()
    flash("Ausência/férias registrada.", "success")
    return redirect(request.referrer or url_for("facilities.programacao"))


# ============================================================================
# PREENCHIMENTO (colaborador) — fluxo obrigatório: escolher HOJE ou OUTRO DIA primeiro
# ============================================================================

@facilities_bp.route("/preencher")
@_logado_required
def preencher_escolher():
    """Tela 1: escolhe HOJE ou um dos dias em que o colaborador (ou, se ele for Encarregado
    de Campo, algum colaborador da equipe da empresa dele) tem atividade."""
    from .almox import _colab_sessao
    _garantir_dias_fixa_ate(date.today())  # [23/09] garante atividades FIXA até hoje
    colab_id, usuario_id = _quem_preencheu()
    ids_visiveis = _colaboradores_ids_visiveis_preencher(colab_id)
    q = AtividadeDia.query.join(AtividadeColaborador, AtividadeColaborador.grupo_id == AtividadeDia.grupo_id)
    if ids_visiveis:
        q = q.filter(AtividadeColaborador.colaborador_id.in_(ids_visiveis))
    datas_ok = {d.data for d in q.all() if d.data <= date.today()}
    # [10/12 agenda] também os dias das equipes em que o colaborador está na escala publicada
    from .agenda import dias_da_escala
    datas_ok |= {d.data for d in dias_da_escala(ids_visiveis) if d.data <= date.today()}
    dias_disponiveis = sorted(datas_ok, reverse=True)
    return render_template("facilities/preencher_escolher.html", dias_disponiveis=dias_disponiveis, hoje=date.today())


@facilities_bp.route("/preencher/<data_str>", methods=["GET", "POST"])
@_logado_required
def preencher_dia(data_str):
    """Tela 2: mostra (e processa) só as atividades do colaborador NAQUELE dia."""
    try:
        data_d = datetime.strptime(data_str, "%Y-%m-%d").date()
    except ValueError:
        abort(404)
    _garantir_dias_fixa_ate(data_d)  # [23/09] garante que atividades FIXA já tenham dia gerado pra essa data
    colab_id, usuario_id = _quem_preencheu()
    ids_visiveis = _colaboradores_ids_visiveis_preencher(colab_id)

    q = AtividadeDia.query.join(AtividadeColaborador, AtividadeColaborador.grupo_id == AtividadeDia.grupo_id)
    q = q.filter(AtividadeDia.data == data_d, AtividadeDia.status != "CANCELADA")
    if ids_visiveis:
        q = q.filter(AtividadeColaborador.colaborador_id.in_(ids_visiveis))
    minhas_atividades = q.all()
    # [10/12 agenda] soma as atividades da(s) equipe(s) em que o colaborador está na escala publicada
    # deste dia (sem tirar nada do comportamento por AtividadeColaborador).
    from .agenda import dias_da_escala
    _ja = {a.id for a in minhas_atividades}
    minhas_atividades += [a for a in dias_da_escala(ids_visiveis, data_d) if a.id not in _ja and a.status != "CANCELADA"]
    # [19/09] dias_restantes do dia anterior (e o esperado calculado na criação, pro 1o dia) —
    # usado no template pra mostrar ao colaborador a referência antes de digitar.
    dias_restantes_anterior_por_dia = {}
    for at in minhas_atividades:
        if at.grupo.eh_fixa:
            continue
        anterior = (AtividadeDia.query.filter(AtividadeDia.grupo_id == at.grupo_id,
                    AtividadeDia.ordem < at.ordem).order_by(AtividadeDia.ordem.desc()).first())
        if anterior and anterior.dias_restantes is not None:
            dias_restantes_anterior_por_dia[at.id] = max(0, anterior.dias_restantes - 1)
        else:
            dias_restantes_anterior_por_dia[at.id] = at.dias_restantes_esperado

    # [22/09] pra atividades com horímetro, verifica se já existe registro de INICIO/FIM do
    # dia — usado no template pra saber qual dos dois formulários mostrar (ou os dois, se
    # nenhum foi feito ainda; ou nenhum, se já fez os dois).
    registros_horimetro_por_dia = {}
    for at in minhas_atividades:
        if not at.grupo.tem_horimetro:
            continue
        existentes = RegistroHorimetro.query.filter_by(dia_id=at.id).all()
        registros_horimetro_por_dia[at.id] = {r.tipo: r for r in existentes}

    # [25/09 terceira leva] mesma ideia, pra atividades com "Quilometragem de viagens" ativa.
    registros_quilometragem_por_dia = {}
    for at in minhas_atividades:
        if not at.grupo.tem_quilometragem:
            continue
        existentes = RegistroQuilometragem.query.filter_by(dia_id=at.id).all()
        registros_quilometragem_por_dia[at.id] = {r.tipo: r for r in existentes}

    if request.method == "POST":
        dia_id = int(request.form.get("dia_id"))
        dia = db.session.get(AtividadeDia, dia_id) or abort(404)
        # [fix CRÍTICO] antes o POST processava qualquer dia_id enviado, sem checar se o dia
        # pertence a uma atividade do colaborador logado — a tela só ESCONDIA os outros dias,
        # mas a rota aceitava preencher qualquer um. Agora valida de verdade: só quem participa
        # da atividade (ou é Encarregado da empresa dela, ou Admin/Master) pode preencher.
        eh_participante = colab_id and any(ac.colaborador_id in ids_visiveis for ac in dia.grupo.colaboradores)
        from .agenda import dia_escalado  # [10/12 agenda] escalado na equipe do dia também pode preencher
        eh_participante = eh_participante or (colab_id and dia_escalado(dia, ids_visiveis))
        eh_gestor = current_user.is_authenticated and (getattr(current_user, "is_admin", False)
                    or getattr(current_user, "is_master", False))
        if not eh_participante and not eh_gestor:
            abort(403)

        descricao = (request.form.get("descricao") or "").strip()
        fotos, fotos_fallback_local = _salvar_fotos("fotos", maximo=4)
        aviso_fallback = ("⚠️ Atenção: foto(s) salvas num armazenamento temporário (Cloudinary indisponível "
                          "no momento) — podem se perder no próximo deploy. Avise o administrador.")

        # [03/12 #60] FOTO OBRIGATÓRIA no preenchimento (colaborador e encarregado/gestor, que
        # passam por esta mesma rota). Vale foto nova OU já anexada no dia (edição). A foto do
        # painel de horímetro/quilometragem é outro campo e NÃO conta como foto da atividade.
        if not fotos and not (json.loads(dia.fotos_json) if dia.fotos_json else []):
            flash("Anexe ao menos 1 foto da atividade — obrigatório para salvar o preenchimento.", "danger")
            return redirect(url_for("facilities.preencher_dia", data_str=data_str))

        if dia.grupo.eh_fixa:
            # [19/09] Atividade FIXA: sem nenhuma métrica de progresso — só fotos + descrição,
            # que agora é OBRIGATÓRIA (confirmado por Antonio).
            if not descricao:
                flash("Descreva o que foi feito no dia — obrigatório para atividades fixas.", "danger")
                return redirect(url_for("facilities.preencher_dia", data_str=data_str))
            dia.descricao_execucao = descricao
            if fotos:
                dia.fotos_json = json.dumps(fotos)
            dia.status = "AGUARDANDO_APROVACAO"
            db.session.add(RegistroPreenchimento(dia_id=dia.id, colaborador_id=colab_id, usuario_id=usuario_id, percentual=0))
            db.session.commit()
            if fotos_fallback_local:
                flash(aviso_fallback, "warning")
            flash("Preenchido — aguardando aprovação do Encarregado de Campo.", "success")
            return redirect(url_for("facilities.preencher_dia", data_str=data_str, compartilhar=dia.id))

        # [19/09] Atividade NORMAL: "dias restantes" no lugar da % antiga.
        if not descricao:
            flash("Descreva o que foi feito no dia.", "danger")
            return redirect(url_for("facilities.preencher_dia", data_str=data_str))
        dias_restantes_str = request.form.get("dias_restantes")
        if dias_restantes_str is None or dias_restantes_str == "":
            flash("Informe quantos dias ainda faltam para concluir.", "danger")
            return redirect(url_for("facilities.preencher_dia", data_str=data_str))
        try:
            dias_restantes_novo = max(0, int(dias_restantes_str))
        except ValueError:
            flash("Valor de dias restantes inválido.", "danger")
            return redirect(url_for("facilities.preencher_dia", data_str=data_str))

        dia_anterior = (AtividadeDia.query.filter(AtividadeDia.grupo_id == dia.grupo_id,
                        AtividadeDia.ordem < dia.ordem).order_by(AtividadeDia.ordem.desc()).first())
        justificativa = (request.form.get("justificativa") or "").strip()

        # [fix 22/09 CRÍTICO] Regra de justificativa: compara contra o esperado, que é
        # (dias_restantes do dia anterior - 1) — o dia que passou "consumiu" 1 dia da
        # estimativa. No PRIMEIRO dia da atividade (sem dia_anterior — inclusive quando a
        # atividade INTEIRA tem só 1 dia, o caso mais comum de "estimei errado"), usa
        # dia.dias_restantes_esperado (calculado na CRIAÇÃO a partir da duração original)
        # — ANTES o código só olhava dia_anterior e nunca usava esse campo, então uma
        # atividade de 1 dia único NUNCA disparava a lógica de crescimento, mesmo que o
        # colaborador reportasse precisar de vários dias a mais.
        esperado = None
        if dia_anterior and dia_anterior.dias_restantes is not None:
            esperado = max(0, dia_anterior.dias_restantes - 1)
        elif not dia_anterior and dia.dias_restantes_esperado is not None:
            esperado = dia.dias_restantes_esperado
        cresceu_alem_do_previsto = esperado is not None and dias_restantes_novo > esperado
        if cresceu_alem_do_previsto and not justificativa:
            flash(f"A atividade precisa de mais dias do que o previsto (esperado: {esperado}, "
                  f"informado: {dias_restantes_novo}) — informe uma justificativa.", "danger")
            return redirect(url_for("facilities.preencher_dia", data_str=data_str))

        dia.dias_restantes = dias_restantes_novo
        dia.dias_restantes_esperado = esperado
        dia.descricao_execucao = descricao
        dia.justificativa_queda = justificativa or None
        dia.status = "AGUARDANDO_APROVACAO"
        if fotos:
            dia.fotos_json = json.dumps(fotos)
        db.session.add(RegistroPreenchimento(dia_id=dia.id, colaborador_id=colab_id, usuario_id=usuario_id, percentual=0))

        conflito_gerado = None
        conflitos_todos = []
        if cresceu_alem_do_previsto:
            # [19/09] Gera o(s) dia(s) extra necessário(s) — a atividade cresceu, então
            # precisamos de mais linhas além das já existentes. A nova linha nasce como
            # "rascunho" (status_cadastro do grupo vira INCOMPLETO) pro Encarregado revisar
            # na aprovação, como se fosse completar uma atividade nova.
            ultimo_dia_existente = max(dia.grupo.dias, key=lambda d: d.ordem)
            qtd_dias_extra = dias_restantes_novo - esperado
            proxima_data = ultimo_dia_existente.data
            for _ in range(qtd_dias_extra):
                proxima_data = proxima_data + timedelta(days=1)
                while not _dia_util(proxima_data):
                    proxima_data += timedelta(days=1)
                novo_dia = AtividadeDia(grupo_id=dia.grupo_id, data=proxima_data,
                                        ordem=ultimo_dia_existente.ordem + 1,
                                        meta_percentual=100, status="PENDENTE",
                                        gerado_por_crescimento=True)
                db.session.add(novo_dia)
                db.session.flush()
                ultimo_dia_existente = novo_dia

                # [item 7 da especificação] dispara a MESMA lógica de conflito de agenda já
                # existente na criação manual, pra cada colaborador da equipe, na nova data.
                for ac in dia.grupo.colaboradores:
                    conflito = _checar_conflito_colaborador(ac.colaborador_id, proxima_data, [proxima_data],
                                                            ignorar_grupo_id=dia.grupo_id)
                    if conflito:
                        conflito_gerado = {"colaborador_id": ac.colaborador_id, "colaborador_nome": ac.colaborador.nome,
                                          "grupo_titulo": conflito["grupo"].titulo, "grupo_id": conflito["grupo"].id,
                                          "nova_data": proxima_data.isoformat()}
                        aviso_txt = (f"{ac.colaborador.nome} já tem outra atividade ('{conflito['grupo'].titulo}') "
                                    f"em {proxima_data.strftime('%d/%m')}")
                        conflitos_todos.append(aviso_txt)
                        # [fix 22/09] grava no DIA NOVO (que é quem tem o conflito de verdade),
                        # não no dia original que está sendo preenchido — antes gravava no lugar
                        # errado, o que funcionava por acaso mas confundia qual dia tinha o problema.
                        novo_dia.aviso_conflito_agenda = aviso_txt
            dia.grupo.duracao_dias_uteis = dia.grupo.duracao_dias_uteis + qtd_dias_extra
            dia.grupo.status_cadastro = "INCOMPLETO"  # [item 4] fica visível pro Encarregado revisar na aprovação

        db.session.commit()
        if fotos_fallback_local:
            flash(aviso_fallback, "warning")
        if conflito_gerado:
            flash(f"Preenchido — atenção: {conflito_gerado['colaborador_nome']} já tem outra atividade "
                  f"('{conflito_gerado['grupo_titulo']}') na nova data gerada. Resolva na tela da atividade.", "warning")
        else:
            flash("Preenchido — aguardando aprovação do Encarregado de Campo.", "success")
        return redirect(url_for("facilities.preencher_dia", data_str=data_str, compartilhar=dia.id))

    return render_template("facilities/preencher_dia.html", data_d=data_d, atividades=minhas_atividades,
                           dias_restantes_anterior_por_dia=dias_restantes_anterior_por_dia,
                           registros_horimetro_por_dia=registros_horimetro_por_dia,
                           registros_quilometragem_por_dia=registros_quilometragem_por_dia,
                           fornecedores_disp=Fornecedor.query.filter_by(ativo=True).order_by(Fornecedor.nome).all(),
                           compartilhar_id=request.args.get("compartilhar"))


def _pode_marcar_dia(dia, colab_id, ids_visiveis):
    """[23/09 segunda leva] mesma checagem de permissão usada no POST normal de preencher_dia
    — reaproveitada pelos 2 botões novos (não executada / finalizada 100%)."""
    eh_participante = colab_id and any(ac.colaborador_id in ids_visiveis for ac in dia.grupo.colaboradores)
    from .agenda import dia_escalado  # [10/12 agenda]
    eh_participante = eh_participante or (colab_id and dia_escalado(dia, ids_visiveis))
    eh_gestor = current_user.is_authenticated and (getattr(current_user, "is_admin", False)
                or getattr(current_user, "is_master", False))
    return eh_participante or eh_gestor


@facilities_bp.route("/preencher/<data_str>/nao-executada", methods=["POST"])
@_logado_required
def preencher_nao_executada(data_str):
    """[23/09 segunda leva] Botão "Atividade não executada" — só pra atividade LOCAL (tipo
    NORMAL, ver AtividadeGrupo.eh_fixa). Marca o dia como precisando de aprovação MESMO sem
    execução — o Encarregado é OBRIGADO a Reprogramar ou Cancelar (não pode simplesmente
    aprovar como se tivesse sido executada), ver aprovacao.html/dia_cancelar."""
    dia_id = request.form.get("dia_id")
    dia = db.session.get(AtividadeDia, int(dia_id)) if dia_id else None
    if not dia:
        abort(404)
    colab_id, usuario_id = _quem_preencheu()
    ids_visiveis = _colaboradores_ids_visiveis_preencher(colab_id)
    if not _pode_marcar_dia(dia, colab_id, ids_visiveis):
        abort(403)
    if dia.grupo.eh_fixa:
        flash("Atividade fixa não usa esse botão.", "danger")
        return redirect(url_for("facilities.preencher_dia", data_str=data_str))
    dia.nao_executada = True
    dia.descricao_execucao = dia.descricao_execucao or "(Não executada neste dia)"
    dia.status = "AGUARDANDO_APROVACAO"
    db.session.commit()
    flash("Marcado como não executada — o Encarregado vai precisar reprogramar ou cancelar esta atividade.", "warning")
    return redirect(url_for("facilities.preencher_dia", data_str=data_str))


@facilities_bp.route("/preencher/<data_str>/finalizar-100", methods=["POST"])
@_logado_required
def preencher_finalizar_100(data_str):
    """[23/09 segunda leva] Botão "Atividade finalizada 100%" — só pra atividade LOCAL. Marca
    AtividadeGrupo.finalizada_antecipadamente, exclui os AtividadeDia FUTUROS ainda não
    aprovados do grupo, e grava a justificativa automática "Atividade já foi entregue" no
    justificativa_queda deste dia (que passa a ser o último report do grupo)."""
    dia_id = request.form.get("dia_id")
    dia = db.session.get(AtividadeDia, int(dia_id)) if dia_id else None
    if not dia:
        abort(404)
    colab_id, usuario_id = _quem_preencheu()
    ids_visiveis = _colaboradores_ids_visiveis_preencher(colab_id)
    if not _pode_marcar_dia(dia, colab_id, ids_visiveis):
        abort(403)
    grupo = dia.grupo
    if grupo.eh_fixa:
        flash("Atividade fixa não usa esse botão.", "danger")
        return redirect(url_for("facilities.preencher_dia", data_str=data_str))

    # [03/12 #60] "Finalizada 100%" também exige foto (nova ou já anexada ao dia); "Não
    # executada" NÃO exige (decisão do Antonio). Valida ANTES de excluir os dias futuros.
    fotos_novas, fotos_fallback_local = _salvar_fotos("fotos", maximo=4)
    fotos_existentes = json.loads(dia.fotos_json) if dia.fotos_json else []
    if not fotos_novas and not fotos_existentes:
        flash("Anexe ao menos 1 foto para finalizar a atividade (100%).", "danger")
        return redirect(url_for("facilities.preencher_dia", data_str=data_str))
    if fotos_novas:
        dia.fotos_json = json.dumps((fotos_existentes + fotos_novas)[:4])

    hoje = date.today()
    futuros =AtividadeDia.query.filter(AtividadeDia.grupo_id == grupo.id,
                                        AtividadeDia.data > hoje,
                                        AtividadeDia.status != "APROVADA",
                                        AtividadeDia.id != dia.id).all()
    for f in futuros:
        db.session.delete(f)

    grupo.finalizada_antecipadamente = True
    grupo.finalizada_em = datetime.utcnow()
    dia.dias_restantes = 0
    if not dia.descricao_execucao:
        dia.descricao_execucao = "Atividade finalizada 100%."
    dia.justificativa_queda = "Atividade já foi entregue"
    dia.status = "AGUARDANDO_APROVACAO"
    db.session.add(RegistroPreenchimento(dia_id=dia.id, colaborador_id=colab_id, usuario_id=usuario_id, percentual=100))
    db.session.commit()
    if fotos_fallback_local:
        flash("⚠️ Atenção: foto(s) salvas num armazenamento temporário (Cloudinary indisponível "
              "no momento) — podem se perder no próximo deploy. Avise o administrador.", "warning")
    flash("Atividade marcada como finalizada 100% — aguardando aprovação do Encarregado de Campo.", "success")
    return redirect(url_for("facilities.preencher_dia", data_str=data_str))


@facilities_bp.route("/preencher/<data_str>/horimetro", methods=["POST"])
@_logado_required
def preencher_horimetro(data_str):
    """[22/09] Registro de horímetro (INICIO ou FIM) — separado do preenchimento normal da
    atividade porque é um momento distinto do dia (manhã vs. tarde) e tem seus próprios
    campos (valor do horímetro + foto do painel, fora das 4 fotos normais da atividade)."""
    dia_id = int(request.form.get("dia_id"))
    tipo_registro = request.form.get("tipo_registro")
    if tipo_registro not in ("INICIO", "FIM"):
        abort(400)
    dia = db.session.get(AtividadeDia, dia_id) or abort(404)
    if not dia.grupo.tem_horimetro:
        abort(400)

    colab_id, usuario_id = _quem_preencheu()
    ids_visiveis = _colaboradores_ids_visiveis_preencher(colab_id)
    eh_participante = colab_id and any(ac.colaborador_id in ids_visiveis for ac in dia.grupo.colaboradores)
    from .agenda import dia_escalado  # [10/12 agenda]
    eh_participante = eh_participante or (colab_id and dia_escalado(dia, ids_visiveis))
    eh_gestor = current_user.is_authenticated and (getattr(current_user, "is_admin", False)
                or getattr(current_user, "is_master", False))
    if not eh_participante and not eh_gestor:
        abort(403)

    # não deixa duplicar: só 1 registro de cada tipo por dia
    ja_existe = RegistroHorimetro.query.filter_by(dia_id=dia_id, tipo=tipo_registro).first()
    if ja_existe:
        flash(f"Já existe um registro de {tipo_registro.lower()} para este dia.", "warning")
        return redirect(url_for("facilities.preencher_dia", data_str=data_str))

    valor_str = (request.form.get("valor_horimetro") or "").strip()
    fornecedor_id = request.form.get("fornecedor_id") or None
    if not valor_str:
        flash("Informe o valor do horímetro.", "danger")
        return redirect(url_for("facilities.preencher_dia", data_str=data_str))
    # [23/09 reformulacao RDO — item 12.iii] aceita vírgula OU ponto como separador decimal;
    # rejeita letras/caracteres especiais (valida ANTES de trocar vírgula por ponto).
    import re as _re
    if not _re.fullmatch(r"[0-9]+([.,][0-9]+)?", valor_str):
        flash("Valor de horímetro inválido — use só números (vírgula ou ponto para decimal).", "danger")
        return redirect(url_for("facilities.preencher_dia", data_str=data_str))
    try:
        valor_horimetro = float(valor_str.replace(",", "."))
    except ValueError:
        flash("Valor de horímetro inválido.", "danger")
        return redirect(url_for("facilities.preencher_dia", data_str=data_str))

    if tipo_registro == "INICIO":
        # [23/09 reformulacao RDO — item 12.i] o INICIAL não pode ser menor que o FINAL do dia
        # anterior da MESMA máquina (última RegistroHorimetro tipo FIM, em qualquer atividade,
        # com data anterior à deste dia).
        fim_anterior = (RegistroHorimetro.query.join(AtividadeDia, RegistroHorimetro.dia_id == AtividadeDia.id)
                       .filter(RegistroHorimetro.maquina_id == dia.grupo.maquina_horimetro_id,
                              RegistroHorimetro.tipo == "FIM", AtividadeDia.data < dia.data)
                       .order_by(AtividadeDia.data.desc()).first())
        if fim_anterior and valor_horimetro < fim_anterior.valor_horimetro:
            flash(f"O horímetro inicial ({valor_horimetro}) não pode ser menor que o horímetro final "
                  f"do dia anterior desta máquina ({fim_anterior.valor_horimetro}).", "danger")
            return redirect(url_for("facilities.preencher_dia", data_str=data_str))

        # [23/09 reformulacao RDO — item 12.ii] bloqueia informar o INICIAL de hoje se o dia
        # útil anterior desta MESMA atividade já teve um INICIO registrado mas nunca teve o
        # FIM preenchido (report do dia anterior ficou pela metade).
        dia_anterior_grupo = (AtividadeDia.query
                              .filter(AtividadeDia.grupo_id == dia.grupo_id, AtividadeDia.data < dia.data)
                              .order_by(AtividadeDia.data.desc()).first())
        if dia_anterior_grupo:
            tem_inicio_anterior = RegistroHorimetro.query.filter_by(dia_id=dia_anterior_grupo.id, tipo="INICIO").first()
            tem_fim_anterior = RegistroHorimetro.query.filter_by(dia_id=dia_anterior_grupo.id, tipo="FIM").first()
            if tem_inicio_anterior and not tem_fim_anterior:
                flash("O horímetro FINAL do dia anterior desta atividade ainda não foi informado — "
                      "preencha-o antes de registrar o inicial de hoje.", "danger")
                return redirect(url_for("facilities.preencher_dia", data_str=data_str))

    # [22/09] a foto do painel é UMA SÓ, fora das 4 fotos normais da atividade — usa um campo
    # de formulário próprio ("foto_painel"), não o "fotos" usado no preenchimento normal.
    fotos_painel, foto_fallback_local = _salvar_fotos("foto_painel", maximo=1)
    foto_painel_url = fotos_painel[0] if fotos_painel else None

    registro = RegistroHorimetro(dia_id=dia_id, maquina_id=dia.grupo.maquina_horimetro_id,
                                 tipo=tipo_registro, valor_horimetro=valor_horimetro,
                                 foto_painel_url=foto_painel_url,
                                 fornecedor_id=int(fornecedor_id) if fornecedor_id else None,
                                 criado_por_colaborador_id=colab_id, criado_por_usuario_id=usuario_id)
    db.session.add(registro)
    db.session.commit()
    if foto_fallback_local:
        flash("⚠️ Atenção: a foto do painel foi salva num armazenamento temporário (Cloudinary indisponível "
              "no momento) — pode se perder no próximo deploy. Avise o administrador.", "warning")
    flash(f"Horímetro de {'início' if tipo_registro == 'INICIO' else 'fim'} do dia registrado.", "success")
    return redirect(url_for("facilities.preencher_dia", data_str=data_str))


@facilities_bp.route("/preencher/<data_str>/quilometragem", methods=["POST"])
@_logado_required
def preencher_quilometragem(data_str):
    """[25/09 terceira leva] Registro de quilometragem (INICIO ou FIM) — mesmo espírito de
    preencher_horimetro, mas SEM cadastro de veículo: placa/modelo são digitados livremente a
    CADA report (podem mudar de veículo a cada dia). Por isso NÃO tem as travas i/ii de
    sequência entre dias do horímetro (só fazem sentido pra uma máquina fixa cadastrada) — só a
    validação de formato numérico (vírgula/ponto, sem letras)."""
    dia_id = int(request.form.get("dia_id"))
    tipo_registro = request.form.get("tipo_registro")
    if tipo_registro not in ("INICIO", "FIM"):
        abort(400)
    dia = db.session.get(AtividadeDia, dia_id) or abort(404)
    if not dia.grupo.tem_quilometragem:
        abort(400)

    colab_id, usuario_id = _quem_preencheu()
    ids_visiveis = _colaboradores_ids_visiveis_preencher(colab_id)
    eh_participante = colab_id and any(ac.colaborador_id in ids_visiveis for ac in dia.grupo.colaboradores)
    from .agenda import dia_escalado  # [10/12 agenda]
    eh_participante = eh_participante or (colab_id and dia_escalado(dia, ids_visiveis))
    eh_gestor = current_user.is_authenticated and (getattr(current_user, "is_admin", False)
                or getattr(current_user, "is_master", False))
    if not eh_participante and not eh_gestor:
        abort(403)

    # não deixa duplicar: só 1 registro de cada tipo por dia (mesma trava do horímetro)
    ja_existe = RegistroQuilometragem.query.filter_by(dia_id=dia_id, tipo=tipo_registro).first()
    if ja_existe:
        flash(f"Já existe um registro de {tipo_registro.lower()} para este dia.", "warning")
        return redirect(url_for("facilities.preencher_dia", data_str=data_str))

    valor_str = (request.form.get("valor_km") or "").strip()
    placa = (request.form.get("placa") or "").strip()
    modelo = (request.form.get("modelo") or "").strip()
    fornecedor_id = request.form.get("fornecedor_id") or None
    if not valor_str:
        flash("Informe o valor da quilometragem.", "danger")
        return redirect(url_for("facilities.preencher_dia", data_str=data_str))
    if not placa or not modelo:
        flash("Informe a placa e o modelo do veículo.", "danger")
        return redirect(url_for("facilities.preencher_dia", data_str=data_str))
    # aceita vírgula OU ponto como separador decimal; rejeita letras/caracteres especiais
    # (mesma regra do horímetro, item 12.iii da leva anterior).
    import re as _re
    if not _re.fullmatch(r"[0-9]+([.,][0-9]+)?", valor_str):
        flash("Valor de quilometragem inválido — use só números (vírgula ou ponto para decimal).", "danger")
        return redirect(url_for("facilities.preencher_dia", data_str=data_str))
    try:
        valor_km = float(valor_str.replace(",", "."))
    except ValueError:
        flash("Valor de quilometragem inválido.", "danger")
        return redirect(url_for("facilities.preencher_dia", data_str=data_str))

    # foto do painel/odômetro — segue o padrão do horímetro, por consistência (campo próprio,
    # fora das 4 fotos normais da atividade).
    fotos_painel, foto_fallback_local = _salvar_fotos("foto_painel", maximo=1)
    foto_painel_url = fotos_painel[0] if fotos_painel else None

    registro = RegistroQuilometragem(dia_id=dia_id, tipo=tipo_registro, valor_km=valor_km,
                                     placa=placa or None, modelo=modelo or None,
                                     foto_painel_url=foto_painel_url,
                                     fornecedor_id=int(fornecedor_id) if fornecedor_id else None,
                                     criado_por_colaborador_id=colab_id, criado_por_usuario_id=usuario_id)
    db.session.add(registro)
    db.session.commit()
    if foto_fallback_local:
        flash("⚠️ Atenção: a foto do painel foi salva num armazenamento temporário (Cloudinary indisponível "
              "no momento) — pode se perder no próximo deploy. Avise o administrador.", "warning")
    flash(f"Quilometragem de {'início' if tipo_registro == 'INICIO' else 'fim'} do dia registrada.", "success")
    return redirect(url_for("facilities.preencher_dia", data_str=data_str))


# ============================================================================
# APROVAÇÃO (Encarregado de Campo) — só Aprovar ou Retificar (sem reprovar)
# ============================================================================

@facilities_bp.route("/aprovacao")
@_ver_required
def aprovacao():
    from .almox import _colab_sessao
    colab = _colab_sessao()
    # [fix] mesma checagem: Encarregado pode estar logado NORMALMENTE (current_user é o
    # próprio Colaborador) ou via sessão de campo (colab) — antes só a segunda era vista.
    is_encarregado = (
        (current_user.is_authenticated and (getattr(current_user, "is_admin", False)
            or getattr(current_user, "is_master", False)
            or getattr(current_user, "eh_encarregado_campo", False)))
        or getattr(colab, "eh_encarregado_campo", False)
    )
    if not is_encarregado:
        abort(403)
    colab_atual = colab if colab else (current_user if (current_user.is_authenticated and isinstance(current_user, Colaborador)) else None)
    # [fix] Admin (qualquer um, is_admin já cobre o Master também, já que Master sempre tem
    # papel="admin") vê TODAS as pendências, sem filtro de empresa — só filtra por empresa
    # quando quem está vendo é um Colaborador Encarregado (não Admin/Usuario).
    eh_admin_ou_master = current_user.is_authenticated and (getattr(current_user, "is_admin", False)
                         or getattr(current_user, "is_master", False))

    def _filtra_por_empresa(query):
        """[25/09 terceira leva] mesmo filtro de empresa do Encarregado, extraído pra reusar
        tanto na lista de pendentes quanto na nova de "aprovadas aguardando RDO"."""
        if colab_atual and not eh_admin_ou_master:
            empresas_ids = {e.id for e in colab_atual.empresas_encarregado}
            if empresas_ids:
                nomes_empresas = {db.session.get(Fornecedor, eid).nome_fantasia or db.session.get(Fornecedor, eid).razao_social
                                  for eid in empresas_ids}
                query = (query.join(AtividadeGrupo)
                        .join(AtividadeColaborador, AtividadeColaborador.grupo_id == AtividadeGrupo.id)
                        .join(Colaborador, Colaborador.id == AtividadeColaborador.colaborador_id)
                        .filter(Colaborador.empresa.in_(nomes_empresas)))
        return query

    q = _filtra_por_empresa(AtividadeDia.query.filter_by(status="AGUARDANDO_APROVACAO"))
    pendentes = q.order_by(AtividadeDia.data.desc()).all()

    # [25/09 terceira leva] item 1 — depois de aprovada, a atividade continua listada (numa aba
    # separada) até o dia dela entrar num RDO gerado. Um RDO "cobre" uma data+planta quando já
    # existe um RelatorioDiarioObra com aquela data+planta_id (não olha empresa aqui).
    q2 = _filtra_por_empresa(AtividadeDia.query.filter_by(status="APROVADA"))
    aprovadas = q2.order_by(AtividadeDia.data.desc()).all()
    cobertos = set(db.session.query(RelatorioDiarioObra.data, RelatorioDiarioObra.planta_id).all())
    aguardando_rdo = [d for d in aprovadas if (d.data, d.grupo.planta_id) not in cobertos]

    return render_template("facilities/aprovacao.html", pendentes=pendentes, aguardando_rdo=aguardando_rdo)


def _ag_recalcular_apos_aprovar(dia):
    """[10/12 agenda] Só atua em atividade da Agenda (ag_equipe_id): recalcula `ag_l` do bloco e
    re-sincroniza a equipe (cascata). Nunca derruba a aprovação: falha é ignorada."""
    if not getattr(dia.grupo, "ag_equipe_id", None):
        return
    try:
        from .agenda import recalcular_apos_aprovacao
        recalcular_apos_aprovacao(dia)
    except Exception:
        db.session.rollback()
        current_app.logger.exception("[agenda] falha ao recalcular após aprovação do dia %s", dia.id)


def _validar_e_gravar_percentual_dia(dia, valor_atual_percentual=None):
    """[23/09 reformulacao RDO] Grava o "% do dia" (AtividadeDia.percentual) informado pelo
    ENCARREGADO na aprovação. Obrigatório pra atividade NORMAL; ignorado pra FIXA. Trava:
    o acumulado do grupo (somando dias já APROVADOS + este que está sendo aprovado agora)
    não pode ultrapassar 100. Retorna None em caso de sucesso, ou uma string com a mensagem
    de erro pra ser exibida via flash (nesse caso, NADA é gravado)."""
    if dia.grupo.eh_fixa:
        dia.percentual = None
        return None
    percentual_str = request.form.get("percentual_dia")
    if percentual_str in (None, ""):
        return "Informe o % executado no dia pra aprovar esta atividade."
    try:
        percentual_novo = int(round(float(percentual_str.replace(",", "."))))
    except ValueError:
        return "% do dia inválido — use só números."
    if percentual_novo < 0 or percentual_novo > 100:
        return "% do dia deve estar entre 0 e 100."
    # [23/09 segunda leva] TRAVA DE SEGURANÇA: se o colaborador indicou dias_restantes == 0
    # (não haverá mais dias pra essa atividade) mas ela NÃO foi marcada como "Finalizada 100%"
    # (item 3 do pedido — AtividadeGrupo.finalizada_antecipadamente) e o Encarregado tenta
    # aprovar com menos de 100%, bloqueia — força o Encarregado a reprogramar/adicionar mais
    # dias em vez de deixar a atividade "presa" incompleta sem previsão de terminar.
    if (dia.dias_restantes == 0 and not dia.grupo.finalizada_antecipadamente
            and percentual_novo < 100):
        return ("Não tem como deixar a atividade sem finalizar toda, é necessário indicar um "
                "dia para executar o restante.")
    # soma os dias já aprovados do grupo, EXCETO este (se ele já estava aprovado antes, ex.:
    # retificação), pra não contar o valor antigo dele duas vezes.
    acumulado_outros = sum(
        d.percentual for d in dia.grupo.dias
        if d.id != dia.id and d.status == "APROVADA" and d.percentual is not None
    )
    if acumulado_outros + percentual_novo > 100:
        return (f"Essa atividade já tem {acumulado_outros}% acumulado; "
                f"{percentual_novo}% ultrapassaria 100%.")
    dia.percentual = percentual_novo
    return None


@facilities_bp.route("/aprovacao/<int:dia_id>/aprovar", methods=["POST"])
@_ver_required
def aprovar_dia(dia_id):
    dia = db.session.get(AtividadeDia, dia_id) or abort(404)
    if dia.nao_executada:
        flash("Atividade marcada como não executada — reprograme ou cancele em vez de aprovar.", "danger")
        return redirect(url_for("facilities.aprovacao"))
    erro_percentual = _validar_e_gravar_percentual_dia(dia)
    if erro_percentual:
        flash(erro_percentual, "danger")
        return redirect(url_for("facilities.aprovacao"))
    dia.status = "APROVADA"
    dia.aprovado_em = datetime.utcnow()
    _marcar_aprovado_por(dia)
    # [item 7] o Encarregado pode ANEXAR fotos extras na hora de aprovar, somando com as que
    # o colaborador já tinha enviado — até o limite de 4 no total (não substitui as existentes).
    fotos_existentes = json.loads(dia.fotos_json) if dia.fotos_json else []
    vagas = max(0, 4 - len(fotos_existentes))
    if vagas:
        novas_fotos, novas_fallback_local = _salvar_fotos("fotos", maximo=vagas)
        if novas_fotos:
            dia.fotos_json = json.dumps(fotos_existentes + novas_fotos)
    else:
        novas_fallback_local = False
    db.session.commit()
    _ag_recalcular_apos_aprovar(dia)  # [10/12 agenda]
    if novas_fallback_local:
        flash("⚠️ Atenção: foto(s) salvas num armazenamento temporário (Cloudinary indisponível no momento) — "
              "podem se perder no próximo deploy.", "warning")
    flash("Aprovado.", "success")
    return redirect(url_for("facilities.aprovacao"))


@facilities_bp.route("/aprovacao/<int:dia_id>/retificar", methods=["POST"])
@_ver_required
def retificar_dia(dia_id):
    """[v3] Não existe mais "reprovar": o Encarregado edita direto e já sai aprovado.
    [23/09] Antes de sobrescrever o que o colaborador apontou, grava um HistoricoRetificacao
    com o valor ANTES e DEPOIS — visível pro Admin depois, a partir do RDO (ver rdo_preview)."""
    dia = db.session.get(AtividadeDia, dia_id) or abort(404)
    dias_restantes_antes = dia.dias_restantes
    descricao_antes = dia.descricao_execucao
    dias_restantes_depois = dias_restantes_antes
    if not dia.grupo.eh_fixa:
        dias_restantes_str = request.form.get("dias_restantes")
        if dias_restantes_str not in (None, ""):
            try:
                dias_restantes_depois = max(0, int(dias_restantes_str))
                dia.dias_restantes = dias_restantes_depois
            except ValueError:
                pass
    descricao_depois = (request.form.get("descricao") or dia.descricao_execucao)
    dia.descricao_execucao = descricao_depois

    erro_percentual = _validar_e_gravar_percentual_dia(dia)
    if erro_percentual:
        flash(erro_percentual, "danger")
        return redirect(url_for("facilities.aprovacao"))

    # [23/09] só grava histórico se algo de fato mudou — evita poluir com retificações
    # que só re-salvaram o mesmo valor (ex.: só anexando foto extra, sem mudar nada mais).
    if dias_restantes_antes != dias_restantes_depois or descricao_antes != descricao_depois:
        from .almox import _colab_sessao
        colab_atual = _colab_sessao() or (current_user if (current_user.is_authenticated and isinstance(current_user, Colaborador)) else None)
        hist = HistoricoRetificacao(dia_id=dia.id, dias_restantes_antes=dias_restantes_antes,
                                    dias_restantes_depois=dias_restantes_depois,
                                    descricao_antes=descricao_antes, descricao_depois=descricao_depois)
        if current_user.is_authenticated and isinstance(current_user, Colaborador):
            hist.retificado_por_colaborador_id = current_user.id
        elif current_user.is_authenticated:
            hist.retificado_por_usuario_id = current_user.id
        elif colab_atual:
            hist.retificado_por_colaborador_id = colab_atual.id
        db.session.add(hist)

    dia.retificado = True
    dia.status = "APROVADA"
    dia.aprovado_em = datetime.utcnow()
    _marcar_aprovado_por(dia)
    # [item 7] mesma regra de soma de fotos até 4, na retificação também
    fotos_existentes = json.loads(dia.fotos_json) if dia.fotos_json else []
    vagas = max(0, 4 - len(fotos_existentes))
    if vagas:
        novas_fotos, novas_fallback_local = _salvar_fotos("fotos", maximo=vagas)
        if novas_fotos:
            dia.fotos_json = json.dumps(fotos_existentes + novas_fotos)
    else:
        novas_fallback_local = False
    db.session.commit()
    _ag_recalcular_apos_aprovar(dia)  # [10/12 agenda]
    if novas_fallback_local:
        flash("⚠️ Atenção: foto(s) salvas num armazenamento temporário (Cloudinary indisponível no momento) — "
              "podem se perder no próximo deploy.", "warning")
    flash("Retificado e aprovado.", "success")
    return redirect(url_for("facilities.aprovacao"))


@facilities_bp.route("/aprovacao/<int:dia_id>/cancelar", methods=["POST"])
@_ver_required
def dia_cancelar(dia_id):
    """[23/09 segunda leva] Segunda opção obrigatória do fluxo "Atividade não executada": o
    Encarregado cancela este dia com motivo (reaproveita AtividadeGrupo.motivo_cancelamento,
    já usado em Programação de Atividades — motivo fica visível pra todos)."""
    dia = db.session.get(AtividadeDia, dia_id) or abort(404)
    motivo = (request.form.get("motivo_cancelamento") or "").strip()
    if not motivo:
        flash("Informe o motivo do cancelamento.", "danger")
        return redirect(url_for("facilities.aprovacao"))
    dia.status = "CANCELADA"
    dia.motivo_reprogramacao = f"[cancelado] {motivo}"
    dia.grupo.motivo_cancelamento = motivo
    db.session.commit()
    flash("Dia cancelado.", "success")
    return redirect(url_for("facilities.aprovacao"))


@facilities_bp.route("/aprovacao/<int:dia_id>/reprogramar", methods=["POST"])
@_ver_required
def reprogramar_dia(dia_id):
    """[item 10] Reprograma um dia de atividade. Duas opções:
    - "somente_esta": só o dia clicado muda de data; os demais dias pendentes (se houver)
      continuam nas datas originais.
    - "todas_restantes": TODOS os dias ainda não aprovados a partir deste (inclusive) são
      recalculados a partir da nova data informada, pulando fim de semana/feriados (mesma
      lógica de _gerar_dias_uteis usada na criação da atividade) — preserva a ordem/sequência
      entre eles, só desloca o "início" da parte que falta.
    Em ambos os casos, exige motivo (histórico de por que foi reprogramado)."""
    dia = db.session.get(AtividadeDia, dia_id) or abort(404)
    nova_data = request.form.get("nova_data")
    motivo = (request.form.get("motivo") or "").strip()
    escopo = request.form.get("escopo", "somente_esta")
    if not nova_data or not motivo:
        flash("Informe a nova data e o motivo.", "danger")
        return redirect(request.referrer or url_for("facilities.aprovacao"))
    nova_data_d = datetime.strptime(nova_data, "%Y-%m-%d").date()

    # [fix] a reprogramação NUNCA checava conflito de agenda dos colaboradores da equipe na
    # nova data — mesma lógica já usada na criação manual e no crescimento automático, mas
    # que faltava aqui. Antes de mover a data, verifica pra cada colaborador do grupo.
    def _avisar_conflitos(datas_novas, grupo_id_ignorar):
        avisos = []
        for ac in dia.grupo.colaboradores:
            conflito = _checar_conflito_colaborador(ac.colaborador_id, datas_novas[0], datas_novas,
                                                     ignorar_grupo_id=grupo_id_ignorar)
            if conflito:
                avisos.append(f"{ac.colaborador.nome} já tem outra atividade ('{conflito['grupo'].titulo}') "
                              f"em {', '.join(d.strftime('%d/%m') for d in conflito['dias'])}")
        return avisos

    if escopo == "todas_restantes":
        # todos os dias do MESMO grupo, a partir deste (por ordem), que ainda não foram
        # aprovados — os já aprovados ficam intocados, o histórico deles não deve mudar.
        restantes = (AtividadeDia.query.filter(AtividadeDia.grupo_id == dia.grupo_id,
                     AtividadeDia.ordem >= dia.ordem, AtividadeDia.status != "APROVADA")
                     .order_by(AtividadeDia.ordem).all())
        novas_datas = _gerar_dias_uteis(nova_data_d, len(restantes))
        avisos = _avisar_conflitos(novas_datas, dia.grupo_id)
        for d, nova_d in zip(restantes, novas_datas):
            d.reprogramado_de = d.data
            d.data = nova_d
            d.motivo_reprogramacao = motivo
        db.session.commit()
        msg = f"{len(restantes)} dia(s) reprogramado(s) a partir de {nova_data_d.strftime('%d/%m/%Y')}."
        if avisos:
            msg += " ⚠️ Conflito de agenda: " + "; ".join(avisos)
        flash(msg, "warning" if avisos else "success")
    else:
        avisos = _avisar_conflitos([nova_data_d], dia.grupo_id)
        dia.reprogramado_de = dia.data
        dia.data = nova_data_d
        dia.motivo_reprogramacao = motivo
        db.session.commit()
        msg = "Dia reprogramado."
        if avisos:
            msg += " ⚠️ Conflito de agenda: " + "; ".join(avisos)
        flash(msg, "warning" if avisos else "success")
    return redirect(request.referrer or url_for("facilities.aprovacao"))


# ============================================================================
# RESUMO DIÁRIO (imagem/PDF) — início/fim, por empresa
# ============================================================================

@facilities_bp.route("/resumo-diario")
@_ver_programacao_required
def resumo_diario():
    data_str = request.args.get("data") or date.today().strftime("%Y-%m-%d")
    data_d = datetime.strptime(data_str, "%Y-%m-%d").date()
    tipo = request.args.get("tipo", "inicio")

    agora = _agora_brasil()
    hoje_brasil = _hoje_brasil()
    fim_liberado = data_d < hoje_brasil or (data_d == hoje_brasil and agora.hour >= 14)
    if tipo == "fim" and not fim_liberado:
        flash("O resumo de FIM só fica disponível após as 14h (ou em dias anteriores).", "warning")
        return redirect(url_for("facilities.programacao", data=data_str))

    dias = AtividadeDia.query.filter(AtividadeDia.data == data_d, AtividadeDia.status != "CANCELADA").all()
    # [fix 22/09] status_cadastro=INCOMPLETO tem DOIS motivos possíveis: (1) faltou preencher
    # planta/prédio na criação — esse SIM deve sair do resumo, é dado real faltando; (2) a
    # atividade cresceu além do previsto (gerado_por_crescimento) — esse continua com todos os
    # dados preenchidos, só está marcado incompleto pro Encarregado revisar a extensão; NÃO deve
    # ser excluído do resumo, senão o aviso de "alterou duração" pedido por Antonio nunca apareceria.
    dias_completos = [d for d in dias if d.grupo.status_cadastro != "INCOMPLETO"
                     or any(dg.gerado_por_crescimento for dg in d.grupo.dias)]
    n_incompletas_no_dia = len(dias) - len(dias_completos)
    dias = dias_completos

    empresas_ids = set()
    for d in dias:
        for ac in d.grupo.colaboradores:
            if ac.colaborador and ac.colaborador.empresa:
                empresas_ids.add(ac.colaborador.empresa)

    fornecedor_sel = request.args.get("empresa")
    linhas = []
    ausentes_da_empresa = []
    if fornecedor_sel:
        for d in dias:
            colaboradores_da_empresa = [ac.colaborador.nome for ac in d.grupo.colaboradores
                                        if ac.colaborador and ac.colaborador.empresa == fornecedor_sel]
            if not colaboradores_da_empresa:
                continue
            nomes_fmt = ", ".join(_remover_particulas_sobrenome(n) for n in colaboradores_da_empresa)
            linha = {"local": d.grupo.predio.nome if d.grupo.predio else "—",
                    "titulo": d.grupo.titulo, "colaboradores": nomes_fmt}
            # [fix 22/09] Antonio pediu pra trocar "Progresso" por "dias executados/total" —
            # mais claro que "faltam X dias" sozinho. dias_executados = a ordem deste dia (ele
            # é o dia N de cumprimento); duracao_total já reflete crescimento (se a atividade
            # cresceu, duracao_dias_uteis do grupo já foi atualizada). Coluna extra avisa se
            # a atividade teve a duração alterada (algum dia do grupo nasceu por crescimento).
            if tipo == "fim":
                # [23/09 reformulacao RDO] Antonio pediu pra % acumulada (soma dos dias já
                # aprovados do grupo) substituir a exibição de "dias executados/total" aqui —
                # atividade FIXA continua mostrando só a indicação de fixa, sem percentual.
                if d.grupo.eh_fixa:
                    linha["progresso"] = "Atividade fixa"
                else:
                    acumulado = d.grupo.percentual_acumulado or 0
                    linha["progresso"] = f"{acumulado}% concluído ({d.ordem}/{d.grupo.duracao_dias_uteis} dias)"
                houve_alteracao = any(dg.gerado_por_crescimento for dg in d.grupo.dias)
                linha["alteracao"] = "Sim — cresceu além do previsto" if houve_alteracao else "—"
                linha["observacoes"] = d.descricao_execucao or "—"
            linhas.append(linha)

        # [item novo] colaboradores da empresa que estão de férias/ausentes NESTE dia
        from .models import AusenciaColaborador
        colaboradores_empresa = Colaborador.query.filter_by(empresa=fornecedor_sel, ativo=True).all()
        for c in colaboradores_empresa:
            aus = (AusenciaColaborador.query.filter_by(colaborador_id=c.id)
                  .filter(AusenciaColaborador.data_inicio <= data_d, AusenciaColaborador.data_retorno > data_d)
                  .first())
            if aus:
                ausentes_da_empresa.append({"nome": _remover_particulas_sobrenome(c.nome), "motivo": aus.motivo})

    return render_template("facilities/resumo_diario.html", data_d=data_d, tipo=tipo,
                           fim_liberado=fim_liberado, empresas=sorted(empresas_ids),
                           empresa_sel=fornecedor_sel, linhas=linhas,
                           ausentes_da_empresa=ausentes_da_empresa,
                           n_incompletas_no_dia=n_incompletas_no_dia)


# ============================================================================
# RELATÓRIO DIÁRIO DE OBRA (RDO)
# ============================================================================

def _ausentes_do_dia(r):
    """[23/09 segunda leva] Colaboradores das atividades do RDO que estão de férias/ausência
    na data do RDO — usado pra mostrar um aviso simples no preview/PDF (item 4 do pedido)."""
    colaboradores_ids = {ac.colaborador_id for grupo in r.atividades for ac in grupo.colaboradores}
    if not colaboradores_ids:
        return []
    ausentes = []
    for cid in colaboradores_ids:
        aus = (AusenciaColaborador.query.filter_by(colaborador_id=cid)
              .filter(AusenciaColaborador.data_inicio <= r.data, AusenciaColaborador.data_retorno > r.data)
              .first())
        if aus:
            colab = db.session.get(Colaborador, cid)
            ausentes.append({"nome": colab.nome if colab else "—", "motivo": aus.motivo})
    return ausentes


@facilities_bp.route("/rdo/atividades-do-dia")
@_rdo_required
def rdo_atividades_do_dia():
    """[v4] Endpoint AJAX: dado uma data (e opcionalmente uma planta), devolve as atividades
    programadas para aquele dia — com status, % e se travam o RDO (pendente/atrasada). O
    front chama isso DEPOIS que o usuário escolhe a data, não antes (corrige o bug de sempre
    carregar "hoje")."""
    from flask import jsonify
    data_str = request.args.get("data")
    if not data_str:
        return jsonify(atividades=[], pode_gerar=False, motivo_bloqueio="Escolha uma data.")
    try:
        data_d = datetime.strptime(data_str, "%Y-%m-%d").date()
    except ValueError:
        return jsonify(atividades=[], pode_gerar=False, motivo_bloqueio="Data inválida.")

    planta_id = request.args.get("planta_id")
    q = AtividadeDia.query.filter(AtividadeDia.data == data_d, AtividadeDia.status != "CANCELADA")
    if planta_id and planta_id.isdigit():
        q = q.join(AtividadeGrupo).filter(AtividadeGrupo.planta_id == int(planta_id))
    dias = q.all()

    itens = []
    bloqueia = False
    for d in dias:
        # [v4] trava se houver PENDENTE (nunca preenchida), ATRASADA, ou "rascunho" — aqui
        # tratamos "rascunho" como AGUARDANDO_APROVACAO ainda não aprovado pelo Encarregado,
        # já que a % ainda pode mudar até lá.
        status_bloqueia = d.status in ("PENDENTE",) or d.atrasada
        if status_bloqueia:
            bloqueia = True
        itens.append({
            "grupo_id": d.grupo_id, "titulo": d.grupo.titulo,
            "status": d.status, "atrasada": d.atrasada, "percentual": d.percentual,
            "meta": d.meta_percentual,
            "colaboradores": [{"nome": ac.colaborador.nome} for ac in d.grupo.colaboradores if ac.colaborador]
        })

    motivo = None
    if bloqueia:
        motivo = "Há atividade(s) pendente(s) ou atrasada(s) neste dia — reprograme ou preencha antes de gerar o RDO."
    elif not itens:
        motivo = "Nenhuma atividade programada para este dia."

    # média ponderada: soma(percentual * meta) / soma(meta) — pondera pelo "peso" da meta de
    # cada atividade no dia (uma atividade com meta 100% pesa mais que uma com meta 25%).
    media_ponderada = _calcular_media_ponderada_dia(dias)

    # [23/09 segunda leva, ajustado 25/09 pra multi-empresa] preview da mão de obra/maquinário
    # AUTOMÁTICOS, filtrados pelas empresas escolhidas no novo multi-select — só pra o
    # Encarregado conferir antes de salvar (a gravação de verdade acontece no POST de rdo(),
    # usando a mesma lógica). Aceita vários "fornecedor_id" na querystring.
    fornecedores_ids = [f for f in request.args.getlist("fornecedor_id") if f.isdigit()]
    nomes_colab, nomes_maquinas = [], []
    if fornecedores_ids:
        empresas_sel_preview = [db.session.get(Fornecedor, int(f)) for f in fornecedores_ids]
        empresas_sel_preview = [e for e in empresas_sel_preview if e]
        nomes_empresas_preview = {(e.nome_fantasia or e.razao_social or e.nome or "").strip().upper() for e in empresas_sel_preview}
        ids_empresas_preview = {e.id for e in empresas_sel_preview}
        if nomes_empresas_preview:
            nomes_colab = sorted({ac.colaborador.nome for d in dias for ac in d.grupo.colaboradores
                                  if ac.colaborador and (ac.colaborador.empresa or "").strip().upper() in nomes_empresas_preview})
        if ids_empresas_preview:
            nomes_maquinas = sorted({d.grupo.maquina_horimetro.nome for d in dias
                                     if d.grupo.tem_horimetro and d.grupo.maquina_horimetro
                                     and (not d.grupo.maquina_horimetro.fornecedor_padrao_id
                                          or d.grupo.maquina_horimetro.fornecedor_padrao_id in ids_empresas_preview)})

    return jsonify(atividades=itens, pode_gerar=(not bloqueia and bool(itens)),
                   motivo_bloqueio=motivo, media_ponderada=media_ponderada,
                   mao_de_obra_sugerida=nomes_colab, maquinario_sugerido=nomes_maquinas)


@facilities_bp.route("/rdo", methods=["GET", "POST"])
@_rdo_required
def rdo():
    plantas_disp, ids_permitidas = _plantas_ctx()
    from .almox import _colab_sessao
    colab_atual = _colab_sessao() or (current_user if (current_user.is_authenticated and isinstance(current_user, Colaborador)) else None)

    if request.method == "POST":
        pode_criar = getattr(current_user, "is_admin", False) or getattr(current_user, "is_master", False) \
                     or getattr(colab_atual, "pode_rdo", False)
        if not pode_criar:
            abort(403)
        data_str = request.form.get("data")
        planta_id = request.form.get("planta_id")
        clima = (request.form.get("condicao_climatica") or "").strip()
        # [25/09 terceira leva] Empresa vira MULTI-SELEÇÃO — Encarregado pode marcar 2+
        # empresas no mesmo RDO (antes era um único <select>). Aceita tanto vários campos
        # "fornecedores_ids" (select multiple/checkboxes) quanto, por compatibilidade com
        # chamadas antigas, um único "fornecedor_id".
        fornecedores_ids_str = request.form.getlist("fornecedores_ids")
        if not fornecedores_ids_str and request.form.get("fornecedor_id"):
            fornecedores_ids_str = [request.form.get("fornecedor_id")]
        if not data_str or not planta_id or not clima or not fornecedores_ids_str:
            flash("Data, Planta, Condição climática e ao menos uma Empresa são obrigatórios.", "danger")
            return redirect(url_for("facilities.rdo"))
        empresas_sel = [db.session.get(Fornecedor, int(fid)) for fid in fornecedores_ids_str if fid.isdigit()]
        empresas_sel = [e for e in empresas_sel if e]
        if not empresas_sel:
            flash("Empresa inválida.", "danger")
            return redirect(url_for("facilities.rdo"))
        # [fix 23/09 segunda leva, mantido na terceira] Fornecedor.nome_fantasia/razao_social
        # são normalizados pra MAIÚSCULAS pela rotina de migração (_maiusculas_cadastros), mas
        # Colaborador.empresa (texto livre digitado no cadastro do colaborador) NÃO passa por
        # essa normalização — comparação direta (==) quase sempre falharia por causa da caixa.
        # Compara em maiúsculas dos dois lados. Agora é um CONJUNTO (multi-empresa).
        nomes_empresas_sel = {(e.nome_fantasia or e.razao_social or e.nome or "").strip().upper() for e in empresas_sel}
        ids_empresas_sel = {e.id for e in empresas_sel}
        try:
            data_d = datetime.strptime(data_str, "%Y-%m-%d").date()
        except ValueError:
            flash("Data inválida.", "danger")
            return redirect(url_for("facilities.rdo"))
        ids_ok = {p.id for p in plantas_disp}
        if int(planta_id) not in ids_ok:
            flash("Planta inválida.", "danger")
            return redirect(url_for("facilities.rdo"))

        # [item novo] Encarregado só pode fazer RDO das PRÓPRIAS empresas — checamos se pelo
        # menos uma atividade do dia/planta é de uma empresa dele (Admin/Master não têm essa
        # restrição).
        eh_admin_ou_master = current_user.is_authenticated and (getattr(current_user, "is_admin", False)
                             or getattr(current_user, "is_master", False))
        dias_do_dia = (AtividadeDia.query.join(AtividadeGrupo)
                      .filter(AtividadeDia.data == data_d, AtividadeGrupo.planta_id == int(planta_id),
                             AtividadeDia.status != "CANCELADA").all())
        if not eh_admin_ou_master and colab_atual:
            empresas_encarregado = {e.nome_fantasia or e.razao_social for e in colab_atual.empresas_encarregado}
            empresas_do_dia = {ac.colaborador.empresa for d in dias_do_dia for ac in d.grupo.colaboradores
                               if ac.colaborador and ac.colaborador.empresa}
            if empresas_encarregado and not (empresas_encarregado & empresas_do_dia):
                flash("Você só pode fazer RDO de dias com atividades das empresas que você é Encarregado.", "danger")
                return redirect(url_for("facilities.rdo"))

        # [item novo] repete a trava de pendente/atrasada também no servidor (não confia só no JS)
        bloqueia = any((d.status == "PENDENTE" or d.atrasada) for d in dias_do_dia)
        if bloqueia:
            flash("Há atividade pendente ou atrasada neste dia — não é possível gerar o RDO ainda.", "danger")
            return redirect(url_for("facilities.rdo"))

        media = _calcular_media_ponderada_dia(dias_do_dia)

        # [fix 25/09 terceira leva] BUG: antes, `atividades_ids_json` (as atividades que de fato
        # entram no RDO/preview/PDF) usava TODAS as atividades da data+planta, sem considerar a
        # empresa selecionada — uma atividade de OUTRA empresa aparecia incorretamente no RDO.
        # Agora só entram os GRUPOS cuja equipe tenha PELO MENOS UM colaborador de QUALQUER UMA
        # das empresas selecionadas (dedupe natural por set — equipe mista de 2+ empresas
        # marcadas aparece UMA SÓ VEZ, não duplicada).
        grupos_ids_empresa = set()
        for d in dias_do_dia:
            if d.grupo_id in grupos_ids_empresa:
                continue
            if any((ac.colaborador.empresa or "").strip().upper() in nomes_empresas_sel
                   for ac in d.grupo.colaboradores if ac.colaborador):
                grupos_ids_empresa.add(d.grupo_id)

        # [23/09 reformulacao RDO] clima_manha/clima_tarde substituem condicao_climatica pra
        # RDOs novos — mas a coluna antiga continua NOT NULL (RDOs antigos a usam), então
        # gravamos nela também um resumo (não trava nada, só mantém compatibilidade).
        clima_manha = (request.form.get("clima_manha") or "Ensolarado").strip()
        clima_tarde = (request.form.get("clima_tarde") or "Ensolarado").strip()

        rdo_novo = RelatorioDiarioObra(
            data=data_d, planta_id=int(planta_id), condicao_climatica=clima,
            clima_manha=clima_manha, clima_tarde=clima_tarde,
            horario_inicio=(request.form.get("horario_inicio") or "07:00").strip(),
            horario_termino=(request.form.get("horario_termino") or "16:48").strip(),
            horario_intervalo_inicio=(request.form.get("horario_intervalo_inicio") or "12:00").strip(),
            horario_intervalo_fim=(request.form.get("horario_intervalo_fim") or "13:00").strip(),
            atividades_ids_json=json.dumps(list(grupos_ids_empresa)),
            percentual_medio=media,
            ocorrencias=(request.form.get("ocorrencias") or "").strip(),
            comentarios=(request.form.get("comentarios") or "").strip(),
            status="PENDENTE")
        # [23/09 segunda leva] campo "Observações" removido do form — Ocorrências e Comentários
        # cobrem o mesmo papel; a coluna observacoes continua existindo no banco, sem uso aqui.
        _marcar_autor(rdo_novo, "criado_por")
        db.session.add(rdo_novo)
        db.session.flush()  # [data] precisa do rdo_novo.id antes de gravar mão de obra/equipamentos

        # [25/09 terceira leva] grava as empresas selecionadas (RDOEmpresa — multi-seleção).
        for e in empresas_sel:
            db.session.add(RDOEmpresa(rdo_id=rdo_novo.id, fornecedor_id=e.id))

        # [23/09 segunda leva, ajustado 25/09 pra multi-empresa] MÃO DE OBRA AUTOMÁTICA: busca
        # os colaboradores das AtividadeColaborador das atividades do dia/planta, filtrados por
        # QUALQUER UMA das empresas SELECIONADAS — função vem do cadastro (Colaborador.cargo/
        # funcao), não mais digitada no form do RDO. Dedupe por colaborador.id garante que
        # alguém de equipe mista (2+ empresas marcadas) apareça UMA SÓ VEZ.
        colaboradores_vistos = set()
        for d in dias_do_dia:
            for ac in d.grupo.colaboradores:
                colab = ac.colaborador
                if not colab or colab.id in colaboradores_vistos:
                    continue
                if (colab.empresa or "").strip().upper() not in nomes_empresas_sel:
                    continue
                colaboradores_vistos.add(colab.id)
                db.session.add(RDOMaoDeObra(
                    rdo_id=rdo_novo.id, colaborador_id=colab.id,
                    funcao=colab.cargo_exib if colab.cargo_exib != "—" else None,
                    horario_entrada="07:00", horario_saida="16:48"))

        # [23/09 segunda leva, ajustado 25/09 pra multi-empresa] MAQUINÁRIO AUTOMÁTICO: só os
        # NOMES das máquinas usadas no dia, via AtividadeGrupo.maquina_horimetro. Entram máquinas
        # cuja empresa PADRÃO bate com QUALQUER UMA das selecionadas (ou sem empresa padrão
        # cadastrada — nesse caso não há como filtrar, então mostra mesmo assim).
        maquinas_vistas = set()
        for d in dias_do_dia:
            grupo = d.grupo
            if not grupo.tem_horimetro or not grupo.maquina_horimetro:
                continue
            maquina = grupo.maquina_horimetro
            if maquina.id in maquinas_vistas:
                continue
            if maquina.fornecedor_padrao_id and maquina.fornecedor_padrao_id not in ids_empresas_sel:
                continue
            maquinas_vistas.add(maquina.id)
            db.session.add(RDOEquipamento(rdo_id=rdo_novo.id, nome_livre=maquina.nome, quantidade=1))

        db.session.commit()
        flash("RDO registrado — confira o preview antes de confirmar o envio para aprovação.", "success")
        # [item 8] Preview: em vez de já cair na lista geral, mostra o RDO completo primeiro
        # (a pessoa pode ver se está tudo certo antes de considerar "pronto").
        return redirect(url_for("facilities.rdo_preview", rdo_id=rdo_novo.id))

    q = RelatorioDiarioObra.query
    if ids_permitidas:
        q = q.filter(db.or_(RelatorioDiarioObra.planta_id.in_(ids_permitidas), RelatorioDiarioObra.planta_id.is_(None)))
    itens = q.order_by(RelatorioDiarioObra.data.desc()).limit(60).all()

    eh_gestor = (current_user.is_authenticated and (getattr(current_user, "is_admin", False)
                or getattr(current_user, "is_master", False))) or getattr(colab_atual, "eh_encarregado_campo", False)

    # [23/09 segunda leva] mão de obra/maquinário agora são automáticos (ver POST acima) — o
    # combobox de colaboradores do form manual não é mais necessário; fica só o select de
    # empresas, que direciona a busca automática.
    fornecedores_disp = Fornecedor.query.filter_by(ativo=True).order_by(Fornecedor.nome_fantasia).all()

    return render_template("facilities/rdo.html", itens=itens, plantas_disp=plantas_disp,
                           hoje=date.today(), eh_gestor=eh_gestor,
                           fornecedores_disp=fornecedores_disp,
                           eh_admin=(current_user.is_authenticated and (getattr(current_user, "is_admin", False)
                                     or getattr(current_user, "is_master", False))))


@facilities_bp.route("/rdo/dados-planta")
@_rdo_required
def rdo_dados_planta():
    """[23/09 reformulacao RDO] Endpoint AJAX: dado planta_id, devolve (a) os equipamentos
    ativos cadastrados pra ela (EquipamentoTerceiro) e (b) os equipamentos+quantidades do RDO
    MAIS RECENTE daquela mesma planta (pra pré-preencher o form de um RDO novo, item 4)."""
    from flask import jsonify
    planta_id = request.args.get("planta_id")
    if not planta_id or not planta_id.isdigit():
        return jsonify(equipamentos=[], sugestoes=[])
    equipamentos = (EquipamentoTerceiro.query
                   .filter_by(planta_id=int(planta_id), ativo=True)
                   .order_by(EquipamentoTerceiro.nome).all())
    rdo_anterior = (RelatorioDiarioObra.query
                   .filter(RelatorioDiarioObra.planta_id == int(planta_id))
                   .order_by(RelatorioDiarioObra.data.desc(), RelatorioDiarioObra.id.desc())
                   .first())
    sugestoes = []
    if rdo_anterior:
        sugestoes = [{"equipamento_id": e.equipamento_id, "nome": e.nome, "quantidade": e.quantidade}
                    for e in rdo_anterior.equipamentos]
    return jsonify(equipamentos=[{"id": e.id, "nome": e.nome} for e in equipamentos],
                   sugestoes=sugestoes)


@facilities_bp.route("/rdo/<int:rdo_id>/aprovar", methods=["POST"])
@_rdo_required
def rdo_aprovar(rdo_id):
    """[item novo] Aprovação em duas etapas: um Encarregado aprova, e um Admin aprova — o RDO
    só sai de PENDENTE quando os dois tiverem aprovado.
    [fix 23/09] A ordem agora é FORÇADA: o Encarregado precisa aprovar PRIMEIRO — o Admin só
    consegue aprovar depois que a aprovação do Encarregado já existir."""
    from .almox import _colab_sessao
    r = db.session.get(RelatorioDiarioObra, rdo_id) or abort(404)
    colab_atual = _colab_sessao() or (current_user if (current_user.is_authenticated and isinstance(current_user, Colaborador)) else None)
    eh_admin = current_user.is_authenticated and (getattr(current_user, "is_admin", False) or getattr(current_user, "is_master", False))
    eh_encarregado_de_verdade = colab_atual and getattr(colab_atual, "eh_encarregado_campo", False)
    eh_encarregado = eh_admin or eh_encarregado_de_verdade
    if not eh_encarregado:
        abort(403)

    if eh_admin and not eh_encarregado_de_verdade:
        # Admin tentando aprovar — só pode se o Encarregado já tiver aprovado antes.
        if not r.aprovado_encarregado_em:
            flash("O Encarregado de Campo precisa aprovar este RDO antes do Admin.", "danger")
            return redirect(url_for("facilities.rdo_preview", rdo_id=rdo_id))
        r.aprovado_admin_em = datetime.utcnow()
        r.aprovado_admin_por = current_user.id
    if eh_encarregado_de_verdade:
        r.aprovado_encarregado_em = datetime.utcnow()
        r.aprovado_encarregado_por = colab_atual.id
    if r.totalmente_aprovado:
        r.status = "APROVADO"
    db.session.commit()
    flash("RDO aprovado." if r.totalmente_aprovado else "Sua aprovação foi registrada — aguardando a outra parte.", "success")
    return redirect(url_for("facilities.rdo"))


@facilities_bp.route("/rdo/<int:rdo_id>/pdf")
@_rdo_required
def rdo_pdf(rdo_id):
    """[item novo] Exporta o RDO em PDF — disponível mesmo pendente (não só aprovado), com
    layout Serena, fotos das atividades, observações da equipe e % de execução."""
    from flask import send_file
    from .pdf_rdo import gerar_pdf_rdo
    r = db.session.get(RelatorioDiarioObra, rdo_id) or abort(404)
    buf = gerar_pdf_rdo(r)
    nome_arquivo = f"RDO_{r.data.strftime('%Y%m%d')}_{(r.planta.nome if r.planta else 'planta').replace(' ', '_')}.pdf"
    return send_file(buf, mimetype="application/pdf", as_attachment=False, download_name=nome_arquivo)


@facilities_bp.route("/rdo/pdf-lote", methods=["POST"])
@_rdo_required
def rdo_pdf_lote():
    """[item novo] Gera um único PDF combinado com vários RDOs selecionados na lista
    (checkbox), um atrás do outro — cada um gerado com o mesmo layout do PDF individual."""
    from flask import send_file
    from io import BytesIO
    from pypdf import PdfWriter, PdfReader
    from .pdf_rdo import gerar_pdf_rdo
    ids = [int(x) for x in request.form.getlist("rdo_ids") if x.isdigit()]
    if not ids:
        flash("Selecione ao menos um RDO para baixar.", "warning")
        return redirect(url_for("facilities.rdo"))
    writer = PdfWriter()
    for rid in ids:
        r = db.session.get(RelatorioDiarioObra, rid)
        if not r:
            continue
        buf = gerar_pdf_rdo(r)
        reader = PdfReader(buf)
        for page in reader.pages:
            writer.add_page(page)
    saida = BytesIO()
    writer.write(saida)
    saida.seek(0)
    return send_file(saida, mimetype="application/pdf", as_attachment=False,
                     download_name=f"RDOs_{date.today().strftime('%Y%m%d')}.pdf")


@facilities_bp.route("/diagnostico-cloudinary")
def diagnostico_cloudinary():
    """[TEMPORÁRIO — diagnóstico] Só Admin/Master. Testa a configuração do Cloudinary DE
    VERDADE (faz um upload de teste, não só olha se a variável existe) — pra confirmar de
    uma vez por todas se CLOUDINARY_URL está configurada corretamente em produção. Isso
    explica por que as fotos continuam caindo no disco local (/uploads/...) mesmo depois
    dos avisos: se o Cloudinary nunca funcionou de verdade, toda foto sempre caiu ali,
    silenciosamente, antes dos avisos existirem."""
    if not (current_user.is_authenticated and (getattr(current_user, "is_admin", False) or getattr(current_user, "is_master", False))):
        abort(403)
    from flask import jsonify
    diagnostico = {"cloudinary_url_configurada": bool(current_app.config.get("CLOUDINARY_URL"))}
    valor = current_app.config.get("CLOUDINARY_URL") or ""
    if valor:
        # nunca expõe a chave secreta inteira — só o suficiente pra confirmar o formato
        diagnostico["formato_parece_valido"] = valor.startswith("cloudinary://") and "@" in valor
        diagnostico["comeco_do_valor"] = valor[:20] + "..." if len(valor) > 20 else valor
        # [fix] Parseia a URL manualmente e expõe cloud_name (não sensível) + os primeiros/
        # últimos caracteres da api_key e o TAMANHO do secret (sem expor o secret em si) —
        # "Invalid Signature" quase sempre significa que api_key e api_secret não são do
        # MESMO par de credenciais (ex.: colou o secret de outra conta, ou sobrou/faltou um
        # caractere ao copiar). Isso ajuda a pessoa comparar com o que está no painel do
        # Cloudinary sem eu nunca ver o secret completo.
        try:
            sem_prefixo = valor.replace("cloudinary://", "", 1)
            credenciais, cloud_name = sem_prefixo.rsplit("@", 1)
            api_key, api_secret = credenciais.split(":", 1)
            diagnostico["cloud_name_lido"] = cloud_name
            diagnostico["api_key_lida"] = api_key
            diagnostico["api_secret_tamanho"] = len(api_secret)
            diagnostico["api_secret_tem_espaco_ou_quebra_linha"] = (" " in api_secret or "\n" in api_secret or "\r" in api_secret)
            diagnostico["api_key_tem_caracteres_suspeitos"] = any(c in api_key for c in "<>\"' \n\r")
        except Exception:
            diagnostico["aviso_parse"] = "Não consegui separar a URL em partes — formato pode estar quebrado (falta @ ou :)."
    if not diagnostico["cloudinary_url_configurada"]:
        diagnostico["diagnostico"] = "CLOUDINARY_URL não está definida no ambiente do Render — toda foto vai cair no disco local (volátil)."
        return jsonify(diagnostico)
    try:
        import cloudinary
        import cloudinary.uploader
        import cloudinary.api
        from io import BytesIO
        cloudinary.config(secure=True)
        # [fix] cloudinary.api.ping() é uma checagem MAIS SIMPLES que só confirma se a
        # assinatura/credenciais batem, sem precisar de upload — se ISSO já falhar com
        # "Invalid Signature", confirma 100% que é a credencial (api_key/api_secret), não
        # algo relacionado ao upload em si (permissão de pasta, plano, etc.).
        cloudinary.api.ping()
        diagnostico["ping_funcionou"] = True
        pixel_1x1 = bytes.fromhex("47494638396101000100800000000000ffffff21f90401000000002c00000000010001000002024401003b")
        res = cloudinary.uploader.upload(BytesIO(pixel_1x1), folder="_teste_diagnostico", public_id="teste_conexao")
        diagnostico["upload_de_teste_funcionou"] = True
        diagnostico["url_gerada"] = res.get("secure_url")
        diagnostico["diagnostico"] = "Cloudinary está funcionando corretamente."
        try:
            cloudinary.uploader.destroy(res["public_id"])
        except Exception:
            pass
    except Exception as e:
        diagnostico["upload_de_teste_funcionou"] = False
        diagnostico["erro_tipo"] = type(e).__name__
        diagnostico["erro_mensagem"] = str(e)
        diagnostico["diagnostico"] = ("O Cloudinary está CONFIGURADO mas o upload de teste FALHOU — "
                                      "é por isso que as fotos caem no disco local. Veja erro_mensagem "
                                      "acima para o motivo exato (credencial errada, conta suspensa, etc.).")
    return jsonify(diagnostico)


@facilities_bp.route("/rdo/<int:rdo_id>/diagnostico-fotos")
def rdo_diagnostico_fotos(rdo_id):
    """[TEMPORÁRIO — diagnóstico] Só Admin/Master. Testa, passo a passo, por que as fotos não
    aparecem no PDF do RDO: lista as atividades vinculadas, o fotos_json de cada uma, e tenta
    baixar cada foto de verdade, reportando o erro exato se falhar. Remover depois de
    confirmado o motivo real em produção."""
    if not (current_user.is_authenticated and (getattr(current_user, "is_admin", False) or getattr(current_user, "is_master", False))):
        abort(403)
    from .pdf_rdo import _baixar_foto, _TEM_PIL
    r = db.session.get(RelatorioDiarioObra, rdo_id) or abort(404)
    diagnostico = {"pillow_disponivel": _TEM_PIL, "cloudinary_configurado": bool(current_app.config.get("CLOUDINARY_URL")),
                  "atividades": []}
    for grupo in r.atividades:
        dia_do_grupo = next((d for d in grupo.dias if d.data == r.data), None)
        item = {"titulo": grupo.titulo, "tem_dia_no_rdo": dia_do_grupo is not None}
        if dia_do_grupo:
            item["fotos_json_bruto"] = dia_do_grupo.fotos_json
            fotos_urls = []
            if dia_do_grupo.fotos_json:
                try:
                    fotos_urls = json.loads(dia_do_grupo.fotos_json)
                except (ValueError, TypeError) as e:
                    item["erro_ao_ler_json"] = str(e)
            item["fotos_testadas"] = []
            for url in fotos_urls:
                resultado = _baixar_foto(url)
                item["fotos_testadas"].append({
                    "url": url, "baixou_com_sucesso": resultado is not None,
                    "tamanho_bytes": len(resultado) if resultado else None
                })
        diagnostico["atividades"].append(item)
    from flask import jsonify
    return jsonify(diagnostico)


def _pode_editar_rdo(r, colab_atual):
    """[item 8] Regra de edição do RDO: se está PENDENTE, o Encarregado ou Admin já pode
    editar direto. Se está APROVADO, precisa que um Admin "reabra" primeiro (rdo_reabrir) —
    isso zera as duas aprovações e volta pra PENDENTE — só depois o Encarregado (ou o
    próprio Admin) consegue editar de novo."""
    eh_admin = current_user.is_authenticated and (getattr(current_user, "is_admin", False)
              or getattr(current_user, "is_master", False))
    eh_encarregado = eh_admin or getattr(colab_atual, "eh_encarregado_campo", False)
    if not eh_encarregado:
        return False
    return r.status == "PENDENTE"


@facilities_bp.route("/rdo/<int:rdo_id>/preview")
@_rdo_required
def rdo_preview(rdo_id):
    """[item 8] Preview completo do RDO — igual ao que vai pro PDF, mas na tela, pra pessoa
    confirmar antes de considerar pronto pra aprovação. Mostra também o botão de editar (se
    permitido) e de aprovar (se for gestor)."""
    from .almox import _colab_sessao
    r = db.session.get(RelatorioDiarioObra, rdo_id) or abort(404)
    colab_atual = _colab_sessao() or (current_user if (current_user.is_authenticated and isinstance(current_user, Colaborador)) else None)
    eh_gestor = (current_user.is_authenticated and (getattr(current_user, "is_admin", False)
                or getattr(current_user, "is_master", False))) or getattr(colab_atual, "eh_encarregado_campo", False)
    eh_admin = current_user.is_authenticated and (getattr(current_user, "is_admin", False) or getattr(current_user, "is_master", False))
    return render_template("facilities/rdo_preview.html", r=r, pode_editar=_pode_editar_rdo(r, colab_atual),
                           eh_gestor=eh_gestor, eh_admin=eh_admin, ausentes_do_dia=_ausentes_do_dia(r))


@facilities_bp.route("/atividade-dia/<int:dia_id>/historico")
@_rdo_required
def historico_retificacoes(dia_id):
    """[23/09] Mostra todas as edições (retificações) feitas num dia específico de atividade
    — o que o colaborador apontou originalmente, o que o Encarregado mudou, e quem mudou.
    Acessado a partir do "Ver" no RDO, clicando na atividade específica."""
    dia = db.session.get(AtividadeDia, dia_id) or abort(404)
    historico = (HistoricoRetificacao.query.filter_by(dia_id=dia_id)
                .order_by(HistoricoRetificacao.criado_em.desc()).all())
    return render_template("facilities/historico_retificacoes.html", dia=dia, historico=historico)


@facilities_bp.route("/rdo/<int:rdo_id>/editar", methods=["GET", "POST"])
@_rdo_required
def rdo_editar(rdo_id):
    """[item 8] Edita um RDO existente — só permitido enquanto PENDENTE (ver _pode_editar_rdo).
    Recalcula a % média se as atividades vinculadas ainda existirem."""
    from .almox import _colab_sessao
    r = db.session.get(RelatorioDiarioObra, rdo_id) or abort(404)
    colab_atual = _colab_sessao() or (current_user if (current_user.is_authenticated and isinstance(current_user, Colaborador)) else None)
    if not _pode_editar_rdo(r, colab_atual):
        flash("Este RDO já foi aprovado — um Admin precisa reabri-lo antes de editar.", "danger")
        return redirect(url_for("facilities.rdo_preview", rdo_id=rdo_id))

    plantas_disp, ids_permitidas = _plantas_ctx()
    if request.method == "POST":
        clima = (request.form.get("condicao_climatica") or "").strip()
        if not clima:
            flash("Condição climática é obrigatória.", "danger")
            return redirect(url_for("facilities.rdo_editar", rdo_id=rdo_id))
        r.condicao_climatica = clima
        r.horario_inicio = (request.form.get("horario_inicio") or r.horario_inicio or "07:00").strip()
        r.horario_termino = (request.form.get("horario_termino") or r.horario_termino or "16:48").strip()
        r.mao_de_obra_texto = (request.form.get("mao_de_obra_texto") or "").strip()
        r.equipamentos_texto = (request.form.get("equipamentos_texto") or "").strip()
        # [23/09 segunda leva] campo "Observações" removido da tela — não é mais gravado aqui
        # (coluna observacoes continua existindo no banco, só sem uso na UI).
        db.session.commit()
        flash("RDO atualizado.", "success")
        return redirect(url_for("facilities.rdo_preview", rdo_id=rdo_id))

    return render_template("facilities/rdo_editar.html", r=r, plantas_disp=plantas_disp)


@facilities_bp.route("/rdo/<int:rdo_id>/reabrir", methods=["POST"])
@_rdo_required
def rdo_reabrir(rdo_id):
    """[item 8] Só Admin/Master pode reabrir um RDO já aprovado — zera as duas aprovações e
    volta pra PENDENTE, liberando o Encarregado pra editar de novo."""
    r = db.session.get(RelatorioDiarioObra, rdo_id) or abort(404)
    eh_admin = current_user.is_authenticated and (getattr(current_user, "is_admin", False) or getattr(current_user, "is_master", False))
    if not eh_admin:
        abort(403)
    r.status = "PENDENTE"
    r.aprovado_encarregado_em = None
    r.aprovado_encarregado_por = None
    r.aprovado_admin_em = None
    r.aprovado_admin_por = None
    db.session.commit()
    flash("RDO reaberto — agora pode ser editado novamente.", "success")
    return redirect(url_for("facilities.rdo_preview", rdo_id=rdo_id))


@facilities_bp.route("/rdo/<int:rdo_id>/excluir", methods=["POST"])
@_rdo_required
def rdo_excluir(rdo_id):
    """[item novo] Exclui um RDO — só permitido enquanto PENDENTE. Se estiver APROVADO,
    precisa reabrir primeiro (rdo_reabrir), que zera as aprovações e volta pra PENDENTE."""
    r = db.session.get(RelatorioDiarioObra, rdo_id) or abort(404)
    from .almox import _colab_sessao
    colab_atual = _colab_sessao() or (current_user if (current_user.is_authenticated and isinstance(current_user, Colaborador)) else None)
    eh_gestor = (current_user.is_authenticated and (getattr(current_user, "is_admin", False)
                or getattr(current_user, "is_master", False))) or getattr(colab_atual, "eh_encarregado_campo", False)
    if not eh_gestor:
        abort(403)
    if r.status != "PENDENTE":
        flash("Este RDO está aprovado — reabra-o primeiro para poder excluir.", "danger")
        return redirect(url_for("facilities.rdo_preview", rdo_id=rdo_id))
    db.session.delete(r)
    db.session.commit()
    flash("RDO excluído.", "success")
    return redirect(url_for("facilities.rdo"))


@facilities_bp.route("/rdo/excluir-lote", methods=["POST"])
@_rdo_required
def rdo_excluir_lote(rdo_id=None):
    """[item novo] Exclui vários RDOs de uma vez (checkbox na lista) — mesma regra: só os
    que estiverem PENDENTE são excluídos; os aprovados são ignorados, com aviso."""
    from .almox import _colab_sessao
    colab_atual = _colab_sessao() or (current_user if (current_user.is_authenticated and isinstance(current_user, Colaborador)) else None)
    eh_gestor = (current_user.is_authenticated and (getattr(current_user, "is_admin", False)
                or getattr(current_user, "is_master", False))) or getattr(colab_atual, "eh_encarregado_campo", False)
    if not eh_gestor:
        abort(403)
    ids = [int(x) for x in request.form.getlist("rdo_ids") if x.isdigit()]
    excluidos, bloqueados = 0, 0
    for rid in ids:
        r = db.session.get(RelatorioDiarioObra, rid)
        if not r:
            continue
        if r.status != "PENDENTE":
            bloqueados += 1
            continue
        db.session.delete(r)
        excluidos += 1
    db.session.commit()
    msg = f"{excluidos} RDO(s) excluído(s)."
    if bloqueados:
        msg += f" {bloqueados} ignorado(s) por estarem aprovados (reabra antes de excluir)."
    flash(msg, "success" if excluidos else "warning")
    return redirect(url_for("facilities.rdo"))


# ============================================================================
# PAINEL DE HORÍMETROS (22/09) — todos os lançamentos, com filtro de período e total de horas
# ============================================================================

@facilities_bp.route("/painel-horimetros")
@_ver_programacao_required
def painel_horimetros():
    """[22/09] Tabela dinâmica com todos os lançamentos de horímetro — INICIO e FIM de cada
    dia de atividades com horímetro. Filtro de período (semana/mês/trimestre/semestre) +
    [23/09] filtro por MÁQUINA específica, com total de horas calculado (fim - início, por
    máquina, somado no período e já considerando o filtro de máquina se houver)."""
    periodo = request.args.get("periodo", "mes")
    maquina_filtro_id = request.args.get("maquina_id") or None
    hoje = date.today()
    if periodo == "semana":
        data_ini_filtro = hoje - timedelta(days=hoje.weekday())
    elif periodo == "trimestre":
        mes_ini = ((hoje.month - 1) // 3) * 3 + 1
        data_ini_filtro = date(hoje.year, mes_ini, 1)
    elif periodo == "semestre":
        mes_ini = 1 if hoje.month <= 6 else 7
        data_ini_filtro = date(hoje.year, mes_ini, 1)
    else:  # mes (padrão)
        data_ini_filtro = date(hoje.year, hoje.month, 1)

    q = (RegistroHorimetro.query.join(AtividadeDia, RegistroHorimetro.dia_id == AtividadeDia.id)
        .filter(AtividadeDia.data >= data_ini_filtro))
    if maquina_filtro_id:
        q = q.filter(RegistroHorimetro.maquina_id == int(maquina_filtro_id))
    registros = q.order_by(AtividadeDia.data.desc()).all()

    # total de horas: pra cada (maquina, dia), pega o par INICIO/FIM e soma (fim - inicio)
    por_dia_maquina = {}
    for r in registros:
        chave = (r.maquina_id, r.dia_id)
        por_dia_maquina.setdefault(chave, {})[r.tipo] = r.valor_horimetro
    total_horas = 0.0
    for valores in por_dia_maquina.values():
        if "INICIO" in valores and "FIM" in valores:
            total_horas += max(0.0, valores["FIM"] - valores["INICIO"])

    maquinas_disp = MaquinarioPesadoTerceiro.query.filter_by(ativo=True).order_by(MaquinarioPesadoTerceiro.nome).all()
    eh_gestor = (current_user.is_authenticated and (getattr(current_user, "is_admin", False)
                or getattr(current_user, "is_master", False)))
    return render_template("facilities/painel_horimetros.html", registros=registros, periodo=periodo,
                           total_horas=round(total_horas, 1), maquinas_disp=maquinas_disp,
                           maquina_filtro_id=int(maquina_filtro_id) if maquina_filtro_id else None,
                           data_ini_filtro=data_ini_filtro, hoje=hoje, eh_gestor=eh_gestor)


@facilities_bp.route("/painel-horimetros/<int:registro_id>/aprovar", methods=["POST"])
@_ver_programacao_required
def painel_horimetros_aprovar(registro_id):
    """[23/09] Aprovação do registro de horímetro — mesmo espírito do RDO (Encarregado ou
    Admin aprova). Aqui é aprovação única (não em 2 etapas como o RDO), já que é um registro
    simples de um valor, não um documento com múltiplas partes envolvidas."""
    registro = db.session.get(RegistroHorimetro, registro_id) or abort(404)
    from .almox import _colab_sessao
    colab_atual = _colab_sessao() or (current_user if (current_user.is_authenticated and isinstance(current_user, Colaborador)) else None)
    eh_gestor = (current_user.is_authenticated and (getattr(current_user, "is_admin", False)
                or getattr(current_user, "is_master", False))) or getattr(colab_atual, "eh_encarregado_campo", False)
    if not eh_gestor:
        abort(403)
    registro.status = "APROVADO"
    registro.aprovado_em = datetime.utcnow()
    if current_user.is_authenticated and isinstance(current_user, Colaborador):
        registro.aprovado_por_colaborador_id = current_user.id
    elif current_user.is_authenticated:
        registro.aprovado_por_usuario_id = current_user.id
    elif colab_atual:
        registro.aprovado_por_colaborador_id = colab_atual.id
    db.session.commit()
    flash("Registro de horímetro aprovado.", "success")
    return redirect(url_for("facilities.painel_horimetros"))


@facilities_bp.route("/painel-horimetros/<int:registro_id>/excluir", methods=["POST"])
@_ver_programacao_required
def painel_horimetros_excluir(registro_id):
    """[23/09] Exclui um registro de horímetro — só permitido enquanto PENDENTE (mesma regra
    do RDO: precisa estar sem aprovação pra poder excluir)."""
    registro = db.session.get(RegistroHorimetro, registro_id) or abort(404)
    from .almox import _colab_sessao
    colab_atual = _colab_sessao() or (current_user if (current_user.is_authenticated and isinstance(current_user, Colaborador)) else None)
    eh_gestor = (current_user.is_authenticated and (getattr(current_user, "is_admin", False)
                or getattr(current_user, "is_master", False))) or getattr(colab_atual, "eh_encarregado_campo", False)
    if not eh_gestor:
        abort(403)
    if registro.status == "APROVADO":
        flash("Este registro já está aprovado — não pode ser excluído.", "danger")
        return redirect(url_for("facilities.painel_horimetros"))
    db.session.delete(registro)
    db.session.commit()
    flash("Registro de horímetro excluído.", "success")
    return redirect(url_for("facilities.painel_horimetros"))


# ============================================================================
# PAINEL DE QUILOMETRAGEM — [25/09 terceira leva] espelha o Painel de Horímetros, mas sem
# filtro de "máquina" (não há cadastro de veículo — placa/modelo variam por report).
# ============================================================================

@facilities_bp.route("/painel-quilometragem")
@_ver_programacao_required
def painel_quilometragem():
    """Tabela dinâmica com todos os lançamentos de quilometragem — INICIO e FIM de cada dia de
    atividades com quilometragem_ativa. Filtro de período (semana/mês/trimestre/semestre) e
    total de KM rodado (soma de fim-início dos pares completos, por dia — sem "máquina" fixa,
    o par é identificado só pelo dia_id)."""
    periodo = request.args.get("periodo", "mes")
    hoje = date.today()
    if periodo == "semana":
        data_ini_filtro = hoje - timedelta(days=hoje.weekday())
    elif periodo == "trimestre":
        mes_ini = ((hoje.month - 1) // 3) * 3 + 1
        data_ini_filtro = date(hoje.year, mes_ini, 1)
    elif periodo == "semestre":
        mes_ini = 1 if hoje.month <= 6 else 7
        data_ini_filtro = date(hoje.year, mes_ini, 1)
    else:  # mes (padrão)
        data_ini_filtro = date(hoje.year, hoje.month, 1)

    registros = (RegistroQuilometragem.query
                .join(AtividadeDia, RegistroQuilometragem.dia_id == AtividadeDia.id)
                .filter(AtividadeDia.data >= data_ini_filtro)
                .order_by(AtividadeDia.data.desc()).all())

    # total de KM: pra cada dia (dia_id), pega o par INICIO/FIM e soma (fim - início)
    por_dia = {}
    for r in registros:
        por_dia.setdefault(r.dia_id, {})[r.tipo] = r.valor_km
    total_km = 0.0
    for valores in por_dia.values():
        if "INICIO" in valores and "FIM" in valores:
            total_km += max(0.0, valores["FIM"] - valores["INICIO"])

    eh_gestor = (current_user.is_authenticated and (getattr(current_user, "is_admin", False)
                or getattr(current_user, "is_master", False)))
    return render_template("facilities/painel_quilometragem.html", registros=registros, periodo=periodo,
                           total_km=round(total_km, 1), data_ini_filtro=data_ini_filtro, hoje=hoje,
                           eh_gestor=eh_gestor)


@facilities_bp.route("/painel-quilometragem/<int:registro_id>/aprovar", methods=["POST"])
@_ver_programacao_required
def painel_quilometragem_aprovar(registro_id):
    """Aprovação do registro de quilometragem — mesmo espírito do painel de horímetros."""
    registro = db.session.get(RegistroQuilometragem, registro_id) or abort(404)
    from .almox import _colab_sessao
    colab_atual = _colab_sessao() or (current_user if (current_user.is_authenticated and isinstance(current_user, Colaborador)) else None)
    eh_gestor = (current_user.is_authenticated and (getattr(current_user, "is_admin", False)
                or getattr(current_user, "is_master", False))) or getattr(colab_atual, "eh_encarregado_campo", False)
    if not eh_gestor:
        abort(403)
    registro.status = "APROVADO"
    registro.aprovado_em = datetime.utcnow()
    if current_user.is_authenticated and isinstance(current_user, Colaborador):
        registro.aprovado_por_colaborador_id = current_user.id
    elif current_user.is_authenticated:
        registro.aprovado_por_usuario_id = current_user.id
    elif colab_atual:
        registro.aprovado_por_colaborador_id = colab_atual.id
    db.session.commit()
    flash("Registro de quilometragem aprovado.", "success")
    return redirect(url_for("facilities.painel_quilometragem"))


@facilities_bp.route("/painel-quilometragem/<int:registro_id>/excluir", methods=["POST"])
@_ver_programacao_required
def painel_quilometragem_excluir(registro_id):
    """Exclui um registro de quilometragem — só permitido enquanto PENDENTE."""
    registro = db.session.get(RegistroQuilometragem, registro_id) or abort(404)
    from .almox import _colab_sessao
    colab_atual = _colab_sessao() or (current_user if (current_user.is_authenticated and isinstance(current_user, Colaborador)) else None)
    eh_gestor = (current_user.is_authenticated and (getattr(current_user, "is_admin", False)
                or getattr(current_user, "is_master", False))) or getattr(colab_atual, "eh_encarregado_campo", False)
    if not eh_gestor:
        abort(403)
    if registro.status == "APROVADO":
        flash("Este registro já está aprovado — não pode ser excluído.", "danger")
        return redirect(url_for("facilities.painel_quilometragem"))
    db.session.delete(registro)
    db.session.commit()
    flash("Registro de quilometragem excluído.", "success")
    return redirect(url_for("facilities.painel_quilometragem"))
