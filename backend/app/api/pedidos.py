from datetime import date
from typing import List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel

from app.core.deps import get_current_user, lider_ou_superior
from app.models.schemas import (
    AgendarColetaRequest,
    AlterarStatusRequest,
    BloquearPedidoRequest,
    ComunicadoUsoCreate,
    ConfirmarColetaRequest,
    CotacaoFreteRequest,
    DevolucaoCreate,
    DevolverAoCrmRequest,
    EditarItensRequest,
    DataFaturamentoRequest,
    FaturamentoRequest,
    MetaFaturamentoRequest,
    TransportadoraClienteRequest,
    FinalizarConferenciaRequest,
    FinalizarSeparacaoRequest,
    GerarOVRequest,
    ImportacaoResultado,
    OcorrenciaCreate,
    OcorrenciaFechar,
    PedidoCreate,
    PedidoOutboundCreate,
    ReclassificarCanalRequest,
    VendaBioRequest,
    RejeicaoSefazRequest, TrocarOVRequest, EsperaRequest, AgendamentoRequest,
    TratativaRequest,
    UsuarioOut,
    DevolverPendenciaRequest, DevolverReservaRequest,
    DadosOVUpdate,
    AdicionarItensRequest,
)
from app.services import (anexo_service, importacao_service, notas_d365_service,
                          pedido_service)

router = APIRouter(prefix="/pedidos", tags=["pedidos"])


# ── CRUD Pedidos ───────────────────────────────────────────────────────────────

@router.post("", status_code=201)
def criar_pedido(payload: PedidoCreate, usuario: UsuarioOut = Depends(get_current_user)):
    return pedido_service.criar_pedido(payload, usuario)


@router.post("/outbound", status_code=201)
def criar_pedido_outbound(payload: PedidoOutboundCreate, usuario: UsuarioOut = Depends(get_current_user)):
    """Venda outbound fechada direto pelo comercial (sem passar pelo CRM).
    Cai no kanban em AGUARD_DADOS_OV — operações completa o número da OV depois."""
    return pedido_service.criar_pedido_outbound(payload, usuario)


@router.post("/comunicado-uso", status_code=201)
def criar_comunicado_uso(payload: ComunicadoUsoCreate, usuario: UsuarioOut = Depends(get_current_user)):
    return pedido_service.criar_comunicado_uso(payload, usuario)


@router.post("/devolucao", status_code=201)
def criar_devolucao(payload: DevolucaoCreate, usuario: UsuarioOut = Depends(get_current_user)):
    """Registra a devolução de uma venda — não soma no faturamento bruto,
    subtrai do líquido (mesma lógica do "Valor correto" do D365)."""
    return pedido_service.criar_devolucao(payload, usuario)


@router.post("/resumo-diario")
def enviar_resumo_diario(_: UsuarioOut = Depends(get_current_user)):
    """Envia o resumo do dia ao canal Teams (o mesmo do envio automático das 08h)."""
    from app.services import resumo_service
    return resumo_service.enviar_resumo(forcar=True)


@router.get("/meta")
def obter_meta(competencia: str = Query(...), _: UsuarioOut = Depends(get_current_user)):
    """Meta de faturamento do mês (competencia = 'YYYY-MM')."""
    return pedido_service.obter_meta(competencia)


@router.put("/meta")
def definir_meta(payload: MetaFaturamentoRequest, _: UsuarioOut = Depends(get_current_user)):
    return pedido_service.definir_meta(payload.competencia, payload.canal, payload.valor)


@router.get("")
def listar_pedidos(
    status: Optional[str] = Query(None),
    cliente_id: Optional[UUID] = Query(None),
    data_inicio: Optional[date] = Query(None),
    data_fim: Optional[date] = Query(None),
    prioridade: Optional[str] = Query(None),
    atrasados: Optional[bool] = Query(None),
    _: UsuarioOut = Depends(get_current_user),
):
    return pedido_service.listar_pedidos(
        status_filter=status,
        cliente_id=str(cliente_id) if cliente_id else None,
        data_inicio=data_inicio,
        data_fim=data_fim,
        prioridade=prioridade,
        atrasados=atrasados,
    )


@router.get("/familia/{numero_pedido}")
def listar_familia(numero_pedido: str, _: UsuarioOut = Depends(get_current_user)):
    return pedido_service.listar_familia(numero_pedido)


@router.get("/{pedido_id}")
def obter_pedido(pedido_id: UUID, _: UsuarioOut = Depends(get_current_user)):
    return pedido_service.obter_pedido(str(pedido_id))


# Ate 24/08/2026 a autoria da movimentacao nao valia: o codigo gravava sempre o
# primeiro usuario da tabela, nao quem agiu — 91% do historico de uma semana saiu
# no nome de uma pessoa do comercial que nao tinha feito inventario nenhum.
# Mostrar aquele nome seria afirmar uma coisa falsa sobre alguem, entao o historico
# ate ali aparece sem autor.
#
# O corte e 25/08 e nao 24/08 de proposito: a correcao subiu no dia 24, e as
# movimentacoes gravadas ANTES do deploy daquele mesmo dia ainda saíram erradas.
# Perder um dia de autoria correta e melhor do que exibir um dia de autoria falsa.
_AUTORIA_CONFIAVEL_A_PARTIR_DE = "2026-08-25"


@router.get("/{pedido_id}/movimentacoes")
def listar_movimentacoes(pedido_id: UUID, _: UsuarioOut = Depends(get_current_user)):
    """Histórico da OV, com quem fez cada passo."""
    from app.core.database import get_service_db
    db = get_service_db()
    rows = db.table("movimentacoes").select(
        "status_anterior, status_novo, observacao, criado_em, usuarios(nome)"
    ).eq("pedido_id", str(pedido_id)).order("criado_em").execute().data

    for r in rows:
        nome = (r.pop("usuarios", None) or {}).get("nome")
        confiavel = str(r.get("criado_em") or "")[:10] >= _AUTORIA_CONFIAVEL_A_PARTIR_DE
        r["usuario"] = nome if (nome and confiavel) else None
    return rows


@router.patch("/{pedido_id}/completar-dados-crm")
def completar_dados_ov(pedido_id: UUID, payload: GerarOVRequest,
                       usuario: UsuarioOut = Depends(get_current_user)):
    """Completa uma OV-esqueleto criada pelo ganho de uma oportunidade no CRM:
    número real (D365), data prevista e frete. Sai de AGUARD_DADOS_OV direto
    para LIBERADO."""
    return pedido_service.completar_dados_ov(
        str(pedido_id), payload.numero_pedido, payload.data_prevista_entrega,
        payload.tipo_frete, payload.local_entrega, usuario,
        payload.condicao_pagamento)


@router.patch("/{pedido_id}/dados")
def atualizar_dados_ov(pedido_id: UUID, payload: DadosOVUpdate,
                       usuario: UsuarioOut = Depends(get_current_user)):
    """Corrige os dados cadastrais da OV (cliente, condição de pagamento, local
    de entrega, etc.) enquanto ela não faturou. Cada alteração vai para o
    histórico com o valor de antes e o de depois."""
    return pedido_service.atualizar_dados(str(pedido_id), payload.alteracoes(), usuario)


@router.get("/{pedido_id}/divergencia-nf")
def divergencia_nf(pedido_id: UUID, _: UsuarioOut = Depends(get_current_user)):
    """Onde a OV discorda da própria nota fiscal, campo a campo.

    Não altera nada: é o que a tela mostra antes de alguém decidir alinhar.
    """
    return pedido_service.divergencia_nf(str(pedido_id))


class AlinharNFRequest(BaseModel):
    # Lista explícita: alinhar é uma decisão por campo, não um "corrige tudo".
    # O valor não vem daqui — vem da nota —, só a escolha de quais campos.
    campos: List[str]


@router.post("/{pedido_id}/alinhar-nf")
def alinhar_a_nf(pedido_id: UUID, payload: AlinharNFRequest,
                 usuario: UsuarioOut = Depends(get_current_user)):
    """Copia para a OV o que o espelho fiscal diz, nos campos escolhidos.

    Vale mesmo depois do faturamento — é justamente aí que serve. Não é edição
    livre: o único valor possível é o da nota, e cada alinhamento vai para o
    histórico com o antes e o depois.

    Fechado para a Biomedical: `/pedidos` está no escopo deles (lançam OV e
    acompanham entrega), mas o escopo é por prefixo e não alcança uma rota no
    meio do caminho. Alinhar mexe em valor e natureza — portanto em receita e
    meta da MSB —, e essa decisão é da operação daqui.
    """
    if getattr(usuario, "perfil", None) == "BIO":
        raise HTTPException(status_code=403,
                            detail="Alinhar a OV à NF é da operação da MSB.")
    return pedido_service.alinhar_a_nf(str(pedido_id), payload.campos, usuario)


@router.patch("/{pedido_id}/canal-licitacao")
def reclassificar_canal_licitacao(pedido_id: UUID, payload: ReclassificarCanalRequest,
                                  usuario: UsuarioOut = Depends(get_current_user)):
    """Reclassifica uma OV de licitação legado para Uro/Vascular (drill-down do Painel Comercial)."""
    return pedido_service.reclassificar_canal_licitacao(str(pedido_id), payload.canal.value, usuario)


@router.patch("/{pedido_id}/venda-bio")
def marcar_venda_bio(pedido_id: UUID, payload: VendaBioRequest,
                     usuario: UsuarioOut = Depends(get_current_user)):
    """Marca (ou desmarca) a OV como venda fechada pela Biomedical.

    Sem trava de status: a OV já está faturada quando a pergunta aparece, no
    fechamento do mês. Isto não muda a NF — muda para qual meta a receita vai.
    """
    return pedido_service.marcar_venda_bio(str(pedido_id), payload.venda_bio, usuario)


@router.patch("/{pedido_id}/itens")
def editar_itens(pedido_id: UUID, payload: EditarItensRequest,
                 usuario: UsuarioOut = Depends(get_current_user)):
    """Substitui os itens da OV — ex.: item sem estoque trocado por outro.
    Bloqueado depois de FATURADO (o item vira o que está na NF).

    Responde 409 ESTOQUE_INSUFICIENTE quando o AUMENTO pedido não cabe no
    estoque; o operador confirma o parcial e reenvia com decisao_estoque."""
    return pedido_service.editar_itens(
        str(pedido_id), payload.itens, usuario,
        decisao=payload.decisao_estoque,
        observacao_estoque=payload.observacao_estoque,
        previsao_pcp=payload.previsao_pcp_iso(),
        escolha_estoque=payload.escolha_por_produto(),
        retirada_e_correcao=payload.retirada_e_correcao,
    )


