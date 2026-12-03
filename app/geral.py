from flask import Blueprint, render_template, redirect, url_for, request, flash, current_app, jsonify
from flask_login import login_required, current_user

from .extensions import db
from .models import Sugestao
from .emails import enviar_email
from .util import cnpj_valido, so_digitos

geral_bp = Blueprint("geral", __name__)


@geral_bp.route("/faq")
@login_required
def faq():
    return render_template("geral/faq.html")


@geral_bp.route("/novidades")
@login_required
def novidades():
    return render_template("geral/novidades.html")


@geral_bp.route("/sugerir", methods=["GET", "POST"])
@login_required
def sugerir():
    if request.method == "POST":
        texto = request.form.get("texto", "").strip()
        if texto:
            sugestao = Sugestao(texto=texto)
            from .facilities import _marcar_autor
            _marcar_autor(sugestao, "autor")
            db.session.add(sugestao)
            db.session.commit()
            enviar_email(current_app.config.get("ADMIN_EMAIL"), "Nova sugestão de melhoria",
                         f"{current_user.nome} sugeriu:\n\n{texto}")
            flash("Obrigado! Sua sugestão foi enviada. 💡", "success")
            return redirect(url_for("geral.sugerir"))
        flash("Escreva sua sugestão.", "warning")
    return render_template("geral/sugerir.html")


# [03/12 #65] Proxy de consulta de CNPJ (BrasilAPI). Passa pelo backend pra: validar o CNPJ
# (14 dígitos + dígitos verificadores) antes de gastar a chamada externa, exigir login, evitar
# problema de CORS/CSP no navegador e padronizar a resposta/erros. Nunca levanta exceção pro
# front: devolve JSON {ok: bool, ...}. O teste REAL depende de rede externa (no sandbox só mock).
BRASILAPI_CNPJ_URL = "https://brasilapi.com.br/api/cnpj/v1/{cnpj}"


@geral_bp.route("/cnpj/<cnpj>")
@login_required
def consulta_cnpj(cnpj):
    import requests
    d = so_digitos(cnpj)
    if not cnpj_valido(d):
        return jsonify(ok=False, erro="CNPJ inválido — confira os 14 dígitos."), 400
    try:
        r = requests.get(BRASILAPI_CNPJ_URL.format(cnpj=d), timeout=6,
                         headers={"Accept": "application/json", "User-Agent": "SIGA"})
    except requests.Timeout:
        return jsonify(ok=False, erro="A consulta demorou demais — preencha manualmente."), 504
    except requests.RequestException:
        return jsonify(ok=False, erro="Serviço de consulta indisponível — preencha manualmente."), 502
    if r.status_code in (400, 404):
        return jsonify(ok=False, erro="CNPJ não encontrado na base pública."), 404
    if r.status_code != 200:
        return jsonify(ok=False, erro="Serviço de consulta indisponível — preencha manualmente."), 502
    try:
        j = r.json()
    except ValueError:
        return jsonify(ok=False, erro="Resposta inválida do serviço de consulta."), 502
    tel = (j.get("ddd_telefone_1") or "").strip()
    dados = {
        "cnpj": d,
        "razao_social": (j.get("razao_social") or "").strip().upper(),
        "nome_fantasia": (j.get("nome_fantasia") or "").strip().upper(),
        "cep": so_digitos(j.get("cep")),
        "logradouro": ((j.get("descricao_tipo_de_logradouro") or "") + " " + (j.get("logradouro") or "")).strip().upper()
                      if j.get("logradouro") else "",
        "numero": (j.get("numero") or "").strip(),
        "complemento": (j.get("complemento") or "").strip().upper(),
        "bairro": (j.get("bairro") or "").strip().upper(),
        "cidade": (j.get("municipio") or "").strip().upper(),
        "estado": (j.get("uf") or "").strip().upper(),
        "telefone": tel,
        "email": (j.get("email") or "").strip().lower(),
        "situacao": (j.get("descricao_situacao_cadastral") or "").strip(),
    }
    return jsonify(ok=True, dados=dados)
