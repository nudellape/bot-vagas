"""Testes offline (sem internet): simulam respostas da Gupy."""
from datetime import date

import pytest

from bot import analise, main, registro
from bot.models import Vaga
from bot.sources import gupy

HOJE = date(2026, 11, 17)
CFG = main.carregar_config()


def job(id_, name, city="Campinas", wt="hybrid", desc="", pub="2026-11-14", prazo="2026-11-30",
        tipo="vacancy_type_internship", empresa="Empresa X"):
    return {"id": id_, "name": name, "careerPageName": empresa, "city": city, "state": "São Paulo",
            "workplaceType": wt, "description": desc, "publishedDate": pub + "T10:00:00.000Z",
            "applicationDeadline": prazo + "T00:00:00.000Z" if prazo else None,
            "jobUrl": f"https://x.gupy.io/job/{id_}", "type": tipo}


class FakeResp:
    def __init__(self, data):
        self._d = data
    def raise_for_status(self):
        pass
    def json(self):
        return self._d


class FakeSession:
    """Devolve os jobs só para a primeira consulta de cada cidade; o resto vem vazio."""
    def __init__(self, jobs, falhar=False):
        self.jobs, self.falhar, self.chamadas = jobs, falhar, 0
    def get(self, url, params=None, **kw):
        self.chamadas += 1
        if self.falhar:
            raise ConnectionError("simulado")
        if "gupy" not in url:
            return FakeResp({"content": [], "totalFound": 0, "data": []})
        if params.get("offset", 0) == 0 and params.get("city") == "Campinas" and params["jobName"] == "estágio":
            return FakeResp({"data": self.jobs, "pagination": {"total": len(self.jobs)}})
        return FakeResp({"data": [], "pagination": {"total": 0}})


@pytest.fixture(autouse=True)
def sem_pausa(monkeypatch):
    monkeypatch.setattr(gupy.time, "sleep", lambda *_: None)


# ---------------------------------------------------------------- nota

def test_vaga_ideal_tem_nota_alta():
    v = gupy._to_vaga(job(1, "Estágio em Planejamento e PMO", desc=(
        "Requisitos: cursando Engenharia Agrícola, Produção ou áreas afins. Formatura entre 2027 e 2028. "
        "Excel avançado e Power BI. Jornada de 30 horas semanais. Bolsa de R$ 2.200,00, vale-transporte, "
        "assistência médica. Programa de estágio com mentoria e treinamento.")))
    analise.pontuar(v, CFG, HOJE)
    assert v.nota >= 90, v.detalhe_nota
    assert v.carga_horaria == "30h/semana"
    assert "R$ 2.200,00" in v.bolsa_beneficios
    assert v.alertas == []
    assert v.recente


def test_curso_desconhecido_fica_no_meio_e_estagio_tem_jornada_legal():
    v = gupy._to_vaga(job(2, "Estágio em Supply Chain", desc="Atuar com fornecedores."))
    analise.pontuar(v, CFG, HOJE)
    assert "Curso 13/25 (DESCONHECIDO" in v.detalhe_nota
    assert "Jornada 15/15 (estágio: por lei até 30h semanais)" in v.detalhe_nota
    assert 55 <= v.nota <= 75


def test_formatura_incompativel_gera_alerta():
    v = gupy._to_vaga(job(3, "Estágio em Dados", desc="Formatura prevista até dezembro de 2027. Engenharias."))
    analise.pontuar(v, CFG, HOJE)
    assert any("formatura até 2027" in a for a in v.alertas)


def test_curso_listado_sem_engenharia_gera_alerta():
    v = gupy._to_vaga(job(4, "Estágio Financeiro", desc="Cursando Administração, Economia ou Contábeis."))
    analise.pontuar(v, CFG, HOJE)
    assert any("Curso" in a for a in v.alertas)


def test_40h_penaliza_jornada():
    v = gupy._to_vaga(job(5, "Estágio Qualidade", desc="Horário: 8 horas por dia."))
    analise.pontuar(v, CFG, HOJE)
    assert "Jornada 3/15" in v.detalhe_nota


def test_bi_nao_casa_com_biologia_e_intern_nao_casa_com_interno():
    assert analise.eh_estagio(Vaga(id="a", fonte="t", empresa="", titulo="Analista Interno", tipo="vacancy_type_effective")) is False
    assert analise.eh_estagio(Vaga(id="b", fonte="t", empresa="", titulo="Data Intern", tipo="")) is True
    from bot.text import contains_any
    assert contains_any("estagio em biologia", ["bi"]) == []
    assert contains_any("estagio em bi e dados", ["bi"]) == ["bi"]


# ------------------------------------------------------- pipeline + registro