@router.post("/{pedido_id}/adicionar-itens")
def adicionar_itens(pedido_id: UUID, payload: AdicionarItensRequest,
                    usuario: UsuarioOut = Depends(get_current_user)):
    """Acrescenta itens a uma OV existente. O que tem estoque entra na OV; o que
    falta vira saldo na pendência dela (2ª remessa, mesma OV, NF própria).

    Responde 409 ESTOQUE_INSUFICIENTE quando falta material; o operador escolhe
    quanto levar e reenvia com decisao_estoque."""
    return pedido_service.adicionar_itens(
        str(pedido_id), payload.itens, usuario,
        decisao=payload.decisao_estoque,
        observacao_estoque=payload.observacao_estoque,
        previsao_pcp=payload.previsao_pcp_iso(),
        escolha=payload.escolha_por_produto(),
    )


@router.post("/{pedido_id}/devolver-reserva")
def devolver_reserva(pedido_id: UUID, payload: DevolverReservaRequest,
                     usuario: UsuarioOut = Depends(get_current_user)):
    """Libera para o estoque parte do que esta OV reservou, jogando o saldo na
    pendência dela. Usado na tela de Estoque, no detalhe do comprometido."""
    return pedido_service.devolver_reserva(
        str(pedido_id), payload.codigo, payload.qtd, usuario, payload.observacao)


@router.patch("/{pedido_id}/status")
def alterar_status(
    pedido_id: UUID,
    payload: AlterarStatusRequest,
    usuario: UsuarioOut = Depends(get_current_user),
):
    return pedido_service.alterar_status(str(pedido_id), payload.novo_status.value, usuario, payload.observacao)


class ReativarRequest(BaseModel):
    motivo: str
    dados: Optional[dict] = None


@router.post("/{pedido_id}/reativar")
def reativar_pedido(
    pedido_id: UUID,
    payload: ReativarRequest,
    usuario: UsuarioOut = Depends(get_current_user),
):
    return pedido_service.reativar_pedido(str(pedido_id), payload.motivo, usuario, payload.dados)


class RetornarEtapaRequest(BaseModel):
    status_destino: str
    motivo: str = ''
    registrar_ocorrencia: bool = True


@router.post("/{pedido_id}/retornar-etapa")
def retornar_etapa(
    pedido_id: UUID,
    payload: RetornarEtapaRequest,
    usuario: UsuarioOut = Depends(get_current_user),
):
    from app.core.database import get_service_db
    from app.services.inventario_service import _agora, _get_usuario_real
    from app.models.enums import StatusPedido

    db = get_service_db()
    uid = _get_usuario_real(str(usuario.id))

    pedido = db.table("pedidos").select("*").eq("id", str(pedido_id)).single().execute().data
    if not pedido:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="Pedido não encontrado")

    status_anterior = pedido["status"]
    agora = _agora()

    # Se estava no pallet, remove o vinculo (DELETE — tabela nao tem coluna status)
    if status_anterior == StatusPedido.AGUARD_COLETA.value:
        db.table("pallet_pedidos").delete().eq("pedido_id", str(pedido_id)).execute()

    # Atualiza status
    db.table("pedidos").update({
        "status": payload.status_destino,
        "atualizado_em": agora,
    }).eq("id", str(pedido_id)).execute()

    # Movimentação
    db.table("movimentacoes").insert({
        "pedido_id": str(pedido_id),
        "status_anterior": status_anterior,
        "status_novo": payload.status_destino,
        "usuario_id": uid,
        "observacao": f"↩ Retorno de etapa. Motivo: {payload.motivo}",
        "criado_em": agora,
    }).execute()

    # Ocorrência — só cria se solicitado
    if payload.registrar_ocorrencia:
        db.table("ocorrencias").insert({
            "pedido_id": str(pedido_id),
            "tipo": "Retornou a OV",
            "descricao": (
                f"OV {pedido['numero_pedido']} retornou de '{status_anterior}' para '{payload.status_destino}'.\n"
                f"Motivo: {payload.motivo}"
            ),
            "responsavel_id": uid,
            "status": "FECHADA",
            "resolucao": payload.motivo,
            "resolvido_por": uid,
            "resolvido_em": agora,
            "criado_em": agora,
        }).execute()

    return {"ok": True, "status_anterior": status_anterior, "status_novo": payload.status_destino}


class CancelarRequest(BaseModel):
    motivo: str


@router.post("/{pedido_id}/devolver-pendencia")
def devolver_para_pendencia_comercial(pedido_id: UUID, payload: DevolverPendenciaRequest,
                                      usuario: UsuarioOut = Depends(get_current_user)):
    """Joga a OV de volta para a pendência do comercial — inteira ou em parte.

    Sem `itens` devolve a OV toda; com lista, só as quantidades escolhidas. O
    estoque volta a ficar disponível na hora e o saldo continua devido ao
    cliente, para sair como 2a remessa quando houver material.

    Recusado depois de faturar: ali o material já saiu.
    """
    return pedido_service.devolver_ov_para_pendencia(
        str(pedido_id), usuario,
        itens=([{"codigo": i.codigo, "qtd": i.qtd} for i in payload.itens]
               if payload.itens is not None else None),
        observacao=payload.observacao)


@router.post("/{pedido_id}/devolver-crm")
def devolver_ao_crm(
    pedido_id: UUID,
    payload: DevolverAoCrmRequest,
    usuario: UsuarioOut = Depends(get_current_user),
):
    """Devolve ao comercial uma OV que nasceu do CRM, na etapa que ele escolher.

    A OV é cancelada e a oportunidade volta para o funil. Só vale antes de faturar —
    depois disso a OV é documento fiscal.
    """
    return pedido_service.devolver_ao_crm(
        str(pedido_id), payload.estagio, payload.motivo, usuario)


@router.post("/{pedido_id}/cancelar")
def cancelar_pedido(
    pedido_id: UUID,
    payload: CancelarRequest,
    usuario: UsuarioOut = Depends(get_current_user),
):
    from app.core.database import get_service_db
    from app.services.inventario_service import _agora, _get_usuario_real
    from app.models.enums import StatusPedido

    db = get_service_db()
    uid = _get_usuario_real(str(usuario.id))

    pedido = db.table("pedidos").select("*").eq("id", str(pedido_id)).single().execute().data
    if not pedido:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="Pedido não encontrado")

    if pedido["status"] in (StatusPedido.EXPEDIDO.value, StatusPedido.CANCELADO.value):
        from fastapi import HTTPException
        raise HTTPException(status_code=422, detail="Pedido já expedido ou cancelado não pode ser cancelado")

    status_anterior = pedido["status"]
    agora = _agora()

    # Cancela o pedido
    db.table("pedidos").update({
        "status": StatusPedido.CANCELADO.value,
        "atualizado_em": agora,
    }).eq("id", str(pedido_id)).execute()

    # Remove do pallet se estiver em algum
    db.table("pallet_pedidos").update({
        "status": "CANCELADO",
    }).eq("pedido_id", str(pedido_id)).eq("status", "AGUARDANDO").execute()

    # Registra movimentação
    db.table("movimentacoes").insert({
        "pedido_id": str(pedido_id),
        "status_anterior": status_anterior,
        "status_novo": StatusPedido.CANCELADO.value,
        "usuario_id": uid,
        "observacao": f"OV cancelada. Motivo: {payload.motivo}",
        "criado_em": agora,
    }).execute()

    # Registra ocorrência
    db.table("ocorrencias").insert({
        "pedido_id": str(pedido_id),
        "tipo": "Cancelamento de OV",
        "descricao": f"OV {pedido['numero_pedido']} cancelada.\nStatus no momento do cancelamento: {status_anterior}\nMotivo: {payload.motivo}",
        "responsavel_id": uid,
        "status": "FECHADA",
        "resolucao": payload.motivo,
        "resolvido_por": uid,
        "resolvido_em": agora,
        "criado_em": agora,
    }).execute()

    # Desfaz o vínculo com a oportunidade do CRM, se houver.
    #
    # Sem isto a oportunidade continuava exibindo um link para uma OV cancelada e
    # se declarando com repasse CONCLUIDO — e, pior, a liberação da pendência de
    # estoque ficava travada, porque uma OV cancelada não aceita remessa derivada.
    # Soltando o vínculo, a venda volta para a fila de Repasse p/ OV e a pendência
    # volta a poder abrir uma OV nova.
    try:
        vinculadas = db.table("crm_oportunidades").select("id, titulo")\
            .eq("gerado_ov_id", str(pedido_id)).execute().data
        for opp in vinculadas:
            db.table("crm_oportunidades").update({
                "gerado_ov_id": None,
                "gerado_ov_ref": None,
                "repasse_status": "AGUARDANDO",
                "atualizado_em": agora,
            }).eq("id", opp["id"]).execute()
    except Exception:
        # Cancelar a OV é a operação principal e já foi feita; se a limpeza do
        # vínculo falhar (coluna ausente, CRM indisponível), não desfaz o resto.
        pass

    return {"ok": True, "numero_pedido": pedido["numero_pedido"], "motivo": payload.motivo}


@router.patch("/{pedido_id}/bloquear")
def bloquear_pedido(
    pedido_id: UUID,
    payload: BloquearPedidoRequest,
    usuario: UsuarioOut = Depends(lider_ou_superior),
):
    return pedido_service.alterar_status(str(pedido_id), "BLOQUEADO", usuario, payload.motivo)


# ── Separação ──────────────────────────────────────────────────────────────────

@router.post("/{pedido_id}/separacao/iniciar")
def iniciar_separacao(pedido_id: UUID, usuario: UsuarioOut = Depends(get_current_user)):
    return pedido_service.iniciar_separacao(str(pedido_id), usuario)


@router.post("/{pedido_id}/separacao/finalizar")
def finalizar_separacao(
    pedido_id: UUID,
    payload: FinalizarSeparacaoRequest,
    usuario: UsuarioOut = Depends(get_current_user),
):
    return pedido_service.finalizar_separacao(str(pedido_id), payload, usuario)


# ── Conferência ────────────────────────────────────────────────────────────────

@router.post("/{pedido_id}/conferencia/iniciar")
def iniciar_conferencia(pedido_id: UUID, usuario: UsuarioOut = Depends(get_current_user)):
    return pedido_service.iniciar_conferencia(str(pedido_id), usuario)


@router.post("/{pedido_id}/conferencia/finalizar")
def finalizar_conferencia(
    pedido_id: UUID,
    payload: FinalizarConferenciaRequest,
    usuario: UsuarioOut = Depends(get_current_user),
):
    return pedido_service.finalizar_conferencia(str(pedido_id), payload, usuario)


