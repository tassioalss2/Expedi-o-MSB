# -*- coding: utf-8 -*-
"""Espelho das notas fiscais do D365 — a fonte de verdade do faturamento.

POR QUE EXISTE
--------------
Hoje o faturamento do app é derivado da operação: uma OV do kanban recebe NF e
vira faturamento. Isso funciona enquanto tudo o que a MSB fatura passa pela
nossa operação. Quando a licitação passar para a Bio, o comunicado de uso vai
ser emitido por quem não usa o app — a nota continua saindo pela MSB, mas o
app não fica sabendo, e o faturamento mostrado fica curto.

A conciliação de 01 a 14/10/2026 já mostrava a diferença antes de a Bio
assumir: 19 notas (R$ 10.965,06) existiam no D365 e não no app — 15 de
consignação e 4 de venda a não contribuinte, exatamente o tipo de nota que vai
crescer.

A saída é separar as duas coisas: o KANBAN continua sendo a operação (o que a
logística tem de fazer) e o FATURAMENTO passa a ser o que o D365 emitiu,
venha de onde vier. Este módulo guarda esse espelho e confronta as duas pontas.

O export usado é o "DynamicsExport" de notas fiscais, uma linha por NF:
Finalidade · Número · Série · ID do estabelecimento fiscal · Modelo · Status ·
Conta · Emissor · Nome · Data do documento · Data de lançamento · Hora ·
Valor total · Valor total de produtos · CNPJ/CPF · IE · Direção ·
Tipo de empresa · Chave de acesso · Descrição da operação.
"""
import io
import time
import unicodedata
from datetime import datetime, date, timedelta, timezone
from typing import Optional

import pandas as pd

from app.core.database import get_service_db, ler_tudo
from app.models.enums import OPERACOES_FATURAMENTO, conta_faturamento
from app.models.schemas import UsuarioOut


# ── Leitura do arquivo ────────────────────────────────────────────────────────

def _sem_acento(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", str(s or ""))
                   if not unicodedata.combining(c)).strip().lower()


# Cada campo do espelho e os cabeçalhos que o D365 usa para ele. Casa sem
# acento e sem caixa, porque o export vem do idioma do usuário e um "Número"
# virando "Numero" não pode quebrar a importação.
COLUNAS = {
    "numero":          ["numero", "numero da nota fiscal", "nf"],
    "serie":           ["serie"],
    "estabelecimento": ["id do estabelecimento fiscal", "estabelecimento"],
    "modelo":          ["modelo"],
    "finalidade":      ["finalidade"],
    "status":          ["status"],
    "direcao":         ["direcao"],
    "cliente_conta":   ["conta", "codigo do cliente"],
    "cliente_nome":    ["nome", "cliente"],
    "cnpj":            ["cnpj/cpf", "cnpj"],
    "data_documento":  ["data do documento", "data"],
    "data_lancamento": ["data de lancamento"],
    "valor_total":     ["valor total"],
    "valor_produtos":  ["valor total de produtos"],
    "operacao":        ["descricao da operacao", "operacao"],
    "chave_acesso":    ["chave de acesso"],
    "emissor":         ["emissor da nota fiscal", "emissor"],
}

OBRIGATORIAS = ("numero", "data_documento", "valor_total")

# Sem estas o arquivo até importa, mas não serve para o que foi feito. A
# primeira é a que decide se a nota é VENDA — sem ela nenhuma nota entra no
# faturamento e a tela fica vazia sem dizer por quê, que foi o que aconteceu no
# export de 20/10/2026.
RECOMENDADAS = {
    "operacao": ("Descrição da operação", "sem ela não dá para separar venda de "
                 "remessa, amostra ou compra — nenhuma nota entra no faturamento"),
    "valor_produtos": ("Valor total de produtos", "sem ela o frete embutido na nota "
                       "entra como venda"),
}


def _mapear_colunas(df: pd.DataFrame) -> dict:
    achadas = {}
    disponiveis = {_sem_acento(c): c for c in df.columns}
    for campo, nomes in COLUNAS.items():
        for n in nomes:
            if n in disponiveis:
                achadas[campo] = disponiveis[n]
                break
    return achadas


def _so_digitos(v) -> str:
    return "".join(c for c in str(v or "") if c.isdigit())


def chave_nf(numero) -> str:
    """Só os dígitos, sem zeros à esquerda.

    O D365 exporta 000021124 e a operadora digita 21124 no app. Sem normalizar,
    a mesma nota aparece como duas — e a conciliação acusaria um buraco que não
    existe.
    """
    d = "".join(c for c in str(numero or "") if c.isdigit())
    return d.lstrip("0") or d


def _data(v) -> Optional[str]:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return None
    if isinstance(v, (datetime, date)):
        return str(v)[:10]
    t = str(v).strip()
    if not t or t.lower() == "nat":
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(t[:10], fmt).date().isoformat()
        except ValueError:
            continue
    return t[:10]


def _num(v) -> float:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    t = str(v).strip().replace("R$", "").replace(" ", "")
    if "," in t and "." in t:
        t = t.replace(".", "").replace(",", ".")
    elif "," in t:
        t = t.replace(",", ".")
    try:
        return float(t)
    except ValueError:
        return 0.0


def _txt(v) -> Optional[str]:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return None
    t = str(v).strip()
    return t or None


# ── Natureza da operação ──────────────────────────────────────────────────────
#
# A operação fiscal do D365 diz as DUAS coisas que o app precisa saber — a
# natureza (é receita? é comunicado de uso?) e de onde a venda veio (licitação
# ou comercial). A regra é do Tássio, 14/10/2026:
#
#   · "destinada a não contribuinte"          → venda DIRETA de LICITAÇÃO
#   · "remetida anteriormente em consignação" → COMUNICADO DE USO (licitação)
#   · qualquer outra                          → venda normal, NÃO é licitação
#
# A ordem importa: "destinada a não contri" é um caso particular de "venda de
# produção do estabelecimento", então tem de ser testada antes. Operação que
# não casa com nada entra sem classificação, e a tela pede — chutar a natureza
# de uma nota é chutar se ela conta como receita.
MAPA_OPERACAO = (
    # ── Devolução vem ANTES de tudo ───────────────────────────────────────────
    # A devolução se chama pelo nome da venda que ela desfaz: "Dev venda merc
    # adquirida ou receb terceiros". Qualquer regra de venda testada primeiro
    # captura esse texto e transforma o estorno em receita — foi o que
    # aconteceu em 29/10/2026 com as NFs 21069 e 21075, R$ 3.649,60 que
    # entraram como venda E deixaram de sair da meta, errando R$ 7.299,20 numa
    # tacada. Com o prefixo testado antes, o nome da venda lá dentro é
    # inofensivo.
    #
    # Entre elas a ordem também importa: "dev simb" primeiro, porque devolução
    # SIMBÓLICA não é venda desfeita — é o acerto fiscal do material que estava
    # em consignação e foi usado, e anda junto com o comunicado de uso, nos
    # mesmos clientes. Somada às devoluções de verdade, ela inflava o estorno
    # de outubro de R$ 20.033,60 para R$ 32.379,71.
    ("dev simb",                      ("DEVOLUCAO_SIMBOLICA", None)),
    ("devolucao",                     ("DEVOLUCAO",      None)),
    ("dev venda",                     ("DEVOLUCAO",      None)),
    ("ret merc",                      ("RETORNO",        None)),

    ("destinada a nao contri",        ("VENDA_NORMAL",   "LICITACAO")),
    ("remet ant consignacao",         ("COMUNICADO_USO", "LICITACAO")),
    # "Remessa merc consignação mercantil" é o material SAINDO para o cliente,
    # não a venda dele. A regra de baixo pegava as duas pelo "consignacao
    # mercantil" e três remessas entraram como faturamento em outubro, R$ 18 mil
    # de receita que não existia. A venda vem depois, no comunicado de uso.
    ("remessa merc consignacao",      ("CONSIGNADO",     "LICITACAO")),
    ("remessa em consignacao",        ("CONSIGNADO",     "LICITACAO")),
    ("consignacao mercantil",         ("COMUNICADO_USO", "LICITACAO")),
    ("venda de producao do estabelecimento", ("VENDA_NORMAL", "COMERCIAL")),
    ("venda de mercadoria adquirida", ("VENDA_NORMAL",   "COMERCIAL")),
    # O D365 escreve a mesma operacao abreviada em algumas notas ("Venda merc
    # adquirida ou receb terceiros"), e "mercadoria" por extenso nao casa com
    # "merc". Casou com nada, e a NF 21335 (MEDINTERP, R$ 50.000) ficou pedindo
    # classificacao todo mes. Nao da para encurtar para "adquirida" sozinho:
    # "Devolucao de venda de merc adquirida" tem a mesma palavra e viraria
    # receita, porque esta regra e testada antes das de devolucao.
    ("venda merc adquirida",          ("VENDA_NORMAL",   "COMERCIAL")),
    ("exportacao",                    ("EXPORTACAO",     "COMERCIAL")),
    # As de baixo não são receita. Vêm do export sem filtro (o livro fiscal
    # inteiro) e precisam de nome para não caírem em "a classificar" todo mês.
    # Amostra e bonificação vêm ANTES de "remessa": as duas se chamam
    # "Remessa amostra grátis" e "Remessa bonificação, doação ou brinde", e
    # quem casasse com "remessa" primeiro apagaria a natureza delas.
    ("amostra",                       ("AMOSTRA",            None)),
    ("bonificacao",                   ("BONIFICACAO_DOACAO", None)),
    ("doacao",                        ("BONIFICACAO_DOACAO", None)),
    ("brinde",                        ("BONIFICACAO_DOACAO", None)),
    ("comodato",                      ("COMODATO",           None)),
    ("remessa",                       ("REMESSA",        None)),
    ("compra",                        ("COMPRA",         None)),
    ("aquis",                         ("COMPRA",         None)),
    ("ent bem",                       ("ENTRADA",        None)),
)

