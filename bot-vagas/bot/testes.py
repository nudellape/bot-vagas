"""Testes e etapas com prazo, lidos da aba "Testes" (escrita pelo Apps Script a partir do Gmail).

Cada linha: Chave, Programa, Etapa, Prazo (AAAA-MM-DD), Hora, Link do teste, E-mail, Recebido em, Agenda.
O robô manda esses prazos para o site e avisa no Telegram quando faltam 3 dias ou menos.
"""
from __future__ import annotations

import html
import json
import logging
import os
from datetime import date

log = logging.getLogger(__name__)


def _data(s) -> date | None:
    try:
        return date.fromisoformat(str(s).strip()[:10])
    except ValueError:
        return None


def normalizar(linhas: list[dict], hoje: date, dias_passados: int = 3) -> list[dict]:
    """Rows -> sorted list of upcoming deadlines (and the ones that ended in the last few days)."""
    vistos, out = set(), []
    for r in linhas:
        d = _data(r.get("Prazo"))
        if not d or (hoje - d).days > dias_passados:
            continue
        chave = str(r.get("Chave") or f"{r.get('Programa')}|{r.get('Etapa')}|{d}")
        if chave in vistos:
            continue
        vistos.add(chave)
        out.append({
            "programa": str(r.get("Programa") or "").strip(),
            "etapa": str(r.get("Etapa") or "").strip(),
            "prazo": d.isoformat(),
            "hora": str(r.get("Hora") or "").strip(),
            "link": str(r.get("Link do teste") or "").strip(),
            "email": str(r.get("E-mail") or "").strip(),
            "dias": (d - hoje).days,
        })
    return sorted(out, key=lambda t: (t["prazo"], t["hora"] or "23:59"))


ARQUIVO = os.path.join(os.path.dirname(__file__), "..", "dados", "testes.json")


def _do_arquivo() -> list[dict]:
    """Rows saved in the repo (read from Gmail by hand before the script is updated)."""
    try:
        with open(ARQUIVO, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


def ler(cfg: dict, hoje: date) -> list[dict]:
    sid, cred = os.getenv("SHEET_ID"), os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")
    if not (sid and cred):
        return []
    extra = _do_arquivo()
    try:
        import gspread
        from google.oauth2.service_account import Credentials

        creds = Credentials.from_service_account_info(
            json.loads(cred), scopes=["https://www.googleapis.com/auth/spreadsheets"])
        try:
            aba = gspread.authorize(creds).open_by_key(sid).worksheet((cfg.get("testes") or {}).get("aba", "Testes"))
        except gspread.WorksheetNotFound:
            return normalizar(extra, hoje)  # script not updated yet
        testes = normalizar(aba.get_all_records() + extra, hoje)
        log.info("testes: %d prazos na aba", len(testes))
        return testes
    except Exception as e:  # noqa: BLE001 - extra info: failure only goes to the log
        log.warning("testes não lidos: %s", e)
        return normalizar(extra, hoje)


def quando(dias: int) -> str:
    return {0: "HOJE", 1: "amanhã"}.get(dias, f"em {dias} dias")


def texto_telegram(testes: list[dict], antecedencia: int = 3) -> str:
    """Section for the daily message: deadlines from today up to `antecedencia` days ahead."""
    perto = [t for t in testes if 0 <= t["dias"] <= antecedencia]
    if not perto:
        return ""
    linhas = [f"\n<b>⏰ Testes e etapas com prazo ({len(perto)})</b>"]
    for t in perto:
        hora = f" às {t['hora']}" if t["hora"] else ""
        alvo = t["link"] or t["email"]
        nome = html.escape(f"{t['etapa']} · {t['programa']}")
        nome = f'<a href="{html.escape(alvo)}">{nome}</a>' if alvo else nome
        d = date.fromisoformat(t["prazo"]).strftime("%d/%m")
        linhas.append(f"• <b>{quando(t['dias'])}</b> ({d}{hora}): {nome}")
    linhas.append("Se já fez, pode ignorar.")
    return "\n".join(linhas)