# ── Tratativa ──────────────────────────────────────────────────────────────────

@router.post("/{pedido_id}/tratativa")
def registrar_tratativa(
    pedido_id: UUID,
    payload: TratativaRequest,
    usuario: UsuarioOut = Depends(lider_ou_superior),
):
    return pedido_service.registrar_tratativa(str(pedido_id), payload, usuario)


# ── Faturamento ────────────────────────────────────────────────────────────────

@router.post("/{pedido_id}/cotacao-frete")
def registrar_cotacao_frete(
    pedido_id: UUID,
    payload: CotacaoFreteRequest,
    usuario: UsuarioOut = Depends(get_current_user),
):
    return pedido_service.registrar_cotacao_frete(str(pedido_id), payload, usuario)


@router.post("/{pedido_id}/transportadora-cliente")
def registrar_transportadora_cliente(
    pedido_id: UUID,
    payload: TransportadoraClienteRequest,
    usuario: UsuarioOut = Depends(get_current_user),
):
    return pedido_service.registrar_transportadora_cliente(str(pedido_id), payload, usuario)


@router.post("/{pedido_id}/faturamento")
def registrar_faturamento(
    pedido_id: UUID,
    payload: FaturamentoRequest,
    usuario: UsuarioOut = Depends(get_current_user),
):
    return pedido_service.registrar_faturamento(str(pedido_id), payload, usuario)


@router.patch("/{pedido_id}/data-faturamento")
def corrigir_data_faturamento(
    pedido_id: UUID,
    payload: DataFaturamentoRequest,
    usuario: UsuarioOut = Depends(get_current_user),
):
    """Corrige a competência de uma OV já faturada (nota emitida em outro dia)."""
    return pedido_service.corrigir_data_faturamento(str(pedido_id), payload, usuario)


@router.post("/{pedido_id}/rejeicao-sefaz")
def trocar_ov_por_rejeicao(
    pedido_id: UUID,
    payload: RejeicaoSefazRequest,
    usuario: UsuarioOut = Depends(get_current_user),
):
    """A SEFAZ rejeitou a nota: troca o número da OV e mantém a logística.

    O D365 abre uma OV nova, mas o material já está separado, cubado e no
    pallet — refazer a expedição por um erro fiscal é trabalho jogado fora.
    """
    return pedido_service.trocar_numero_por_rejeicao(
        str(pedido_id), payload.novo_numero, payload.motivo, usuario)


@router.post("/{pedido_id}/parar")
def parar_venda(
    pedido_id: UUID,
    payload: EsperaRequest,
    usuario: UsuarioOut = Depends(get_current_user),
):
    """O cliente adiou: a venda sai do kanban e fica nas Pendencias, com motivo.

    Nao e cancelamento — a venda continua viva e volta pelo /retomar.
    """
    return pedido_service.marcar_espera(
        str(pedido_id), payload.tipo, payload.motivo, usuario)


@router.patch("/{pedido_id}/agendamento")
def definir_agendamento(
    pedido_id: UUID,
    payload: AgendamentoRequest,
    usuario: UsuarioOut = Depends(get_current_user),
):
    """Hora marcada com o cliente/orgao para receber a carga.

    E a informacao que a transportadora precisa antes de sair: na licitacao,
    entregar fora da janela e carga recusada. Enviar sem data limpa o
    agendamento."""
    return pedido_service.definir_agendamento(str(pedido_id), payload, usuario)


@router.post("/{pedido_id}/retomar")
def retomar_venda(pedido_id: UUID, usuario: UsuarioOut = Depends(get_current_user)):
    """O cliente resolveu: a venda volta para o kanban de onde parou."""
    return pedido_service.retomar_da_espera(str(pedido_id), usuario)


@router.post("/{pedido_id}/trocar-ov")
def trocar_ov(
    pedido_id: UUID,
    payload: TrocarOVRequest,
    usuario: UsuarioOut = Depends(get_current_user),
):
    """A remessa nasceu na OV errada — aponta para a certa, sem refazer nada.

    Antes disto a saida era cancelar e recriar, e ai itens, frete, separacao e
    historico ficavam para tras.
    """
    return pedido_service.corrigir_numero_da_ov(
        str(pedido_id), payload.novo_numero, payload.motivo, usuario)


@router.post("/{pedido_id}/ciente-da-alteracao")
def marcar_ciente(pedido_id: UUID, usuario: UsuarioOut = Depends(get_current_user)):
    """A expedicao viu que o comercial mexeu na OV — some o selo do card.

    Fica registrado QUEM viu e QUANDO: e o que resolve a discussao de "ninguem
    me avisou".
    """
    return pedido_service.marcar_ciente(str(pedido_id), usuario)


@router.get("/{pedido_id}/aviso-nf")
def aviso_nf_emitida(pedido_id: UUID, _: UsuarioOut = Depends(get_current_user)):
    """O e-mail que avisa o cliente da NF, da transportadora e da previsão.

    Traz também o saldo pendente quando a OV saiu parcial: quem fatura manda um
    e-mail, não dois.
    """
    return pedido_service.aviso_nf_emitida(str(pedido_id))


@router.get("/{pedido_id}/aviso-coleta-fob")
def aviso_coleta_fob(pedido_id: UUID, _: UsuarioOut = Depends(get_current_user)):
    """O texto que pede ao cliente FOB a transportadora da coleta."""
    return pedido_service.aviso_coleta_fob(str(pedido_id))


@router.get("/{pedido_id}/cotacao-cif")
def aviso_cotacao_cif(pedido_id: UUID, _: UsuarioOut = Depends(get_current_user)):
    """A mensagem que pede cotação de frete à transportadora (CIF)."""
    return pedido_service.aviso_cotacao_cif(str(pedido_id))


class EnderecoEntrega(BaseModel):
    endereco: str
    # Guardar no cliente faz a próxima OV dele vir preenchida. Desmarcável para
    # a entrega pontual em outro lugar (uma obra, outro hospital da rede).
    lembrar_no_cliente: bool = True


@router.patch("/{pedido_id}/endereco-entrega")
def definir_endereco_entrega(pedido_id: UUID, payload: EnderecoEntrega,
                             _: UsuarioOut = Depends(get_current_user)):
    """Guarda o endereço de entrega copiado do D365."""
    return pedido_service.definir_endereco_entrega(
        str(pedido_id), payload.endereco, payload.lembrar_no_cliente)


class AvisoEnviado(BaseModel):
    # cotacao_cif | coleta_fob | nf_emitida
    tipo: str
    enviado: bool = True


@router.patch("/{pedido_id}/aviso-enviado")
def marcar_aviso_enviado(pedido_id: UUID, payload: AvisoEnviado,
                         usuario: UsuarioOut = Depends(get_current_user)):
    """Marca (ou desmarca) que uma das mensagens do app já foi enviada."""
    return pedido_service.marcar_aviso_enviado(
        str(pedido_id), payload.tipo, payload.enviado, usuario)


# ── Coleta ─────────────────────────────────────────────────────────────────────

@router.post("/{pedido_id}/coleta/agendar")
def agendar_coleta(
    pedido_id: UUID,
    payload: AgendarColetaRequest,
    usuario: UsuarioOut = Depends(get_current_user),
):
    return pedido_service.agendar_coleta(str(pedido_id), payload, usuario)


@router.post("/{pedido_id}/coleta/confirmar")
def confirmar_coleta(
    pedido_id: UUID,
    payload: ConfirmarColetaRequest,
    usuario: UsuarioOut = Depends(get_current_user),
):
    return pedido_service.confirmar_coleta(str(pedido_id), payload, usuario)


# ── Ocorrências ────────────────────────────────────────────────────────────────

@router.post("/ocorrencias", status_code=201)
def criar_ocorrencia(payload: OcorrenciaCreate, usuario: UsuarioOut = Depends(get_current_user)):
    return pedido_service.criar_ocorrencia(payload, usuario)


@router.patch("/ocorrencias/{ocorrencia_id}/fechar")
def fechar_ocorrencia(
    ocorrencia_id: UUID,
    payload: OcorrenciaFechar,
    usuario: UsuarioOut = Depends(lider_ou_superior),
):
    return pedido_service.fechar_ocorrencia(str(ocorrencia_id), payload.resolucao, usuario)


# ── Anexos da OV ───────────────────────────────────────────────────────────────

@router.get("/{pedido_id}/anexos")
def listar_anexos(pedido_id: UUID, _: UsuarioOut = Depends(get_current_user)):
    """Os documentos desta OV — empenho, ordem de compra, comprovante."""
    return anexo_service.listar(str(pedido_id))


@router.post("/{pedido_id}/anexos")
async def anexar_documento(
    pedido_id: UUID,
    arquivo: UploadFile = File(...),
    descricao: Optional[str] = Form(None),
    usuario: UsuarioOut = Depends(get_current_user),
):
    conteudo = await arquivo.read()
    return anexo_service.anexar(
        str(pedido_id), conteudo, arquivo.filename or "documento",
        usuario, descricao=descricao, tipo=arquivo.content_type)


@router.get("/anexos/{anexo_id}/link")
def link_do_anexo(anexo_id: UUID, _: UsuarioOut = Depends(get_current_user)):
    """URL assinada de 5 minutos — o bucket é privado."""
    return anexo_service.link(str(anexo_id))


@router.delete("/anexos/{anexo_id}")
def remover_anexo(anexo_id: UUID, usuario: UsuarioOut = Depends(get_current_user)):
    return anexo_service.remover(str(anexo_id), usuario)


# ── Importação ─────────────────────────────────────────────────────────────────

@router.post("/importar", response_model=ImportacaoResultado)
async def importar_pedidos(
    arquivo: UploadFile = File(...),
    usuario: UsuarioOut = Depends(get_current_user),
):
    conteudo = await arquivo.read()
    return importacao_service.importar_arquivo(conteudo, arquivo.filename or "arquivo.csv", usuario)


# ── Dashboard / Indicadores ────────────────────────────────────────────────────

def _eh_biomedical(pedido: dict) -> bool:
    """Transfer price = vendas para a Biomedical (empresa do grupo).
    Identificada pelo nome do cliente. Ajuste aqui se o cadastro mudar."""
    nome = ((pedido.get("clientes") or {}).get("nome") or "").upper()
    return "BIOMEDICAL" in nome


# Só estas naturezas entram no faturamento; as demais (bonificação, amostra,
# consignado) geram NF e passam pelo fluxo, mas não são faturamento.
_OPERACOES_FATURAMENTO = {"VENDA_NORMAL", "EXPORTACAO", "COMUNICADO_USO"}