# Praticamente toda licitação é vascular. Serve de palpite inicial para a nota
# que NÃO passou pelo app — sem ela, o faturamento da Bio entraria sem linha e
# sumiria do placar por canal. Raro não é nunca: a tela deixa corrigir a nota.
LINHA_PADRAO_LICITACAO = "VASCULAR"


# As naturezas que a tela pode atribuir. É o conjunto que o MAPA_OPERACAO já
# usa — ensinar uma operação não pode inventar uma natureza que o resto do app
# não sabe ler.
TIPOS_ENSINAVEIS = (
    "VENDA_NORMAL", "EXPORTACAO", "COMUNICADO_USO", "DEVOLUCAO",
    "DEVOLUCAO_SIMBOLICA", "CONSIGNADO", "AMOSTRA", "BONIFICACAO_DOACAO",
    "COMODATO", "REMESSA", "RETORNO", "COMPRA", "ENTRADA",
)


# ── Operações ensinadas pela tela (migração v61) ────────────────────────────
# O mapa acima é o que o código sabe. Quando o D365 emite uma operação nova,
# ninguém quer esperar uma versão do app para dizer o que ela é: a tela ensina,
# e a resposta fica aqui. Cache curto porque `classificar` roda por nota.
_APRENDIDO: dict = {}
_APRENDIDO_EM: float = 0.0
_APRENDIDO_TTL = 60.0


def _aprendido() -> dict:
    """Mapa ensinado pelo usuário: texto normalizado -> (tipo, origem).

    Best-effort de propósito: sem a tabela (migração ainda não rodada) ou sem
    banco, o app continua classificando pelo mapa do código. Uma tela de
    conferência não pode cair porque uma tabela nova ainda não existe.
    """
    global _APRENDIDO, _APRENDIDO_EM
    agora = time.time()
    if _APRENDIDO_EM and agora - _APRENDIDO_EM < _APRENDIDO_TTL:
        return _APRENDIDO
    try:
        rows = get_service_db().table("operacoes_d365_mapa").select(
            "operacao, tipo_operacao, origem_venda").limit(500).execute().data
        _APRENDIDO = {r["operacao"]: (r.get("tipo_operacao"), r.get("origem_venda"))
                      for r in rows if r.get("operacao")}
    except Exception as exc:
        print("mapa de operacoes ensinadas indisponivel: %s" % str(exc)[:120])
        _APRENDIDO = {}
    _APRENDIDO_EM = agora
    return _APRENDIDO


def esquecer_cache_operacoes() -> None:
    """Chamado logo depois de ensinar, para a resposta já sair classificada."""
    global _APRENDIDO_EM
    _APRENDIDO_EM = 0.0


# Rótulo do balde das notas que vieram sem descrição de operação no export.
# Não é uma operação: é a ausência dela, e por isso não se ensina.
SEM_OPERACAO = "(nota sem operação no export)"


def classificar_nota(nota_id: str, tipo_operacao: str,
                     origem_venda: Optional[str] = None) -> dict:
    """Natureza de UMA nota, quando não há texto de operação para ensinar.

    A nota da Onfly (serviço contratado pela MSB) chegou sem descrição nenhuma
    no export. Ensinar pelo texto não resolve — não há texto —, então a
    classificação fica na própria nota.
    """
    if tipo_operacao not in TIPOS_ENSINAVEIS:
        raise ValueError("natureza desconhecida: %s" % tipo_operacao)
    alvo = {"tipo_operacao": tipo_operacao}
    if origem_venda:
        alvo["origem_venda"] = origem_venda
    db = get_service_db()
    db.table("notas_d365").update(alvo).eq("id", nota_id).execute()
    linha = db.table("notas_d365").select(
        "id, numero, cliente_nome, tipo_operacao, origem_venda"
    ).eq("id", nota_id).execute().data
    return linha[0] if linha else {"id": nota_id, **alvo}


def _eh_saida(direcao: Optional[str]) -> bool:
    return _sem_acento(direcao or "saida").startswith("said")


def _ov_da_nota(candidatos: list, direcao: Optional[str],
                conta: Optional[str]) -> Optional[str]:
    """A OV que emitiu esta nota — ou nenhuma, quando não dá para afirmar.

    `candidatos` são as OVs vivas com o MESMO número de NF. Costuma ser uma,
    mas o número não é identificador: o D365 reinicia a numeração por
    estabelecimento e série.

    Duas travas, nesta ordem:

      · nota de ENTRADA nunca é a NF de uma OV nossa. A devolução é emitida
        pelo cliente, com a numeração dele, e casá-la com uma venda pelo número
        pendura o estorno na OV errada — foi o que aconteceu com a devolução da
        Infinity (NF 000021254) e a OV017233, da EBSERH;
      · havendo mais de uma OV com o mesmo número, o cliente desempata.

    O cliente NÃO é exigido quando há um candidato só. A conta do D365 e o
    cliente da OV são cadastros diferentes e nem sempre apontam para a mesma
    entidade — no setor público a nota sai para a Secretaria e a OV está no
    órgão do empenho. Exigir igualdade desligaria 15 notas de saída que o app
    casou corretamente, o que é pior do que o defeito que esta função conserta.

    Na dúvida, devolve None. Nota sem OV aparece como "não passou pelo app",
    que é visível e conferível; nota na OV errada não aparece em lugar nenhum.
    """
    if not candidatos or not _eh_saida(direcao):
        return None
    if len(candidatos) == 1:
        return candidatos[0][0]
    conta_n = (conta or "").strip().upper()
    iguais = ([c for c in candidatos if (c[1] or "").strip().upper() == conta_n]
              if conta_n else [])
    return iguais[0][0] if len(iguais) == 1 else None


def data_competencia(nota: dict) -> str:
    """O mês a que a nota pertence: a data de LANÇAMENTO.

    O mês fecha pela contabilidade, e o que entra nela é o lançamento, não a
    emissão. A devolução da Infinity (NF 000021254) tem documento de 19/10 e
    lançamento em 04/11: o estorno aconteceu em novembro e é novembro que tem
    de senti-lo. Export antigo, sem a coluna de lançamento, continua valendo
    pela data do documento.
    """
    return str(nota.get("data_lancamento") or nota.get("data_documento") or "")[:10]


def _notas_do_periodo(db, colunas: str, ini: str, fim: str) -> list:
    """As notas cuja COMPETÊNCIA cai no período — ver `data_competencia`.

    `data_competencia` é coluna gerada (migração v62). Enquanto ela não existe,
    cai na data do documento: uma tela de conferência não pode ficar vazia
    porque uma migração ainda não rodou.
    """
    try:
        return db.table("notas_d365").select(colunas)\
            .gte("data_competencia", ini).lte("data_competencia", fim)\
            .limit(5000).execute().data
    except Exception as exc:
        print("data_competencia indisponivel (migracao v62?): %s" % str(exc)[:110])
        return db.table("notas_d365").select(colunas)\
            .gte("data_documento", ini).lte("data_documento", fim)\
            .limit(5000).execute().data


def classificar(texto: Optional[str]) -> tuple:
    """(tipo_operacao, origem_venda) a partir da descrição da operação.

    O que foi ensinado na tela vale ANTES do mapa do código: quem ensinou viu
    a nota, e o código não sabia. A comparação é por igualdade do texto todo —
    o mapa do código usa pedaço de texto, que é bom para generalizar e perigoso
    para uma regra que alguém criou olhando uma nota só.
    """
    t = _sem_acento(texto)
    if not t:
        return None, None
    ensinado = _aprendido().get(t)
    if ensinado:
        return ensinado
    for marca, (tipo, origem) in MAPA_OPERACAO:
        if marca in t:
            return tipo, origem
    return None, None


def ensinar_operacao(operacao: str, tipo_operacao: str,
                     origem_venda: Optional[str] = None,
                     observacao: Optional[str] = None,
                     usuario_id: Optional[str] = None) -> dict:
    """Grava a tradução de uma operação fiscal e reclassifica o espelho.

    Reclassificar na hora importa: sem isso o número só mudaria na próxima
    importação, e o mês fechado ninguém reimporta. `classificar_na_leitura`
    cobre a leitura, mas gravar deixa o espelho coerente para quem consulta a
    tabela direto.
    """
    db = get_service_db()
    chave = _sem_acento(operacao)
    if not chave:
        raise ValueError("operacao vazia")
    linha = {
        "operacao": chave,
        "operacao_exibe": operacao,
        "tipo_operacao": tipo_operacao,
        "origem_venda": origem_venda or None,
        "observacao": observacao or None,
        "ensinado_por": usuario_id,
        "atualizado_em": datetime.now(timezone.utc).isoformat(),
    }
    db.table("operacoes_d365_mapa").upsert(linha, on_conflict="operacao").execute()
    esquecer_cache_operacoes()

    # As notas que já estão no espelho com essa operação passam a ter natureza.
    alvo = {"tipo_operacao": tipo_operacao}
    if origem_venda:
        alvo["origem_venda"] = origem_venda
    atualizadas = 0
    try:
        pendentes = db.table("notas_d365").select("id, operacao").is_(
            "tipo_operacao", "null").limit(5000).execute().data
        ids = [n["id"] for n in pendentes if _sem_acento(n.get("operacao")) == chave]
        for i in range(0, len(ids), 100):
            db.table("notas_d365").update(alvo).in_("id", ids[i:i + 100]).execute()
        atualizadas = len(ids)
    except Exception as exc:
        print("reclassificacao do espelho falhou: %s" % str(exc)[:140])

    return {"operacao": operacao, "tipo_operacao": tipo_operacao,
            "origem_venda": origem_venda, "notas_reclassificadas": atualizadas}


