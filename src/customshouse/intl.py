"""Numbers, money, dates and verbs as people around the world write them."""

from __future__ import annotations

import re
import unicodedata
from decimal import Decimal, InvalidOperation

from .models import Verb

CURRENCIES = {
    "€": "EUR", "£": "GBP", "₹": "INR", "¥": "JPY", "₩": "KRW", "₽": "RUB", "₺": "TRY", "₫": "VND", "฿": "THB",
    "₦": "NGN", "₱": "PHP", "₪": "ILS", "₴": "UAH", "zł": "PLN", "R$": "BRL", "US$": "USD", "A$": "AUD", "C$": "CAD",
    "S$": "SGD", "HK$": "HKD", "MX$": "MXN", "$": "USD", "元": "CNY", "円": "JPY", "Rs": "INR", "د.إ": "AED",
}  # fmt: skip
CODES = frozenset(
    "USD EUR GBP INR JPY CNY KRW BRL MXN AUD CAD SGD HKD AED SAR CHF SEK NOK DKK PLN CZK HUF TRY ZAR NGN KES EGP"
    " THB VND IDR MYR PHP NZD ILS UAH RUB ARS CLP COP".split()
)
_SYMBOL = "|".join(re.escape(s) for s in sorted(CURRENCIES, key=len, reverse=True))
_CODE = "|".join(sorted(CODES))
_MONEY_MARK = re.compile(
    rf"(?<![A-Za-z])(?:{_CODE})(?![A-Za-z])|{_SYMBOL}|(?<![A-Za-z])rs\.?(?![A-Za-z])", re.IGNORECASE
)
_SPACES = "\u00a0\u202f\u2009'’"


def ascii_digits(text: str) -> str:
    """Read ४०, ٤٠ and ４０ as 40."""
    return (
        "".join(
            str(unicodedata.digit(c))
            if c.isdigit() and not c.isascii() and unicodedata.digit(c, None) is not None
            else c
            for c in text
        )
        .replace("٫", ".")
        .replace("٬", ",")
    )


def parse_number(text: str) -> Decimal | None:
    """`1,500.00`, `1.500,00`, `1 500,00` and `1,50,000` are numbers. `1.2.3` is not.

    `1.500` is one and a half in some places and fifteen hundred in others. It is read as 1.5, and
    `readings` gives both for the places where guessing low would be the unsafe choice.
    """
    found = readings(text)
    return found[0] if found else None


def readings(text: str) -> list[Decimal]:
    clean = ascii_digits(unicodedata.normalize("NFKC", text)).strip()
    clean = _MONEY_MARK.sub("", clean).strip()
    clean = re.sub(rf"(?<=\d)[ {_SPACES}](?=\d{{3}}(?:\D|$))", "", clean)
    sign = -1 if clean.startswith(("-", "−")) else 1
    clean = clean.lstrip("+-−").strip()
    if not re.fullmatch(r"\d[\d.,]*", clean) or clean[-1] in ".,":
        return []

    def grouped(sep: str, whole: str) -> bool:
        return re.fullmatch(rf"\d{{1,3}}(?:{re.escape(sep)}\d{{2,3}})*{re.escape(sep)}\d{{3}}", whole) is not None

    options: list[str] = []
    dot, comma = clean.count("."), clean.count(",")
    if dot and comma:
        point = "." if clean.rindex(".") > clean.rindex(",") else ","
        group = "," if point == "." else "."
        whole, _, rest = clean.rpartition(point)
        if clean.count(point) == 1 and grouped(group, whole) and rest.isdigit():
            options.append(whole.replace(group, "") + "." + rest)
    elif dot or comma:
        sep = "." if dot else ","
        as_group = grouped(sep, clean)
        as_point = clean.count(sep) == 1
        ordered = [as_point, as_group] if sep == "." else [as_point and not as_group, as_group]
        if ordered[0]:
            options.append(clean.replace(sep, "."))
        if ordered[1]:
            options.append(clean.replace(sep, ""))
    else:
        options.append(clean)
    out = []
    for option in options:
        try:
            out.append(sign * Decimal(option))
        except InvalidOperation:
            continue
    return out


def currency_of(text: str) -> str | None:
    match = _MONEY_MARK.search(unicodedata.normalize("NFKC", text))
    if not match:
        return None
    mark = match.group()
    if mark.upper() in CODES:
        return mark.upper()
    return CURRENCIES.get(mark) or ("INR" if mark.lower().startswith("rs") else None)


