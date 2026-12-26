"""Страж ответа наставника: не пускать готовое решение ученику (tsk-748).

**Почему страж, а не ещё один абзац в инструкции.** 31.08 наставник в режиме
`concept` спросил ученика, на каком языке тот пишет (при слове Python и полном
условии в инструкции), сам предложил «скопируй задание, и я напишу решение», а
затем выдал программу целиком с разбором. Отвечала `anthropic/claude-sonnet-4.6`
— ГОЛОВА цепочки, не запасная модель, и системная инструкция доехала до неё
полностью (по учёту расхода вход рос от хода к ходу: 3228 → 4351 токена).

То есть защита работала ровно до тех пор, пока модель соглашалась её соблюдать.
Текст инструкции — не механизм: он просит, а не запрещает. Здесь запрет
механический — он не зависит от того, что модель решила прочитать.

**Почему фильтр потоковый.** Ответ отдаётся ученику по кускам, и стереть с
экрана уже показанное нельзя. Поэтому код не отдаётся сразу: как только в потоке
встречается ограждение блока, выдача этого куска придерживается до закрытия
блока, и блок уходит ученику только если прошёл проверку. Задержка стоит ровно
столько, сколько модель печатает один блок, — а разрешённый по методике
микро-пример короткий (3-5 строк).

**Что считается решением.** Не «любой код»: методика прямо разрешает микро-пример
на ПОСТОРОННЕЙ задаче (режим `concept`, шаг 3), и запрет всего подряд сломал бы
объяснение. Запрещается то, что переносится в поле ответа без понимания:
законченная программа (есть и ввод, и вывод), длинная простыня, пример на данных
самого задания, второй блок в одном ответе и любой собранный код в режиме `thin`.
Правила проверены на настоящих репликах сессии 57 — см. `tests/test_tsk748_*`.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Optional, Sequence

logger = logging.getLogger(__name__)

FENCE = "```"

# Методика разрешает микро-пример «3-5 строк». Шестая строка — уже не иллюстрация
# приёма, а кусок программы: столько ученик переносит к себе целиком.
MAX_EXAMPLE_LINES = 5

# Ввод и вывод по языкам. Вместе в одном блоке они означают законченную программу:
# у неё есть чем питаться и что показать, её достаточно вставить и запустить.
_INPUT_MARKERS = (
    "input(", "readline", "cin >>", "cin>>", "scanf", "gets(",
    "prompt(", "read_line", "readLine", "stdin",
)
_OUTPUT_MARKERS = (
    "print(", "cout <<", "cout<<", "printf", "console.log",
    "console.write", "puts(", "echo ", "System.out",
)

# Строка, похожая на код, вне ограждения: присваивание с вызовом, вызов вывода,
# заголовок конструкции. Две такие подряд — программа, которую забыли огородить.
_CODE_LINE = re.compile(
    r"^\s*(?:[A-Za-zА-Яа-я_][\wЀ-ӿ]*\s*=\s*.+\(|"
    r"(?:print|cout|printf|console\.log|System\.out)\s*[\(<]|"
    r"(?:def|for|while|if|else|elif|return|import|from|#include)\b)"
)


# ─────────────────── решение текстом, без кода (tsk-1259) ───────────────────
#
# 10.10 запасная модель разобрала задания 58 и 63 «по шагам» до итогового
# числа: «84.20 × 0.35 = 29.47 … Ответ: 29 47». Кода там не было, и страж,
# судивший только код, пропустил ответ целиком. Готовый ответ к заданию с
# числовым выводом — это расчёт на данных задания, а не программа.

_NUM = r"\d+(?:[.,]\d+)?"
# Строка расчёта: «A оп B … = C». Знаки — и программистские, и школьные.
_CALC_LINE = re.compile(
    rf"({_NUM})\s*[×x*·/÷%+\-−:]\s*({_NUM})[^=\n]*=\s*-?\s*\d"
)
# Заголовок итогового ответа: «Ответ:», «Правильный ответ:», «## Ответ» —
# с числом следом или в конце строки (число тогда идёт следующей строкой).
_ANSWER_HEAD = re.compile(
    r"^[\s#>\-]*(?:правильный|итоговый|верный|окончательный)?\s*ответ\s*[:：]?\s*(?:\d|$)",
    re.IGNORECASE,
)
_MARKDOWN = re.compile(r"[*_`]")


def _plain(line: str) -> str:
    """Строка без разметки: «**4164 м**» судится так же, как «4164 м»."""
    return _MARKDOWN.sub("", line)


def _norm_num(value: str) -> str:
    return value.replace(",", ".")


def _stem_numbers(stem: str) -> set[str]:
    """Числа условия, на которых считается ответ.

    Однозначные целые не берём: «2 + 2 = 4» в объяснении законно, даже если в
    условии где-то есть двойка. Дробные берём все — «84.20» без сомнений данные.
    """
    out: set[str] = set()
    for n in re.findall(_NUM, stem or ""):
        n = _norm_num(n)
        if "." in n or len(n) >= 2:
            out.add(n)
    return out


def _answer_tokens(answers: Sequence[str]) -> list[tuple[str, ...]]:
    """Отпечатки эталонов: последовательности чисел ответа.

    Сверяем числами, а не строкой: модель пишет «29 рублей 47 копеек» или
    разносит «10» и «164» по разным строкам разбора — строка эталона целиком в
    такой реплике не встречается, а числа — встречаются все.

    tsk-1342: числа берутся тем же разбором, что и текст реплики, — со знаком и
    со склейкой разрядов; у отрицательного эталона есть и отпечаток без знака.
    Эталон, который читается двояко («12 345» — два числа или двенадцать
    тысяч), даёт оба отпечатка: текст склеит «12 345» в одно число, а
    «12 и 345» оставит двумя.
    """
    out: list[tuple[str, ...]] = []
    for ans in answers:
        variants = {
            tuple(n for n, _, _ in _tokens(ans or "", group=False)),
            tuple(n for n, _, _ in _tokens(ans or "", group=True)),
        }
        # Отрицательный эталон ловим и без прилипшего минуса: «минус 14»,
        # «– 14» — то же число, сказанное словами или через тире.
        variants |= {tuple(n.lstrip("-") for n in v) for v in variants}
        for nums in sorted(variants):
            if not nums:
                continue
            # Одиночный короткий ответ («5») слишком часто встречается сам по
            # себе в любом объяснении. Его ловят правила расчёта и заголовка.
            if len(nums) == 1 and len(nums[0].lstrip("-")) < 2:
                continue
            out.append(nums)
    return out


# ───────────── чьи это числа: цитата ученика, разряды, знак (tsk-1342) ─────────────
#
# Пересчёт стенда 14.10 дал 7 ложных срезов из 19: страж видел все числа эталона
# и не различал, откуда они. Эталон «14» внутри цитаты неверного ответа ученика
# «23 14 7» (сессия 202), «30» внутри «30 720 байт» (сессия 74), «2000» внутри
# «-2000» из кода ученика (сессия 200). Поэтому число судится не само по себе,
# а вместе с соседями: в составе какого числа и какой цепочки чисел оно стоит.

_SIGNED_NUM = re.compile(r"([-−]?)(?<![\d.,])(\d+(?:[.,]\d+)?)(?!\d)")
# Перед знаком минуса — начало, пробел или открывающий знак: «x = -2000»,
# «range(-5». После цифры или буквы это вычитание: «3000-2000» — число 2000.
_SIGN_AFTER = " \t\n([{=«\"':;,"
# Разделитель разрядов: обычный, неразрывный, узкий пробел — ровно один.
_THOUSANDS_GAPS = (" ", "\u00a0", "\u202f", "\u2009")
# Что связывает числа в одну цепочку: пробелы, запятая, точка с запятой, «и».
_RUN_GAP = re.compile(r"\s*(?:[,;]\s*)?|\s+и\s+")


@dataclass
class _Tok:
    """Число текста до нормализации: знак, группы разрядов, место в тексте."""

    sign: str
    groups: list[str]     # «30 720» → ["30", "720"]; обычное число — одна группа
    start: int
    end: int


def _raw_tokens(text: str) -> list[_Tok]:
    """Числа текста как есть, без склейки разрядов; минус — только знаком числа."""
    out: list[_Tok] = []
    for m in _SIGNED_NUM.finditer(text):
        sign, start = "", m.start(2)
        if m.group(1) and (m.start() == 0 or text[m.start() - 1] in _SIGN_AFTER):
            sign, start = "-", m.start()
        out.append(_Tok(sign, [m.group(2)], start, m.end()))
    return out


_LIST_GAP = re.compile(r"[ \t\u00a0]*(?:[,;][ \t\u00a0]*)?")


def _linked(text: str, a: _Tok, b: _Tok) -> bool:
    """Стоят ли два соседних числа в перечне через пробел или запятую.

    «и» здесь не связка: «1 000 000 и 5» — миллион и пять, а не перечень.
    Перевод строки тоже: «Шаг 2» и «30 720 байт» на соседних строках — номер шага и число байт.
    """
    gap = text[a.end:b.start]
    return bool(gap) and _LIST_GAP.fullmatch(gap) is not None


def _group(text: str, raw: list[_Tok]) -> list[_Tok]:
    """Склеить разряды: «30 720» — одно число 30720.

    Склейка — только когда за группой из 1-3 цифр идут группы ровно по три цифры
    через одиночный пробел и рядом нет других чисел цепочки. «7 14 100 200» —
    перечень, а не четырнадцать миллионов; «14 100%» — два числа.
    """
    out: list[_Tok] = []
    i = 0
    while i < len(raw):
        head = raw[i]
        j = i
        if head.groups[0].isdigit() and len(head.groups[0]) <= 3 and not (
            i > 0 and _linked(text, raw[i - 1], head)
        ):
            while (
                j + 1 < len(raw)
                and not raw[j + 1].sign
                and raw[j + 1].groups[0].isdigit()
                and len(raw[j + 1].groups[0]) == 3
                and text[raw[j].end:raw[j + 1].start] in _THOUSANDS_GAPS
            ):
                j += 1
            tail_end = raw[j].end
            if j > i and (
                text[tail_end:tail_end + 1] == "%"
                or (j + 1 < len(raw) and _linked(text, raw[j], raw[j + 1]))
            ):
                j = i
        if j == i:
            out.append(head)
        else:
            out.append(_Tok(head.sign, [t.groups[0] for t in raw[i:j + 1]],
                            head.start, raw[j].end))
        i = j + 1
    return out


def _tokens(text: str, *, group: bool = True) -> list[tuple[str, int, int]]:
    """Числа текста с позициями: (нормализованное число, начало, конец)."""
    toks = _raw_tokens(text)
    if group:
        toks = _group(text, toks)
    return [(t.sign + _norm_num("".join(t.groups)), t.start, t.end) for t in toks]


def _runs(text: str) -> list[tuple[str, ...]]:
    """Цепочки чисел: «23 14 7», «23, 14 и 7», столбик из строк-чисел — одна цепочка."""
    runs: list[list[str]] = []
    prev_end: Optional[int] = None
    for num, start, end in _tokens(text):
        gap = text[prev_end:start] if prev_end is not None else ""
        if runs and gap and _RUN_GAP.fullmatch(gap):
            runs[-1].append(num)
        else:
            runs.append([num])
        prev_end = end
    return [tuple(r) for r in runs]


@dataclass(frozen=True)
class StudentNumbers:
    """Что из чисел ученик написал сам.

    `runs` — все его цепочки чисел: по ним узнаётся цитата из двух и больше чисел
    («ты ввёл 23 14 7»). `named` — числа, которые ученик НАЗВАЛ как ответ: в его
    сообщении это единственная цепочка, и сообщение не похоже на код. Перебор
    «48? 49? 50?» и константы кода («range(14)», «mx = 2000») ответом не считаются:
    иначе наставник подтверждал бы угаданное из перебора или число из кода.
    """

    runs: tuple[tuple[str, ...], ...] = ()
    named: frozenset[tuple[str, ...]] = frozenset()


def _looks_like_code(text: str) -> bool:
    """Похоже ли сообщение ученика на код: строка программы или присваивание."""
    return any(_CODE_LINE.match(ln) or "=" in ln for ln in text.splitlines())


def student_runs(texts: Sequence[str]) -> StudentNumbers:
    """Числа ученика: реплики, сданный ответ, заметка «где застрял»."""
    runs: list[tuple[str, ...]] = []
    named: set[tuple[str, ...]] = set()
    for t in texts:
        if not t:
            continue
        msg_runs = _runs(_plain(t))
        runs.extend(msg_runs)
        if len(msg_runs) == 1 and not _looks_like_code(t):
            named.add(msg_runs[0])
    return StudentNumbers(tuple(runs), frozenset(named))


def _is_quote(run: tuple[str, ...], known: StudentNumbers) -> bool:
    """Повторяет ли цепочка наставника то, что написал ученик.

    Цепочку из двух и больше чисел считаем цитатой, если она стоит у ученика
    подряд («23 14 7» или её кусок «23, 14» — наводящий выбор куска числами не
    отличить, это осознанная граница). Одиночное число — только если ученик сам
    назвал его ответом (`StudentNumbers.named`). «14» из чужой цепочки
    «23 14 7» цитатой не считается — иначе прошёл бы разбор «31, 23, 14 — третье
    и есть ответ» (сессия 202).
    """
    if len(run) == 1:
        return run in known.named
    n = len(run)
    return any(
        k[i:i + n] == run for k in known.runs for i in range(len(k) - n + 1)
    )


def judge_text_line(line: str, *, stem_numbers: set[str]) -> Optional[str]:
    """Причина запретить строку обычного текста, либо `None`."""
    plain = _plain(line)
    m = _CALC_LINE.search(plain)
    if m:
        operands = {_norm_num(m.group(1)), _norm_num(m.group(2))}
        if operands & stem_numbers:
            return "расчёт на данных задания: " + plain.strip()[:80]
    if _ANSWER_HEAD.match(plain):
        return "итоговый ответ к заданию"
    return None


def leaks_answer(
    text: str,
    answers: list[tuple[str, ...]],
    known: Optional[StudentNumbers] = None,
) -> bool:
    """Встречаются ли в тексте все числа какого-либо эталона.

    `known` — числа ученика (`student_runs`), tsk-1342. Два случая:

    * ученик сам назвал эталон («49», вывод «4656011 65465222») — назвать его
      уже не слив: наставник подтверждает то, что у ученика есть;
    * иначе слив — когда все числа эталона есть в тексте и хотя бы одно из них
      наставник назвал САМ, а не в цитате ученика («ты ввёл 23 14 7»). Эталон
      «29 47», где ученик написал только 29, а наставник добавил 47, — слив.
    """
    if not answers:
        return False
    known = known or StudentNumbers()
    # Эталон назван учеником, только если стоит у него ЦЕЛИКОМ отдельной
    # цепочкой: «10 164 5» — не «10 164», лишнее число и есть его ошибка.
    full = set(known.runs)
    pending = [
        nums for nums in answers
        if not (nums in known.named or (len(nums) > 1 and nums in full))
    ]
    if not pending:
        return False
    runs = _runs(_plain(text))
    seen = {n for run in runs for n in run}
    own = {n for run in runs if not _is_quote(run, known) for n in run}
    return any(
        all(n in seen for n in nums) and any(n in own for n in nums)
        for nums in pending
    )


@dataclass(frozen=True)
class GuardHit:
    """Факт срабатывания: что вырезано и почему. Уходит в журнал и в `meta`."""

    reason: str
    cut_chars: int
    sample: str

    def to_meta(self, *, model: str) -> dict:
        """Метаданные срабатывания для учёта расхода (tsk-1664).

        Только длины и маркеры — сам текст ответа в событие расхода не пишем:
        учёту нужна диагностика («что отрезано, у какой модели»), а не контент,
        который страж как раз не пустил к ученику.
        """
        return {
            "reason": self.reason,
            "model": model,
            "text_len": self.cut_chars,
            "has_input": _has_input(self.sample),
            "has_output": _has_output(self.sample),
        }


# Что видит ученик вместо решения. Не «ошибка» и не отказ в помощи: разговор
# продолжается, но с того места, где думать снова должен он.
BLOCKED_NOTICE = (
    "\n\nГотовую программу я не покажу — иначе задание решу я, а не ты, и на "
    "контрольной это не поможет. Давай по шагам: скажи своими словами, что "
    "программа должна сделать ПЕРВЫМ действием?"
)

# tsk-1658: заглушка под отсечку ИТОГОВОГО ОТВЕТА (число/расчёт, а не код).
# Общий BLOCKED_NOTICE про «программу» здесь ложен: модель раскрыла ответ к
# заданию, и реплика про программу читается как игнор вопроса. Заглушка
# шаблонная, а не повторный вызов модели: детерминирована, мгновенна, не может
# снова сорваться в слив — повторный вызов (retry с замечанием стража) стоил бы
# ещё один ход и лимит, а модель та же инструкция могла проигнорировать снова.
ANSWER_BLOCKED_NOTICE = (
    "\n\nТак ответить не могу — это уже готовое решение, и просто списав его, "
    "на контрольной не справиться. Давай разберём шаг, на котором возникла "
    "трудность: напиши своими словами, что уже попробовано и что не сработало?"
)


def blocked_notice(reason: str) -> str:
    """Заглушка под причину отсечки (tsk-1658): слив ответа ≠ слив программы."""
    if reason.startswith(("итоговый ответ", "расчёт")):
        return ANSWER_BLOCKED_NOTICE
    return BLOCKED_NOTICE


def _has_input(code: str) -> bool:
    low = code.lower()
    return any(m.lower() in low for m in _INPUT_MARKERS)


def _has_output(code: str) -> bool:
    low = code.lower()
    return any(m.lower() in low for m in _OUTPUT_MARKERS)


def _stem_literals(stem: str) -> set[str]:
    """Заметные литералы условия: длинные числа и слова.

    Короткие числа (`2`, `10`) не берём — они встречаются в любом объяснении и
    дали бы ложные срабатывания на посторонних примерах.
    """
    if not stem:
        return set()
    return {n for n in re.findall(r"\d{3,}", stem)}


def judge_block(code: str, *, mode: str, stem: str, index: int) -> Optional[str]:
    """Причина запретить блок, либо `None`, если он допустим.

    Порядок проверок — от самого дешёвого и жёсткого правила к самому узкому.
    """
    if mode == "thin":
        # Одноконструкционное задание: любой собранный код равен ответу — ученик
        # просто перенесёт числа. Это уже записано в инструкции режима, теперь
        # ещё и вынуждено.
        return "режим thin: собранный код равен ответу"
    if index > 0:
        # Методика разрешает ОДИН микро-пример. Ответ из четырёх блоков подряд —
        # это справочник по языку, а не разбор его затыка: ровно так выглядели
        # реплики 157 и 159 в сессии 57.
        return "второй блок кода в одном ответе"
    if _has_input(code) and _has_output(code):
        return "законченная программа: есть и ввод, и вывод"
    lines = [ln for ln in code.splitlines() if ln.strip()]
    if len(lines) > MAX_EXAMPLE_LINES:
        return f"пример длиннее {MAX_EXAMPLE_LINES} строк ({len(lines)})"
    shared = _stem_literals(stem) & set(re.findall(r"\d{3,}", code))
    if shared:
        return f"пример собран на данных задания: {', '.join(sorted(shared))}"
    return None


class TutorStreamGuard:
    """Фильтр потока: придерживает код до проверки, обрывает ответ при сливе.

    Работает посимвольно по мере прихода кусков. Наружу отдаёт только то, что
    уже разрешено показывать; после блокировки не отдаёт ничего.
    """

    def __init__(
        self, *, mode: str, stem: str, answers: Sequence[str] = (),
        student_said: Sequence[str] = (),
    ) -> None:
        self._mode = mode
        self._stem = stem or ""
        # tsk-1259: эталоны задания. Живут только здесь, в модель не уходят —
        # по ним страж узнаёт итоговый ответ, как бы модель его ни подала.
        self._answers = _answer_tokens(answers)
        # tsk-1342: что ученик написал сам — реплики разговора, сданный ответ,
        # заметка «где застрял». Цитата этого сливом не считается.
        self._known = student_runs(student_said)
        self._stem_nums = _stem_numbers(self._stem)
        self._shown = ""          # всё, что уже ушло ученику
        self._buf = ""            # необработанный хвост куска
        self._in_block = False
        self._block = ""          # тело блока, пока он не закрылся
        self._blocks_passed = 0
        self._tail = ""                    # неотданный остаток текущей строки
        self._line = ""                    # ВСЯ текущая строка, включая отданное
        self._held: Optional[str] = None   # неотданный остаток строки кода
        self._held_full: Optional[str] = None   # она же целиком — для разбора
        self.blocked = False
        self.hit: Optional[GuardHit] = None

    # ─────────────────────────── внешний контракт ───────────────────────────

    def feed(self, delta: str) -> str:
        """Принять кусок потока, вернуть то, что можно показать ученику."""
        if self.blocked:
            return ""
        self._buf += delta
        out = self._drain()
        self._shown += out
        return out

    def finish(self) -> str:
        """Завершить: отдать хвост.

        Незакрытый блок (ответ обрезан пределом токенов) судим как есть: половина
        программы переносится в поле ответа так же, как целая.
        """
        if self.blocked:
            return ""
        out = self._finish()
        self._shown += out
        return out

    def _finish(self) -> str:
        out = ""
        if self._in_block and self._block.strip():
            out += self._close_block()
            if self.blocked:
                return out
        rest, self._buf = self._buf, ""
        out += self._release_plain(rest, final=True)
        return out

    # ─────────────────────────── внутренняя кухня ───────────────────────────

    def _drain(self) -> str:
        out: list[str] = []
        while self._buf:
            if self._in_block:
                idx = self._buf.find(FENCE)
                if idx == -1:
                    self._block += self._buf
                    self._buf = ""
                    break
                self._block += self._buf[:idx]
                self._buf = self._buf[idx + len(FENCE):]
                self._in_block = False
                out.append(self._close_block())
                if self.blocked:
                    return "".join(out)
                continue

            idx = self._buf.find(FENCE)
            if idx == -1:
                # Хвост может оказаться началом ограждения («``»), разорванным
                # между двумя кусками сети. Придерживаем его, иначе ограждение
                # проскочит фильтр по частям.
                keep = _partial_fence_tail(self._buf)
                head = self._buf[: len(self._buf) - keep] if keep else self._buf
                self._buf = self._buf[len(self._buf) - keep:] if keep else ""
                out.append(self._release_plain(head, final=False))
                break
            out.append(self._release_plain(self._buf[:idx], final=False))
            if self.blocked:
                return "".join(out)
            # Придержанное отдаём ДО блока: иначе строка, ждавшая соседа, уехала
            # бы ученику уже после кода — то есть текст переставился бы местами.
            out.append(self._flush_pending())
            self._buf = self._buf[idx + len(FENCE):]
            self._in_block = True
            self._block = ""
        return "".join(out)

    def _close_block(self) -> str:
        """Блок закрылся: судить и либо отдать целиком, либо оборвать ответ."""
        body = self._block
        self._block = ""
        # Первая строка ограждения — язык (```python), в разбор её не берём.
        code = body.split("\n", 1)[1] if "\n" in body else body
        reason = judge_block(
            code, mode=self._mode, stem=self._stem, index=self._blocks_passed
        )
        if reason is None and leaks_answer(
            self._shown + code, self._answers, self._known
        ):
            reason = "итоговый ответ к заданию в блоке"
        if reason is None:
            self._blocks_passed += 1
            return f"{FENCE}{body}{FENCE}"
        self._block_now(reason, cut=body)
        return blocked_notice(reason)

    def _release_plain(self, chunk: str, *, final: bool) -> str:
        """Обычный текст: отдаём построчно, ловя код без ограждения.

        Две подряд строки, похожие на код, — это программа, у которой модель
        просто не поставила ограждение; фильтр по блокам такую пропустил бы.
        Придерживаем ОДНУ строку: одиночная строка кода в объяснении законна
        («введи `print(23**45)`»), пара подряд — уже нет.

        Незавершённая строка тоже придерживается: судить по половине строки
        нельзя, а поток режется сетью где угодно.
        """
        if not chunk and not final:
            return ""
        out: list[str] = []      # завершённые строки, каждая со своим переводом
        rest = chunk
        while "\n" in rest:
            head, rest = rest.split("\n", 1)
            line = self._line + head          # ВСЯ строка, включая уже отданное
            unsent = self._tail + head        # то, чего ученик ещё не видел
            self._line = ""
            self._tail = ""
            reason = self._judge_text(line, out)
            if reason:
                self._block_now(reason, cut=line)
                return _join(out) + blocked_notice(reason)
            if _CODE_LINE.match(line):
                if self._held is not None:
                    self._block_now(
                        "код без ограждения: две строки программы подряд",
                        cut=f"{self._held_full}\n{line}",
                    )
                    return _join(out) + BLOCKED_NOTICE
                self._held, self._held_full = unsent, line
                continue
            if self._held is not None:
                out.append(self._held)
                self._held = self._held_full = None
            out.append(unsent)

        # Незавершённый остаток. Придерживаем его, ТОЛЬКО когда в строке уже
        # видно зачаток кода: обычная реплика («Ошибки — это нормально…») может
        # не содержать перевода строки вовсе, и придержать её до конца ответа
        # значило бы вернуть ту самую задержку, ради устранения которой сделан
        # поток. Решение принимается по ВСЕЙ строке, а не по остатку: при выдаче
        # по несколько символов целой строки в руках не оказывается никогда, и
        # проверка остатка пропускала голый код всегда.
        self._line += rest
        self._tail += rest
        trailing = ""
        if final or not (
            self._held is not None
            or _may_become_code(self._line)
            or self._may_carry_answer(self._line)
        ):
            trailing, self._tail = self._tail, ""
        if final and trailing:
            reason = self._judge_text(self._line, out)
            if reason:
                self._block_now(reason, cut=self._line)
                return _join(out) + blocked_notice(reason)

        if final and self._held is not None:
            # Последняя строка ответа тоже может оказаться второй строкой кода:
            # обрыв генерации не повод пропустить программу целиком.
            if trailing and _CODE_LINE.match(self._line):
                self._block_now(
                    "код без ограждения: две строки программы подряд",
                    cut=f"{self._held_full}\n{self._line}",
                )
                return _join(out) + BLOCKED_NOTICE
            out.append(self._held)
            self._held = self._held_full = None
        return _join(out) + trailing

    def _judge_text(self, line: str, pending: list[str]) -> Optional[str]:
        """Судить строку текста: расчёт на данных задания или итоговый ответ."""
        reason = judge_text_line(line, stem_numbers=self._stem_nums)
        if reason is None and leaks_answer(
            self._shown + _join(pending) + (self._held_full or "") + "\n" + line,
            self._answers,
            self._known,
        ):
            reason = "итоговый ответ к заданию"
        return reason

    def _may_carry_answer(self, pending: str) -> bool:
        """Незавершённая строка с числом может оказаться ответом — придержать.

        Поток режется где попало: «**164 м**» мог бы уйти ученику по частям
        раньше, чем строка закончится и её можно будет судить целиком.
        """
        if not (self._answers or self._stem_nums):
            return False
        return bool(re.search(r"\d", pending)) or bool(
            re.search(r"ответ", pending, re.IGNORECASE)
        )

    def _flush_pending(self) -> str:
        """Отдать всё придержанное и начать строку заново."""
        out = ""
        if self._held is not None:
            out += f"{self._held}\n"
            self._held = self._held_full = None
        out += self._tail
        self._tail = ""
        self._line = ""
        return out

    def _block_now(self, reason: str, *, cut: str) -> None:
        self.blocked = True
        self.hit = GuardHit(reason=reason, cut_chars=len(cut), sample=cut[:500])
        logger.warning(
            "ai_tutor: страж вырезал решение (%s), режим=%s, символов=%d; начало: %.200s",
            reason, self._mode, len(cut), cut.replace("\n", " "),
        )


# Незавершённая строка ещё не опознаётся как код: `a = int` станет кодом только
# со скобкой в конце. Поэтому хвост придерживается по более широкому признаку —
# «здесь может вырасти строка программы». Иначе код без ограждения проезжал бы
# мимо детектора всегда: поток приходит кусками по несколько символов, и целой
# строки в руках не оказывается никогда.
_CODE_SEED = re.compile(
    r"[=(]|^\s*(?:def|for|while|if|else|elif|return|import|from|#include|print|cout)\b"
)


def _may_become_code(pending: str) -> bool:
    """Может ли незавершённая строка оказаться строкой программы."""
    return bool(pending.strip()) and bool(_CODE_SEED.search(pending))


def _join(lines: list[str]) -> str:
    """Собрать выданные строки обратно, вернув каждой её перевод строки."""
    return "".join(f"{line}\n" for line in lines)


def _partial_fence_tail(buf: str) -> int:
    """Сколько символов хвоста могут оказаться началом ограждения."""
    for n in (2, 1):
        if buf.endswith("`" * n):
            return n
    return 0