def _conta_faturamento(pedido: dict) -> bool:
    # Legado sem tipo_operacao definido é tratado como venda normal.
    return (pedido.get("tipo_operacao") or "VENDA_NORMAL") in _OPERACOES_FATURAMENTO


def _eh_devolucao(pedido: dict) -> bool:
    return pedido.get("tipo_operacao") == "DEVOLUCAO"


def _canal_base(canal: Optional[str]) -> str:
    """Canal onde o faturamento é contabilizado. Licitação sempre cai no
    canal base (Uro ou Vascular); LICITACAO puro é legado sem base definida."""
    if canal == "LICITACAO_URO":
        return "URO"
    if canal == "LICITACAO_VASCULAR":
        return "VASCULAR"
    return canal or "SEM_CANAL"


def _eh_licitacao(pedido: dict) -> bool:
    """Licitação vem de `forma_venda`; o canal legado cobre as OVs antigas."""
    fv = pedido.get("forma_venda")
    if fv:
        return fv == "LICITACAO"
    return str(pedido.get("canal") or "").startswith("LICITACAO")


# Como a venda aconteceu, em baldes que não se sobrepõem — é o que o gráfico
# empilha, e empilhar exige que cada NF caia em um só.
#
# A ordem importa: todo comunicado de uso do mês é de licitação (90 notas em
# outubro, nenhuma exceção), então perguntar "é licitação?" primeiro deixaria o
# balde do comunicado vazio. Comunicado de uso é a natureza da nota; licitação
# é como a venda foi ganha. A natureza vem antes.
_TIPOS_VENDA = ("DIRETA", "BIO", "LICITACAO", "COMUNICADO_USO", "EXPORTACAO")

_TIPO_VENDA_LABEL = {
    "DIRETA": "Venda direta",
    "BIO": "Venda da Bio",
    "LICITACAO": "Licitação",
    "COMUNICADO_USO": "Comunicado de uso",
    "EXPORTACAO": "Exportação",
}


def _tipo_venda(pedido: dict) -> str:
    # A venda da Bio vem antes de tudo porque ela é a pergunta "de quem foi",
    # e é a única que o resto da tela não responde: a receita dela fica fora
    # das metas, e aqui fica à vista de que dia ela veio. Hoje a Bio só fecha
    # venda direta — se um dia fechar uma licitação, ela vai contar aqui e sair
    # de "Licitação", e aí é o caso de conversar sobre a ordem.
    if pedido.get("venda_bio"):
        return "BIO"
    op = pedido.get("tipo_operacao") or "VENDA_NORMAL"
    if op in ("COMUNICADO_USO", "EXPORTACAO"):
        return op
    return "LICITACAO" if _eh_licitacao(pedido) else "DIRETA"


# O deploy do código sobe antes de a migration rodar. Sem isto, pedir a coluna
# nova no select derrubaria o Painel Comercial nesse intervalo — e as duas têm
# comportamento de reserva: `forma_venda` cai no canal legado, `venda_bio` cai
# em falso, que é o que toda OV era até agora.
_COLUNAS_OPCIONAIS: dict = {}


def _tem_coluna(db, coluna: str) -> bool:
    if coluna not in _COLUNAS_OPCIONAIS:
        try:
            db.table("pedidos").select(coluna).limit(1).execute()
            _COLUNAS_OPCIONAIS[coluna] = True
        except Exception:
            _COLUNAS_OPCIONAIS[coluna] = False
    return _COLUNAS_OPCIONAIS[coluna]


def _campos_pedido(db, base: str) -> str:
    """Acrescenta as colunas novas ao select só depois que elas existem."""
    for coluna in ("forma_venda", "venda_bio"):
        if _tem_coluna(db, coluna):
            base += ", " + coluna
    return base


def _contexto_linha(db, ids: list) -> tuple:
    """Itens, produtos e mapa de linhas — o necessário para ratear por SKU.

    Um pacote só porque os três andam juntos em toda leitura que atribui receita
    a uma linha comercial.
    """
    from app.services import linha_produto
    itens_por_pedido: dict = {}
    for i in range(0, len(ids), 40):
        for it in db.table("itens_pedido").select(
                "pedido_id, produto_id, qtd_solicitada, valor_unitario"
        ).in_("pedido_id", ids[i:i + 40]).execute().data:
            itens_por_pedido.setdefault(it["pedido_id"], []).append(it)
    produtos = {p["id"]: p for p in db.table("produtos").select("id, codigo, familia").execute().data}
    return itens_por_pedido, produtos, linha_produto.mapa_por_codigo(db)


def _faturados_no_periodo(inicio: date, fim: date) -> dict:
    """pedido_id -> data de faturamento (BRT, ISO) das NFs faturadas no período.

    Atribui cada NF ao dia em que foi de fato faturada (movimentação para o
    status FATURADO), e não pela última atualização do pedido — que muda a
    cada mudança de status (coleta, expedição, etc.).

    A fonte da verdade é `pedidos.data_faturamento` (v31), gravada no instante do
    faturamento. A dedução pelas movimentações só entra quando ela falta.

    Nessa dedução vale a PRIMEIRA movimentação de FATURADO, porque correções em OV
    já faturada (trocar transportadora, corrigir valor) gravam uma movimentação
    repetindo o status — e a venda passava a contar também no mês da correção
    (3 OVs de julho reapareceram em agosto, R$ 4.939,84).

    Mas a dedução erra no caso oposto: OV REFATURADA. A OV016168 foi faturada em
    31/07 com uma NF emprestada por engano, revertida em 04/08 e refaturada em
    05/08 com a nota real — a primeira movimentação deixava R$ 5.600 em julho, mês
    errado, sobrando em julho e faltando em agosto contra o D365. Nenhuma
    heurística sobre o histórico acerta os dois casos; por isso a data gravada tem
    precedência, e refaturar a sobrescreve.
    """
    from datetime import datetime, timedelta, timezone
    from app.core.database import get_service_db
    db = get_service_db()

    def _data_brt(ts_str: Optional[str]):
        if not ts_str:
            return None
        try:
            ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
            return (ts.astimezone(timezone.utc) - timedelta(hours=3)).date()
        except Exception:
            return None

    # Janela alargada em 1 dia para cobrir a conversão UTC->BRT nas bordas do mês.
    janela_ini = (inicio - timedelta(days=1)).isoformat()
    janela_fim = (fim + timedelta(days=1)).isoformat()

    # ── Fonte da verdade: a data gravada no faturamento ───────────────────────
    gravada: dict[str, str] = {}
    tem_coluna = True
    try:
        rows = db.table("pedidos").select("id, data_faturamento")\
            .gte("data_faturamento", f"{janela_ini}T00:00:00")\
            .lte("data_faturamento", f"{janela_fim}T23:59:59").execute().data
        for r in rows:
            if r.get("data_faturamento"):
                gravada[r["id"]] = r["data_faturamento"]
    except Exception:
        # Migration v31 pendente: segue só com a dedução pelas movimentações.
        tem_coluna = False

    # Quem TEM data gravada não deve ser datado pela movimentação — senão a OV
    # refaturada voltaria a contar no mês da primeira nota. Descobre esse conjunto
    # à parte da janela, porque a data gravada pode cair fora dela.
    com_data: set = set()
    if tem_coluna:
        try:
            todas = db.table("pedidos").select("id").not_is("data_faturamento", "null").execute().data
            com_data = {r["id"] for r in todas}
        except Exception:
            com_data = set(gravada)

    movs = db.table("movimentacoes").select(
        "pedido_id, criado_em"
    ).eq("status_novo", "FATURADO")\
        .gte("criado_em", f"{janela_ini}T00:00:00")\
        .lte("criado_em", f"{janela_fim}T23:59:59").execute().data

    candidatos = {m["pedido_id"] for m in movs
                  if m.get("pedido_id") and m["pedido_id"] not in com_data}
    if not candidatos and not gravada:
        return {}

    # Para os candidatos, busca TODAS as movimentações de FATURADO e fica com a
    # primeira — a data real da emissão da nota.
    ids_cand = list(candidatos)
    primeira: dict[str, str] = {}
    for i in range(0, len(ids_cand), 40):
        todas = db.table("movimentacoes").select("pedido_id, criado_em")\
            .eq("status_novo", "FATURADO").in_("pedido_id", ids_cand[i:i + 40]).execute().data
        for m in todas:
            pid, ts = m.get("pedido_id"), m.get("criado_em")
            if not pid or not ts:
                continue
            if pid not in primeira or ts < primeira[pid]:
                primeira[pid] = ts

    # A data gravada vence a deduzida.
    primeira.update(gravada)

    faturados: dict[str, str] = {}
    for pid, ts in primeira.items():
        d = _data_brt(ts)
        if d and inicio <= d <= fim:
            faturados[pid] = d.isoformat()
    if not faturados:
        return faturados

    # Faturamento é nota fiscal: sem número de NF, o pedido não conta. A
    # movimentação de FATURADO fica no histórico mesmo quando a OV volta atrás
    # no fluxo e a NF é removida (caso real: NF digitada por engano, OV
    # devolvida para Liberado) — sem este corte, o frete dela continuava sendo
    # descontado do faturamento e derrubava o total.
    ids = list(faturados.keys())
    com_nf: set = set()
    for i in range(0, len(ids), 40):
        rows = db.table("pedidos").select("id, numero_nf")\
            .in_("id", ids[i:i + 40]).execute().data
        com_nf.update(r["id"] for r in rows if (r.get("numero_nf") or "").strip())
    return {pid: dia for pid, dia in faturados.items() if pid in com_nf}


