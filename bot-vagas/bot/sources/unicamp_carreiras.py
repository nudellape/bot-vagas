"""Fonte: Central de Oportunidades do Unicamp Carreiras (sistema.carreiras.unicamp.br).

O site só abre com o login de Nu, e o robô nunca guarda senha. Por isso as vagas são
copiadas com Nu logado no navegador e salvas em dados/unicamp_carreiras.json:
    [{"codigo", "titulo", "empresa", "cidade", "coletado_em"}]
Esta fonte só lê o arquivo. As vagas valem por `dias` depois da coleta e passam pelos
mesmos filtros de região e área. O link pede login: a vaga se acha pelo código.
"""
from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta

from ..models import Vaga

ARQUIVO = os.path.join(os.path.dirname(__file__), "..", "..", "dados", "unicamp_carreiras.json")
LINK = "https://sistema.carreiras.unicamp.br/HSgpCentralOportunidades.aspx"
VERIFICACAO = ("Unicamp Carreiras: entre com o seu login, abra Central de Oportunidades > "
               "Todas Oportunidades e procure o código {codigo}")


def vagas_das_linhas(linhas: list[dict], hoje: date, dias: int = 21) -> list[Vaga]:
    out = []
    limite = hoje - timedelta(days=dias)
    for r in linhas:
        cod, titulo = str(r.get("codigo", "")).strip(), str(r.get("titulo", "")).strip()
        if not (cod and titulo):
            continue
        try:
            coletado = datetime.strptime(str(r.get("coletado_em", ""))[:10], "%Y-%m-%d").date()
        except ValueError:
            coletado = None
        if coletado and coletado < limite:
            continue
        cidade = str(r.get("cidade", "")).strip()
        remoto = cidade.lower() == "remoto"
        out.append(Vaga(
            id=f"unicamp:{cod}",
            fonte="Unicamp Carreiras",
            empresa=str(r.get("empresa", "")).strip() or "não informada",
            titulo=titulo,
            cidade="" if remoto else cidade,
            estado="SP" if cidade and not remoto else "",
            modalidade="remoto" if remoto else "",
            descricao=str(r.get("descricao", "")).strip(),
            publicada_em=coletado.isoformat() if coletado else "",
            link=LINK,
            tipo="estágio",
            verificacao=VERIFICACAO.format(codigo=cod),
        ))
    return out


def coletar(cfg: dict, session=None):
    """Returns (vagas, avisos, fontes_ok, ids). Never marks anything closed: the file is a snapshot."""
    c = cfg.get("unicamp_carreiras") or {}
    if not c.get("ativo", True) or not os.getenv("SHEET_ID"):
        return [], [], set(), set()  # local runs and tests stay deterministic
    try:
        with open(ARQUIVO, encoding="utf-8") as f:
            vagas = vagas_das_linhas(json.load(f), date.today(), int(c.get("dias", 21)))
    except (OSError, ValueError) as e:
        return [], [f"Unicamp Carreiras: {e}"], set(), set()
    return vagas, [], set(), {v.id for v in vagas}
