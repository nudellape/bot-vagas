"""Comentário curto da IA (Gemini) para as vagas novas que vão virar alerta.

Divisão de trabalho:
- as REGRAS do bot (analise.py) fazem tudo que é decisão: filtro, nota de 0 a 100, alertas;
- a IA só recebe esses resultados prontos + o texto da vaga e escreve 1 ou 2 frases:
  o que a vaga pede e um ponto do perfil que combina (ou o que falta).

Se não houver GEMINI_API_KEY, ou se a IA falhar depois de 3 tentativas, o alerta sai igual, sem comentário.
A IA nunca muda nota, status nem filtro.
"""
from __future__ import annotations

import logging
import os
import re
import time

import requests

log = logging.getLogger(__name__)

URL = "https://generativelanguage.googleapis.com/v1beta/models/{modelo}:generateContent"
COLUNA = "Comentário IA"

PROMPT = """Você ajuda uma pessoa a decidir se vale se candidatar a uma vaga.
Escreva em português do Brasil, no máximo 2 frases curtas (até 45 palavras no total).
Frase 1: o que a vaga pede de mais importante.
Frase 2: um ponto do perfil que combina com a vaga, ou o que falta, se faltar algo claro.

Regras:
- Use SÓ o que está nos dados abaixo. Se a descrição não diz algo, não invente.
- Não repita a nota nem diga se deve ou não se candidatar: a nota já foi calculada.
- Não use gênero para a pessoa (nada de "candidata"/"candidato", "a estudante"/"o estudante").
- Sem emojis, sem listas, sem markdown.

PERFIL:
{perfil}

VAGA:
Empresa: {empresa}
Título: {titulo}
Local: {cidade} · {modalidade}
Carga horária: {carga}
Nota calculada pelas regras: {nota}/100 ({detalhe})
Alertas das regras: {alertas}
Descrição (trecho):
{descricao}
"""


def _cfg(cfg: dict) -> dict:
    return cfg.get("ia") or {}


def gerar_comentario(dados: dict, cfg: dict, session=None, tentativas: int = 3, pausa: float = 2.0) -> str:
    """Devolve o comentário, ou "" se não houver chave ou se a IA falhar."""
    chave = os.getenv("GEMINI_API_KEY")
    c = _cfg(cfg)
    if not chave or c.get("ativo") is False:
        return ""
    s = session or requests
    prompt = PROMPT.format(perfil=str(c.get("perfil", "")).strip(), **dados)
    corpo = {"contents": [{"parts": [{"text": prompt}]}],
             "generationConfig": {"temperature": 0.3, "maxOutputTokens": 300}}
    modelos = c.get("modelos") or ["gemini-flash-latest"]
    for modelo in modelos:
        for n in range(1, tentativas + 1):
            try:
                r = s.post(URL.format(modelo=modelo), json=corpo, timeout=40,
                           headers={"x-goog-api-key": chave, "Content-Type": "application/json"})
                if r.status_code == 404:  # modelo não existe mais: tenta o próximo da lista
                    log.warning("IA: modelo %s não encontrado", modelo)
                    break
                r.raise_for_status()
                texto = _extrair(r.json())
                if texto:
                    return texto
                log.warning("IA: resposta vazia (%s, tentativa %d)", modelo, n)
            except Exception as e:  # noqa: BLE001
                log.warning("IA: falha (%s, tentativa %d): %s", modelo, n, e)
            if n < tentativas:
                time.sleep(pausa * n)
        else:
            return ""  # 3 tentativas falharam num modelo que existe: desiste, alerta sai sem comentário
    return ""


def _extrair(resp: dict) -> str:
    try:
        partes = resp["candidates"][0]["content"]["parts"]
    except (KeyError, IndexError, TypeError):
        return ""
    texto = " ".join(p.get("text", "") for p in partes if isinstance(p, dict)).strip()
    texto = re.sub(r"[*_#`]", "", texto)          # tira markdown que escapar
    texto = re.sub(r"\s+", " ", texto)
    return texto[:400]


def _dados(linha: dict) -> dict:
    return {
        "empresa": linha.get("Empresa", ""), "titulo": linha.get("Vaga", ""),
        "cidade": linha.get("Cidade", ""), "modalidade": linha.get("Modalidade", ""),
        "carga": linha.get("Carga horária", ""), "nota": linha.get("Nota", ""),
        "detalhe": str(linha.get("Detalhe da nota", ""))[:400],
        "alertas": linha.get("Alertas") or "nenhum",
        "descricao": str(linha.get("_descricao") or linha.get("Trecho") or "não informada")[:2500],
    }


def comentar_novas(novas: list[dict], descricoes: dict[str, str], cfg: dict, session=None) -> int:
    """Escreve o comentário nas linhas novas com nota >= limiar (as que viram alerta).
    Mexe nas próprias linhas, então o comentário vai para a planilha, o site e o Telegram.
    Devolve quantas receberam comentário."""
    if not os.getenv("GEMINI_API_KEY") or _cfg(cfg).get("ativo") is False:
        return 0
    limiar = int(cfg["perfil"]["limiar_alerta"])
    maximo = int(_cfg(cfg).get("max_por_rodada", 10))
    alvo = sorted((r for r in novas if int(r.get("Nota") or 0) >= limiar), key=lambda r: -int(r["Nota"]))[:maximo]
    feitos = 0
    for r in alvo:
        dados = _dados({**r, "_descricao": descricoes.get(r.get("ID", ""), "")})
        texto = gerar_comentario(dados, cfg, session)
        if texto:
            r[COLUNA] = texto
            feitos += 1
    log.info("IA: %d de %d vaga(s) comentada(s)", feitos, len(alvo))
    return feitos