@router.get("/dashboard/financeiro")
def dashboard_financeiro(
    data_inicio: Optional[date] = Query(None),
    data_fim: Optional[date] = Query(None),
    _: UsuarioOut = Depends(get_current_user),
):
    """Faturamento NF e custo de frete das notas FATURADAS no período."""
    from app.core.database import get_service_db
    db = get_service_db()

    hoje = pedido_service._hoje_brt()
    inicio = data_inicio or date(hoje.year, hoje.month, 1)
    fim = data_fim or hoje

    faturados = _faturados_no_periodo(inicio, fim)

    def _resumo(lista: list) -> dict:
        # Natureza do frete (DRE):
        # - CIF_COM_VALOR: frete embutido na NF, ressarcido pelo cliente -> neutro no resultado
        # - CIF_SEM_VALOR: frete NÃO vai na NF e, desde a migração de 16/09/2026,
        #   também não está dentro do valor_nf -> nada a remover do bruto.
        total_nf_bruto = sum(float(p["valor_nf"] or 0) for p in lista if p.get("valor_nf"))
        total_produtos = sum(float(p["valor_produtos"] or 0) for p in lista if p.get("valor_produtos"))
        total_frete = sum(float(p["valor_frete"] or 0) for p in lista if p.get("valor_frete"))
        frete_ressarcido = sum(float(p["valor_frete"] or 0) for p in lista
                               if p.get("valor_frete") and p.get("tipo_frete") == "CIF_COM_VALOR")
        frete_proprio = sum(float(p["valor_frete"] or 0) for p in lista
                            if p.get("valor_frete") and p.get("tipo_frete") == "CIF_SEM_VALOR")
        # Faturamento = NF fiscal, e o valor_nf JA e a nota fiscal.
        total_nf = total_nf_bruto
        return {
            "total_nf": round(total_nf, 2),
            "total_produtos": round(total_produtos, 2),
            "total_frete": round(total_frete, 2),
            # Sem frete: também tira o CIF com valor (esse sim está na NF, mas é frete).
            "faturamento_sem_frete": round(total_nf - frete_ressarcido, 2),
            "frete_ressarcido": round(frete_ressarcido, 2),
            "frete_proprio": round(frete_proprio, 2),
            "qtd_nfs": sum(1 for p in lista if p.get("valor_nf")),
            "qtd_com_frete": sum(1 for p in lista if p.get("valor_frete")),
        }

    def _liquido(bruto: dict, devolucao: dict) -> dict:
        return {
            **bruto,
            "total_nf": round(bruto["total_nf"] + devolucao["total_nf"], 2),
            "faturamento_sem_frete": round(
                bruto["faturamento_sem_frete"] + devolucao["faturamento_sem_frete"], 2),
        }

    def _espelho_devolucoes(transfer: bool = False) -> list:
        """A devolução que não passou pelo app, no formato que `_resumo` lê.

        Negativa porque é assim que `_liquido` a consome: ele SOMA o resumo da
        devolução ao do bruto.

        `transfer=True` traz a da Biomedical, que vai para o balde do transfer
        price. Sem isso ela não some de "Vendas" — some do app inteiro, e o
        transfer aparece pelo bruto como se nada tivesse voltado.
        """
        try:
            notas = notas_d365_service.devolucoes_do_periodo(
                inicio.isoformat(), fim.isoformat(), transfer=transfer).get("notas") or []
        except Exception as exc:                   # espelho é opcional
            print("devolucoes do D365 indisponiveis: %s" % str(exc)[:140])
            return []
        return [{"valor_nf": -float(n.get("valor") or 0),
                 "valor_produtos": -float(n.get("valor") or 0),
                 "valor_frete": 0.0, "tipo_frete": None} for n in notas]

    def _sem_faturamento(lista: list) -> list:
        # Agrega as operações que NÃO entram no faturamento por natureza.
        LABELS = {
            "BONIFICACAO_DOACAO": "Bonificação/Doação",
            "AMOSTRA": "Amostra",
            "CONSIGNADO": "Consignado",
        }
        agg: dict = {}
        for p in lista:
            op = p.get("tipo_operacao") or ""
            if op in _OPERACOES_FATURAMENTO or op == "DEVOLUCAO":
                continue
            g = agg.setdefault(op, {"tipo": op, "label": LABELS.get(op, op or "—"), "qtd": 0, "valor_nf": 0.0})
            g["qtd"] += 1
            g["valor_nf"] += float(p.get("valor_nf") or 0)
        for g in agg.values():
            g["valor_nf"] = round(g["valor_nf"], 2)
        return sorted(agg.values(), key=lambda x: -x["valor_nf"])

    # Nenhuma OV faturada no período. Não é o mesmo que "nada aconteceu": o
    # D365 pode ter emitido venda e devolução sem passar pelo app — e, desde
    # que o Kanban migrou, esse é o caso NORMAL, não a exceção.
    #
    # Aqui já se respondeu "a devolução do dia é igual à venda do dia": todas
    # as chaves apontavam para o MESMO dicionário `vazio`, então o complemento
    # somado às vendas aparecia também como devolução. Cada bloco agora é o seu
    # próprio dicionário, e a devolução vem de onde sempre veio.
    if not faturados:
        comp = notas_d365_service.complemento_do_periodo(inicio.isoformat(), fim.isoformat())
        vendas = _resumo([])
        if comp["qtd"]:
            vendas = {**vendas, "total_nf": comp["valor"], "total_produtos": comp["valor"],
                      "faturamento_sem_frete": comp["valor"], "qtd_nfs": comp["qtd"]}
        devolucoes = _resumo(_espelho_devolucoes())
        # Sem OV faturada não há VENDA de transfer price (ela nasce de OV), mas
        # pode haver DEVOLUÇÃO dela: a nota de entrada vem do espelho e não
        # depende de OV nenhuma. Zerar as duas por simetria esconderia uma.
        dev_transfer = _resumo(_espelho_devolucoes(transfer=True))
        # Sem OV faturada também pode haver VENDA de transfer price nascida no
        # D365 — e num período curto esse é o caso comum, não a exceção.
        ct = notas_d365_service.complemento_do_periodo(
            inicio.isoformat(), fim.isoformat(), transfer=True)
        vazio_transfer = _resumo([])
        if ct["qtd"]:
            vazio_transfer = {**vazio_transfer, "total_nf": ct["valor"],
                              "total_produtos": ct["valor"],
                              "faturamento_sem_frete": ct["valor"],
                              "qtd_nfs": ct["qtd"]}
        return {
            "periodo": {"inicio": inicio.isoformat(), "fim": fim.isoformat()},
            # Topo é o BRUTO, como no caminho normal: o líquido tem chave própria.
            **vendas,
            "transfer_price": vazio_transfer,
            "outras_vendas": vendas,
            "complemento_d365": {k: comp[k] for k in ("qtd", "valor", "licitacao")},
            "devolucoes": devolucoes,
            "devolucoes_transfer": dev_transfer,
            "outras_vendas_liquido": _liquido(vendas, devolucoes),
            "transfer_price_liquido": _liquido(vazio_transfer, dev_transfer),
            "faturamento_liquido": _liquido(vendas, devolucoes),
            "sem_faturamento": [],
        }

    ids = list(faturados.keys())
    pedidos = db.table("pedidos").select(
        "id, numero_nf, valor_nf, valor_produtos, valor_frete, tipo_frete, tipo_operacao, status, clientes(nome)"
    ).in_("id", ids).neq("status", "CANCELADO").execute().data

    # Só entram no faturamento bruto venda normal e comunicado de uso.
    faturaveis = [p for p in pedidos if _conta_faturamento(p)]
    transfer = [p for p in faturaveis if _eh_biomedical(p)]
    outras = [p for p in faturaveis if not _eh_biomedical(p)]

    # Devolução: nota de entrada estornando uma venda anterior. Não soma no
    # bruto, mas precisa subtrair do líquido — é o "Valor correto" do D365.
    devolucoes = [p for p in pedidos if _eh_devolucao(p) and not _eh_biomedical(p)]
    devolucoes_transfer = [p for p in pedidos if _eh_devolucao(p) and _eh_biomedical(p)]

    # A devolução quase nunca passa pelo app: ela é nota de ENTRADA e não nasce
    # de OV (em outubro, nenhuma das 6). Sem o espelho aqui, este card mostrava
    # devolução zero enquanto o Faturamento conferido mostrava R$ 51.705,85 —
    # dois números para a mesma pergunta, na mesma semana.
    #
    # Entram como negativo porque é assim que `_liquido` as consome: ele SOMA o
    # resumo da devolução ao do bruto.
    devolucoes += _espelho_devolucoes()
    devolucoes_transfer += _espelho_devolucoes(transfer=True)

    resumo_outras = _resumo(outras)
    resumo_devolucoes = _resumo(devolucoes)
    resumo_transfer = _resumo(transfer)
    resumo_dev_transfer = _resumo(devolucoes_transfer)
    total = _resumo(faturaveis)
    total_devolucoes = _resumo(devolucoes + devolucoes_transfer)

    # Híbrido: o que o D365 emitiu e NÃO passou pelo app entra aqui — o
    # comunicado de uso que a Bio fatura direto no D365. Só a diferença, para
    # não contar duas vezes o que já veio da OV.
    comp = notas_d365_service.complemento_do_periodo(inicio.isoformat(), fim.isoformat())
    if comp["qtd"]:
        for alvo in (resumo_outras, total):
            alvo["total_nf"] = round(alvo["total_nf"] + comp["valor"], 2)
            alvo["total_produtos"] = round(alvo["total_produtos"] + comp["valor"], 2)
            alvo["faturamento_sem_frete"] = round(
                alvo["faturamento_sem_frete"] + comp["valor"], 2)
            alvo["qtd_nfs"] += comp["qtd"]

    # O transfer price tem o mesmo híbrido, e faltava: `transfer` acima sai só
    # dos PEDIDOS, e a venda para a Biomedical também nasce direto no D365.
    # Em novembro/2026 isso escondia R$ 285.341,50 em 3 notas — esta tela dizia
    # 1 NF e R$ 22.500,00 enquanto o Faturamento conferido dizia 4 NF e
    # R$ 307.841,50, para a mesma pergunta e o mesmo mês.
    #
    # Não entra em `total`: transfer price fica fora do faturamento, aqui como
    # em todo o resto do app. Entra no balde dele, que é o que a tela mostra.
    comp_transfer = notas_d365_service.complemento_do_periodo(
        inicio.isoformat(), fim.isoformat(), transfer=True)
    #
    # `total` entra junto porque ele é "Vendas + Transfer", e é assim que a
    # tela o chama. Deixar o transfer fora dele faria o rodapé do card somar
    # 1.469.410,35 + 307.841,50 e mostrar 1.491.910,35 — e o indicador de
    # "quanto do faturamento é transfer" dividir por um total que não contém
    # o transfer inteiro.
    if comp_transfer["qtd"]:
        for alvo in (resumo_transfer, total):
            alvo["total_nf"] = round(alvo["total_nf"] + comp_transfer["valor"], 2)
            alvo["total_produtos"] = round(
                alvo["total_produtos"] + comp_transfer["valor"], 2)
            alvo["faturamento_sem_frete"] = round(
                alvo["faturamento_sem_frete"] + comp_transfer["valor"], 2)
            alvo["qtd_nfs"] += comp_transfer["qtd"]

    return {
        "periodo": {"inicio": inicio.isoformat(), "fim": fim.isoformat()},
        **total,
        "transfer_price": resumo_transfer,
        "outras_vendas": resumo_outras,
        # O pedaço que veio do espelho, para a tela poder dizer de onde saiu.
        "complemento_d365": {k: comp[k] for k in ("qtd", "valor", "licitacao")},
        "devolucoes": resumo_devolucoes,
        "devolucoes_transfer": resumo_dev_transfer,
        "outras_vendas_liquido": _liquido(resumo_outras, resumo_devolucoes),
        "transfer_price_liquido": _liquido(resumo_transfer, resumo_dev_transfer),
        "faturamento_liquido": _liquido(total, total_devolucoes),
        "sem_faturamento": _sem_faturamento(pedidos),
    }