def operacoes_a_classificar(ini: str, fim: str) -> list:
    """Operações do espelho que o app não sabe traduzir, com exemplos.

    Entrada entra na lista, e não é detalhe: devolução é nota de ENTRADA e abate
    a meta. Uma entrada desconhecida pode ser uma devolução que ninguém está
    descontando — justamente o caso que não pode passar batido. A tela diz a
    direção para quem responde saber o que está olhando.
    """
    db = get_service_db()
    notas = _notas_do_periodo(db,
        "id, numero, cliente_nome, data_documento, data_lancamento, valor_total, "
        "valor_produtos, operacao, tipo_operacao, direcao, status", ini, fim)
    classificar_na_leitura(notas)

    agg: dict = {}
    for n in notas:
        if n.get("tipo_operacao") or not _aprovada(n):
            continue
        texto = (n.get("operacao") or "").strip()
        # Nota sem texto de operação não dá para ENSINAR: o que o app aprende é
        # a tradução de um texto, e sem texto a regra nunca casaria com nada.
        # Ela vai para um balde próprio, e a tela classifica nota a nota.
        chave = texto or SEM_OPERACAO
        g = agg.setdefault(chave, {
            "operacao": chave, "qtd": 0, "valor": 0.0,
            "sem_operacao": not texto,
            "direcoes": set(), "exemplos": [],
        })
        g["qtd"] += 1
        g["valor"] = round(g["valor"] + valor_da_nota(n), 2)
        g["direcoes"].add(n.get("direcao") or "Saída")
        # Sem operação, cada nota é um caso: todas vão para a tela, não só
        # quatro de amostra, porque é nelas que se clica.
        if g["sem_operacao"] or len(g["exemplos"]) < 4:
            g["exemplos"].append({
                "id": n.get("id"),
                "nf": n.get("numero"), "data": str(n.get("data_documento") or "")[:10],
                "cliente": n.get("cliente_nome"),
                "valor": round(valor_da_nota(n), 2),
                "direcao": n.get("direcao") or "Saída",
            })
    saida = []
    for g in agg.values():
        g["direcoes"] = sorted(g["direcoes"])
        # Entrada já fica fora do faturamento por ser entrada; saída sem
        # natureza é que está mexendo num número que alguém vai olhar.
        g["afeta_faturamento"] = "Saída" in g["direcoes"]
        saida.append(g)
    return sorted(saida, key=lambda x: (not x["afeta_faturamento"], -x["valor"]))


def tipo_da_operacao(texto: Optional[str]) -> Optional[str]:
    return classificar(texto)[0]


def classificar_na_leitura(notas: list) -> list:
    """Aplica o mapa às notas que foram importadas antes de ele aprender.

    A classificação acontece na importação e fica gravada. Então, toda vez que
    eu ensino uma operação nova ao app, as notas que já estão no espelho
    continuam pedindo classificação até alguém reimportar o mês — e ninguém
    reimporta um mês fechado só por causa disso. Aqui a tradução vale na hora
    da leitura, sem escrever nada: o espelho continua sendo o que o D365 disse.
    """
    for n in notas:
        if not n.get("tipo_operacao") and n.get("operacao"):
            tipo, origem = classificar(n.get("operacao"))
            if tipo:
                n["tipo_operacao"] = tipo
                n["origem_venda"] = n.get("origem_venda") or origem
    return notas


# ── Importação ────────────────────────────────────────────────────────────────

def _pagina(db, tabela: str, cols: str) -> list:
    out = []
    for off in range(0, 100000, 1000):
        lote = db.table(tabela).select(cols).limit(1000).offset(off).execute().data
        out += lote
        if len(lote) < 1000:
            break
    return out


def _dia_brt(ts) -> Optional[str]:
    """O dia de um timestamp do banco, em horário de Brasília.

    O banco grava UTC. Uma OV registrada às 22h de Brasília está gravada como
    01h do dia seguinte, e comparar o texto cru acusaria divergência onde não
    há — por isso a conversão vem antes de qualquer comparação de data.
    """
    if not ts:
        return None
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return (d.astimezone(timezone.utc) - timedelta(hours=3)).date().isoformat()


def _puxar_faturamento_para_a_nota(db, linhas: list) -> list:
    """Acerta a data de faturamento da OV pela data da nota fiscal.

    A nota é o fato; a data que estava na OV é a hora em que a operadora mexeu
    no app. Toda vez que o faturamento sai no fim do dia e só é informado na
    manhã seguinte, a OV nasce com um dia a mais — e esse dia muda o placar do
    dia, a previsão e, quando cai na virada, o mês.

    Foi o Tássio quem pediu, em 12/11/2026, depois de um faturamento de
    11/11 informado em 12/11: "corrija tudo com base nas notas fiscais que eu
    importo". Então a correção mora aqui, na importação, e não numa limpeza
    manual que alguém precisa lembrar de rodar.

    Três cuidados:

    - só nota de SAÍDA APROVADA entra. Devolução tem data própria e cancelada
      não é faturamento;
    - a OV com mais de uma nota vale pela MAIS ANTIGA: o faturamento começou
      ali, e as remessas seguintes não devem empurrar a data para a frente;
    - o deslocamento é em DIAS INTEIROS, preservando a hora gravada. A hora
      real do faturamento ninguém sabe — o D365 exporta só a data —, e manter
      a hora preserva a ordem dos registros do dia em vez de inventar um
      horário igual para todos.

    OV sem data de faturamento não é tocada: ela não foi marcada como faturada
    no app, e preencher a data aqui mudaria o estado dela por tabela.
    """
    alvo: dict = {}
    for l in linhas:
        pid = l.get("pedido_id")
        if not pid or not _vale_como_faturamento(l):
            continue
        dia = data_competencia(l)
        if dia and (pid not in alvo or dia < alvo[pid]):
            alvo[pid] = dia
    if not alvo:
        return []

    ids = sorted(alvo)
    atuais = []
    for i in range(0, len(ids), 40):
        atuais += db.table("pedidos").select(
            "id, numero_pedido, numero_nf, data_faturamento"
        ).in_("id", ids[i:i + 40]).execute().data

    corrigidas = []
    for p in atuais:
        gravado = _dia_brt(p.get("data_faturamento"))
        da_nota = alvo.get(p["id"])
        if not gravado or not da_nota or gravado == da_nota:
            continue
        try:
            dias = (date.fromisoformat(gravado) - date.fromisoformat(da_nota)).days
            velho = datetime.fromisoformat(
                str(p["data_faturamento"]).replace("Z", "+00:00"))
        except ValueError:
            continue
        novo = (velho - timedelta(days=dias)).isoformat()
        db.table("pedidos").update({"data_faturamento": novo}).eq("id", p["id"]).execute()
        corrigidas.append({"ov": p.get("numero_pedido"), "nf": p.get("numero_nf"),
                           "de": gravado, "para": da_nota, "dias": dias})
    return corrigidas


