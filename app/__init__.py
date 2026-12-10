import os
from datetime import datetime

from flask import Flask, send_from_directory, session, redirect, url_for, request
from sqlalchemy import inspect, text

from .extensions import db, login_manager, csrf, migrate
from .models import Usuario, TipoMaterial
from .seed_data import TIPOS_PADRAO


def _light_migrate():
    """Adiciona colunas novas que ainda não existem (não apaga dados).
    [fix CRÍTICO 23/09] Antes, um ALTER TABLE que falhasse (por qualquer motivo — corrida
    entre workers do Gunicorn subindo ao mesmo tempo e tentando adicionar a mesma coluna,
    nome reservado, tipo incompatível) derrubava a exceção pra fora do loop inteiro, sem
    commitar NADA — inclusive colunas de tabelas que viriam depois na ordem do loop, mesmo
    sem relação nenhuma com o erro. Isso explica RDOs (e outras tabelas) continuarem faltando
    colunas novas mesmo depois de várias entregas — bastava UM erro em QUALQUER tabela pra
    travar a migração inteira daquele worker. Agora cada coluna é isolada num commit próprio
    com seu try/except: uma falha isolada (ex.: outro worker já criou a coluna um instante
    antes) não impede as demais colunas, de qualquer tabela, de serem migradas."""
    insp = inspect(db.engine)
    for table in db.metadata.sorted_tables:
        if not insp.has_table(table.name):
            continue
        existentes = {c["name"] for c in insp.get_columns(table.name)}
        for col in table.columns:
            if col.name not in existentes:
                tipo = col.type.compile(dialect=db.engine.dialect)
                try:
                    db.session.execute(text(f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" {tipo}'))
                    db.session.commit()
                except Exception:
                    db.session.rollback()
    # Roadmap 19.11 — a coluna 'tarefas' dos Perfis cresceu (lista completa passa de 400 chars).
    # No Postgres, amplia varchar(400) -> TEXT (idempotente). SQLite não precisa (não impõe tamanho).
    if db.engine.dialect.name == "postgresql" and insp.has_table("almox_papeis"):
        try:
            db.session.execute(text('ALTER TABLE almox_papeis ALTER COLUMN tarefas TYPE TEXT'))
            db.session.commit()
        except Exception:
            db.session.rollback()
    # [fix 23/09] comentarios.autor_id era NOT NULL desde a criação original da tabela — agora
    # o autor é gravado em autor_usuario_id/autor_colaborador_id (colunas novas), então
    # autor_id nunca mais é preenchido. Sem relaxar o NOT NULL aqui, TODO comentário novo
    # falharia com IntegrityError (mesmo com as colunas novas já migradas corretamente).
    if insp.has_table("comentarios"):
        colunas_comentarios = insp.get_columns("comentarios")
        autor_id_col = next((c for c in colunas_comentarios if c["name"] == "autor_id"), None)
        if autor_id_col is not None and not autor_id_col.get("nullable", True):
            try:
                if db.engine.dialect.name == "postgresql":
                    db.session.execute(text('ALTER TABLE comentarios ALTER COLUMN autor_id DROP NOT NULL'))
                    db.session.commit()
                else:
                    # SQLite não suporta ALTER COLUMN DROP NOT NULL — só usado no ambiente de
                    # teste local; em produção (Postgres) o ramo acima já resolve de verdade.
                    db.session.execute(text("PRAGMA foreign_keys=off"))
                    db.session.execute(text(
                        "CREATE TABLE comentarios_novo (id INTEGER PRIMARY KEY, "
                        "solicitacao_id INTEGER NOT NULL, autor_id INTEGER, "
                        "autor_usuario_id INTEGER, autor_colaborador_id INTEGER, "
                        "texto TEXT NOT NULL, criado_em DATETIME)"))
                    db.session.execute(text("INSERT INTO comentarios_novo SELECT * FROM comentarios"))
                    db.session.execute(text("DROP TABLE comentarios"))
                    db.session.execute(text("ALTER TABLE comentarios_novo RENAME TO comentarios"))
                    db.session.execute(text("PRAGMA foreign_keys=on"))
                    db.session.commit()
            except Exception:
                db.session.rollback()
    # Fornecedores antigos com 'nome' nulo/vazio quebram telas que ordenam por nome
    # (Coletas próprias, Histórico de preços). Preenche a partir de fantasia/razão/email.
    if insp.has_table("fornecedores") and "nome" in {c["name"] for c in insp.get_columns("fornecedores")}:
        try:
            db.session.execute(text(
                "UPDATE fornecedores SET nome = "
                "COALESCE(NULLIF(nome, ''), NULLIF(nome_fantasia, ''), "
                "NULLIF(razao_social, ''), NULLIF(email, ''), 'SEM NOME') "
                "WHERE nome IS NULL OR nome = ''"))
            db.session.commit()
        except Exception:
            db.session.rollback()
    for table in db.metadata.sorted_tables:
        if insp.has_table(table.name) and "ativo" in {c["name"] for c in insp.get_columns(table.name)}:
            db.session.execute(text(f'UPDATE "{table.name}" SET ativo = TRUE WHERE ativo IS NULL'))
    db.session.commit()
    # Coluna "aprovacao" recém-criada (item 145): registros antigos = 'aprovado' (não somem das listas).
    for tabela in ("fornecedores", "transportadoras"):
        if insp.has_table(tabela) and "aprovacao" in {c["name"] for c in insp.get_columns(tabela)}:
            db.session.execute(text(f"UPDATE \"{tabela}\" SET aprovacao = 'aprovado' WHERE aprovacao IS NULL"))
    db.session.commit()
    # Roadmap §3 — papel RONDA foi removido. Usuários antigos com 'ronda' passam a 'almoxarifado'
    # (mantêm acesso ao módulo; as tarefas de campo agora são do "Colaborador diverso" via QR).
    if insp.has_table("usuarios"):
        try:
            db.session.execute(text("UPDATE usuarios SET papel = 'almoxarifado' WHERE papel = 'ronda'"))
            db.session.commit()
        except Exception:
            db.session.rollback()
    # Etapa 2.5 — garante exatamente UM Admin Master. Se ninguém for master ainda,
    # elege antonio.carvalho@srna.co (ou o primeiro admin) como master.
    if insp.has_table("usuarios") and "is_master" in {c["name"] for c in insp.get_columns("usuarios")}:
        try:
            from .models import Usuario as _U
            db.session.execute(text("UPDATE usuarios SET is_master = FALSE WHERE is_master IS NULL"))
            db.session.commit()
            if _U.query.filter_by(is_master=True).first() is None:
                alvo = (_U.query.filter_by(email="antonio.carvalho@srna.co").first()
                        or _U.query.filter_by(papel="admin").order_by(_U.id).first())
                if alvo:
                    alvo.papel = "admin"
                    alvo.is_master = True
                    db.session.commit()
        except Exception:
            db.session.rollback()
    # Garante que o link aceite URLs longas (ex.: Mercado Livre) no PostgreSQL.
    if db.engine.dialect.name == "postgresql":
        try:
            db.session.execute(text('ALTER TABLE solicitacoes ALTER COLUMN link_similar TYPE TEXT'))
            db.session.commit()
        except Exception:
            db.session.rollback()
        # O email do fornecedor passou a ser opcional (item 145: cadastro pendente vindo do
        # relatório de carga não tem e-mail). A tabela antiga foi criada com NOT NULL —
        # remove essa restrição para não quebrar o INSERT do cadastro pendente.
        try:
            db.session.execute(text('ALTER TABLE fornecedores ALTER COLUMN email DROP NOT NULL'))
            db.session.commit()
        except Exception:
            db.session.rollback()
        # Solicitante: solicitante_id apontava só p/ usuarios; colaborador que cria caía no id de
        # outro usuário. Agora usa snapshot (solicitante_nome) + solicitante_colab_id; solicitante_id
        # deixa de ser NOT NULL.
        try:
            db.session.execute(text('ALTER TABLE solicitacoes ALTER COLUMN solicitante_id DROP NOT NULL'))
            db.session.commit()
        except Exception:
            db.session.rollback()
        # [10/12 agenda] atividade FIXA/da agenda pode não ter duração: a tabela antiga criou
        # duracao_dias_uteis como NOT NULL (o modelo já diz nullable). Relaxa a restrição.
        try:
            db.session.execute(text('ALTER TABLE sf_atividades_grupo ALTER COLUMN duracao_dias_uteis DROP NOT NULL'))
            db.session.commit()
        except Exception:
            db.session.rollback()
    # Backfill: todos os cadastros em MAIÚSCULAS (item 88). Idempotente.
    _maiusculas_cadastros(insp)
    _migrar_solicitante_nome()
    # Unificação Fornecedores/Empresas (item 150). Aditiva e idempotente.
    _unificar_empresas_fornecedores(insp)


def _unificar_empresas_fornecedores(insp):
    """Item 150 — unifica Empresas dentro de Fornecedores, de forma ADITIVA e sem risco:
    - fornecedores existentes viram is_fornecedor=True (backfill dos NULL);
    - cada Empresa vira um Fornecedor com is_empresa_interna=True (se ainda não migrada);
    - Usuario.empresa_fornecedor_id é populado a partir do empresa_id antigo.
    Nada é apagado nem renumerado — os vínculos antigos continuam existindo.
    Em qualquer falha, faz rollback e não aplica (deixa como estava)."""
    from .models import Empresa, Fornecedor, Usuario
    try:
        cols_forn = {c["name"] for c in insp.get_columns("fornecedores")}
        if "is_fornecedor" not in cols_forn or "is_empresa_interna" not in cols_forn:
            return  # colunas ainda não existem neste boot; próximo boot aplica

        # 1) fornecedores sem papel definido = fornecedores de verdade
        db.session.execute(text(
            "UPDATE fornecedores SET is_fornecedor = TRUE WHERE is_fornecedor IS NULL"))
        db.session.execute(text(
            "UPDATE fornecedores SET is_empresa_interna = FALSE WHERE is_empresa_interna IS NULL"))
        db.session.commit()

        if not insp.has_table("empresas"):
            return

        # 2) cada Empresa vira um Fornecedor-empresa-interna (se ainda não existe um com esse nome)
        mapa = {}   # empresa_id -> fornecedor_id
        for emp in Empresa.query.all():
            nome = (emp.nome or "").strip()
            if not nome:
                continue
            # já migrada? procura fornecedor com mesmo nome marcado como empresa interna
            existente = (Fornecedor.query
                         .filter(Fornecedor.is_empresa_interna.is_(True))
                         .filter((Fornecedor.razao_social == nome) | (Fornecedor.nome_fantasia == nome))
                         .first())
            if existente:
                mapa[emp.id] = existente.id
                continue
            novo = Fornecedor(razao_social=nome, nome_fantasia=nome,
                              is_fornecedor=False, is_empresa_interna=True,
                              aprovacao="aprovado", ativo=bool(getattr(emp, "ativo", True)),
                              usa_email=False)
            db.session.add(novo)
            db.session.flush()   # garante o id sem fechar a transação
            mapa[emp.id] = novo.id
        db.session.commit()

        # 3) popula Usuario.empresa_fornecedor_id a partir do empresa_id antigo
        cols_user = {c["name"] for c in insp.get_columns("usuarios")}
        if "empresa_fornecedor_id" in cols_user:
            for u in Usuario.query.filter(Usuario.empresa_id.isnot(None)).all():
                if u.empresa_fornecedor_id is None and u.empresa_id in mapa:
                    u.empresa_fornecedor_id = mapa[u.empresa_id]
            db.session.commit()
    except Exception:
        db.session.rollback()
        import logging
        logging.getLogger(__name__).exception("Falha na unificação Empresas/Fornecedores (item 150) — mantido estado anterior")


def _maiusculas_cadastros(insp):
    """Converte para maiúsculas os cadastros já existentes (só altera o que precisa)."""
    alvos = [
        ("empresas", ["nome"]),
        ("usuarios", ["nome"]),
        ("tipos_material", ["nome"]),
        ("atividades", ["nome"]),
        ("cidades", ["nome", "uf"]),
        ("transportadoras", ["nome"]),
        ("fornecedores", ["razao_social", "nome_fantasia", "contato_nome"]),
    ]
    for tabela, colunas in alvos:
        if not insp.has_table(tabela):
            continue
        existentes = {c["name"] for c in insp.get_columns(tabela)}
        for col in colunas:
            if col not in existentes:
                continue
            try:
                db.session.execute(text(
                    f'UPDATE "{tabela}" SET "{col}" = UPPER("{col}") '
                    f'WHERE "{col}" IS NOT NULL AND "{col}" <> UPPER("{col}")'))
                db.session.commit()
            except Exception:
                db.session.rollback()


def _seed_tipos():
    """Cria os tipos de material padrão se ainda não existirem (idempotente)."""
    existentes = {t.nome for t in TipoMaterial.query.all()}
    novos = [TipoMaterial(nome=n) for n in TIPOS_PADRAO if n not in existentes]
    if novos:
        db.session.add_all(novos)
        db.session.commit()


def _seed_almox():
    """Popula o módulo Almoxarifado na primeira vez (idempotente).
    - Extintores: 246 reais extraídos da planilha CONTROLE_DE_EXTINTORES_DMA.
    - Chaves: poucas de exemplo (não havia base real).
    - Colaboradores: vazio (sem base real ainda)."""
    from datetime import datetime as _dt
    from .models import Extintor, Chave, QuadroChave
    import secrets
    try:
        if Extintor.query.first() is None:
            from .seed_extintores import EXTINTORES_SEED
            novos = []
            for e in EXTINTORES_SEED:
                val = None
                if e.get("validade"):
                    try:
                        val = _dt.strptime(e["validade"], "%Y-%m-%d").date()
                    except ValueError:
                        val = None
                novos.append(Extintor(codigo=e["codigo"], predio=e["predio"], local=e["local"],
                                      tipo=e["tipo"], classe=e["classe"], validade=val,
                                      status="No Local", ativo=True))
            db.session.add_all(novos)
            db.session.commit()
        # Quadros de Chave padrão (localizadores)
        if QuadroChave.query.first() is None:
            db.session.add_all([QuadroChave(nome=n) for n in
                                ["QUADRO DE CHAVES — D6", "QUADRO DE CHAVES — MIR", "QUADRO DE CHAVES — SEPN"]])
            db.session.commit()
        if Chave.query.first() is None:
            qd6 = QuadroChave.query.filter(QuadroChave.nome.like("%D6%")).first()
            qmir = QuadroChave.query.filter(QuadroChave.nome.like("%MIR%")).first()
            exemplo = [
                Chave(descricao="SALA FRIA D6", quadro_chave_id=qd6.id if qd6 else None, status="Disponível"),
                Chave(descricao="CONTAINER MIR", quadro_chave_id=qmir.id if qmir else None, status="Disponível"),
                Chave(descricao="GALPÃO D6", quadro_chave_id=qd6.id if qd6 else None, status="Disponível"),
            ]
            db.session.add_all(exemplo)
            db.session.commit()
        # Backfill do QR individual das chaves que ainda não têm
        faltando = Chave.query.filter((Chave.qr_uid.is_(None)) | (Chave.qr_uid == "")).all()
        if faltando:
            usados = {c.qr_uid for c in Chave.query.all() if c.qr_uid}
            for c in faltando:
                uid = "CH-" + secrets.token_hex(4).upper()
                while uid in usados:
                    uid = "CH-" + secrets.token_hex(4).upper()
                usados.add(uid)
                c.qr_uid = uid
            db.session.commit()
        # Papel de colaborador padrão "COLABORADOR DIVERSO" com todas as tarefas de campo
        from .models import PapelColaborador, Colaborador, TAREFAS_COLABORADOR
        if PapelColaborador.query.filter(db.func.upper(PapelColaborador.nome) == "COLABORADOR DIVERSO").first() is None:
            todas = ",".join(k for k, _ in TAREFAS_COLABORADOR)
            db.session.add(PapelColaborador(nome="COLABORADOR DIVERSO", tarefas=todas))
            db.session.commit()
        # Backfill dos colaboradores existentes: papel, cargo (do funcao) e QR
        cols = Colaborador.query.all()
        if cols:
            usados_c = {c.qr_uid for c in cols if c.qr_uid}
            mudou = False
            for c in cols:
                if not c.papel:
                    c.papel = "COLABORADOR DIVERSO"; mudou = True
                if not c.cargo and c.funcao:
                    c.cargo = c.funcao; mudou = True
                if not c.qr_uid:
                    uid = "COL-" + secrets.token_hex(4).upper()
                    while uid in usados_c:
                        uid = "COL-" + secrets.token_hex(4).upper()
                    usados_c.add(uid); c.qr_uid = uid; mudou = True
            if mudou:
                db.session.commit()
        # Etapa material — local padrão "Estocagem Temporária"
        from .models import LocalAlmox as _Loc, ProdutoAlmox as _Prod
        if _Loc.query.filter_by(temporaria=True).first() is None:
            db.session.add(_Loc(nome="ESTOCAGEM TEMPORÁRIA", temporaria=True))
            db.session.commit()
        temp = _Loc.query.filter_by(temporaria=True).first()
        sem_local = _Prod.query.filter(_Prod.local_id.is_(None)).all()
        if sem_local and temp:
            for p in sem_local:
                p.local_id = temp.id
            db.session.commit()
        from .models import Extintor as _Ext
        exts = _Ext.query.all()
        if exts:
            usados_e = {e.qr_uid for e in exts if e.qr_uid}
            mud_e = False
            for e in exts:
                if not e.qr_uid:
                    uid = "EXT-" + secrets.token_hex(4).upper()
                    while uid in usados_e:
                        uid = "EXT-" + secrets.token_hex(4).upper()
                    usados_e.add(uid); e.qr_uid = uid; mud_e = True
                if not e.situacao:
                    e.situacao = "NO_PRAZO"; mud_e = True
            if mud_e:
                db.session.commit()
    except Exception:
        db.session.rollback()
        import logging
        logging.getLogger(__name__).exception("Falha no seed do módulo Almoxarifado — mantido estado anterior")


def _seed_perfis_padrao():
    """Garante Perfis de acesso equivalentes aos papéis antigos, com as permissões certas.
    Anti-lockout: colaboradores que têm o papel antigo (ex.: ALMOXARIFADO) passam a bater
    com um Perfil que JÁ concede o acesso equivalente. Se o Perfil existir mas estiver VAZIO,
    é preenchido (o Antonio pode ajustar depois). Perfis já configurados NÃO são tocados."""
    from .models import PapelColaborador
    padrao = {
        "ADMIN": ["perm_total"],
        "ALMOXARIFADO": ["perm_modulo_almox", "perm_chaves", "perm_extintores",
                          "perm_colaboradores", "perm_solicitar", "perm_cadastros",
                          "perm_relatorios", "perm_cotacao", "perm_aprovar", "perm_perfis"],
        "SOLICITANTE": ["perm_solicitar"],
        "VISUALIZADOR": [],
        "COLABORADOR DIVERSO": ["perm_solicitar"],
    }
    for nome, perms in padrao.items():
        pf = PapelColaborador.query.filter(db.func.upper(PapelColaborador.nome) == nome).first()
        if pf is None:
            db.session.add(PapelColaborador(nome=nome, tarefas=",".join(perms), ativo=True))
        elif not (pf.tarefas or "").strip():   # existe mas está vazio -> preenche o equivalente
            pf.tarefas = ",".join(perms)
    db.session.commit()


def _seed_fabricantes():
    """Cria alguns fabricantes comuns se a tabela estiver vazia (o Antonio cadastra o resto)."""
    from .models import Fabricante
    if Fabricante.query.count() > 0:
        return
    for nome in ["3M", "CISER", "SIEMENS", "WEG", "PADO", "TRAMONTINA"]:
        db.session.add(Fabricante(nome=nome, ativo=True))
    db.session.commit()


def _migrar_solicitante_nome():
    """Backfill do nome do solicitante (snapshot). Antes, colaborador que criava solicitação caía no
    id de um usuário qualquer. Usa o log de sistema (AlmoxLog '#<id>: criada') como fonte confiável do
    autor; para registros antigos sem log, cai no usuário vinculado. Idempotente (só onde nome é nulo)."""
    import re
    from .models import Solicitacao, AlmoxLog
    try:
        pend = Solicitacao.query.filter(Solicitacao.solicitante_nome.is_(None)).all()
        if not pend:
            return
        mapa = {}
        for lg in AlmoxLog.query.filter(AlmoxLog.categoria == "Solicitação").all():
            m = re.match(r"#(\d+):\s*criada", (lg.detalhe or ""))
            if m and lg.autor_nome:
                mapa[int(m.group(1))] = lg.autor_nome
        n = 0
        for s in pend:
            nome = mapa.get(s.id)
            if not nome and s.solicitante_id and s.solicitante:
                nome = s.solicitante.nome
            if nome:
                s.solicitante_nome = nome
                n += 1
        if n:
            db.session.commit()
    except Exception:
        db.session.rollback()


def _migrar_estoque_localizador():
    """Converte o estoque atual (saldo + localizador_id no produto) para EstoqueLocalizador.
    Idempotente: só cria a linha se o produto ainda não tem NENHUMA linha de estoque por localizador.
    Não apaga saldo/localizador_id antigos (ficam como espelho de segurança)."""
    from .models import ProdutoAlmox, EstoqueLocalizador
    try:
        produtos = ProdutoAlmox.query.all()
    except Exception:
        return
    criadas = 0
    for p in produtos:
        ja_tem = EstoqueLocalizador.query.filter_by(produto_id=p.id).first()
        if ja_tem is not None:
            continue
        if (p.saldo or 0) == 0 and not p.localizador_id:
            continue  # nada a migrar
        db.session.add(EstoqueLocalizador(produto_id=p.id, localizador_id=p.localizador_id,
                                          quantidade=p.saldo or 0))
        criadas += 1
    if criadas:
        db.session.commit()


def _migrar_planta_padrao():
    """[135] Separação por planta: TODO dado já existente vai para "Delta Maranhão" (decisão de Antonio —
    Delta Piauí começa vazio). Idempotente: só preenche o que ainda está None/sem vínculo.
    Não remove nem altera registros que já tenham planta_id definido (proteção contra rodar 2x)."""
    from .models import (Planta, Solicitacao, Notinha, Chave, Extintor, ProdutoAlmox,
                         Usuario, Colaborador, UsuarioPlanta, ColaboradorPlanta)
    try:
        planta_ma = Planta.query.filter(Planta.nome.ilike("%maranh%")).first()
    except Exception:
        return  # tabela ainda não existe nesta execução (primeiro boot) — próximo boot resolve
    if planta_ma is None:
        planta_ma = Planta(nome="Delta Maranhão", ativo=True)
        db.session.add(planta_ma)
        db.session.commit()

    # 1) registros operacionais sem planta -> Delta Maranhão
    for Modelo in (Solicitacao, Notinha, Chave, Extintor, ProdutoAlmox):
        try:
            Modelo.query.filter(Modelo.planta_id.is_(None)).update(
                {Modelo.planta_id: planta_ma.id}, synchronize_session=False)
        except Exception:
            db.session.rollback()
    db.session.commit()

    # 2) usuarios/colaboradores existentes sem NENHUM vinculo de planta -> vincula a Delta Maranhão
    try:
        ids_ja_vinc = {up.usuario_id for up in UsuarioPlanta.query.all()}
        for u in Usuario.query.all():
            if u.id not in ids_ja_vinc:
                db.session.add(UsuarioPlanta(usuario_id=u.id, planta_id=planta_ma.id))
        ids_ja_vinc_c = {cp.colaborador_id for cp in ColaboradorPlanta.query.all()}
        for c in Colaborador.query.all():
            if c.id not in ids_ja_vinc_c:
                db.session.add(ColaboradorPlanta(colaborador_id=c.id, planta_id=planta_ma.id))
        db.session.commit()
    except Exception:
        db.session.rollback()


def _migrar_pendencias_orfas():
    """[R31] Resolve automaticamente pendencias de etiqueta abertas cujo extintor JA ESTA INATIVO
    (desativado antes desta correcao existir). Idempotente: so mexe nas que ainda estao abertas."""
    from .models import PendenciaEtiqueta, Extintor
    try:
        orfas = (PendenciaEtiqueta.query
                 .join(Extintor, Extintor.id == PendenciaEtiqueta.extintor_id)
                 .filter(PendenciaEtiqueta.resolvida.is_(False), Extintor.ativo.is_(False))
                 .all())
        for p in orfas:
            p.resolvida = True
            p.resolvida_em = datetime.utcnow()
            p.resolvida_por = "sistema (migração: extintor já estava inativo)"
        if orfas:
            db.session.commit()
    except Exception:
        db.session.rollback()


def create_app():
    app = Flask(__name__)
    app.config.from_object("config.Config")

    db.init_app(app)
    login_manager.init_app(app)
    csrf.init_app(app)
    migrate.init_app(app, db)

    login_manager.login_view = "auth.login"
    login_manager.login_message = "Faça login para continuar."

    @app.template_filter("fromjson")
    def _fromjson(valor):
        """[item 7] Filtro Jinja pra ler campos *_json (fotos, etc.) direto no template,
        sem precisar passar a lista já decodificada em toda rota que renderiza."""
        import json as _json
        if not valor:
            return []
        try:
            return _json.loads(valor)
        except (ValueError, TypeError):
            return []

    @login_manager.user_loader
    def load_user(uid):
        from .models import Colaborador
        s = str(uid)
        if s.startswith("C:"):
            return db.session.get(Colaborador, int(s[2:]))
        if s.startswith("U:"):
            return db.session.get(Usuario, int(s[2:]))
        # sessões antigas (sem prefixo) = Usuario
        try:
            return db.session.get(Usuario, int(s))
        except (TypeError, ValueError):
            return None

    from .auth import auth_bp
    from .solicitante import sol_bp
    from .admin import admin_bp
    from .almox import almox_bp
    from .geral import geral_bp
    from .notinhas import notinhas_bp
    from .relatorios import relatorios_bp
    from .facilities import facilities_bp
    from .agenda import agenda_bp  # [10/12 agenda]

    app.register_blueprint(auth_bp)
    app.register_blueprint(sol_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(almox_bp)
    app.register_blueprint(geral_bp)
    app.register_blueprint(notinhas_bp)
    app.register_blueprint(relatorios_bp)
    app.register_blueprint(facilities_bp)
    app.register_blueprint(agenda_bp)  # [10/12 agenda]

    @app.route("/uploads/<path:nome>")
    def uploads(nome):
        return send_from_directory(app.config["UPLOAD_FOLDER"], nome)

    from flask import redirect, abort
    from .models import STATUS, STATUS_LABEL, Solicitacao

    @app.errorhandler(413)
    def _upload_grande(e):
        # Substitui a tela crua "Request Entity Too Large" por um aviso claro.
        from flask import request, redirect, flash, url_for
        limite_mb = app.config["MAX_CONTENT_LENGTH"] // (1024 * 1024)
        flash(f"Os arquivos enviados passaram do limite de {limite_mb} MB por envio. "
              f"Envie menos fotos de uma vez (ou fotos menores) e tente novamente.", "warning")
        # volta para a tela de onde veio, se der; senão para o início
        destino = request.referrer or url_for("auth.index")
        return redirect(destino), 303

    @app.route("/r/<int:sid>")
    def link_curto(sid):
        s = db.session.get(Solicitacao, sid)
        if not s or not s.link_similar:
            abort(404)
        return redirect(s.link_similar)

    @app.context_processor
    def inject_status():
        ctx = {"STATUS": STATUS, "STATUS_LABEL": STATUS_LABEL}
        from flask_login import current_user
        if current_user.is_authenticated and current_user.is_admin:
            ctx["n_aprovacoes"] = Solicitacao.query.filter_by(status="AGUARDANDO_APROVACAO").count()
            ctx["n_cotacao"] = Solicitacao.query.filter_by(status="AGUARDANDO_ENVIO_COTACAO").count()
            # item 150: cadastros (fornecedores/empresas) ativos sem CNPJ = precisam ser completados
            from .models import Fornecedor
            try:
                ctx["n_cadastros_incompletos"] = (Fornecedor.query
                    .filter(Fornecedor.ativo.is_(True))
                    .filter((Fornecedor.cnpj.is_(None)) | (Fornecedor.cnpj == ""))
                    .count())
            except Exception:
                ctx["n_cadastros_incompletos"] = 0
            # notificações do almoxarifado (classificar OPEX/CAPEX, NF sem cadastro, baixa de inventário)
            try:
                from .models import NotificacaoAlmox
                ctx["n_notif_almox"] = NotificacaoAlmox.query.filter_by(lida=False).count()
            except Exception:
                ctx["n_notif_almox"] = 0
        return ctx

    @app.context_processor
    def inject_planta_ativa():
        """[136] Planta ativa da sessao + lista de plantas do usuario (para o seletor no topo)."""
        from flask_login import current_user
        ctx = {"planta_ativa": None, "plantas_disponiveis": [], "pode_trocar_planta": False}
        try:
            if not current_user.is_authenticated:
                return ctx
            plantas = list(getattr(current_user, "plantas", []) or [])
            pode_ver_outras = bool(getattr(current_user, "pode_ver_outras_plantas", False))
            if pode_ver_outras:
                from .models import Planta
                plantas = Planta.query.filter_by(ativo=True).order_by(Planta.nome).all()
            ctx["plantas_disponiveis"] = plantas
            ctx["pode_trocar_planta"] = pode_ver_outras or len(plantas) > 1
            pid = session.get("planta_ativa_id")
            ativa = None
            if pid:
                ativa = next((p for p in plantas if p.id == pid), None)
            if ativa is None and plantas:
                ativa = plantas[0]
                session["planta_ativa_id"] = ativa.id
            ctx["planta_ativa"] = ativa
        except Exception:
            pass
        return ctx

    @app.route("/trocar-planta/<int:planta_id>", methods=["POST"])
    def trocar_planta(planta_id):
        """[136] Troca a planta ativa da sessao (so entre plantas permitidas para o usuario)."""
        from flask_login import current_user
        from .models import Planta
        if not current_user.is_authenticated:
            return redirect(url_for("auth.login"))
        permitidas = list(getattr(current_user, "plantas", []) or [])
        if getattr(current_user, "pode_ver_outras_plantas", False):
            permitidas = Planta.query.filter_by(ativo=True).all()
        if any(p.id == planta_id for p in permitidas):
            session["planta_ativa_id"] = planta_id
        return redirect(request.referrer or url_for("almox.home"))

    @app.context_processor
    def inject_pendencias_extintor():
        ctx = {"n_pend_extintor": 0}
        from flask_login import current_user
        try:
            if current_user.is_authenticated and getattr(current_user, "pode_extintores", False):
                from .models import Extintor, PendenciaEtiqueta
                irregulares = Extintor.query.filter(
                    Extintor.ativo.is_(True),
                    Extintor.situacao.in_(["IRREGULAR", "ATENCAO", "EM_RECARGA", "PRONTO_REPO"])).count()
                etiqueta = PendenciaEtiqueta.query.filter_by(resolvida=False).count()
                ctx["n_pend_extintor"] = irregulares
                ctx["n_pend_etiqueta"] = etiqueta
        except Exception:
            pass
        return ctx

    with app.app_context():
        os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
        db.create_all()
        _light_migrate()
        _seed_tipos()
        _seed_almox()
        _seed_perfis_padrao()
        _seed_fabricantes()
        _migrar_estoque_localizador()
        _migrar_planta_padrao()
        _migrar_pendencias_orfas()
        try:
            from .facilities import _promover_falhas_vencidas
            _promover_falhas_vencidas()
        except Exception:
            pass

    return app