@router.get("/dashboard/financeiro/detalhe")
def dashboard_financeiro_detalhe(
    data_inicio: Optional[date] = Query(None),
    data_fim: Optional[date] = Query(None),
    _: UsuarioOut = Depends(get_current_user),
):
    """Lista as NFs faturadas no período que geram os números do card financeiro.

    Retorna uma linha por pedido faturado, com os campos necessários para o
    front filtrar por grupo (transfer price / outras) e por natureza de frete.
    """
    from app.core.database import get_service_db
    db = get_service_db()

    hoje = pedido_service._hoje_brt()
    inicio = data_inicio or date(hoje.year, hoje.month, 1)
    fim = data_fim or hoje

    faturados = _faturados_no_periodo(inicio, fim)
    ids = list(faturados.keys())
    pedidos = [] if not ids else db.table("pedidos").select(_campos_pedido(
        db, "id, numero_pedido, numero_nf, valor_nf, valor_produtos, valor_frete, "
            "tipo_frete, tipo_operacao, canal, status, clientes(nome)")
    ).in_("id", ids).neq("status", "CANCELADO").execute().data

    # A LINHA de cada NF sai dos itens, igual ao card por linha. Sem isso o
    # drill-down (que filtra no front) não fecharia com o total do card.
    from app.services import linha_produto
    itens_por_pedido, produtos, mapa_linha = ({}, {}, {}) if not ids else _contexto_linha(db, ids)

    linhas = []
    for p in pedidos:
        valor_nf = float(p.get("valor_nf") or 0)
        valor_frete = float(p.get("valor_frete") or 0)
        tipo_frete = p.get("tipo_frete")
        # O valor_nf ja e a nota: o frete do CIF sem valor nao esta mais nele.
        # CIF com valor: frete está na NF, mas é frete -> tira só do "sem frete".
        frete_na_nf = valor_frete if tipo_frete == "CIF_COM_VALOR" else 0.0
        bruto = valor_nf
        linhas.append({
            "id": p["id"],
            "numero_pedido": p.get("numero_pedido"),
            "numero_nf": p.get("numero_nf"),
            "cliente": (p.get("clientes") or {}).get("nome", "—"),
            "tipo_frete": tipo_frete,
            "tipo_operacao": p.get("tipo_operacao") or "VENDA_NORMAL",
            "canal": p.get("canal"),
            "forma_venda": p.get("forma_venda"),
            "eh_licitacao": _eh_licitacao(p),
            "eh_faturamento": _conta_faturamento(p),
            "eh_devolucao": _eh_devolucao(p),
            "valor_nf": round(bruto, 2),
            "valor_frete": round(valor_frete, 2),
            "valor_sem_frete": round(bruto - frete_na_nf, 2),
            "eh_biomedical": _eh_biomedical(p),
            "data": faturados.get(p["id"]),
            "venda_bio": bool(p.get("venda_bio")),
            # {linha: valor} — quanto desta NF foi para cada meta.
            "linhas": linha_produto.ratear_por_linha(
                round(bruto - frete_na_nf, 2), itens_por_pedido.get(p["id"]) or [],
                produtos, mapa_linha, p.get("canal"), bool(p.get("venda_bio"))),
        })

    # O card financeiro soma o complemento do D365 — a nota que não passou pelo
    # app, como o comunicado de uso que a Bio emite direto no sistema. Sem ela
    # aqui, o drill-down de um dia em que só houve comunicado de uso abre vazio
    # embaixo de um total que não é zero.
    try:
        from app.services import notas_d365_service
        complemento = notas_d365_service.complemento_do_periodo(
            inicio.isoformat(), fim.isoformat()).get("notas") or []
    except Exception as exc:                       # espelho é opcional
        print("complemento do D365 indisponivel no detalhe: %s" % str(exc)[:140])
        complemento = []

    for n in complemento:
        valor = round(float(n.get("valor") or 0), 2)
        linhas.append({
            "id": "d365:%s" % n.get("id"),
            "numero_pedido": None,
            "numero_nf": n.get("nf"),
            "cliente": n.get("cliente") or "—",
            "tipo_frete": None,
            "tipo_operacao": n.get("tipo_operacao") or "VENDA_NORMAL",
            "canal": None,
            "forma_venda": None,
            "eh_licitacao": (n.get("origem_venda") or "") == "LICITACAO",
            "eh_faturamento": True,      # o complemento já é só receita de venda
            "eh_devolucao": False,
            "valor_nf": valor,
            "valor_frete": 0.0,
            "valor_sem_frete": valor,
            "eh_biomedical": False,      # transfer price fica fora do complemento
            "data": str(n.get("data") or "")[:10],
            "linhas": {n["linha"]: valor} if n.get("linha") else {},
            # A tela mostra de onde veio: não há OV para abrir.
            "origem": "D365",
        })

    # Devolução entra NEGATIVA, e na linha dela quando houver. Sem isto, abrir
    # uma linha cujo card já mostra o líquido listaria só as vendas e somaria o
    # bruto — a lista diria um número e o card, outro.
    try:
        from app.services import notas_d365_service
        devolvidas = notas_d365_service.devolucoes_do_periodo(
            inicio.isoformat(), fim.isoformat()).get("notas") or []
    except Exception as exc:                       # espelho é opcional
        print("devolucoes do D365 indisponiveis no detalhe: %s" % str(exc)[:140])
        devolvidas = []

    for n in devolvidas:
        valor = -round(float(n.get("valor") or 0), 2)
        linhas.append({
            "id": "d365dev:%s" % n.get("id"),
            "numero_pedido": None,
            "numero_nf": n.get("nf"),
            "cliente": n.get("cliente") or "—",
            "tipo_frete": None,
            "tipo_operacao": "DEVOLUCAO",
            "canal": None,
            "forma_venda": None,
            "eh_licitacao": False,
            "eh_faturamento": False,
            "eh_devolucao": True,
            "valor_nf": valor,
            "valor_frete": 0.0,
            "valor_sem_frete": valor,
            "eh_biomedical": False,   # transfer price fica fora destas devoluções
            "data": str(n.get("data") or "")[:10],
            "linhas": {n["linha"]: valor} if n.get("linha") else {},
            "origem": "D365",
        })

    return sorted(linhas, key=lambda x: (x["data"] or "", x["numero_pedido"] or ""))


@router.get("/dashboard/vendas-por-cliente")
def vendas_por_cliente(
    data_inicio: date = Query(...),
    data_fim: date = Query(...),
    _: UsuarioOut = Depends(get_current_user),
):
    """Vendas (sem frete) agrupadas por cliente no período.

    Escopo = Vendas: só operações de faturamento (venda normal + comunicado
    de uso), excluindo Transfer Price (Biomedical) e Esterilize.
    """
    from app.core.database import get_service_db
    db = get_service_db()

    faturados = _faturados_no_periodo(data_inicio, data_fim)
    if not faturados:
        return []

    ids = list(faturados.keys())
    peds: list = []
    for i in range(0, len(ids), 40):
        peds += db.table("pedidos").select(
            "valor_nf, valor_frete, tipo_frete, tipo_operacao, status, clientes(nome)"
        ).in_("id", ids[i:i + 40]).neq("status", "CANCELADO").execute().data

    agg: dict = {}
    for p in peds:
        nome = ((p.get("clientes") or {}).get("nome") or "").strip()
        if not nome or "ESTERILIZE" in nome.upper() or _eh_biomedical(p):
            continue
        if not _conta_faturamento(p):
            continue
        valor = float(p.get("valor_nf") or 0)
        # Só o CIF COM valor: nele o frete está DENTRO da nota. No CIF sem
        # valor o valor_nf já é só produtos (migração de 16/09/2026).
        if p.get("tipo_frete") == "CIF_COM_VALOR":
            valor -= float(p.get("valor_frete") or 0)  # sem frete = só produtos
        g = agg.setdefault(nome, {"cliente": nome, "qtd": 0, "valor": 0.0})
        g["qtd"] += 1
        g["valor"] += valor

    for g in agg.values():
        g["valor"] = round(g["valor"], 2)
    return sorted(agg.values(), key=lambda x: -x["valor"])