def importar(conteudo: bytes, nome_arquivo: str, usuario: UsuarioOut) -> dict:
    """Lê o export e grava o espelho. Reimportar o mesmo período não duplica.

    A identidade da nota é número + série + estabelecimento. As notas do arquivo
    são regravadas inteiras: o espelho não guarda nada digitado à mão, então
    refazer a linha a partir do D365 é sempre o certo.
    """
    try:
        # Tudo como TEXTO. O pandas transformava "000021124" em 21124 e a chave
        # de acesso de 44 dígitos em 2.926e+43 — número de nota é identificador,
        # não quantidade. Data e valor são convertidos aqui embaixo, na mão.
        if nome_arquivo.lower().endswith(".csv"):
            df = pd.read_csv(io.BytesIO(conteudo), sep=";", dtype=str)
        else:
            df = pd.read_excel(io.BytesIO(conteudo), dtype=str)
    except Exception as e:
        return {"erro": f"Não consegui ler o arquivo: {e}", "importadas": 0}

    col = _mapear_colunas(df)
    faltando = [c for c in OBRIGATORIAS if c not in col]
    if faltando:
        return {
            "erro": "O arquivo não parece ser o export de notas do D365 — faltam as "
                    "colunas: " + ", ".join(faltando),
            "colunas_encontradas": list(df.columns)[:30],
            "importadas": 0,
        }

    # Coluna que falta e muda o resultado: avisa ALTO, porque o arquivo importa
    # bonito e a tela fica vazia depois — o erro só aparece onde ninguém liga
    # com a importação.
    avisos = ["Faltou a coluna \"%s\" no export: %s." % RECOMENDADAS[c]
              for c in RECOMENDADAS if c not in col]

    db = get_service_db()

    # Clientes pelo código do D365 (coluna "Conta") e OVs pelo número da NF:
    # as duas pontas que ligam a nota ao que o app já sabe.
    clientes = {}
    for c in _pagina(db, "clientes", "id, codigo"):
        if c.get("codigo"):
            clientes[str(c["codigo"]).strip().upper()] = c["id"]
    # Número de NF não identifica nota: o D365 reinicia a numeração por
    # estabelecimento e série, e o mesmo 000021254 existe duas vezes — uma
    # devolução da Infinity (entrada, 19/10) e uma venda da EBSERH (saída,
    # 23/10). Casando só pelo número, a devolução da Infinity ficou pendurada
    # na OV da EBSERH. Por isso a lista de candidatos, resolvida por `_ov_da_nota`.
    codigo_do_cliente = {}
    for c in _pagina(db, "clientes", "id, codigo"):
        if c.get("codigo"):
            codigo_do_cliente[c["id"]] = str(c["codigo"]).strip().upper()
    ovs: dict = {}
    for p in _pagina(db, "pedidos", "id, numero_nf, status, cliente_id"):
        k = chave_nf(p.get("numero_nf"))
        if k and p.get("status") != "CANCELADO":
            ovs.setdefault(k, []).append(
                (p["id"], codigo_do_cliente.get(p.get("cliente_id"))))

    linhas, sem_classificacao = [], {}
    for _, r in df.iterrows():
        numero = _txt(r[col["numero"]])
        if not numero:
            continue
        operacao = _txt(r[col["operacao"]]) if "operacao" in col else None
        tipo, origem = classificar(operacao)
        if operacao and not tipo:
            sem_classificacao[operacao] = sem_classificacao.get(operacao, 0) + 1
        conta = (_txt(r[col["cliente_conta"]]) if "cliente_conta" in col else None)
        chave = chave_nf(numero)
        serie = _txt(r[col["serie"]]) if "serie" in col else None
        cnpj = _txt(r[col["cnpj"]]) if "cnpj" in col else None
        direcao = _txt(r[col["direcao"]]) if "direcao" in col else None
        status = _txt(r[col["status"]]) if "status" in col else None
        emissor = _txt(r[col["emissor"]]) if "emissor" in col else None
        pedido_da_nota = _ov_da_nota(ovs.get(chave), direcao, conta)
        # A nota de ENTRADA é numerada pelo fornecedor: o número sozinho não
        # identifica nada. O CNPJ e a direção entram na chave; o status fica
        # fora dela, para a reimportação substituir a versão anterior.
        # Só ASCII, sem vírgula e sem espaço: esta chave viaja na URL do
        # PostgREST num filtro `in.(…)`, e acento ou vírgula ali quebra a
        # consulta de um jeito difícil de enxergar.
        chave_nota = "-".join([
            _sem_acento(direcao) or "x", chave or numero, _so_digitos(serie),
            _so_digitos(cnpj) or _sem_acento(conta).replace("-", "") or "x"])
        linhas.append({
            "numero": numero,
            "serie": serie,
            "estabelecimento": _txt(r[col["estabelecimento"]]) if "estabelecimento" in col else None,
            "chave_numero": chave,
            "chave_nota": chave_nota,
            "identidade": chave_nota + "-" + (_sem_acento(status) or "x"),
            "emissor": emissor,
            "modelo": _txt(r[col["modelo"]]) if "modelo" in col else None,
            "finalidade": _txt(r[col["finalidade"]]) if "finalidade" in col else None,
            "status": status,
            "direcao": direcao,
            "cliente_conta": conta,
            "cliente_nome": _txt(r[col["cliente_nome"]]) if "cliente_nome" in col else None,
            "cnpj": cnpj,
            "cliente_id": clientes.get((conta or "").strip().upper()),
            "data_documento": _data(r[col["data_documento"]]),
            "data_lancamento": _data(r[col["data_lancamento"]]) if "data_lancamento" in col else None,
            "valor_total": round(_num(r[col["valor_total"]]), 2),
            "valor_produtos": round(_num(r[col["valor_produtos"]]), 2) if "valor_produtos" in col else None,
            "operacao": operacao,
            "tipo_operacao": tipo,
            "origem_venda": origem,
            # Nota COM OV não usa a linha daqui: a OV manda, item a item, e é
            # rateio melhor do que qualquer palpite. Sem OV, licitação nasce
            # vascular e o resto fica sem linha até alguém dizer.
            "linha": (None if pedido_da_nota
                      else (LINHA_PADRAO_LICITACAO if origem == "LICITACAO" else None)),
            # Sempre presente, mesmo falso. O PostgREST recusa a gravação em
            # lote quando os objetos não têm exatamente as mesmas chaves
            # ("All object keys must match"), e esta era acrescentada só nas
            # notas que tinham linha corrigida à mão. Enquanto ninguém corrigia
            # nenhuma, todos os objetos eram iguais e o defeito não aparecia;
            # bastou existir UMA correção para a gravação inteira ser recusada.
            "linha_ajustada": False,
            "chave_acesso": _txt(r[col["chave_acesso"]]) if "chave_acesso" in col else None,
            "pedido_id": pedido_da_nota,
            "arquivo": nome_arquivo,
            "importado_por": str(usuario.id),
        })

    if not linhas:
        return {"erro": "O arquivo não tem nenhuma nota.", "importadas": 0}

    # Regrava as notas deste arquivo. Nenhuma nota fora do arquivo é tocada.
    #
    # A ORDEM aqui não é detalhe: GRAVA primeiro, APAGA depois.
    #
    # Antes era o contrário — apagava todas as chaves do arquivo e só então
    # inseria. Entre as duas coisas o espelho ficava vazio, e qualquer soluço
    # na inserção (rede, timeout, uma linha recusada) deixava assim: como o
    # export é o livro fiscal inteiro, "todas as chaves do arquivo" é tudo. Foi
    # o que aconteceu em 29/10/2026 — a tabela zerou, o faturamento do painel
    # perdeu o que não vinha de OV e as devoluções sumiram das metas.
    #
    # Agora o upsert por `identidade` reescreve cada nota no lugar, então em
    # nenhum instante a nota deixa de existir. Se algo falhar no meio, o que
    # sobra é o espelho antigo misturado com o novo — e esse é o lado certo de
    # falhar: dado a mais se conserta reimportando, dado a menos ninguém vê.
    #
    # A linha corrigida à mão sobrevive: é a única informação do espelho que não
    # vem do D365, e perdê-la a cada reimportação faria o operador corrigir a
    # mesma nota todo dia.
    #
    # A NATUREZA classificada à mão também, pelo mesmo motivo. Quando o export
    # não traz descrição de operação (acontece: as notas da Onfly chegam sem
    # texto nenhum), `_traduzir_operacao` devolve None — e gravar esse None por
    # cima apagaria o que alguém já respondeu em `classificar_nota`. A regra é
    # estreita de propósito: só preserva quando o ARQUIVO NÃO TEM NADA A DIZER.
    # Se o export passar a trazer a operação, ele manda, como sempre mandou.
    chaves = sorted({l["chave_nota"] for l in linhas})
    ajustadas: dict = {}
    naturezas: dict = {}           # chave_nota -> (tipo_operacao, origem_venda)
    existentes: dict = {}          # chave_nota -> {identidades no banco}
    for i in range(0, len(chaves), 40):
        lote = chaves[i:i + 40]
        for n in db.table("notas_d365").select(
                "chave_nota, identidade, linha, linha_ajustada, "
                "tipo_operacao, origem_venda"
        ).in_("chave_nota", lote).execute().data:
            if n.get("linha_ajustada"):
                ajustadas[n["chave_nota"]] = n.get("linha")
            if n.get("tipo_operacao"):
                naturezas[n["chave_nota"]] = (n.get("tipo_operacao"),
                                              n.get("origem_venda"))
            existentes.setdefault(n["chave_nota"], set()).add(n.get("identidade"))

    preservadas = 0
    for l in linhas:
        if l["chave_nota"] in ajustadas:
            l["linha"] = ajustadas[l["chave_nota"]]
            l["linha_ajustada"] = True
        if not l.get("tipo_operacao") and l["chave_nota"] in naturezas:
            tipo_antigo, origem_antiga = naturezas[l["chave_nota"]]
            l["tipo_operacao"] = tipo_antigo
            if not l.get("origem_venda"):
                l["origem_venda"] = origem_antiga
            preservadas += 1

    for i in range(0, len(linhas), 200):
        db.table("notas_d365").upsert(linhas[i:i + 200], on_conflict="identidade").execute()

    # Só agora o que sobrou: a versão antiga de uma nota cujo status mudou (a
    # aprovada que virou cancelada), que tem a mesma chave e outra identidade.
    no_arquivo = {l["identidade"] for l in linhas}
    obsoletas = sorted({ident for chave, idents in existentes.items()
                        for ident in idents
                        if ident and ident not in no_arquivo})
    for i in range(0, len(obsoletas), 40):
        db.table("notas_d365").delete().in_("identidade", obsoletas[i:i + 40]).execute()

    corrigidas_datas = _puxar_faturamento_para_a_nota(db, linhas)

    datas = [l["data_documento"] for l in linhas if l["data_documento"]]
    # O export traz as canceladas, e ainda bem: é assim que uma nota que morreu
    # depois de importada some do faturamento sem ninguém avisar o app. Elas
    # entram no espelho (o registro é a verdade do D365) e ficam fora da conta.
    saidas = [l for l in linhas if _vale_como_faturamento(l)]
    return {
        "importadas": len(linhas),
        "avisos": avisos,
        # Sem natureza nenhuma classificada o espelho nao serve para faturamento:
        # a tela precisa dizer isso em vez de parecer que nada foi importado.
        "sem_classificacao": sum(1 for l in saidas if _eh_receita(l)) == 0,
        "canceladas": sum(1 for l in linhas if not _aprovada(l)),
        "periodo_ini": min(datas) if datas else None,
        "periodo_fim": max(datas) if datas else None,
        # Transfer price (Biomedical) fica fora do faturamento, aqui como em
        # todo o resto do app.
        "valor_total": round(sum(valor_da_nota(l) for l in saidas
                                 if _eh_receita(l)
                                 and not eh_transfer_price(l.get("cliente_nome"))), 2),
        "valor_transfer": round(sum(valor_da_nota(l) for l in saidas
                                    if _eh_receita(l)
                                    and eh_transfer_price(l.get("cliente_nome"))), 2),
        "com_ov": sum(1 for l in linhas if l["pedido_id"]),
        "sem_ov": sum(1 for l in linhas if not l["pedido_id"]),
        "datas_corrigidas": corrigidas_datas,
        # Quantas notas mantiveram a natureza que alguém classificou à mão
        # porque o arquivo veio sem a operação. Relatado para que preservar não
        # seja uma gentileza invisível: se este número crescer, o export está
        # vindo pior e vale descobrir por quê.
        "naturezas_preservadas": preservadas,
        "operacoes_sem_classificacao": [
            {"operacao": k, "qtd": v} for k, v in sorted(
                sem_classificacao.items(), key=lambda x: -x[1])],
        "por_tipo": _agrupar_por_tipo(
            [l for l in saidas if not eh_transfer_price(l.get("cliente_nome"))]),
    }