def test_fluxo_completo_csv(tmp_path, monkeypatch):
    monkeypatch.setenv("CSV_PATH", str(tmp_path / "vagas.csv"))
    monkeypatch.setitem(CFG, "programas_destaque", [])  # only Gupy in this flow
    jobs = [
        job(10, "Estágio em Melhoria Contínua", desc="Engenharias. 6 horas por dia."),
        job(10, "Estágio em Melhoria Contínua", desc="Engenharias. 6 horas por dia."),       # duplicata
        job(11, "Analista de Dados Pleno", tipo="vacancy_type_effective"),                     # não é estágio
        job(12, "Estágio em Logística", city="Recife", wt="on-site"),                          # fora da região
        job(13, "Estágio Sustentabilidade", pub="2026-09-01"),                                 # antiga, mas a Gupy só lista abertas: entra
        job(14, "Estágio em Operações", city="Paulínia", wt="on-site", desc="30 horas semanais."),
    ]
    brutas, erros, ok = main.coletar_tudo(CFG, FakeSession(jobs))
    assert erros == [] and "gupy:" in ok
    vagas, ids = main.processar(brutas, CFG, HOJE)
    assert sorted(v.id for v in vagas) == ["gupy:10", "gupy:13", "gupy:14"]

    reg = registro.abrir_registro()
    linhas, novas, mud = registro.mesclar(reg.ler(), vagas, ok, "2026-11-17", ids)
    reg.gravar(linhas)
    assert len(novas) == 3 and all(r["Status"] == "nova" for r in novas)

    # Nu marca uma candidatura; no dia seguinte a vaga 14 some e a 10 continua
    lidas = reg.ler()
    for r in lidas:
        if r["ID"] == "gupy:14":
            r["Status"] = "candidatura enviada"
            r["Minhas notas"] = "enviei dia 17"
    reg.gravar(lidas)

    brutas2, _, ok2 = main.coletar_tudo(CFG, FakeSession([jobs[0], job(15, "Estágio PMO")]))
    vagas2, ids2 = main.processar(brutas2, CFG, HOJE)
    linhas2, novas2, mud2 = registro.mesclar(reg.ler(), vagas2, ok2, "2026-11-18", ids2)
    reg.gravar(linhas2)
    por_id = {r["ID"]: r for r in reg.ler()}

    assert [r["ID"] for r in novas2] == ["gupy:15"]                       # só a nova é alertada
    assert por_id["gupy:14"]["Status"] == "candidatura enviada"           # status de Nu preservado
    assert por_id["gupy:14"]["Minhas notas"] == "enviei dia 17"
    assert por_id["gupy:14"]["Verificação"].startswith("não listada")
    assert por_id["gupy:10"]["Data da descoberta"] == "2026-11-17"        # descoberta original mantida
    assert any("saiu da fonte" in m for m in mud2)


def test_falha_de_fonte_nao_encerra_vagas(tmp_path, monkeypatch):
    monkeypatch.setenv("CSV_PATH", str(tmp_path / "vagas.csv"))
    reg = registro.abrir_registro()
    v = gupy._to_vaga(job(20, "Estágio Dados"))
    analise.pontuar(v, CFG, HOJE)
    linhas, _, _ = registro.mesclar([], [v], {"gupy:"}, "2026-11-17")
    reg.gravar(linhas)

    brutas, erros, ok = main.coletar_tudo(CFG, FakeSession([], falhar=True))
    assert erros and "gupy:" not in ok
    linhas2, _, mud = registro.mesclar(reg.ler(), [], ok, "2026-11-18")
    assert linhas2[0]["Status"] == "nova" and mud == []


def test_texto_do_alerta():
    from bot import alertas
    r = registro.vaga_para_linha(analise.pontuar(gupy._to_vaga(job(30, "Estágio <PMO>")), CFG, HOJE), "2026-11-17")
    r["Nota"] = 80
    t = alertas.montar_texto([r], ["X: prazo mudou"], [], 55, "17/11/2026")
    assert "&lt;PMO&gt;" in t and "Mudanças" in t
    assert alertas.montar_texto([], [], [], 55, "17/11/2026") is None


# ------------------------------------------------------ Agrobase e FAPESP

RSS = b"""<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"
 xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel>
<item><title>Est\xc3\xa1gio em agricultura de precis\xc3\xa3o \xe2\x80\x93 Jaguari\xc3\xbana/SP</title>
<link>https://www.agrobase.com.br/estagios/?p=40001</link><guid>https://www.agrobase.com.br/estagios/?p=40001</guid>
<pubDate>Mon, 16 Nov 2026 10:00:00 +0000</pubDate>
<content:encoded><![CDATA[<p>Empresa: Fazenda Modelo</p><p>Cursando Engenharia Agr\xc3\xadcola. 6 horas por dia.</p>]]></content:encoded></item>
<item><title>Est\xc3\xa1gio em vendas \xe2\x80\x93 Cuiab\xc3\xa1/MT</title><link>https://x/?p=2</link>
<pubDate>Mon, 16 Nov 2026 10:00:00 +0000</pubDate></item>
<item><title>Est\xc3\xa1gio antigo \xe2\x80\x93 Campinas/SP</title><link>https://x/?p=3</link>
<pubDate>Mon, 01 Sep 2026 10:00:00 +0000</pubDate></item>
</channel></rss>"""


def test_agrobase_le_feed_filtra_cidade_e_data():
    from bot.sources import agrobase
    alvo = {"campinas", "jaguariuna", "paulinia"}
    vagas = agrobase.ler_feed(RSS, False, alvo, HOJE, 21)
    assert [v.cidade for v in vagas] == ["Jaguariúna"]
    v = vagas[0]
    assert v.id == "agrobase:40001" and v.empresa == "Fazenda Modelo"
    assert v.titulo == "Estágio em agricultura de precisão" and v.verificacao.startswith("NÃO CONFIRMADA")
    analise.pontuar(v, CFG, HOJE)
    assert "Engenharia Agrícola citada" == v.cursos_aceitos and v.carga_horaria == "6h/dia"


