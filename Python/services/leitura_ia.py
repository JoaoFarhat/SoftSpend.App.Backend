"""Leitura por IA: o único caminho até o Claude a partir das rotas.

`ler(db, user_id, tipo, entrada)` faz, nesta ordem e num lugar só:

1. confere a assinatura (`assinatura_service.exigir_acesso`): sem acesso,
   `AssinaturaNecessaria` (403) sem reservar vaga nem chamar o Claude;
2. reserva a vaga do dia (`limite_ia.contar`): estourado, 429;
3. chama o leitor do tipo (`ocr_service.extrair_gasto_da_imagem` ou
   `fatura_ia_service.ler_fatura_pdf`) dentro de `claude_client.acompanhar`;
4. confirma a vaga se o Claude atendeu (respondeu, mesmo que mal, ou
   recusou o pedido) e a devolve em **qualquer** exceção em que ele não
   atendeu — sem chave, sem crédito, fora do ar, rede, imagem que não
   abriu, ou um erro nosso antes da chamada.

As exceções do leitor sobem como vieram; traduzir para HTTP é da rota.
A rota continua validando o arquivo antes (arquivo recusado não gasta vaga)
e a dependência `exigir_assinatura` continua nas rotas, para o 403 vir
antes da validação do arquivo, como sempre veio.
"""

from sqlalchemy.orm import Session

from services import (
    assinatura_service,
    claude_client,
    fatura_ia_service,
    limite_ia,
    ocr_service,
)

COMPROVANTE = limite_ia.COMPROVANTE
FATURA = limite_ia.FATURA


def _leitor(tipo: str):
    # Procurado a cada chamada (e não guardado na importação) para os
    # testes poderem trocar a função do serviço.
    if tipo == COMPROVANTE:
        return ocr_service.extrair_gasto_da_imagem
    if tipo == FATURA:
        return fatura_ia_service.ler_fatura_pdf
    raise ValueError(f"tipo de leitura desconhecido: {tipo}")


def ler(db: Session, user_id: str, tipo: str, entrada: bytes):
    """Lê `entrada` com a IA do `tipo`, cobrando a vaga do dia só se o
    Claude atendeu. Síncrona: a rota a chama no threadpool."""
    leitor = _leitor(tipo)
    assinatura_service.exigir_acesso(db, user_id)

    dia = limite_ia.contar(db, user_id, tipo)
    with claude_client.acompanhar() as acompanhamento:
        try:
            return leitor(entrada)
        except BaseException:
            if not acompanhamento.respondeu:
                # Mesma chave de data do `contar`: a virada UTC pode ter
                # passado durante a chamada.
                limite_ia.devolver(db, user_id, tipo, hoje=dia)
            raise