def valor_da_ov(pedido: dict) -> float:
    """O faturamento da OV sem o frete, igual ao Painel Comercial.

    O `valor_nf` é a nota inteira; quando o frete vai embutido nela, o painel
    conta `valor_produtos`. Comparar o total daqui com os produtos do D365
    acusaria divergência onde só há frete.
    """
    v = pedido.get("valor_produtos")
    try:
        v = float(v) if v is not None else 0.0
    except (TypeError, ValueError):
        v = 0.0
    return v if v > 0 else float(pedido.get("valor_nf") or 0)


def valor_da_nota(nota: dict) -> float:
    """O que conta como faturamento nesta nota: o valor dos PRODUTOS.

    "Valor total" do D365 inclui o frete embutido na nota; o faturamento do app
    é vendas SEM frete, e o frete tem conta própria (ressarcido × custo). Somar
    o total aqui faria a mesma nota valer uma coisa no painel e outra na
    conciliação — foi o que aconteceu com a NF 21077, R$ 247.705,63 de total
    contra R$ 245.219,97 de produtos.

    Sem o valor de produtos (export antigo, coluna ausente), cai no total: é o
    melhor que existe, e no export real só 3 das 61 notas tinham frete embutido.
    """
    v = nota.get("valor_produtos")
    try:
        v = float(v) if v is not None else 0.0
    except (TypeError, ValueError):
        v = 0.0
    return v if v > 0 else float(nota.get("valor_total") or 0)


def _aprovada(nota: dict) -> bool:
    """Nota viva. O D365 exporta a cancelada também, e ela não é faturamento."""
    return str(nota.get("status") or "Aprovado").strip().lower().startswith("aprov")


def eh_transfer_price(nome: Optional[str]) -> bool:
    """Nota para a Biomedical: repasse dentro do grupo, não receita da MSB.

    Mesma regra do resto do app (`_eh_biomedical` em api/pedidos.py): casa por
    nome do cliente. O espelho guarda a nota como qualquer outra — ela existe e
    a logística a movimenta —, mas ela fica fora do faturamento e da meta, e a
    conciliação a mostra à parte para ninguém achar que sumiu por engano.
    """
    return "BIOMEDICAL" in (nome or "").upper()


def _eh_receita(nota: dict) -> bool:
    """Natureza de venda, dita explicitamente.

    O export sem filtro traz o livro fiscal inteiro — compra, remessa para
    industrialização, amostra, comodato. Nada disso é faturamento, e o que eu
    ainda não sei traduzir também não entra: nota sem natureza conhecida fica
    de fora e aparece em "a classificar".
    """
    return (nota.get("tipo_operacao") or "") in OPERACOES_FATURAMENTO


def _vale_como_faturamento(nota: dict) -> bool:
    """Saída aprovada. Entrada é devolução e tem tratamento próprio no app."""
    return _aprovada(nota) and (nota.get("direcao") or "Saída") == "Saída"


def _agrupar_por_tipo(linhas: list) -> list:
    agg = {}
    for l in linhas:
        k = l.get("tipo_operacao") or "A CLASSIFICAR"
        g = agg.setdefault(k, {"tipo": k, "qtd": 0, "valor": 0.0})
        g["qtd"] += 1
        g["valor"] = round(g["valor"] + valor_da_nota(l), 2)
    return sorted(agg.values(), key=lambda x: -x["valor"])


def _por_natureza(serializadas: list) -> list:
    """Natureza + origem das notas já serializadas (que trazem `valor` pronto).

    Separado de `_agrupar` porque aquele recalcula o valor da nota crua, e aqui
    as linhas já passaram por isso. Licitação e comercial ficam em baldes
    distintos no mesmo tipo: "venda normal de licitação" e "venda normal do
    comercial" chegam ao app por caminhos diferentes, e confundi-las esconde
    justamente a que não deveria estar fora.
    """
    agg: dict = {}
    for n in serializadas:
        k = (n.get("tipo_operacao") or "A CLASSIFICAR",
             "LICITACAO" if (n.get("origem_venda") or "") == "LICITACAO" else "COMERCIAL")
        g = agg.setdefault(k, {"tipo": k[0], "origem": k[1], "qtd": 0, "valor": 0.0})
        g["qtd"] += 1
        g["valor"] = round(g["valor"] + float(n.get("valor") or 0), 2)
    return sorted(agg.values(), key=lambda x: -x["valor"])


def _agrupar(linhas: list, chave) -> list:
    agg = {}
    for l in linhas:
        k = chave(l)
        g = agg.setdefault(k, {"chave": k, "qtd": 0, "valor": 0.0})
        g["qtd"] += 1
        g["valor"] = round(g["valor"] + valor_da_nota(l), 2)
    return sorted(agg.values(), key=lambda x: -x["valor"])