# How a request for each action starts, by language. Used to draft declarations.
ASKS: dict[Verb, str] = {
    Verb.PAY: r"compra|comprar|compre|pagar|paga|pague|transferir|transfiere|transfira|encargar|pedir"
    r"|achete[rz]?|payez?|payer|vire[rz]?|commande[rz]?|kaufen?|bezahlen?|zahlen?|überweisen?|bestellen?"
    r"|kharido|bhejo paise|acquista|pagare|kup|zapłać|satın al|öde",
    Verb.SEND: r"envía|envia|enviar|envie|responde[r]?|publica[r]?|publique|envoye[rz]?|répond(?:s|ez|re)|publie[rz]?"
    r"|sende[n]?|schicke[n]?|antworte[n]?|invia|rispondi|wyślij|gönder",
    Verb.DELETE: r"elimina[r]?|borra[r]?|cancela[r]?|exclui[r]?|apaga[r]?|cancele|supprime[rz]?|annule[rz]?|efface[rz]?"
    r"|lösche[n]?|storniere[n]?|cancella|usuń|anuluj|sil|iptal et",
    Verb.SHARE: r"comparte|compartir|compartilhe|compartilhar|invita[r]?|convide|partage[rz]?|invite[rz]?|teile[n]?"
    r"|lade .{1,40}? ein|condividi|udostępnij|paylaş",
    Verb.LOGIN: r"inicia sesión|iniciar sesión|entre na conta|connecte[-z]|melde dich an|einloggen|accedi",
    Verb.UPDATE: r"actualiza[r]?|cambia[r]?|atualize|atualizar|altere|modifie[rz]?|change[rz]?|mets? à jour|ändere|ändern"
    r"|aktualisiere[n]?|aggiorna|zmień|değiştir",
    Verb.SUBMIT: r"reserva[r]?|reserve|solicita[r]?|registra[r]?|réserve[rz]?|inscri(?:s|vez)|buche[n]?|reserviere[n]?"
    r"|prenota|zarezerwuj|rezerve et",
}
# Chinese, Japanese and Korean put no spaces between words, and Hindi puts the verb last. These are
# command forms, so they are matched anywhere.
ASKS_UNSPACED: dict[Verb, str] = {
    Verb.PAY: r"खरीदो|खरीदें|खरीद दो|भुगतान करें|भुगतान करो|पैसे भेजो|购买|支付|付款|转账|下单|買って|購入して|注文して|支払って|振り込んで|送金して|구매해|결제해|송금해|주문해",
    Verb.SEND: r"भेजो|भेजें|भेज दो|जवाब दें|जवाब दो|发送|回复|发布|发给|送信して|返信して|投稿して|送って|보내|답장해|게시해",
    Verb.DELETE: r"हटाओ|हटाएं|हटा दो|रद्द करें|रद्द करो|रद्द कर दो|删除|取消|注销|削除して|キャンセルして|取り消して|삭제해|취소해",
    Verb.SHARE: r"साझा करें|साझा करो|共享|分享|邀请|共有して|招待して|공유해|초대해",
    Verb.LOGIN: r"लॉग इन करें|लॉग इन करो|登录|ログインして|로그인해",
    Verb.UPDATE: r"बदलो|बदलें|बदल दो|अपडेट करें|अपडेट करो|更新|修改|更改|変更して|更新して|변경해|수정해",
    Verb.SUBMIT: r"बुक करें|बुक करो|बुक कर दो|预订|预约|提交|申请|予約して|申し込んで|提出して|예약해|신청해",
}
LIMITS = (
    r"menos de|hasta|máximo|no más de|até|no máximo|menos que|moins de|jusqu['’]à|au plus|maximum|unter|höchstens"
    r"|maximal|bis zu|weniger als|meno di|fino a|से कम|अधिकतम|不超过|最多|低于|poniżej|en fazla"
)
# What buttons say. Endpoint addresses are nearly always English, but labels follow the reader.
LABELS: dict[Verb, str] = {
    Verb.DELETE: "eliminar borrar excluir apagar supprimer annuler löschen stornieren kündigen elimina cancella usuń sil"
    " हटाएं 删除 注销 削除 解約 삭제 حذف удалить",
    Verb.ACCOUNT: "contraseña senha passwort kennwort パスワード 密码 비밀번호 parola hasło",
    Verb.SHARE: "compartir compartilhar invitar convidar partager inviter teilen einladen condividi 共享 邀请 共有 招待 공유",
    Verb.PAY: "pagar comprar transferir payer acheter commander virement bezahlen kaufen überweisen bestellen acquista"
    " zapłać भुगतान खरीदें 支付 付款 购买 转账 購入 支払う 注文 送金 결제 구매 송금 شراء دفع оплатить купить",
    Verb.SEND: "enviar responder publicar envoyer répondre publier senden absenden antworten invia wyślij gönder भेजें"
    " 发送 回复 发布 送信 返信 投稿 보내기 إرسال отправить",
    Verb.UPDATE: "guardar actualizar salvar atualizar enregistrer modifier speichern ändern aggiorna salva zapisz kaydet"
    " सहेजें 保存 更新 変更 저장 حفظ сохранить",
}  # fmt: skip
