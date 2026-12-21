"""Сума словом на български език (евро / евроцента)."""
from decimal import Decimal, ROUND_HALF_UP

_UNITS_M = ["", "един", "два", "три", "четири", "пет", "шест", "седем", "осем", "девет"]
_UNITS_N = ["", "едно", "две", "три", "четири", "пет", "шест", "седем", "осем", "девет"]
_TEENS = ["десет", "единадесет", "дванадесет", "тринадесет", "четиринадесет",
          "петнадесет", "шестнадесет", "седемнадесет", "осемнадесет", "деветнадесет"]
_TENS = ["", "", "двадесет", "тридесет", "четиридесет", "петдесет",
         "шестдесет", "седемдесет", "осемдесет", "деветдесет"]
_HUNDREDS = ["", "сто", "двеста", "триста", "четиристотин", "петстотин",
             "шестстотин", "седемстотин", "осемстотин", "деветстотин"]


def _below_1000(n: int, units) -> list[str]:
    h, r = divmod(n, 100)
    words = [_HUNDREDS[h]] if h else []
    if r == 0:
        return words
    if r < 10:
        rest = [units[r]]
    elif r < 20:
        rest = [_TEENS[r - 10]]
    elif r % 10 == 0:
        rest = [_TENS[r // 10]]
    else:
        return words + [_TENS[r // 10], "и", units[r % 10]]
    return words + (["и"] if h else []) + rest


def int_to_words(n: int, gender: str = "n") -> str:
    """gender: 'm' мъжки, 'n' среден (за 'евро')."""
    if n == 0:
        return "нула"
    units = _UNITS_N if gender == "n" else _UNITS_M
    groups = []  # (word list, level)
    billions, n = divmod(n, 1_000_000_000)
    millions, n = divmod(n, 1_000_000)
    thousands, rest = divmod(n, 1000)

    if billions:
        w = ["един", "милиард"] if billions == 1 else _below_1000(billions, _UNITS_M) + ["милиарда"]
        groups.append(w)
    if millions:
        w = ["един", "милион"] if millions == 1 else _below_1000(millions, _UNITS_M) + ["милиона"]
        groups.append(w)
    if thousands:
        w = ["хиляда"] if thousands == 1 else _below_1000(thousands, _UNITS_N[:1] + ["една", "две"] + _UNITS_N[3:]) + ["хиляди"]
        groups.append(w)
    if rest:
        groups.append(_below_1000(rest, units))

    # "и" пред последната група, ако тя е една дума (напр. "хиляда и сто", "две хиляди и пет")
    if len(groups) > 1 and "и" not in groups[-1] and len(groups[-1]) == 1:
        groups[-1] = ["и"] + groups[-1]
    return " ".join(w for g in groups for w in g)


def amount_in_words(amount, currency: str = "EUR") -> str:
    amount = Decimal(str(amount)).quantize(Decimal("0.01"), ROUND_HALF_UP)
    sign = "минус " if amount < 0 else ""
    amount = abs(amount)
    whole = int(amount)
    cents = int((amount - whole) * 100)
    if currency == "BGN":  # документи отпреди 01.01.2026
        text = f"{sign}{int_to_words(whole, 'm')} {'лев' if whole == 1 else 'лева'}"
        if cents:
            text += f" и {cents} {'стотинка' if cents == 1 else 'стотинки'}"
    else:
        text = f"{sign}{int_to_words(whole, 'n')} евро"
        if cents:
            text += f" и {cents} {'евроцент' if cents == 1 else 'евроцента'}"
    return text[0].upper() + text[1:]


if __name__ == "__main__":
    for v in [0, 1, 2, 11, 21, 100, 105, 115, 120, 123, 1000, 1001, 1100, 1120, 2005,
              2500, 21000, 1000005, 2345678, "1234.56", "0.01"]:
        print(v, "->", amount_in_words(v))