def importar_base_itens(conteudo: bytes, nome_arquivo: str) -> dict:
    """Preenche a LINHA das notas do espelho a partir da base item a item.

    O espelho do D365 é nota a nota: ele sabe o valor e a natureza, e não sabe
    o que tinha dentro. A base de itens sabe — uma linha por item de fatura,
    com família e produto —, e a família responde a linha comercial pelo mesmo
    mapa que o resto do app usa (`linha_produto`).

    É por isso que as duas planilhas convivem em vez de uma substituir a outra:
    o export de notas é o que foi faturado, e atualiza o dia inteiro; a base de
    itens é o que foi vendido, e atualiza algumas vezes ao dia. A linha de uma
    nota não muda durante o dia, então o atraso dela não atrapalha.

    Duas formas de casar, nessa ordem:

      1. pelo NÚMERO da nota — o caso normal;
      2. só para DEVOLUÇÃO que sobrou: por cliente + valor. A devolução costuma
         vir em nota do PRÓPRIO cliente (a H W devolveu com a numeração dela),
         e aí o número não existe do nosso lado — mas a nota de crédito está na
         base, negativa, com o mesmo cliente e o mesmo valor. Só vale quando há
         UM candidato; com dois, fica sem linha, porque metade de um palpite é
         pior do que nenhum.

    Não mexe em nota que já tem linha: correção feita à mão continua valendo.
    """
    from app.services import linha_produto

    try:
        if nome_arquivo.lower().endswith(".csv"):
            df = pd.read_csv(io.BytesIO(conteudo), sep=";", dtype=str)
        else:
            df = pd.read_excel(io.BytesIO(conteudo), dtype=str)
    except Exception as e:
        return {"erro": "Não consegui ler o arquivo: %s" % e, "atualizadas": 0}

    cols = {_sem_acento(c): c for c in df.columns}

    def _col(exato: str, *pedacos: str):
        """Nome exato primeiro; só depois o pedaço.

        Procurar só por pedaço erra feio nesta planilha: "faturamento" casa
        antes com "Ano/Mês do faturamento" (202610) do que com a receita, e
        "cliente" casa com "Tipo de cliente" (DISTRIBUIDOR) antes do nome. Nos
        dois casos a importação rodava bonito e respondia errado.
        """
        if exato in cols:
            return cols[exato]
        for chave, original in cols.items():
            if pedacos and all(p in chave for p in pedacos):
                return original
        return None

    c_nf = _col("numero da fatura", "numero", "fatura")
    c_fam = _col("familia", "familia")
    c_val = _col("faturamento")          # a receita, e só ela
    c_cli = _col("cliente")              # o nome, não o tipo
    # O CÓDIGO do produto responde melhor que a família: família é um balde de
    # texto, o código é o item. A planilha traz os dois, e usar só o segundo
    # deixava sem resposta nota cuja família o mapa não conhece.
    c_cod = _col("cod. produto", "cod", "produto")
    if not (c_nf and c_fam and c_val):
        return {"erro": "Não parece a base de notas item a item: faltam as colunas de "
                        "número da fatura, família e faturamento.",
                "colunas_encontradas": list(df.columns)[:30], "atualizadas": 0}

    def _texto(v) -> str:
        # Célula vazia vem como NaN (float) mesmo com dtype=str.
        return "" if v is None or v != v else str(v).strip()

    def _numero(v) -> str:
        return _texto(v).lstrip("0")

    def _valor(v) -> float:
        try:
            return float(str(v).replace(".", "").replace(",", ".")) if "," in str(v) else float(v)
        except (TypeError, ValueError):
            return 0.0

    # Linha de cada NF: a que concentra mais VALOR entre os itens dela. Mesma
    # regra do rateio das OVs — um cateter caro e cinquenta fios baratos não
    # repartem meio a meio.
    db = get_service_db()
    por_codigo = linha_produto.mapa_por_codigo(db)

    por_nf: dict = {}
    creditos: list = []          # linhas negativas, para casar devolução
    for _, r in df.iterrows():
        linha = linha_produto.resolver(
            _texto(r[c_cod]) if c_cod else None, _texto(r[c_fam]), por_codigo)
        if not linha:
            continue
        valor = _valor(r[c_val])
        por_nf.setdefault(_numero(r[c_nf]), {})
        por_nf[_numero(r[c_nf])][linha] = por_nf[_numero(r[c_nf])].get(linha, 0.0) + abs(valor)
        if valor < 0 and c_cli:
            creditos.append({"cliente": _texto(r[c_cli]).upper(),
                             "valor": round(abs(valor), 2), "linha": linha})
    por_nf = {nf: max(p, key=p.get) for nf, p in por_nf.items() if p}

    # Paginado. `.limit(20000)` parecia ler o espelho inteiro e não lia: o
    # PostgREST devolve no máximo 1000 linhas por requisição, então a partir da
    # milésima nota o classificador simplesmente não enxergava o resto — calado,
    # porque uma nota que ele nunca viu é indistinguível de uma que ele viu e
    # não soube responder. Medido em 27/11/2026: o espelho tem 1.252 notas.
    notas = []
    for _pag in range(0, 100):
        lote = db.table("notas_d365").select(
            "id, numero, chave_numero, cliente_nome, valor_total, valor_produtos, "
            "tipo_operacao, linha, pedido_id, direcao, status"
        ).limit(1000).offset(len(notas)).execute().data
        notas += lote
        if len(lote) < 1000:
            break

    por_numero, por_valor, ja_tinha, com_ov = 0, 0, 0, 0
    sem_resposta: list = []
    a_gravar: dict = {}          # linha -> [ids], para gravar em lote no fim
    for n in notas:
        if n.get("linha"):
            ja_tinha += 1
            continue
        # Nota COM OV não usa a linha daqui: a OV manda, item a item, e o
        # rateio dela é por valor de cada item — melhor do que a linha
        # predominante da nota. Preencher aqui só encheria o espelho de um
        # dado que ninguém lê. A devolução é a exceção: ela não tem OV deste
        # lado nem quando parece ter.
        if n.get("pedido_id") and n.get("tipo_operacao") != "DEVOLUCAO":
            com_ov += 1
            continue
        linha = por_nf.get(_numero(n.get("chave_numero")) or _numero(n.get("numero")))
        origem = "numero"
        if not linha and n.get("tipo_operacao") == "DEVOLUCAO":
            nome = (n.get("cliente_nome") or "").strip().upper()
            alvo = round(valor_da_nota(n), 2)
            candidatos = {c["linha"] for c in creditos
                          if c["cliente"] == nome and abs(c["valor"] - alvo) < 0.01}
            if len(candidatos) == 1:
                linha, origem = candidatos.pop(), "valor"
        if not linha:
            if n.get("tipo_operacao") == "DEVOLUCAO":
                sem_resposta.append({"nf": n.get("numero"), "cliente": n.get("cliente_nome"),
                                     "valor": round(valor_da_nota(n), 2)})
            continue
        a_gravar.setdefault(linha, []).append(n["id"])
        if origem == "numero":
            por_numero += 1
        else:
            por_valor += 1

    # Uma requisição por linha comercial, não uma por nota. Com o espelho
    # crescendo toda semana, o laço anterior fazia a importação do BI durar
    # mais a cada mês — e é ela que roda do navegador, com o tempo do gateway
    # correndo. Três linhas são três chamadas; antes eram dezenas.
    for linha, ids in a_gravar.items():
        for i in range(0, len(ids), 100):
            db.table("notas_d365").update({"linha": linha, "linha_ajustada": True})\
                .in_("id", ids[i:i + 100]).execute()

    return {
        "arquivo": nome_arquivo,
        "notas_na_planilha": len(por_nf),
        "atualizadas": por_numero + por_valor,
        "por_numero": por_numero,
        "por_valor": por_valor,
        "ja_tinham_linha": ja_tinha,
        # Fora da conta de propósito: nota com OV tira a linha da própria OV.
        "com_ov_nao_precisam": com_ov,
        "devolucoes_sem_resposta": sem_resposta,
    }


def ajustar_linha(nota_id: str, linha: Optional[str]) -> dict:
    """Corrige a linha comercial de uma nota que não passou pelo app.

    Licitação nasce vascular porque é lá que ela cai quase sempre; quando vier
    um Uro ou um RealClosure, a correção é aqui e vale só para esta nota — não
    vira regra, porque a exceção não é o caso.
    """
    from app.services import linha_produto
    # BIO entra aqui porque é um destino legítimo de correção: produto da
    # Biomedical faturado pela MSB, que conta no total e em meta nenhuma. A
    # lista sai de `linha_produto` para não haver duas verdades sobre quais
    # linhas existem — a validação ficou para trás uma vez e custou uma hora.
    validas = tuple(linha_produto.LINHAS) + (linha_produto.LINHA_BIO,)
    valor = (linha or "").strip().upper() or None
    if valor and valor not in validas:
        raise ValueError("Linha inválida: use %s." % ", ".join(validas))
    db = get_service_db()
    r = db.table("notas_d365").update({
        "linha": valor, "linha_ajustada": True,
    }).eq("id", nota_id).execute().data
    return (r or [{}])[0]


# ── Conciliação ───────────────────────────────────────────────────────────────

def _ultima_importacao(db) -> Optional[dict]:
    """A última subida do export: quando, qual arquivo, quem e quantas notas.

    A importação substitui o espelho inteiro, então todas as notas carregam o
    mesmo carimbo — basta ler o mais recente e contar quantas vieram com ele.
    """
    recente = (db.table("notas_d365").select("importado_em, importado_por, arquivo")
               .order("importado_em", desc=True).limit(1).execute().data)
    if not recente:
        return None
    r = recente[0]
    quando = r.get("importado_em")
    if not quando:
        return None
    nome = None
    if r.get("importado_por"):
        u = db.table("usuarios").select("nome").eq("id", r["importado_por"]).execute().data
        nome = (u[0].get("nome") if u else None)
    # Conta pelo ARQUIVO, não pelo carimbo: cada linha grava o seu próprio
    # importado_em e eles diferem nos microssegundos — comparar o timestamp
    # exato contava 133 de 333 notas da mesma subida.
    da_leva = [n for n in _pagina(db, "notas_d365", "arquivo")
               if n.get("arquivo") == r.get("arquivo")]
    return {"quando": quando, "arquivo": r.get("arquivo"), "por": nome,
            "notas": len(da_leva)}



