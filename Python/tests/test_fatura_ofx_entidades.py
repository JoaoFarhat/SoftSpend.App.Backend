"""Entidades escapadas em OFX viram texto de verdade na prévia.

O OFX escapa caracteres especiais (`&amp;`, `&lt;`, `&gt;`, `&quot;`,
`&apos;`). Ler o valor cru levaria "C&amp;A MODAS" ao título do gasto e
prejudicaria a conciliação por texto; o parser desfaz as entidades antes de
cortar a descrição e antes de procurar pagamento.
"""

from services.fatura_arquivo_service import ler_ofx


def _ofx() -> str:
    return "\n".join(
        [
            "OFXHEADER:100",
            "DATA:OFXSGML",
            "VERSION:102",
            "<OFX>",
            "<SIGNONMSGSRSV1><SONRS><STATUS><CODE>0<SEVERITY>INFO</STATUS>"
            "<DTSERVER>20261020<LANGUAGE>POR<FI><ORG>Banco &amp; Cia</FI></SONRS>"
            "</SIGNONMSGSRSV1>",
            "<CREDITCARDMSGSRSV1><CCSTMTTRNRS><CCSTMTRS><CURDEF>BRL",
            "<BANKTRANLIST><DTSTART>20260901000000<DTEND>20261007000000",
            "<STMTTRN><TRNTYPE>DEBIT<DTPOSTED>20261001000000"
            "<TRNAMT>-10.00<FITID>t1<MEMO>C&amp;A MODAS</STMTTRN>",
            "<STMTTRN><TRNTYPE>DEBIT<DTPOSTED>20261002000000"
            "<TRNAMT>-20.00<FITID>t2<NAME>Bar &quot;Zé&quot;</STMTTRN>",
            "<STMTTRN><TRNTYPE>CREDIT<DTPOSTED>20261003000000"
            "<TRNAMT>30.00<FITID>t3<MEMO>PAGAMENTO &amp; CREDITO</STMTTRN>",
            "</BANKTRANLIST>",
            "<LEDGERBAL><BALAMT>-30.00<DTASOF>20261020000000</LEDGERBAL>",
            "</CCSTMTRS></CCSTMTTRNRS></CREDITCARDMSGSRSV1></OFX>",
        ]
    )


def test_entidades_html_do_ofx_sao_desescapadas():
    fatura = ler_ofx(_ofx())

    assert fatura.emissor == "Banco & Cia"
    assert [c.descricao for c in fatura.compras] == [
        "C&A MODAS",
        'Bar "Zé"',
    ]