LISTA = """<div><a href="/iniciacao-cientifica-em-agricultura-digital-na-unicamp/59001">Iniciação científica em
agricultura digital na Unicamp</a><a href="/pos-doutorado-em-fisica-na-usp/59002">Pós-doutorado em física na USP</a>
<a href="https://agencia.fapesp.br/treinamento-tecnico-na-unicamp-de-limeira/59003">Treinamento técnico na Unicamp de Limeira</a></div>"""
_PRAZO_FAPESP = __import__("datetime").date.today() + __import__("datetime").timedelta(days=20)
NOTICIA = f"""<html><body><h1>Iniciação científica em agricultura digital na Unicamp</h1><p>10 de novembro de 2026</p>
<p>Uma vaga de iniciação científica está disponível na Feagri-Unicamp. As inscrições vão até {_PRAZO_FAPESP:%d/%m/%Y}.</p>
<p>Mais informações em: www.fapesp.br/oportunidades/9901/.</p></body></html>"""


def test_fapesp_listagem_e_noticia(monkeypatch):
    from bot.sources import fapesp
    monkeypatch.setattr(fapesp.time, "sleep", lambda *_: None)

    class R:
        def __init__(s, t): s.text = t; s.status_code = 200
        def raise_for_status(s): pass

    class S:
        def get(s, url, **k):
            return R(LISTA if "/oportunidades" in url else NOTICIA)

    vagas, avisos, ok, ids = fapesp.coletar({**CFG, "fapesp": {"paginas": 1}}, S())
    assert len(vagas) == 1 and ok == set()
    v = vagas[0]
    assert v.cidade == "Campinas" and v.prazo == _PRAZO_FAPESP.isoformat() and v.publicada_em == "2026-11-10"
    assert v.link == "https://www.fapesp.br/oportunidades/9901/" and v.id == "fapesp:9901"
    assert analise.eh_estagio(v)


def test_empregos_de_entrada_e_exclusoes():
    ok = gupy._to_vaga(job(50, "Assistente Administrativo Financeiro", tipo="vacancy_type_effective",
                           desc="Ensino superior completo. 44 horas semanais."))
    senior = gupy._to_vaga(job(51, "Analista de Dados Sênior", tipo="vacancy_type_effective"))
    aprendiz = gupy._to_vaga(job(52, "Jovem Aprendiz Administrativo", tipo="vacancy_type_apprentice"))
    assert analise.eh_alvo(ok, CFG) and not analise.eh_alvo(senior, CFG) and not analise.eh_alvo(aprendiz, CFG)
    analise.pontuar(ok, CFG, HOJE)
    assert analise.tipo_vaga(ok) == "Emprego"
    assert any("CLT" in a for a in ok.alertas) and any("graduação completa" in a for a in ok.alertas)
    assert registro.vaga_para_linha(ok, "2026-11-17")["Tipo"] == "Emprego"


def test_agrobase_ignora_bolsas_e_empresas_nao_confundem():
    from bot import painel
    from bot.sources import agrobase
    rss = RSS.replace(b"Est\xc3\xa1gio em agricultura", b"Bolsa de inicia\xc3\xa7\xc3\xa3o cient\xc3\xadfica em agricultura")
    assert agrobase.ler_feed(rss, False, {"jaguariuna"}, HOJE, 21) == []
    linhas = [{"Empresa": "Shellfish Ltda", "Vaga": "x", "Nota": 50, "Status": "nova", "Verificação": "aberta"}]
    assert painel._conta(linhas, ["shell"]) == (0, 0)


def test_vigia_detecta_linhas_novas(tmp_path):
    from bot import vigia

    class R:
        def __init__(s, t): s.text = t
        def raise_for_status(s): pass

    class S:
        def __init__(s, t): s.t = t
        def get(s, url, **k): return R(s.t)

    pag = [{"nome": "OMC", "url": "https://x/estagio", "cidade": "Valinhos"}]
    dia1 = "<html><body><h1>Carreiras</h1><p>Programa de estágio 2026 encerrado</p><script>var vaga=1</script></body></html>"
    dia2 = dia1.replace("</body>", "<p>Inscrições abertas: Programa de Estágio 2027, 30h semanais</p></body>")
    est1, mud1, res1 = vigia.verificar(pag, {}, "17/11/2026", S(dia1))
    assert mud1 == [] and res1[0]["situacao"] == "primeira leitura"
    vigia.gravar_estado(est1, caminho=str(tmp_path / "v.json"))
    est2, mud2, res2 = vigia.verificar(pag, vigia.ler_estado(caminho=str(tmp_path / "v.json")), "18/11/2026", S(dia2))
    assert len(mud2) == 1 and "2027" in mud2[0] and res2[0]["mudou_em"] == "18/11/2026"
    _, mud3, res3 = vigia.verificar(pag, est2, "19/11/2026", S(dia2))
    assert mud3 == [] and res3[0]["situacao"] == "sem novidades" and res3[0]["mudou_em"] == "18/11/2026"
    _, _, res4 = vigia.verificar(pag, {}, "19/11/2026", S("<div id=root></div>"))
    assert "JavaScript" in res4[0]["situacao"]