def conciliacao(ini: str, fim: str) -> dict:
    """As duas pontas lado a lado no período: o que o D365 emitiu e o que o app
    registrou.

    Três buracos possíveis, e cada um tem um dono:
      · nota no D365 sem OV no app — comunicado de uso de quem não usa o app,
        ou OV que alguém esqueceu de faturar aqui;
      · OV faturada no app sem nota no D365 — número digitado errado, ou
        faturamento que não existiu;
      · a mesma nota com valor ou data diferente nos dois lados.
    """
    db = get_service_db()

    notas = _notas_do_periodo(db,
        "id, numero, chave_numero, serie, cliente_nome, cliente_conta, data_documento, "
        "data_lancamento, valor_total, valor_produtos, operacao, tipo_operacao, "
        "origem_venda, linha, linha_ajustada, direcao, status, pedido_id", ini, fim)
    classificar_na_leitura(notas)

    # Saída aprovada é tudo o que a MSB emitiu e vale; dentro disso, só venda é
    # faturamento. Com o export sem filtro vem o livro inteiro — remessa para
    # industrialização de R$ 233 mil, amostra, comodato —, e somar isso como
    # receita seria pior do que não ter espelho nenhum.
    notas_periodo = list(notas)
    vivas = [n for n in notas if _vale_como_faturamento(n)]
    receita = [n for n in vivas if _eh_receita(n)]
    # Transfer price sai das duas pontas ao mesmo tempo: se saísse só de uma, a
    # diferença entre D365 e app passaria a ser o próprio transfer price.
    notas_transfer = [n for n in receita if eh_transfer_price(n.get("cliente_nome"))]
    notas = [n for n in receita if not eh_transfer_price(n.get("cliente_nome"))]

    peds = db.table("pedidos").select(
        "id, numero_pedido, numero_nf, valor_nf, valor_produtos, data_faturamento, status, "
        "tipo_operacao, cliente_id, clientes(nome)"
    ).gte("data_faturamento", f"{ini}T00:00:00").lte("data_faturamento", f"{fim}T23:59:59")\
        .limit(5000).execute().data
    # Bonificação, amostra e consignado geram NF e NÃO são faturamento — o
    # Painel Comercial já os deixa de fora, e a conciliação tem de olhar para a
    # mesma coisa, senão a diferença entre as duas pontas vira uma doação.
    peds = [p for p in peds if conta_faturamento(p.get("tipo_operacao"))]

    app, app_transfer = {}, {}
    for p in peds:
        k = chave_nf(p.get("numero_nf"))
        if not k or p.get("status") == "CANCELADO":
            continue
        if eh_transfer_price((p.get("clientes") or {}).get("nome")):
            app_transfer[k] = p
        else:
            app[k] = p
    d365 = {n["chave_numero"]: n for n in notas}

    comunicado = [n for n in vivas if n.get("tipo_operacao") == "COMUNICADO_USO"]
    # As devolucoes sao notas de ENTRADA: nao passam por _vale_como_faturamento,
    # que so olha a saida aprovada.
    aprovadas = [n for n in notas_periodo if _aprovada(n)]
    todas_dev = [n for n in aprovadas if n.get("tipo_operacao") == "DEVOLUCAO"]
    # Transfer price sai das DUAS pontas, aqui como na receita logo acima. A
    # venda da Biomedical já não entra em "Vendas"; a devolução dela também não
    # pode sair de lá, ou o estorno derruba uma receita que nunca esteve ali.
    # Enquanto estes dois filtros faltavam, esta tela dizia 13 devoluções e
    # R$ 98.555,01 e o Painel Comercial dizia 12 e R$ 86.420,41 — a diferença
    # era exatamente a devolução da Biomedical (R$ 12.134,60).
    devolucoes = [n for n in todas_dev
                  if not eh_transfer_price(n.get("cliente_nome"))
                  and "ESTERILIZE" not in (n.get("cliente_nome") or "").upper()]
    dev_transfer = [n for n in todas_dev if eh_transfer_price(n.get("cliente_nome"))]
    simbolicas = [n for n in aprovadas if n.get("tipo_operacao") == "DEVOLUCAO_SIMBOLICA"]

    so_d365, so_app, divergentes = [], [], []
    for k, n in d365.items():
        if k in app:
            p = app[k]
            va, vd = round(valor_da_ov(p), 2), round(valor_da_nota(n), 2)
            da = str(p.get("data_faturamento") or "")[:10]
            dd = str(n.get("data_documento") or "")[:10]
            if abs(va - vd) > 0.01 or (da and dd and da != dd):
                divergentes.append({
                    "nf": n["numero"], "ov": p.get("numero_pedido"), "pedido_id": p.get("id"),
                    "valor_app": va, "valor_d365": vd, "data_app": da, "data_d365": dd,
                    "cliente": n.get("cliente_nome"),
                })
        else:
            so_d365.append({
                "id": n.get("id"),
                "nf": n["numero"], "data": n.get("data_documento"),
                "cliente": n.get("cliente_nome"), "cliente_conta": n.get("cliente_conta"),
                "valor": round(valor_da_nota(n), 2),
                "operacao": n.get("operacao"), "tipo_operacao": n.get("tipo_operacao"),
                "origem_venda": n.get("origem_venda"),
                "linha": n.get("linha"), "linha_ajustada": n.get("linha_ajustada"),
            })
    for k, p in app.items():
        if k not in d365:
            so_app.append({
                "nf": p.get("numero_nf"), "ov": p.get("numero_pedido"), "pedido_id": p.get("id"),
                "data": str(p.get("data_faturamento") or "")[:10],
                "valor": round(valor_da_ov(p), 2),
                "cliente": (p.get("clientes") or {}).get("nome"),
                "tipo_operacao": p.get("tipo_operacao"),
            })

    so_d365.sort(key=lambda x: -x["valor"])
    so_app.sort(key=lambda x: -x["valor"])
    total_d365 = round(sum(valor_da_nota(n) for n in notas), 2)
    total_app = round(sum(valor_da_ov(p) for p in app.values()), 2)
    return {
        "periodo": {"ini": ini, "fim": fim},
        # Quando o espelho foi atualizado pela última vez. Sem isto a tela não
        # distingue "o D365 e o app batem" de "o arquivo é de três dias atrás".
        "ultima_importacao": _ultima_importacao(db),
        "d365": {"qtd": len(d365), "valor": total_d365},
        "app": {"qtd": len(app), "valor": total_app},
        "diferenca": round(total_d365 - total_app, 2),
        "casam": len(d365) - len(so_d365),
        "so_d365": so_d365,
        # O mesmo dinheiro de "o app não vê", quebrado por natureza. O número
        # sozinho não diz nada: R$ 56 mil fora do app é esperado quando são 101
        # comunicados de uso que a Bio emite direto no D365, e é problema quando
        # é venda normal que alguém esqueceu de faturar aqui. São coisas
        # diferentes e estavam somadas no mesmo card.
        "so_d365_por_tipo": _por_natureza(so_d365),
        "so_app": so_app,
        "divergentes": sorted(divergentes, key=lambda x: -abs(x["valor_d365"] - x["valor_app"])),
        # Fora da conta, à vista: o material existe e a logística o movimenta,
        # mas repasse dentro do grupo não é faturamento da MSB.
        "transfer": {
            "d365_qtd": len(notas_transfer),
            "d365_valor": round(sum(valor_da_nota(n) for n in notas_transfer), 2),
            "app_qtd": len(app_transfer),
            "app_valor": round(sum(valor_da_ov(p) for p in app_transfer.values()), 2),
            # A devolução do transfer price mora AQUI, não em "Devoluções de
            # venda". Tirá-la de lá sem dar um lugar a ela só trocaria somar
            # errado por sumir — e sumir é pior, porque ninguém procura o que
            # não sabe que existe.
            "devolucao_qtd": len(dev_transfer),
            "devolucao_valor": round(sum(valor_da_nota(n) for n in dev_transfer), 2),
            "d365_liquido": round(sum(valor_da_nota(n) for n in notas_transfer)
                                  - sum(valor_da_nota(n) for n in dev_transfer), 2),
            "notas": sorted([{
                "id": n.get("id"), "nf": n["numero"], "data": n.get("data_documento"),
                "cliente": n.get("cliente_nome"),
                "valor": round(valor_da_nota(n), 2),
                "no_app": n["chave_numero"] in app_transfer,
            } for n in notas_transfer], key=lambda x: -x["valor"]),
            "devolucoes": sorted([{
                "id": n.get("id"), "nf": n["numero"], "data": n.get("data_documento"),
                "cliente": n.get("cliente_nome"),
                "valor": round(valor_da_nota(n), 2),
            } for n in dev_transfer], key=lambda x: -x["valor"]),
        },
        # Devolucao e venda desfeita: o faturamento bruto continua sendo o que
        # saiu, e o liquido e o que ficou. Os dois aparecem, porque a meta olha
        # um e o caixa olha o outro.
        "devolucoes": {
            "qtd": len(devolucoes),
            "valor": round(sum(valor_da_nota(n) for n in devolucoes), 2),
            "liquido": round(total_d365 - sum(valor_da_nota(n) for n in devolucoes), 2),
            "notas": sorted([{
                "id": n.get("id"), "nf": n["numero"], "data": n.get("data_documento"),
                "cliente": n.get("cliente_nome"),
                "valor": round(valor_da_nota(n), 2),
                "operacao": n.get("operacao"),
                "ov": (app.get(n["chave_numero"]) or {}).get("numero_pedido"),
                # A linha da devolução decide de QUAL meta o estorno sai. O
                # D365 não diz, e o espelho não guarda item: quem sabe é quem
                # olha a nota. Sem isso, a devolução some do total e não sai de
                # meta nenhuma.
                "linha": n.get("linha"), "linha_ajustada": n.get("linha_ajustada"),
            } for n in devolucoes], key=lambda x: (str(x["data"] or ""), x["nf"])),
            "simbolicas_qtd": len(simbolicas),
            "simbolicas_valor": round(sum(valor_da_nota(n) for n in simbolicas), 2),
        },
        # Comunicado de uso tem dona: quem emite essas notas no D365 quer
        # conferir, quando o relatorio sobe, o que foi lancado em nome dela.
        # Elas ja estao somadas no faturamento acima — isto aqui e a lista,
        # nao um bloco a parte da conta.
        "comunicado_uso": {
            "qtd": len(comunicado),
            "valor": round(sum(valor_da_nota(n) for n in comunicado), 2),
            "notas": sorted([{
                "id": n.get("id"), "nf": n["numero"], "data": n.get("data_documento"),
                "cliente": n.get("cliente_nome"), "cliente_conta": n.get("cliente_conta"),
                "valor": round(valor_da_nota(n), 2),
                "operacao": n.get("operacao"),
                "origem_venda": n.get("origem_venda"),
                "linha": n.get("linha"), "linha_ajustada": n.get("linha_ajustada"),
                "ov": (app.get(n["chave_numero"]) or app_transfer.get(n["chave_numero"]) or {})
                      .get("numero_pedido"),
            } for n in comunicado], key=lambda x: (str(x["data"] or ""), x["nf"])),
            "por_cliente": _agrupar(comunicado, lambda n: n.get("cliente_nome") or "(sem cliente)"),
        },
        "por_tipo": _agrupar_por_tipo(notas),
        # Operação que o app ainda não sabe traduzir. Fica FORA do faturamento
        # até alguém dizer o que é — e aparece aqui para que seja dito.
        "a_classificar": _agrupar([n for n in vivas if not n.get("tipo_operacao")],
                                  lambda n: n.get("operacao") or "(sem descrição)"),
        # O que a MSB emitiu e NÃO é venda: remessa para industrialização,
        # amostra, bonificação, comodato. Fica à vista porque passa pela
        # logística, e fora do faturamento porque não é receita.
        "saidas_sem_receita": _agrupar(
            [n for n in vivas if not _eh_receita(n) and n.get("tipo_operacao")],
            lambda n: n.get("tipo_operacao")),
        "por_origem": _agrupar(notas, lambda n: n.get("origem_venda") or "COMERCIAL"),
        # Linha das notas que NÃO passaram pelo app: é o pedaço do faturamento
        # que o placar por canal perderia quando a licitação sair daqui.
        "linha_sem_ov": _agrupar([n for n in notas if not n.get("pedido_id")],
                                 lambda n: n.get("linha") or "SEM LINHA"),
        # Sem nota importada no período não há conciliação a fazer: a tela diz
        # "importe o export do mês" em vez de acusar um buraco de 100%. Conta o
        # transfer price também: mês só com nota de Biomedical tem espelho.
        "sem_espelho": len(notas_periodo) == 0,
        # Importou, mas sem a coluna que diz a natureza da nota: a tela tem de
        # mandar reexportar em vez de dizer "nenhuma nota importada".
        "importadas_sem_natureza": sum(1 for n in notas_periodo
                                       if not n.get("tipo_operacao")),
        "notas_no_periodo": len(notas_periodo),
    }