@router.get("/dashboard/vendas-por-canal")
def vendas_por_canal(
    data_inicio: date = Query(...),
    data_fim: date = Query(...),
    _: UsuarioOut = Depends(get_current_user),
):
    """Vendas (sem frete) por LINHA comercial no período, contra a meta da linha.

    Mesmo escopo de "Vendas": faturamento, sem Transfer Price nem Esterilize.

    A linha vem dos ITENS da OV (o SKU sabe a que meta pertence), e não do canal
    que alguém digitou. Muda duas coisas em relação ao que existia antes:

      · OV com itens de duas linhas é DIVIDIDA pelo valor de cada item, em vez
        de contar inteira para uma meta só;
      · canal digitado errado deixa de mandar a venda para a meta errada.

    O canal digitado continua sendo devolvido em `canais_digitado` — é como se
    confere a virada e se acham as OVs cujo palpite não batia com os itens.

    A licitação é um recorte transversal (vem de `forma_venda`): a mesma venda
    conta na linha dela e também aqui, para responder "quanto saiu por licitação
    no mês".

    O que a Biomedical vendeu sai em balde próprio ("Vascular - Bio"): a NF é
    da MSB e a receita é real, mas quem vendeu não foi o comercial da linha —
    somar na meta dela seria creditar a alguém uma venda que não fez.

    Cada linha vem com três números, porque a pergunta é diferente em cada um:
    `bruto` é o que saiu, `devolucao` é o que voltou e `valor` é o líquido —
    bruto menos devolução. A meta é medida contra o LÍQUIDO: venda desfeita não
    é venda. `valor` é o líquido justamente para que quem já lê esse campo (o
    placar da TV, entre outros) passe a medir certo sem precisar saber disso.
    """
    from app.core.database import get_service_db
    db = get_service_db()

    faturados = _faturados_no_periodo(data_inicio, data_fim)
    if not faturados:
        from app.services import linha_produto as _lp
        comp = notas_d365_service.complemento_do_periodo(
            data_inicio.isoformat(), data_fim.isoformat())
        return {"canais": [{"canal": k, "linha": k, "label": _lp.label(k),
                            "qtd": v["qtd"], "bruto": v["valor"], "devolucao": 0.0,
                            "valor": v["valor"]}
                           for k, v in (comp.get("por_linha") or {}).items()
                           if k != "SEM_LINHA"],
                "licitacao": comp.get("licitacao") or {"qtd": 0, "valor": 0.0},
                "canais_digitado": [], "sem_linha": {"qtd": 0, "valor": 0.0},
                "devolucoes": {"qtd": 0, "valor": 0.0,
                               "sem_linha": {"qtd": 0, "valor": 0.0}, "notas": []}}

    LABELS = {"URO": "Uro", "VASCULAR": "Vascular", "REALCLOSURE": "Realclosure", "LICITACAO": "Licitação"}
    ids = list(faturados.keys())

    from app.services import linha_produto
    itens_por_pedido, produtos, mapa_linha = _contexto_linha(db, ids)

    peds: list = []
    for i in range(0, len(ids), 40):
        peds += db.table("pedidos").select(_campos_pedido(
            db, "id, valor_nf, valor_frete, tipo_frete, tipo_operacao, canal, "
                "status, clientes(nome)")
        ).in_("id", ids[i:i + 40]).neq("status", "CANCELADO").execute().data

    agg: dict = {}            # por LINHA do SKU — a base da meta
    digitado: dict = {}       # por canal digitado — só para conferência
    licit = {"qtd": 0, "valor": 0.0}
    sem_linha = {"qtd": 0, "valor": 0.0}

    for p in peds:
        nome = ((p.get("clientes") or {}).get("nome") or "").upper()
        if "ESTERILIZE" in nome or _eh_biomedical(p) or not _conta_faturamento(p):
            continue
        valor = float(p.get("valor_nf") or 0)
        if p.get("tipo_frete") == "CIF_COM_VALOR":
            valor -= float(p.get("valor_frete") or 0)

        ck = _canal_base(p.get("canal"))
        d = digitado.setdefault(ck, {"canal": ck, "label": LABELS.get(ck, "Sem canal"),
                                     "qtd": 0, "valor": 0.0})
        d["qtd"] += 1
        d["valor"] += valor

        if _eh_licitacao(p):
            licit["qtd"] += 1
            licit["valor"] += valor

        rateio = linha_produto.ratear_por_linha(
            valor, itens_por_pedido.get(p["id"]) or [], produtos, mapa_linha,
            p.get("canal"), bool(p.get("venda_bio")))
        if not rateio:
            # Nem itens cadastrados nem canal legado: não há como afirmar a linha.
            sem_linha["qtd"] += 1
            sem_linha["valor"] += valor
            continue
        for linha, v in rateio.items():
            g = agg.setdefault(linha, {"canal": linha, "linha": linha,
                                       "label": linha_produto.label(linha),
                                       "qtd": 0, "bruto": 0.0, "devolucao": 0.0})
            g["bruto"] += v
            # A NF dividida conta em CADA linha que ela toca: é o que o
            # drill-down lista. A soma das contagens pode passar do total de NFs
            # do mês, e é isso mesmo — uma NF de duas linhas aparece nas duas.
            g["qtd"] += 1

    # O faturamento que não passou pelo app entra na linha gravada no espelho —
    # licitação nasce vascular e a tela do espelho corrige a exceção. Sem isto,
    # o comunicado de uso da Bio sumiria do placar por linha.
    comp = notas_d365_service.complemento_do_periodo(
        data_inicio.isoformat(), data_fim.isoformat())
    def _balde(chave: str) -> dict:
        return agg.setdefault(chave, {
            "canal": chave, "linha": None if chave == "SEM_CANAL" else chave,
            "label": "Sem linha" if chave == "SEM_CANAL" else linha_produto.label(chave),
            "qtd": 0, "bruto": 0.0, "devolucao": 0.0})

    for linha, g2 in (comp.get("por_linha") or {}).items():
        g = _balde(linha if linha != "SEM_LINHA" else "SEM_CANAL")
        g["qtd"] += g2["qtd"]
        g["bruto"] += g2["valor"]
    licit["qtd"] += (comp.get("licitacao") or {}).get("qtd", 0)
    licit["valor"] += (comp.get("licitacao") or {}).get("valor", 0.0)

    # Venda desfeita sai da meta da linha que a fez. A devolução chega sem
    # linha (o espelho guarda a nota, não o item), então quase tudo cai no
    # balde sem linha até alguém dizer qual é — e isso fica à vista em
    # `devolucoes.sem_linha`, para não parecer que o estorno sumiu.
    dev = notas_d365_service.devolucoes_do_periodo(
        data_inicio.isoformat(), data_fim.isoformat())
    for linha, g2 in (dev.get("por_linha") or {}).items():
        g = _balde(linha)
        g["devolucao"] += g2["valor"]

    if sem_linha["qtd"]:
        # Soma, não substitui: o complemento do D365 também cai aqui, e
        # sobrescrever apagaria o que ele tinha posto.
        g = _balde("SEM_CANAL")
        g["qtd"] += sem_linha["qtd"]
        g["bruto"] += sem_linha["valor"]

    for g in agg.values():
        g["bruto"] = round(g["bruto"], 2)
        g["devolucao"] = round(g["devolucao"], 2)
        # `valor` é o LÍQUIDO: é ele que a meta enxerga, e é o campo que todo
        # mundo que já lia esta resposta continua lendo.
        g["valor"] = round(g["bruto"] - g["devolucao"], 2)
    for g in digitado.values():
        g["valor"] = round(g["valor"], 2)
    licit["valor"] = round(licit["valor"], 2)
    sem_linha["valor"] = round(sem_linha["valor"], 2)
    return {
        "canais": sorted(agg.values(), key=lambda x: -x["valor"]),
        "licitacao": licit,
        # O que o canal digitado diria — para conferir a virada, não para a meta.
        "canais_digitado": sorted(digitado.values(), key=lambda x: -x["valor"]),
        "sem_linha": sem_linha,
        # O estorno do mês inteiro, com a parte que ainda não tem linha —
        # essa já sai do total e ainda não sai de nenhuma meta.
        "devolucoes": {"qtd": dev["qtd"], "valor": dev["valor"],
                       "sem_linha": dev["sem_linha"], "notas": dev["notas"]},
    }


@router.get("/dashboard/faturamento-diario")
def faturamento_diario(
    data_inicio: date = Query(...),
    data_fim: date = Query(...),
    _: UsuarioOut = Depends(get_current_user),
):
    """Vendas (sem frete) por dia de faturamento no período.

    Mesmo escopo de "Vendas": faturamento, sem Transfer Price nem Esterilize.
    Retorna a série completa de dias (com zeros) para desenhar o gráfico do mês
    e o total do período.

    Cada dia vem quebrado por COMO a venda aconteceu (venda direta, licitação,
    comunicado de uso, exportação), para o gráfico empilhar. Os baldes não se
    sobrepõem — ver `_tipo_venda` — então a soma deles é o valor do dia.
    """
    from datetime import timedelta
    from app.core.database import get_service_db
    db = get_service_db()

    faturados = _faturados_no_periodo(data_inicio, data_fim)

    # Série completa de dias do período (dias sem venda ficam zerados no gráfico).
    dias: dict[str, dict] = {}
    d = data_inicio
    while d <= data_fim:
        iso = d.isoformat()
        dias[iso] = {"dia": iso, "valor": 0.0, "qtd": 0,
                     # Devolucao e grandeza propria: nao e um tipo de venda
                     # negativo, e o estorno de uma venda que ja aconteceu -
                     # as vezes em outro dia, as vezes em outro mes.
                     "devolucao": 0.0, "devolucao_qtd": 0, "liquido": 0.0,
                     **{t: 0.0 for t in _TIPOS_VENDA},
                     "qtds": {t: 0 for t in _TIPOS_VENDA}}
        d += timedelta(days=1)

    totais = {t: {"valor": 0.0, "qtd": 0} for t in _TIPOS_VENDA}

    def _somar(dia: str, tipo: str, valor: float) -> None:
        if dia not in dias:
            return
        dias[dia]["valor"] += valor
        dias[dia]["qtd"] += 1
        dias[dia][tipo] += valor
        dias[dia]["qtds"][tipo] += 1
        totais[tipo]["valor"] += valor
        totais[tipo]["qtd"] += 1

    if faturados:
        ids = list(faturados.keys())
        peds: list = []
        for i in range(0, len(ids), 40):
            peds += db.table("pedidos").select(_campos_pedido(
                db, "id, valor_nf, valor_frete, tipo_frete, tipo_operacao, canal, "
                    "status, clientes(nome)")
            ).in_("id", ids[i:i + 40]).neq("status", "CANCELADO").execute().data
        for p in peds:
            nome = ((p.get("clientes") or {}).get("nome") or "").upper()
            if "ESTERILIZE" in nome or _eh_biomedical(p) or not _conta_faturamento(p):
                continue
            valor = float(p.get("valor_nf") or 0)
            if p.get("tipo_frete") == "CIF_COM_VALOR":
                valor -= float(p.get("valor_frete") or 0)
            _somar(faturados.get(p["id"]), _tipo_venda(p), valor)

    # As notas que não passaram pelo app entram no dia da emissão. Vão pela
    # lista de notas, e não por `por_dia`, porque só a nota carrega a natureza —
    # e é daqui que sai praticamente todo o comunicado de uso: a Bio emite
    # direto no D365, sem OV nenhuma deste lado.
    comp = notas_d365_service.complemento_do_periodo(
        data_inicio.isoformat(), data_fim.isoformat())
    for n in (comp.get("notas") or []):
        op = n.get("tipo_operacao") or "VENDA_NORMAL"
        tipo = (op if op in ("COMUNICADO_USO", "EXPORTACAO")
                else "LICITACAO" if (n.get("origem_venda") or "") == "LICITACAO"
                else "DIRETA")
        _somar(str(n.get("data") or "")[:10], tipo, float(n.get("valor") or 0))

    # Devolucao, no dia do LANCAMENTO. Sem ela o grafico somava R$ 153.779,94
    # enquanto o card ao lado do mesmo mes dizia R$ 128.570,05: dois totais
    # para o mesmo periodo, na mesma tela. Entra como grandeza separada, para
    # a barra do dia continuar sendo o que o dia vendeu e o estorno aparecer
    # abaixo da linha, que e onde ele esta.
    total_dev = 0.0
    qtd_dev = 0
    try:
        devolvidas = notas_d365_service.devolucoes_do_periodo(
            data_inicio.isoformat(), data_fim.isoformat()).get("notas") or []
    except Exception as exc:                       # espelho e opcional
        print("devolucoes do D365 indisponiveis no grafico: %s" % str(exc)[:120])
        devolvidas = []
    for n in devolvidas:
        dia = str(n.get("data") or "")[:10]
        if dia not in dias:
            continue
        v = float(n.get("valor") or 0)
        dias[dia]["devolucao"] += v
        dias[dia]["devolucao_qtd"] += 1
        total_dev += v
        qtd_dev += 1

    serie = sorted(dias.values(), key=lambda x: x["dia"])
    for g in serie:
        g["valor"] = round(g["valor"], 2)
        g["devolucao"] = round(g["devolucao"], 2)
        g["liquido"] = round(g["valor"] - g["devolucao"], 2)
        for t in _TIPOS_VENDA:
            g[t] = round(g[t], 2)
    for t in _TIPOS_VENDA:
        totais[t]["valor"] = round(totais[t]["valor"], 2)
    total = round(sum(g["valor"] for g in serie), 2)
    # `total` segue sendo o BRUTO: e o que os outros cards desta tela ja
    # consomem, e trocar o sentido de uma chave usada noutro lugar conserta
    # uma tela quebrando outra. O liquido vem ao lado, com nome proprio.
    return {"dias": serie, "total": total,
            "devolucoes": {"valor": round(total_dev, 2), "qtd": qtd_dev},
            "total_liquido": round(total - total_dev, 2),
            "tipos": [{"tipo": t, "label": _TIPO_VENDA_LABEL[t], **totais[t]}
                      for t in _TIPOS_VENDA]}