ALERTA = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>Google Alert</title>
<entry><title type="html">&lt;b&gt;Programa de Estágio&lt;/b&gt; 2027 Solvay Paulínia: inscrições abertas</title>
<link href="https://www.google.com/url?rct=j&amp;sa=t&amp;url=https://www.solvay.com/pt-br/estagio-2027&amp;ct=ga"/>
<published>2026-11-16T10:00:00Z</published>
<content type="html">A Solvay abriu o &lt;b&gt;programa de estágio&lt;/b&gt; em Paulínia. Inscrições até 05/12.</content></entry>
<entry><title type="html">Jovem aprendiz em Campinas</title><link href="https://www.google.com/url?url=https://x.com/a"/>
<published>2026-11-16T10:00:00Z</published><content type="html">estágio jovem aprendiz</content></entry>
<entry><title type="html">Programa de estágio encerrado Campinas</title><link href="https://www.google.com/url?url=https://x.com/b"/>
<published>2026-10-01T10:00:00Z</published><content type="html">inscrições até 10/10</content></entry>
</feed>""".encode()


def test_google_alertas():
    from bot.sources import alertas_google
    vagas = alertas_google.ler_feed(ALERTA, ["Campinas", "Paulínia"], "", HOJE)
    assert len(vagas) == 1
    v = vagas[0]
    assert v.link == "https://www.solvay.com/pt-br/estagio-2027" and v.cidade == "Paulínia"
    assert v.prazo == "2026-12-05" and v.empresa == "solvay.com" and analise.eh_alvo(v, CFG)
    assert analise.tipo_vaga(v) == "Programa de estágio"


def test_exclusoes_fora_do_perfil():
    def v(t):
        return gupy._to_vaga(job(1, t, tipo="vacancy_type_effective"))
    assert not analise.eh_alvo(v("AGENTE OPERAÇÕES LEVES (MANOBRISTA/ASSISTENTE)"), CFG)
    assert not analise.eh_alvo(v("Vendedora Interna"), CFG)
    assert not analise.eh_alvo(v("Operador de Caixa"), CFG)
    assert analise.eh_alvo(v("Analista de Fluxo de Caixa Jr"), CFG)
    assert analise.eh_alvo(v("Analista Plan Estoque JR"), CFG)
    assert analise.eh_alvo(gupy._to_vaga(job(2, "Estágio em Liderança e Processos")), CFG)


def test_datas_numericas_e_json_publico(tmp_path):
    import json
    from datetime import datetime
    from bot.registro import br_para_iso
    from bot.site import gerar_site
    assert br_para_iso(46343) == "2026-11-17" and br_para_iso("46343") == "2026-11-17"
    assert br_para_iso("20/11/2026") == "2026-11-20" and br_para_iso("não divulgado") == "não divulgado"
    L = [{"ID": "a", "Nota": 80, "Status": "candidatura enviada", "Vaga": "x", "Data da descoberta": 46343,
          "Prazo": 46346, "Verificação": "aberta"},
         {"ID": "b", "Nota": 70, "Status": "descartada", "Vaga": "y", "Verificação": "aberta"}]
    gerar_site(L, [], [], datetime(2026, 11, 18), str(tmp_path / "index.html"))
    d = json.loads((tmp_path / "vagas.json").read_text(encoding="utf-8"))
    assert [v["id"] for v in d["vagas"]] == ["a"]
    v = d["vagas"][0]
    assert v["status"] == "" and v["descoberta"] == "2026-11-17" and v["prazo"] == "2026-11-20"


def test_dados_neutros_no_json(tmp_path):
    import json
    from datetime import datetime
    from bot.site import gerar_site
    v = gupy._to_vaga(job(77, "Assistente de Planejamento e Qualidade", tipo="vacancy_type_effective", desc=(
        "Cursando Engenharia de Produção ou Mecânica. Formatura entre 2027 e 2028. 40 horas semanais. "
        "Indicadores em Power BI, apoio à qualidade e melhoria contínua. Ensino superior completo desejável.")))
    analise.pontuar(v, CFG, HOJE)
    assert v.horas_semana == 40 and v.curso_categoria == "amplo" and v.formatura_exigida == "2027-2028"
    assert {"Dados e BI", "Qualidade", "Planejamento e projetos", "Processos e melhoria contínua"} <= set(v.areas)
    assert all("2028" not in a or "Pede formatura" in a for a in v.alertas_gerais)   # nada do perfil de Nu
    assert not any("dez/2028" in a for a in v.alertas_gerais)
    linha = registro.vaga_para_linha(v, "2026-11-17")
    linha["Status"] = "nova"
    gerar_site([linha], [], [], datetime(2026, 11, 18), str(tmp_path / "index.html"))
    d = json.loads((tmp_path / "vagas.json").read_text(encoding="utf-8"))["vagas"][0]
    assert d["horas_semana"] == 40 and d["curso_categoria"] == "amplo" and d["formatura_exigida"] == "2027-2028"
    assert "Qualidade" in d["areas"] and d["trecho"].startswith("Cursando Engenharia")
    assert any("CLT" in a for a in d["alertas_gerais"]) and d["pts_aprendizado"] >= 4
    assert d["nota"] == v.nota


def test_emprego_so_entra_com_area_no_titulo():
    cfg = CFG
    assert not analise.emprego_na_area("Assistente de Churrasqueiro", cfg)
    assert not analise.emprego_na_area("Assistente de Loja", cfg)
    assert analise.emprego_na_area("Assistente Administrativo", cfg)
    assert analise.emprego_na_area("Analista Jr de Planejamento", cfg)
    assert analise.emprego_na_area("Trainee 2027", cfg)
    assert not analise.emprego_na_area("Processo Seletivo 2027", cfg)


def test_processo_seletivo_nao_vale_nota_maxima():
    v = analise.pontuar(Vaga(id="t:1", fonte="t", titulo="Estágio - Processo Seletivo 2027", empresa="X",
                             cidade="Campinas", descricao=""), CFG, HOJE)
    assert "Atividades 8/30" in v.detalhe_nota


def test_emprego_fora_da_area_nao_e_alvo_mas_estagio_sim():
    churras = Vaga(id="t:2", fonte="t", titulo="Assistente de Churrasqueiro", empresa="X", cidade="Campinas")
    estagio = Vaga(id="t:3", fonte="t", titulo="Estágio em Loja", empresa="X", cidade="Campinas")
    assert not analise.eh_alvo(churras, CFG)
    assert analise.eh_alvo(estagio, CFG)


def test_detalhe_da_nota_vai_para_o_json():
    from bot.site import _detalhe
    d = _detalhe("Atividades 22/30 (título: dados (muito alta)) | Curso 13/25 (DESCONHECIDO: curso não especificado) | Local 20/20 (Campinas)")
    assert d[0] == {"criterio": "Atividades", "pontos": 22, "max": 30, "motivo": "título: dados (muito alta)"}
    assert [x["criterio"] for x in d] == ["Atividades", "Curso", "Local"]
    assert _detalhe("") == []


def test_trecho_cursos_guarda_a_lista_inteira():
    from bot.text import norm
    d = norm("Requisitos: cursando Engenharia Agrícola, Mecânica, Elétrica ou Produção, com formatura em 2027. Benefícios: VR.")
    t = analise.trecho_cursos(d)
    assert "mecanica" in t and "producao" in t
    assert analise.trecho_cursos(norm("Vaga legal em Campinas.")) == ""


def test_alertas_email_viram_vagas_e_passam_pelos_filtros():
    from bot.main import na_regiao_ou_remota
    from bot.sources.alertas_email import vagas_das_linhas
    linhas = [
        {"ID": "glassdoor:1010333414737", "Fonte": "Glassdoor", "Vaga": "Estágio em Projetos", "Empresa": "MITRATECH LTDA",
         "Cidade": "Campinas", "Link": "https://www.glassdoor.com.br/partner/jobListing.htm?jobListingId=1010333414737", "Recebido em": "2026-11-24"},
        {"ID": "glassdoor:1", "Fonte": "Glassdoor", "Vaga": "Operador de Empilhadeira", "Empresa": "X",
         "Cidade": "Cajamar", "Link": "https://x", "Recebido em": "2026-11-24"},
        {"ID": "indeed:old", "Fonte": "Indeed", "Vaga": "Estágio antigo", "Empresa": "Y",
         "Cidade": "Campinas", "Link": "https://y", "Recebido em": "2026-09-01"},
        {"ID": "", "Vaga": "sem id", "Link": "https://z"},
    ]
    vs = vagas_das_linhas(linhas, HOJE)
    assert [v.id for v in vs] == ["email:glassdoor:1010333414737", "email:glassdoor:1"]
    assert vs[0].fonte == "Glassdoor (e-mail)" and "não confirmada" in vs[0].verificacao
    assert na_regiao_ou_remota(vs[0], CFG) and not na_regiao_ou_remota(vs[1], CFG)
    assert analise.eh_alvo(vs[0], CFG)


def test_bosch_e_cursos_de_outras_areas_nunca_entram():
    bosch = Vaga(id="t:b", fonte="t", titulo="VAGA AFIRMATIVA PcD - ESTÁGIO SUPERIOR - ADMINISTRATIVO", empresa="Bosch", cidade="Campinas")
    odonto = Vaga(id="t:o", fonte="t", titulo="ESTÁGIO EM ODONTOLOGIA - Sem experiência", empresa="Jobbol", cidade="Campinas")
    ok = Vaga(id="t:k", fonte="t", titulo="Estágio em Qualidade", empresa="GE Vernova", cidade="Campinas")
    assert not analise.eh_alvo(bosch, CFG) and not analise.eh_alvo(odonto, CFG) and analise.eh_alvo(ok, CFG)


def test_vaga_do_email_sempre_vai_no_telegram():
    from bot.alertas import montar_texto
    r = {"Nota": 49, "Tipo": "Estágio", "Empresa": "GE Vernova", "Vaga": "Estágio em Qualidade", "Link": "https://x",
         "Cidade": "Campinas", "Modalidade": "", "Carga horária": "", "Publicação": "", "Prazo": "", "Alertas": "",
         "Verificação": "alerta por e-mail (Glassdoor), não confirmada"}
    t = montar_texto([r], [], [], 60, "24/11/2026")
    assert t and "GE Vernova" in t and "do seu e-mail" in t


def test_sao_paulo_so_hibrido_de_empresa_grande_ou_programa():
    from bot.main import na_regiao_ou_remota
    V_ = lambda **k: Vaga(**{"id": "t:x", "fonte": "t", "titulo": "Estágio", "empresa": "X", **k})  # noqa: E731
    assert na_regiao_ou_remota(V_(empresa="Itaú Unibanco", cidade="São Paulo", modalidade="híbrido"), CFG)
    assert not na_regiao_ou_remota(V_(empresa="Itaú Unibanco", cidade="São Paulo", modalidade="presencial"), CFG)
    assert na_regiao_ou_remota(V_(empresa="Itaú Unibanco", cidade="São Paulo", modalidade=""), CFG)
    assert not na_regiao_ou_remota(V_(empresa="Loja do Zé", cidade="São Paulo", modalidade="híbrido"), CFG)
    assert na_regiao_ou_remota(V_(titulo="Programa de Estágio 2027", empresa="Loja do Zé", cidade="São Paulo", modalidade="híbrido"), CFG)
    assert na_regiao_ou_remota(V_(titulo="Programa de Estágio Corporativo", empresa="Itaú Unibanco", cidade=""), CFG)
    assert not na_regiao_ou_remota(V_(empresa="Loja do Zé", cidade=""), CFG)
    assert not na_regiao_ou_remota(V_(empresa="Itaú", cidade="Rio de Janeiro", modalidade="híbrido"), CFG)
    v = analise.pontuar(V_(empresa="Itaú", cidade="São Paulo", modalidade="híbrido"), CFG, HOJE)
    assert "Local 17/20" in v.detalhe_nota and "Prioridade +5" in v.detalhe_nota


def test_prioridades_da_nu_ficam_no_topo():
    remoto = analise.pontuar(Vaga(id="t:r", fonte="t", empresa="Blip", titulo="Programa de Estágio 2027", modalidade="remoto",
                                  descricao="100% remoto, horário flexível. Eng. de Produção ou exatas."), CFG, HOJE)
    assert remoto.nota >= 95 and "Prioridade +12" in remoto.detalhe_nota


def test_remoto_que_nao_cita_engenharia_nao_e_prioridade():
    from bot.main import inferir_modalidade, na_regiao_ou_remota
    v = Vaga(id="t:rr", fonte="google_alertas", empresa="Startup X", titulo="Estágio em Marketing - 100% remoto",
             cidade="Florianópolis", descricao="Vaga 100% remota.")
    inferir_modalidade(v)
    assert v.modalidade == "remoto" and na_regiao_ou_remota(v, CFG)
    sem = analise.pontuar(Vaga(id="t:rr2", fonte="gupy", empresa="Startup X", titulo="Estágio em Atendimento",
                               modalidade="remoto", cidade="Recife", tipo="vacancy_type_internship",
                               descricao="Cursando Administração ou Marketing."), CFG, HOJE)
    com = analise.pontuar(Vaga(id="t:rr3", fonte="gupy", empresa="Startup X", titulo="Estágio em Operações",
                               modalidade="remoto", cidade="Recife", tipo="vacancy_type_internship",
                               descricao="Cursando Engenharia de Produção, Agrícola ou afins."), CFG, HOJE)
    assert sem.nota <= analise.TETO_SEM_ENGENHARIA
    assert com.nota >= 90 > sem.nota
    dados = analise.extrair_cursos("estagio em engenharia de dados. cursando administracao ou economia")[1]
    assert dados == "lista"
    h = Vaga(id="t:h", fonte="t", empresa="X", titulo="Estágio híbrido ou remoto", descricao="modelo híbrido")
    inferir_modalidade(h)
    assert h.modalidade == ""


def test_vaga_da_gupy_antiga_mas_aberta_continua():
    v = Vaga(id="gupy:old", fonte="gupy", empresa="Geopixel", titulo="Estágio em Geoprocessamento", publicada_em="2026-05-01")
    assert analise.dentro_da_janela(v, CFG, HOJE)
    w = Vaga(id="x:old", fonte="agrobase", empresa="X", titulo="Estágio", publicada_em="2026-05-01")
    assert not analise.dentro_da_janela(w, CFG, HOJE)


def test_eureca_converte_itens():
    from bot.sources import eureca
    itens = [
        {"id": "a1", "name": "Estágio em TI | Data & Analytics", "companyName": "Grupo Fleury",
         "programName": "Programa de Estágio Grupo Fleury 2027", "workModel": "remoto", "workModels": ["remoto"],
         "locations": {"states": ["SP"], "cities": ["São Paulo"]}, "weeklyHours": 30,
         "contractTypeKey": "internship", "description": "<p>Python e SQL</p>",
         "createdAt": "2026-11-24 16:36:49+00", "endApplying": "2026-12-08T02:59:00.000Z"},
        {"id": "b2", "name": "Jovem Aprendiz", "companyName": "MRS", "workModels": ["presencial"],
         "contractTypeKey": "young-apprentice", "locations": {}},
        {"id": "c3", "name": "Estágio em Engenharia", "companyName": "X", "workModels": ["presencial", "hibrido"],
         "locations": {"states": ["SP"], "cities": ["Jundiaí", "Campinas"]}, "contractTypeKey": "internship"},
    ]
    vs = eureca.vagas_dos_itens(itens, {"campinas"})
    assert [v.id for v in vs] == ["eureca:a1", "eureca:c3"]
    a, c = vs
    assert a.modalidade == "remoto" and a.prazo == "2026-12-07" and "30 horas" in a.descricao
    assert "Programa de Estágio Grupo Fleury 2027" in a.titulo and a.link.endswith("/vagas/a1")
    assert c.cidade == "Campinas" and c.modalidade == "híbrido"


def test_99jobs_cartoes_e_detalhe():
    from bot.sources import noventaenove as n
    html = ('<a class="opportunity-card" href="https://99jobs.com/grupo-boticario/jobs/518243-programa-de-estagio">'
            '<div class="opportunity-card-content"><h1>Programa de Estágio Grupo Boticário 2...</h1>'
            '<div class="opportunity-labels"><span class="opportunity-label opportunity-label-level"> Estágio </span>'
            '<span class="opportunity-label opportunity-label-acting-mode">Híbrido</span></div>'
            '<div class="opportunity-address"><p> Não informado </p></div>'
            '<div class="opportunity-company-infos"><h2> O BOTICARIO FRANCHISING LTDA </h2></div></div></a>'
            '<a class="opportunity-card" href="https://bluefit.99jobs.com/vagas/520419-estagio-ed-fisica">'
            '<h1>Estágio em Educação Física</h1><span class="opportunity-label-level">Estágio</span>'
            '<span class="opportunity-label-acting-mode">Presencial</span>'
            '<div class="opportunity-address"><p> Goiânia, GO </p></div></a>')
    cs = n.cartoes(html)
    assert [c["id"] for c in cs] == ["518243", "520419"]
    assert cs[0]["modelo"] == "Híbrido" and cs[1]["cidade"] == "Goiânia" and cs[1]["estado"] == "GO"
    assert n._interessa(cs[0], {"campinas"}, {"sao paulo"}) and not n._interessa(cs[1], {"campinas"}, {"sao paulo"})
    t, d = n.detalhe('<div class="opportunities-details"><h2>Programa de Estágio Grupo Boticário 2027.1</h2>'
                     '<div class="content-admin"><ul><li>Bolsa auxílio: R$ 2.300</li></ul></div></div>')
    assert t.endswith("2027.1") and "2.300" in d


def test_cia_de_talentos_so_abertos():
    from datetime import date
    from bot.sources import ciadetalentos as c
    itens = [
        {"opportunityId": 1, "opportunityName": "Estágio Administrativo-Fiscal", "hiringType": None,
         "companyName": "Givaudan", "opportunityLocations": "São Paulo", "opportunityInscriptionEnd": True,
         "countFinishDays": 1, "opportunityHotsiteUrl": "https://x/g"},
        {"opportunityId": 2, "opportunityName": "Programa de Estágio Bayer", "hiringType": "Estágio Superior",
         "companyName": "Bayer", "opportunityLocations": "Localidade: Diversas", "opportunityInscriptionEnd": False,
         "countFinishDays": -150},
        {"opportunityId": 3, "opportunityName": "Programa Trainee", "hiringType": "Trainee",
         "opportunityInscriptionEnd": True, "countFinishDays": 3},
    ]
    vs = c.vagas_dos_itens(itens, date(2026, 11, 26))
    assert [v.id for v in vs] == ["cia:1"] and vs[0].prazo == "2026-11-27" and vs[0].cidade == "São Paulo"
    assert c._cidade("Localidade: Diversas") == ""


def test_vagascom_pagina():
    from bot.sources import vagascom as vc
    html = ('<li class="vaga odd"><h2 class="cargo"><a class="link-detalhes-vaga" '
            'href="/vagas/v2841553/estagio-contabil">Estagio Contábil</a></h2><span class="emprVaga"> Synchro </span>'
            '<span class="nivelVaga"> Estágio </span><div class="detalhes"><p>estudante da área contábil</p></div>'
            '<footer><div class="vaga-local">Campinas / SP <div class="tooltip-place">aceita qualquer cidade</div>'
            '</div><span class="data-publicacao">30/10/2026</span></footer></li>')
    (v,) = vc.vagas_da_pagina(html)
    assert v.id == "vagascom:v2841553" and v.cidade == "Campinas" and v.estado == "SP"
    assert v.publicada_em == "2026-10-30" and v.empresa == "Synchro" and v.link.startswith("https://www.vagas.com.br/")
    assert vc.slug("Paulínia") == "paulinia" and vc.slug("São Paulo") == "sao-paulo"


def test_bolsa_publicada_ou_estimada():
    pub = analise.pontuar(Vaga(id="t:b1", fonte="t", empresa="Blip", titulo="Programa de Estágio 2027", modalidade="remoto",
                               descricao="100% remoto, bolsa R$ 3.300. Eng. de Produção."), CFG, HOJE)
    assert pub.bolsa_estimada == "R$ 3.300 (publicada)"
    grande = analise.pontuar(Vaga(id="t:b2", fonte="gupy", empresa="Syngenta", titulo="Estágio em Qualidade",
                                  cidade="Paulínia", tipo="vacancy_type_internship", descricao="Cursando Engenharia."),
                             CFG, HOJE)
    assert grande.bolsa_estimada == "R$ 2.200 a 3.000 (estimativa)"
    meio = analise.pontuar(Vaga(id="t:b3", fonte="gupy", empresa="Loja Y", titulo="Estágio administrativo",
                                cidade="Campinas", tipo="vacancy_type_internship",
                                descricao="Cursando Administração. Jornada de 20 horas semanais."), CFG, HOJE)
    assert meio.bolsa_estimada == "R$ 1.000 a 1.400 (estimativa)"


def test_testes_prazos_e_telegram():
    from datetime import date
    from bot import testes
    linhas = [
        {"Chave": "a", "Programa": "Programa de Estágio Tech.AI", "Etapa": "Assessment", "Prazo": "2026-11-30",
         "Hora": "23:59", "Link do teste": "https://lxp.ada.tech/x", "E-mail": "https://mail/x"},
        {"Chave": "a", "Programa": "dup", "Etapa": "dup", "Prazo": "2026-11-30"},
        {"Chave": "b", "Programa": "Henkel", "Etapa": "Testes Mindsight", "Prazo": "2026-11-03", "Hora": "12:00"},
        {"Chave": "c", "Programa": "Rodobens", "Etapa": "Case", "Prazo": "2026-12-10"},
    ]
    ts = testes.normalizar(linhas, date(2026, 11, 29))
    assert [t["programa"] for t in ts] == ["Programa de Estágio Tech.AI", "Rodobens"]
    assert ts[0]["dias"] == 1
    txt = testes.texto_telegram(ts)
    assert "amanhã" in txt and "23:59" in txt and "Rodobens" not in txt and 'href="https://lxp.ada.tech/x"' in txt
    assert testes.texto_telegram([]) == ""


# ------------------------------------------------------------------ IA (Gemini)

class _RespIA:
    def __init__(self, status, corpo=None):
        self.status_code, self._c = status, corpo or {}
    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")
    def json(self):
        return self._c


class _SessaoIA:
    def __init__(self, respostas):
        self.respostas, self.chamadas = list(respostas), []
    def post(self, url, **kw):
        self.chamadas.append(url)
        return self.respostas.pop(0)


def _ok(texto):
    return _RespIA(200, {"candidates": [{"content": {"parts": [{"text": texto}]}}]})


_CFG_IA = {"perfil": {"limiar_alerta": 55},
           "ia": {"modelos": ["modelo-a", "modelo-b"], "perfil": "Estudante de engenharia.", "max_por_rodada": 5}}


def _linhas_ia():
    return [{"ID": "gupy:1", "Nota": 80, "Empresa": "X", "Vaga": "Estágio Dados"},
            {"ID": "gupy:2", "Nota": 30, "Empresa": "Y", "Vaga": "Estágio Vendas"}]


def test_ia_sem_chave_nao_chama_nada(monkeypatch):
    from bot import ia
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    s = _SessaoIA([])
    assert ia.comentar_novas(_linhas_ia(), {}, _CFG_IA, s) == 0 and s.chamadas == []


def test_ia_comenta_so_quem_vira_alerta(monkeypatch):
    from bot import ia
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    linhas = _linhas_ia()
    s = _SessaoIA([_ok("Pede **Python** e SQL. Combina com o robô de vagas.")])
    assert ia.comentar_novas(linhas, {"gupy:1": "Python e SQL"}, _CFG_IA, s) == 1
    assert linhas[0]["Comentário IA"] == "Pede Python e SQL. Combina com o robô de vagas."
    assert "Comentário IA" not in linhas[1] and len(s.chamadas) == 1


def test_ia_modelo_404_passa_para_o_proximo(monkeypatch):
    from bot import ia
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    s = _SessaoIA([_RespIA(404), _ok("Pede Excel.")])
    assert ia.gerar_comentario(ia._dados({}), _CFG_IA, s, pausa=0) == "Pede Excel."
    assert "modelo-a" in s.chamadas[0] and "modelo-b" in s.chamadas[1]


def test_ia_falha_3_vezes_e_alerta_sai_sem_comentario(monkeypatch):
    from bot import alertas, ia
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    linhas = _linhas_ia()
    for r in linhas:
        r.update({"Tipo": "Estágio", "Link": "https://x", "Cidade": "Campinas", "Modalidade": "remoto",
                  "Carga horária": "30h", "Publicação": "2026-12-01", "Prazo": "2026-12-20"})
    s = _SessaoIA([_RespIA(500)] * 3)
    monkeypatch.setattr("time.sleep", lambda *_: None)
    assert ia.comentar_novas(linhas, {}, _CFG_IA, s) == 0 and len(s.chamadas) == 3
    texto = alertas.montar_texto(linhas, [], [], 55, "04/12/2026")
    assert "Estágio Dados" in texto and "IA:" not in texto
    linhas[0]["Comentário IA"] = "Pede Python."
    assert "<i>IA: Pede Python.</i>" in alertas.montar_texto(linhas, [], [], 55, "04/12/2026")


def test_unicamp_carreiras_le_arquivo_e_expira():
    from datetime import date

    from bot.sources import unicamp_carreiras as u
    linhas = [
        {"codigo": "1", "titulo": "Estágio Meio Ambiente", "empresa": "X", "cidade": "Sumaré", "coletado_em": "2026-12-08"},
        {"codigo": "2", "titulo": "Estágio antigo", "empresa": "Y", "cidade": "Campinas", "coletado_em": "2026-10-01"},
        {"codigo": "3", "titulo": "Estágio remoto", "empresa": "Z", "cidade": "remoto", "coletado_em": "2026-12-08"},
    ]
    v = u.vagas_das_linhas(linhas, date(2026, 12, 8), dias=21)
    assert [x.id for x in v] == ["unicamp:1", "unicamp:3"]
    assert v[1].modalidade == "remoto" and "código 3" in v[1].verificacao