# ── Complemento: o faturamento que não passa pelo app ─────────────────────────

VAZIO = {"qtd": 0, "valor": 0.0, "por_dia": {}, "por_linha": {},
         "licitacao": {"qtd": 0, "valor": 0.0}, "notas": []}


def nfs_do_app(db) -> set:
    """Toda NF que já existe numa OV viva, normalizada por `chave_nf`.

    Isto era o gargalo do app inteiro. O app grava o número ora "21083", ora
    "000021083", ora "0021178" — então a consulta perguntava por TODAS as
    variantes de zeros à esquerda de cada nota do mês: 233 notas viravam 1.165
    variantes, em 30 consultas de 40. Cada uma levava quase um segundo (não há
    índice em `numero_nf`), e davam 26 s — dentro de `complemento_do_periodo`,
    que por sua vez está dentro do painel financeiro, do faturamento por dia,
    das vendas por linha e da faixa de meta que roda em TODA tela.

    Ler os números uma vez e normalizar em Python faz o mesmo em 1,4 s: 1.087
    pedidos em duas páginas. A lista de variantes deixa de existir — normalizar
    os dois lados é o que `chave_nf` sempre fez.
    """
    return {chave_nf(r["numero_nf"])
            for r in ler_tudo(lambda lim, off: db.table("pedidos")
                              .select("numero_nf, status")
                              .limit(lim).offset(off).execute().data)
            if r.get("numero_nf") and r.get("status") != "CANCELADO"}

VAZIO_DEVOLUCAO = {"qtd": 0, "valor": 0.0, "por_linha": {},
                   "sem_linha": {"qtd": 0, "valor": 0.0}, "notas": []}


def devolucoes_do_periodo(ini: str, fim: str, transfer: bool = False) -> dict:
    """Venda desfeita no período — o que a meta tem de devolver.

    `transfer=True` devolve o OUTRO lado: a devolução da Biomedical, que não
    sai de "Vendas" porque a venda dela também não entra. Ela precisa de um
    caminho próprio, senão fica só excluída — e o balde do transfer price
    mostraria o bruto como se nada tivesse voltado.

    Fica fora daqui, de propósito:

      · DEVOLUCAO_SIMBOLICA, que não é venda desfeita: é o acerto fiscal do
        material que estava em consignação e foi usado. Somá-la inflaria o
        estorno de outubro de R$ 51.705,85 para R$ 84 mil, estornando vendas
        que aconteceram;
      · transfer price, que não entrou na receita e por isso não sai dela.

    A devolução vem só do espelho: ela é nota de ENTRADA e não nasce de OV
    nenhuma — em outubro, as 6 que existem não têm OV do lado de cá.

    `por_linha` só tem o que dá para afirmar. A nota de devolução chega sem
    linha (o D365 não diz, e o espelho não guarda item), então o normal é cair
    tudo em `sem_linha` até alguém dizer qual é, na tela do faturamento
    conferido. Chutar a linha aqui seria tirar dinheiro da meta de alguém no
    palpite.
    """
    db = get_service_db()
    notas = _notas_do_periodo(db,
        "id, numero, chave_numero, cliente_nome, data_documento, data_lancamento, "
        "valor_total, valor_produtos, operacao, tipo_operacao, origem_venda, linha, "
        "linha_ajustada, direcao, status", ini, fim)
    classificar_na_leitura(notas)

    devolucoes = [n for n in notas
                  if _aprovada(n)
                  and n.get("tipo_operacao") == "DEVOLUCAO"
                  and eh_transfer_price(n.get("cliente_nome")) == transfer
                  and "ESTERILIZE" not in (n.get("cliente_nome") or "").upper()]
    if not devolucoes:
        return {**VAZIO_DEVOLUCAO, "por_linha": {}, "sem_linha": {"qtd": 0, "valor": 0.0},
                "notas": []}

    por_linha: dict = {}
    sem_linha = {"qtd": 0, "valor": 0.0}
    for n in devolucoes:
        v = valor_da_nota(n)
        alvo = por_linha.setdefault(n["linha"], {"qtd": 0, "valor": 0.0}) if n.get("linha") else sem_linha
        alvo["qtd"] += 1
        alvo["valor"] = round(alvo["valor"] + v, 2)

    return {
        "qtd": len(devolucoes),
        "valor": round(sum(valor_da_nota(n) for n in devolucoes), 2),
        "por_linha": por_linha,
        "sem_linha": sem_linha,
        "notas": sorted([{
            "id": n.get("id"), "nf": n.get("numero"),
            "data": data_competencia(n), "data_nota": str(n.get("data_documento") or "")[:10],
            "cliente": n.get("cliente_nome"), "valor": round(valor_da_nota(n), 2),
            "operacao": n.get("operacao"), "linha": n.get("linha"),
            "linha_ajustada": n.get("linha_ajustada"),
        } for n in devolucoes], key=lambda x: (str(x["data"] or ""), x["nf"])),
    }


def complemento_do_periodo(ini: str, fim: str, transfer: bool = False) -> dict:
    """As notas do espelho que NÃO têm OV no app — e só elas.

    `transfer=True` devolve o OUTRO lado: a venda PARA a Biomedical que não
    passou pelo app. Ela também não é faturamento, e por isso sai daqui por
    padrão — mas precisa de um caminho, senão some. Em novembro/2026 sumiam
    R$ 285.341,50 em 3 notas: o Painel Comercial montava o balde do transfer
    só com OV, e essas três nasceram no D365.

    É o modelo híbrido que o Tássio pediu (14/10/2026), e ele vem do desenho da
    operação, não de preferência de ninguém:

      · venda normal e venda direta de licitação continuam nascendo no app, com
        kanban e expedição nossos — o faturamento delas sai da OV, como hoje,
        e nada muda;
      · comunicado de uso não passa por aqui: a Bio emite no D365 e não há o que
        a logística faça. Essa nota só existe no espelho.

    Somar as duas fontes direto contaria em dobro tudo o que passou pelo app.
    Por isso o complemento é a DIFERENÇA: nota do D365 sem NF correspondente em
    nenhuma OV viva. O par é conferido ao vivo (e não pelo `pedido_id` gravado
    na importação), senão uma OV faturada depois do import entraria duas vezes.

    Fora: transfer price, devolução, bonificação, amostra e consignado — o que
    não é receita de venda não vira faturamento só porque veio do D365.
    """
    db = get_service_db()
    notas = _notas_do_periodo(db,
        "id, numero, chave_numero, cliente_nome, data_documento, data_lancamento, "
        "valor_total, valor_produtos, operacao, tipo_operacao, origem_venda, linha, "
        "direcao, status", ini, fim)
    classificar_na_leitura(notas)

    notas = [n for n in notas
             if _vale_como_faturamento(n)
             and eh_transfer_price(n.get("cliente_nome")) == transfer
             # Tipo EXPLÍCITO, não o default: `conta_faturamento(None)` trata
             # nulo como venda normal — regra boa para a OV antiga do app, que
             # nasceu antes do campo existir, e perigosa aqui. Com o export sem
             # filtro, uma operação que eu ainda não sei traduzir (remessa para
             # conserto, por exemplo) entraria como receita. Nota sem natureza
             # conhecida fica de fora e aparece em "a classificar".
             and _eh_receita(n)]
    if not notas:
        return dict(VAZIO)

    # Fora do laço: dentro dele, a leitura inteira rodaria uma vez por nota.
    no_app = nfs_do_app(db)
    orfas = [n for n in notas if n["chave_numero"] not in no_app]
    if not orfas:
        return dict(VAZIO)

    por_dia: dict = {}
    por_linha: dict = {}
    licit = {"qtd": 0, "valor": 0.0}
    for n in orfas:
        v = valor_da_nota(n)
        dia = data_competencia(n)
        d = por_dia.setdefault(dia, {"qtd": 0, "valor": 0.0})
        d["qtd"] += 1
        d["valor"] = round(d["valor"] + v, 2)
        linha = n.get("linha") or "SEM_LINHA"
        g = por_linha.setdefault(linha, {"qtd": 0, "valor": 0.0})
        g["qtd"] += 1
        g["valor"] = round(g["valor"] + v, 2)
        if (n.get("origem_venda") or "") == "LICITACAO":
            licit["qtd"] += 1
            licit["valor"] = round(licit["valor"] + v, 2)

    return {
        "qtd": len(orfas),
        "valor": round(sum(valor_da_nota(n) for n in orfas), 2),
        "por_dia": por_dia,
        "por_linha": por_linha,
        "licitacao": licit,
        "notas": sorted([{
            "id": n.get("id"), "nf": n.get("numero"),
            "data": data_competencia(n), "data_nota": str(n.get("data_documento") or "")[:10],
            "cliente": n.get("cliente_nome"), "valor": round(valor_da_nota(n), 2),
            "tipo_operacao": n.get("tipo_operacao"), "linha": n.get("linha"),
            "origem_venda": n.get("origem_venda"),
        } for n in orfas], key=lambda x: -x["valor"]),
    }