@router.get("/dashboard/vendas-por-produto")
def vendas_por_produto(
    data_inicio: date = Query(...),
    data_fim: date = Query(...),
    _: UsuarioOut = Depends(get_current_user),
):
    """Quantidade vendida por produto, a partir dos itens das OVs faturadas no
    período — mesmo escopo de "Vendas" dos demais cards (venda normal e
    comunicado de uso, sem Transfer Price nem Esterilize).

    Antes usava a coluna "Venda" do inventário contínuo (por data da
    contagem física, não da NF) — trocado porque contagem é um passo
    operacional, não a origem da venda; a OV é.
    """
    from app.core.database import get_service_db
    db = get_service_db()

    faturados = _faturados_no_periodo(data_inicio, data_fim)
    if not faturados:
        return []

    ids = list(faturados.keys())
    pedidos: list = []
    for i in range(0, len(ids), 40):
        pedidos += db.table("pedidos").select(
            "id, tipo_operacao, status, clientes(nome)"
        ).in_("id", ids[i:i + 40]).neq("status", "CANCELADO").execute().data

    ids_vendas = [
        p["id"] for p in pedidos
        if _conta_faturamento(p) and not _eh_biomedical(p)
        and "ESTERILIZE" not in ((p.get("clientes") or {}).get("nome") or "").upper()
    ]
    if not ids_vendas:
        return []

    itens: list = []
    for i in range(0, len(ids_vendas), 40):
        itens += db.table("itens_pedido").select(
            "pedido_id, qtd_solicitada, produtos(codigo, descricao)"
        ).in_("pedido_id", ids_vendas[i:i + 40]).execute().data

    agg: dict = {}
    for it in itens:
        qtd = float(it.get("qtd_solicitada") or 0)
        produto = it.get("produtos") or {}
        cod = (produto.get("codigo") or "").strip()
        if qtd <= 0 or not cod:
            continue
        g = agg.setdefault(cod, {"codigo": cod, "descricao": produto.get("descricao"), "qtd": 0.0})
        g["qtd"] += qtd

    for g in agg.values():
        g["qtd"] = round(g["qtd"], 2)
    return sorted(agg.values(), key=lambda x: -x["qtd"])


@router.get("/relatorio/faturamento")
def relatorio_faturamento(
    data_inicio: date = Query(...),
    data_fim: date = Query(...),
    status: Optional[str] = Query(None),
    _: UsuarioOut = Depends(get_current_user),
):
    """Histórico de OVs pela DATA DE FATURAMENTO (movimentação -> FATURADO, BRT).

    O que importa é o dia do faturamento — não a última atualização do registro.
    """
    from app.core.database import get_service_db
    db = get_service_db()

    faturados = _faturados_no_periodo(data_inicio, data_fim)
    if not faturados:
        return []

    ids = list(faturados.keys())
    peds: list = []
    for i in range(0, len(ids), 40):
        peds += db.table("pedidos").select(
            "id, numero_pedido, numero_nf, valor_nf, valor_frete, tipo_frete, status, "
            "data_prevista_entrega, clientes(nome), transportadoras(nome)"
        ).in_("id", ids[i:i + 40]).execute().data

    linhas = []
    for p in peds:
        st = p.get("status")
        # Com status escolhido, filtra por ele; em "Todos", exclui cancelado.
        if status:
            if st != status:
                continue
        elif st == "CANCELADO":
            continue
        # O valor fiscal é o próprio valor_nf: desde a migração de 16/09/2026
        # o frete do CIF sem valor não está mais embutido nele.
        valor_nf = float(p.get("valor_nf") or 0)
        linhas.append({
            "id": p["id"],
            "numero_pedido": p.get("numero_pedido"),
            "numero_nf": p.get("numero_nf"),
            "cliente_nome": (p.get("clientes") or {}).get("nome"),
            "transportadora_nome": (p.get("transportadoras") or {}).get("nome"),
            "status": st,
            "tipo_frete": p.get("tipo_frete"),
            "valor_nf": round(valor_nf, 2),
            "data_prevista_entrega": p.get("data_prevista_entrega"),
            "data_faturamento": faturados.get(p["id"]),
        })

    return sorted(linhas, key=lambda x: x["data_faturamento"] or "", reverse=True)


@router.get("/dashboard/tempo-separacao")
def tempo_separacao(_: UsuarioOut = Depends(get_current_user)):
    """
    Retorna dados para o indicador de tempo de separação.
    - OVs concluídas hoje (chegaram a AGUARD_FATURAMENTO): tempo real
    - OVs em andamento: tempo desde criação até agora
    """
    from app.core.database import get_service_db
    db = get_service_db()

    # OVs que chegaram a AGUARD_FATURAMENTO hoje
    hoje = pedido_service._hoje_brt().isoformat()
    concluidas = db.table("movimentacoes").select("pedido_id, criado_em").eq(
        "status_novo", "AGUARD_FATURAMENTO"
    ).gte("criado_em", f"{hoje}T00:00:00").execute().data

    # Para cada uma, busca o criado_em do pedido
    resultado = []
    for mov in concluidas:
        pedido = db.table("pedidos").select("criado_em,numero_pedido,status").eq("id", mov["pedido_id"]).execute().data
        if pedido:
            resultado.append({
                "numero_pedido": pedido[0]["numero_pedido"],
                "status": pedido[0]["status"],
                "inicio": pedido[0]["criado_em"],
                "fim": mov["criado_em"],
                "concluido": True,
            })

    # OVs em andamento (entre LIBERADO e AGUARD_FATURAMENTO)
    # Busca pedidos em processo de separação (status antes do faturamento)
    STATUS_EM_PROCESSO = ["LIBERADO","EM_INVENTARIO","AGUARD_VERIFICACAO","DIVERGENCIA","AGUARD_TRATATIVA","EM_PROCESSO_SISTEMICO"]
    em_processo = []
    for s in STATUS_EM_PROCESSO:
        res = db.table("pedidos").select("id,numero_pedido,status,criado_em").eq("status", s).execute().data
        em_processo.extend(res)

    for p in em_processo:
        resultado.append({
            "numero_pedido": p["numero_pedido"],
            "status": p["status"],
            "inicio": p["criado_em"],
            "fim": None,  # ainda em andamento
            "concluido": False,
        })

    return resultado


@router.get("/dashboard/operacional")
def dashboard_operacional(_: UsuarioOut = Depends(get_current_user)):
    return pedido_service.obter_dashboard_operacional()


@router.get("/dashboard/indicadores")
def indicadores(
    data_inicio: date = Query(...),
    data_fim: date = Query(...),
    _: UsuarioOut = Depends(get_current_user),
):
    return pedido_service.obter_indicadores(data_inicio, data_fim)


@router.get("/dashboard/horario-criacao")
def horario_criacao(
    data_inicio: Optional[date] = Query(None),
    data_fim: Optional[date] = Query(None),
    _: UsuarioOut = Depends(get_current_user),
):
    return pedido_service.obter_horario_criacao(data_inicio, data_fim)


@router.get("/dashboard/horario-criacao/detalhe")
def horario_criacao_detalhe(
    hora: int = Query(..., ge=0, le=23),
    data_inicio: Optional[date] = Query(None),
    data_fim: Optional[date] = Query(None),
    _: UsuarioOut = Depends(get_current_user),
):
    return pedido_service.obter_horario_criacao_detalhe(hora, data_inicio, data_fim)


@router.get("/faturamento/referencia")
def faturamento_referencia(
    cliente_id: UUID = Query(...),
    _: UsuarioOut = Depends(get_current_user),
):
    """Histórico de NF do cliente — usado para alertar valores fora do padrão."""
    return pedido_service.obter_referencia_nf_cliente(str(cliente_id))


@router.get("/dashboard/esforco")
def esforco_time(
    data_inicio: Optional[date] = Query(None),
    data_fim: Optional[date] = Query(None),
    _: UsuarioOut = Depends(get_current_user),
):
    return pedido_service.obter_esforco_time(data_inicio, data_fim)


@router.get("/dashboard/gargalo-etapas")
def gargalo_etapas(
    data_inicio: Optional[date] = Query(None),
    data_fim: Optional[date] = Query(None),
    _: UsuarioOut = Depends(get_current_user),
):
    return pedido_service.obter_gargalo_etapas(data_inicio, data_fim)


@router.post("/alertas/varredura")
def alertas_varredura(
    horas_parada: int = Query(24, ge=1),
    enviar: bool = Query(True),
    _: UsuarioOut = Depends(get_current_user),
):
    """Varre OVs paradas há +N horas e (opcional) envia resumo ao Teams."""
    return pedido_service.varredura_alertas(horas_parada, enviar)


@router.get("/dashboard/indicadores/detalhes")
def indicadores_detalhes(
    metrica: str = Query(...),
    data_inicio: date = Query(...),
    data_fim: date = Query(...),
    _: UsuarioOut = Depends(get_current_user),
):
    return pedido_service.obter_indicadores_detalhes(metrica, data_inicio, data_fim)
