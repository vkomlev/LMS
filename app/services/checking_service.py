# app/services/checking_service.py

from __future__ import annotations

import ast
import logging
import re
import unicodedata
from decimal import Decimal, InvalidOperation
from collections import Counter
from typing import List, Optional, Set, Dict

from app.schemas.task_content import TaskContent, TaskType
from app.schemas.solution_rules import IoTestCase, SolutionRules, ShortAnswerRules
from app.schemas.checking import (
    StudentAnswer,
    CheckResult,
    CheckResultDetails,
    CheckFeedback,
)
from app.utils.exceptions import DomainError

logger = logging.getLogger(__name__)

_PUNCT_RE = re.compile(r"[^\w\s]", flags=re.UNICODE)
# Есть ли в куске текста буква (любого алфавита). Цифры и '_' буквами не считаются.
_LETTER_RE = re.compile(r"[^\W\d_]", flags=re.UNICODE)
# Знак ВНУТРИ числа: разделитель дробной части, даты, IP, версии — «2.5», «25/12/2024»,
# «192.168.1.0». Внутри чисто числового куска такой знак не разделяет части ответа,
# а склеивает их, поэтому он удаляется (поведение до tsk-694).
_BETWEEN_DIGITS_RE = re.compile(r"(?<=\d)[^\w\s](?=\d)")
# Дефис и апостроф внутри слова: «кто-то», «don't». Тоже не разделитель — удаляются,
# иначе «кто то» стало бы засчитываться за «кто-то».
_INWORD_RE = re.compile(r"(?<=[^\W\d_])['’\-](?=[^\W\d_])", flags=re.UNICODE)

# tsk-899: операторы сравнения/логики C-подобного кода (Arduino/C++), которые
# strip_punctuation стирает как пунктуацию, когда code_ast не смог разобрать
# ответ как Python и сравнение откатывается на текст. Без защиты `x > 90` и
# `x < 90` после нормализации становятся одинаковым «x 90» — код с ПОЛНОСТЬЮ
# ОБРАТНОЙ логикой засчитывается как верный. Порядок важен: двухсимвольные
# операторы проверяются раньше односимвольных, иначе `>=` рассыплется на `>` и `=`.
_CODE_OPERATOR_RE = re.compile(r"<=|>=|==|!=|&&|\|\||[<>]")
_CODE_OPERATOR_PLACEHOLDERS: Dict[str, str] = {
    "<=": " opCMPLE ",
    ">=": " opCMPGE ",
    "==": " opCMPEQ ",
    "!=": " opCMPNE ",
    "&&": " opAND ",
    "||": " opOR ",
    "<": " opCMPLT ",
    ">": " opCMPGT ",
}


class CheckingService:
    """
    Сервис статeless-проверки ответов.

    Задача сервиса — по JSON-описанию задачи (TaskContent),
    правилам проверки (SolutionRules) и ответу ученика (StudentAnswer)
    вернуть CheckResult без обращения к БД и FastAPI.
    """

    @staticmethod
    def build_solution_rules(
        raw: Optional[Dict],
        fallback_max_score: Optional[int],
    ) -> SolutionRules:
        """
        Строит SolutionRules из JSON-поля tasks.solution_rules.

        tsk-325 (F5): у 1116 импортированных заданий ЕГЭ/Python правило проверки
        не заведено — solution_rules хранит JSON null (→ Python None) или пусто.
        Прежний `SolutionRules.model_validate(raw or {})` бросал ошибку на
        обязательном max_score, из-за чего приём ответа падал 500 (аудит tsk-299).

        Пока правило не заведено — не автопроверяем: возвращаем минимальный
        валидный объект с max_score из самой задачи (tasks.max_score). Для SA_COM
        это значит short_answer=None → checking_service вернёт is_correct=None
        («сверять нечем»), а вызывающий эндпоинт уведёт ответ в ручную проверку,
        как для SA_COM без эталона (tsk-210). Ответ ученика при этом ПРИНИМАЕТСЯ,
        приём не падает. F1 заводит правила там, где ответ известен (790 заданий);
        этот фолбэк — сетка для оставшихся без ответа (Яндекс/Крылов) до их
        отдельных задач (tsk-100 / tsk-317).

        Args:
            raw: JSON-значение tasks.solution_rules (None при JSON null / SQL NULL).
            fallback_max_score: tasks.max_score — используется, когда правило пустое.

        Returns:
            Валидный SolutionRules (полноценный при непустом raw, деградированный
            в ручную проверку при пустом).
        """
        if not raw:
            max_score = fallback_max_score if (fallback_max_score or 0) > 0 else 1
            return SolutionRules(max_score=max_score)
        return SolutionRules.model_validate(raw)

    def check_task(
        self,
        task_content: TaskContent,
        solution_rules: SolutionRules,
        answer: StudentAnswer,
    ) -> CheckResult:
        """
        Проверяет один ответ ученика на одну задачу.

        Args:
            task_content: JSON-описание задания (как в tasks.task_content).
            solution_rules: JSON-правила проверки (tasks.solution_rules).
            answer: Ответ ученика.

        Returns:
            CheckResult с баллом, максимумом и деталями.

        Raises:
            DomainError: при некорректной структуре ответа
                         или несовпадении типов задачи и ответа.
        """
        if task_content.type != answer.type:
            raise DomainError(
                detail=(
                    f"Тип ответа ({answer.type}) не совпадает с типом задачи "
                    f"({task_content.type})."
                ),
                status_code=400,
                payload={"task_type": task_content.type, "answer_type": answer.type},
            )

        task_type: TaskType = task_content.type

        if task_type == "SC":
            return self._check_single_choice(task_content, solution_rules, answer)
        if task_type == "MC":
            return self._check_multiple_choice(task_content, solution_rules, answer)
        if task_type in ("SC_Qw", "MC_Qw"):
            return self._check_quiz(task_content, solution_rules, answer)
        if task_type in ("SA", "SA_COM"):
            # tsk-953: прогон тестами — раньше остальных ветвей, включая гейт
            # manual_review_required в `_check_short_answer`: тесты выносят
            # законченный вердикт (решение оператора 2026-09-15), а обязательность
            # ручной проверки у таких заданий снимается при заведении тестов.
            if solution_rules.io_tests is not None:
                return self._check_io_tests(solution_rules, answer)
            if solution_rules.turtle_sim is not None:
                return self._check_turtle_sim(solution_rules, answer)
            return self._check_short_answer(task_content, solution_rules, answer)
        if task_type == "TBL_COM":
            return self._check_table_answer(task_content, solution_rules, answer)
        if task_type == "TA":
            return self._check_text_answer(task_content, solution_rules, answer)

        # На случай будущих расширений типов:
        raise DomainError(
            detail=f"Неподдерживаемый тип задачи: {task_type}",
            status_code=400,
            payload={"task_type": task_type},
        )

    # ---------- Вспомогательные методы ----------

    @staticmethod
    def _ensure_selected_options(answer: StudentAnswer) -> List[str]:
        selected = answer.response.selected_option_ids or []
        if not selected:
            raise DomainError(
                detail="Для задач с выбором нужно передать selected_option_ids.",
                status_code=400,
            )
        return selected

    @staticmethod
    def _ensure_value(answer: StudentAnswer) -> str:
        value = answer.response.value
        if value is None or value == "":
            raise DomainError(
                detail="Для задач с коротким ответом нужно передать поле 'value'.",
                status_code=400,
            )
        return value

    @staticmethod
    def _ensure_text(answer: StudentAnswer) -> str:
        text = answer.response.text
        if text is None or text == "":
            raise DomainError(
                detail="Для задач с развёрнутым ответом нужно передать поле 'text'.",
                status_code=400,
            )
        return text

    # ---------- Проверка SC ----------

    def _check_single_choice(
        self,
        task_content: TaskContent,
        solution_rules: SolutionRules,
        answer: StudentAnswer,
    ) -> CheckResult:
        # Проверяем наличие ответа перед валидацией
        selected = answer.response.selected_option_ids or []
        missing_answer = len(selected) == 0
        
        # Для SC считаем, что должен быть ровно 1 выбранный вариант.
        if len(selected) != 1:
            if missing_answer:
                # Если ответ отсутствует, применяем штраф и возвращаем результат
                penalty = solution_rules.penalties.missing_answer if solution_rules.penalties else 0
                final_score = max(0, 0 - penalty)
                
                details = CheckResultDetails(
                    correct_options=list(solution_rules.correct_options or []) or None,
                    user_options=[],
                )
                
                feedback = self._generate_feedback_sc(
                    task_content=task_content,
                    is_correct=False,
                    user_set=set(),
                    correct_set=set(solution_rules.correct_options or []),
                )
                
                return CheckResult(
                    is_correct=False,
                    score=final_score,
                    max_score=solution_rules.max_score,
                    details=details,
                    feedback=feedback,
                )
            else:
                raise DomainError(
                    detail="Для задач типа SC должен быть выбран ровно один вариант.",
                    status_code=400,
                    payload={"selected_option_ids": selected},
                )

        correct_set: Set[str] = set(solution_rules.correct_options or [])
        user_set: Set[str] = set(selected)

        # Обработка различных режимов оценивания
        if solution_rules.scoring_mode == "custom":
            base_score, is_correct = self._apply_custom_scoring(
                solution_rules,
                user_set,
                correct_set,
                missing_answer,
            )
        else:
            # all_or_nothing (по умолчанию для SC)
            is_correct = user_set == correct_set and len(correct_set) == 1
            base_score = solution_rules.max_score if is_correct else 0
        
        # Применение штрафов
        penalty = 0
        if not is_correct and solution_rules.penalties:
            penalty += solution_rules.penalties.wrong_answer
        
        final_score = max(0, base_score - penalty)

        details = CheckResultDetails(
            correct_options=list(correct_set) or None,
            user_options=list(user_set),
        )

        # Генерация обратной связи
        feedback = self._generate_feedback_sc(
            task_content=task_content,
            is_correct=is_correct,
            user_set=user_set,
            correct_set=correct_set,
        )

        return CheckResult(
            is_correct=is_correct,
            score=final_score,
            max_score=solution_rules.max_score,
            details=details,
            feedback=feedback,
        )

    # ---------- Проверка MC ----------

    def _check_multiple_choice(
        self,
        task_content: TaskContent,
        solution_rules: SolutionRules,
        answer: StudentAnswer,
    ) -> CheckResult:
        # Проверяем наличие ответа
        selected = answer.response.selected_option_ids or []
        missing_answer = len(selected) == 0
        
        correct_set: Set[str] = set(solution_rules.correct_options or [])
        user_set: Set[str] = set(selected)

        # all_or_nothing: либо все и только правильные варианты → полный балл
        if solution_rules.scoring_mode == "all_or_nothing":
            is_correct = user_set == correct_set and bool(correct_set)
            base_score = solution_rules.max_score if is_correct else 0

        # partial: сначала пытаемся применить явные partial_rules,
        # если нет совпадения — даём простой пропорциональный балл.
        elif solution_rules.scoring_mode == "partial":
            base_score = self._apply_partial_rules(solution_rules, user_set)

            if base_score is None:
                # Пропорциональный вариант: только за пересечение с правильными.
                if not correct_set:
                    base_score = 0
                else:
                    num_correct = len(correct_set & user_set)
                    base_score = int(
                        solution_rules.max_score * num_correct / len(correct_set)
                    )
            # tsk-905: раньше здесь стояло `base_score == max_score`, а этот
            # порог достижим, просто отметив ВСЕ верные варианты — не важно,
            # отмечены ли вдобавок неверные. Из-за этого общий блок штрафов
            # ниже (сработал бы только при `not is_correct`) пропускал
            # extra_wrong_mc целиком: «отметить всё» гарантированно давало
            # полный балл. Добавлено требование точного совпадения множеств —
            # штраф за лишние варианты теперь действительно применяется
            # (см. пересчёт is_correct после штрафов ниже, консистентность
            # с final_score).
            is_correct = (
                base_score == solution_rules.max_score and user_set == correct_set
            )

        # custom: используем custom_scoring_config для расширенной логики
        else:  # "custom"
            base_score, is_correct = self._apply_custom_scoring(
                solution_rules,
                user_set,
                correct_set,
                missing_answer,
            )

        # Применение штрафов
        penalty = 0
        if solution_rules.penalties:
            if missing_answer:
                penalty += solution_rules.penalties.missing_answer
            elif not is_correct:
                penalty += solution_rules.penalties.wrong_answer
                
                # Штраф за лишние неверные варианты в MC
                wrong_selected = user_set - correct_set
                if wrong_selected:
                    penalty += solution_rules.penalties.extra_wrong_mc * len(wrong_selected)
        
        # Не даём уйти в отрицательные или сверх max_score
        final_score = max(0, min(base_score - penalty, solution_rules.max_score))

        # tsk-905: в partial-режиме is_correct должен отражать РЕЗУЛЬТАТ
        # после штрафов, а не промежуточный base_score — иначе на заданиях
        # без реального extra_wrong_mc (штраф 0) «отметить всё» давало бы
        # final_score == max_score, но is_correct=False (несовпадение
        # множеств выше), и ученик увидел бы полный балл при статусе
        # «неверно». all_or_nothing/custom не трогаем — там is_correct уже
        # согласован с final_score по построению (penalty=0, когда
        # is_correct=True, потому что wrong_selected пуст при точном
        # совпадении множеств).
        if solution_rules.scoring_mode == "partial":
            is_correct = final_score == solution_rules.max_score

        details = CheckResultDetails(
            correct_options=list(correct_set) or None,
            user_options=list(user_set),
        )

        # Генерация обратной связи
        feedback = self._generate_feedback_mc(
            task_content=task_content,
            is_correct=is_correct,
            user_set=user_set,
            correct_set=correct_set,
        )

        return CheckResult(
            is_correct=is_correct,
            score=final_score,
            max_score=solution_rules.max_score,
            details=details,
            feedback=feedback,
        )

    # ---------- Проверка SC_Qw / MC_Qw (квиз со шкалами) ----------

    def _check_quiz(
        self,
        task_content: TaskContent,
        solution_rules: SolutionRules,
        answer: StudentAnswer,
    ) -> CheckResult:
        """
        Подсчёт баллов по шкалам для квиз-вопросов (SC_Qw/MC_Qw, tsk-122).

        Без «правильно/неверно»: суммирует вклад выбранных вариантов по шкалам
        в ``scale_scores`` (сигнал маршрутизации, ADR-0003). ``is_correct`` = None.
        Для MC_Qw суммируются все выбранные варианты.

        ``score``: квиз — auto_check, отвеченный вопрос = выполненная задача.
        При непустом ответе ``score = max_score`` (ratio 1.0 → PASSED в Learning
        Engine: ``compute_task_state``/``compute_course_state`` гейтят прохождение
        по ``score/max_score``, а не по ``is_correct``; иначе ученик зациклится на
        вопросе-предпочтении, а курс не завершится). Пустой ответ → ``score = 0``.

        :raises DomainError: для SC_Qw выбрано больше одного варианта.
        """
        selected = answer.response.selected_option_ids or []

        # Для SC_Qw допустим максимум один выбранный вариант (0 = пропуск).
        if task_content.type == "SC_Qw" and len(selected) > 1:
            raise DomainError(
                detail="Для задач типа SC_Qw можно выбрать не более одного варианта.",
                status_code=400,
                payload={"selected_option_ids": selected},
            )

        # Объявленные шкалы инициализируем нулями, чтобы scale_scores был полным
        # (упрощает argmax/threshold при накоплении по курсу на Stage 2).
        declared_scales: List[str] = list(task_content.scales or [])
        scale_scores: Dict[str, int] = {scale: 0 for scale in declared_scales}

        user_set: Set[str] = set(selected)
        if task_content.options:
            for option in task_content.options:
                if option.id in user_set and option.scores:
                    for scale, points in option.scores.items():
                        scale_scores[scale] = scale_scores.get(scale, 0) + int(points)

        feedback = self._generate_feedback_quiz(task_content, user_set)

        # Отвеченный квиз = выполненная задача (см. docstring): score=max_score.
        answered = len(user_set) > 0
        score = solution_rules.max_score if answered else 0

        return CheckResult(
            is_correct=None,
            score=score,
            max_score=solution_rules.max_score,
            details=CheckResultDetails(user_options=list(user_set) or None),
            feedback=feedback,
            scale_scores=scale_scores,
        )

    def _generate_feedback_quiz(
        self,
        task_content: TaskContent,
        user_set: Set[str],
    ) -> Optional[CheckFeedback]:
        """Обратная связь по квизу: пояснения к выбранным вариантам, без оценки правильности."""
        if not task_content.options:
            return CheckFeedback(general="Ответ учтён.", by_option=None)

        by_option: Dict[str, str] = {}
        for option in task_content.options:
            if option.id in user_set and option.explanation:
                by_option[option.id] = option.explanation

        return CheckFeedback(
            general="Ответ учтён.",
            by_option=by_option or None,
        )

    @staticmethod
    def _apply_partial_rules(
        solution_rules: SolutionRules,
        user_set: Set[str],
    ) -> Optional[int]:
        """
        Пытается применить одно из явно заданных partial_rules.
        Возвращает score или None, если ни одно правило не подошло.
        """
        for rule in solution_rules.partial_rules or []:
            if set(rule.selected) == user_set:
                return rule.score
        return None

    def _apply_custom_scoring(
        self,
        solution_rules: SolutionRules,
        user_set: Set[str],
        correct_set: Set[str],
        missing_answer: bool,
    ) -> tuple[int, bool]:
        """
        Применяет кастомную логику оценивания на основе custom_scoring_config.
        
        Поддерживаемые форматы конфигурации:
        1. Правила на основе условий:
           {"rules": [{"condition": "all_correct", "score": 10}, ...]}
        2. Формула:
           {"formula": "score = correct_count * 2", "min_score": 0, "max_score": 20}
        3. Пропорциональное оценивание с коэффициентом:
           {"coefficient": 2.0, "min_score": 0}
        
        Если конфигурация не задана или не распознана, используется all_or_nothing.
        
        Returns:
            tuple[int, bool]: (base_score, is_correct)
        """
        config = solution_rules.custom_scoring_config
        
        # Если конфигурация не задана, используем all_or_nothing
        if not config:
            is_correct = user_set == correct_set and bool(correct_set)
            base_score = solution_rules.max_score if is_correct else 0
            return base_score, is_correct
        
        # Убеждаемся, что config - это словарь
        if not isinstance(config, dict):
            # Если config не словарь, используем all_or_nothing
            is_correct = user_set == correct_set and bool(correct_set)
            base_score = solution_rules.max_score if is_correct else 0
            return base_score, is_correct
        
        # Обработка отсутствующего ответа
        if missing_answer:
            return 0, False
        
        # Формат 1: Правила на основе условий
        if "rules" in config and isinstance(config.get("rules"), list):
            for rule in config["rules"]:
                condition = rule.get("condition")
                score = rule.get("score", 0)
                
                if condition == "all_correct":
                    if user_set == correct_set and bool(correct_set):
                        return min(score, solution_rules.max_score), score == solution_rules.max_score
                elif condition == "partial":
                    if user_set & correct_set:  # Есть хотя бы один правильный
                        return min(score, solution_rules.max_score), False
                elif condition == "no_wrong":
                    wrong_selected = user_set - correct_set
                    if not wrong_selected and user_set & correct_set:
                        return min(score, solution_rules.max_score), False
        
        # Формат 2: Формула (упрощенная версия)
        if "formula" in config:
            # Поддерживаем простые формулы вида "score = correct_count * multiplier"
            formula = config["formula"]
            correct_count = len(correct_set & user_set)
            
            if "correct_count" in formula:
                # Извлекаем множитель из формулы (упрощенно)
                try:
                    # Ищем паттерн "correct_count * N" или "N * correct_count"
                    import re
                    match = re.search(r'correct_count\s*\*\s*(\d+(?:\.\d+)?)', formula)
                    if match:
                        multiplier = float(match.group(1))
                        base_score = int(correct_count * multiplier)
                    else:
                        # По умолчанию: correct_count * (max_score / total_correct)
                        if correct_set:
                            base_score = int(solution_rules.max_score * correct_count / len(correct_set))
                        else:
                            base_score = 0
                except Exception:
                    base_score = 0
            else:
                base_score = 0
            
            min_score = config.get("min_score", 0)
            max_score = config.get("max_score", solution_rules.max_score)
            base_score = max(min_score, min(base_score, max_score))
            is_correct = base_score == solution_rules.max_score
            return base_score, is_correct
        
        # Формат 3: Пропорциональное оценивание с коэффициентом
        if "coefficient" in config:
            coefficient = float(config.get("coefficient", 1.0))
            correct_count = len(correct_set & user_set)
            if correct_set:
                base_score = int(solution_rules.max_score * correct_count / len(correct_set) * coefficient)
            else:
                base_score = 0
            
            min_score = config.get("min_score", 0)
            base_score = max(min_score, min(base_score, solution_rules.max_score))
            is_correct = base_score == solution_rules.max_score
            return base_score, is_correct
        
        # Если формат не распознан, используем all_or_nothing
        is_correct = user_set == correct_set and bool(correct_set)
        base_score = solution_rules.max_score if is_correct else 0
        return base_score, is_correct

    # ---------- Гибридный режим: авто-сверка без начисления балла ----------

    @staticmethod
    def _shape_partial_auto_check(
        *,
        matched: bool,
        max_score: int,
    ) -> CheckResult:
        """Приводит итог авто-сверки к гибридному вердикту (tsk-396).

        Единая точка для SA_COM и TBL_COM: разъехавшиеся формулировки и, тем
        хуже, разъехавшийся `score` дали бы «в одном типе задание держится до
        преподавателя, в другом зачитывается сразу» — ровно тот класс расхождения
        между близнецами-типами, который уже ловили в tsk-247 и tsk-372.

        Инварианты:
          - `score=0` ВСЕГДА. Балл — единственное, по чему движок считает PASS
            (`score/max_score >= 0.5`), поэтому авто-часть его не касается:
            иначе задание и курс зачлись бы до проверки человеком.
          - числа сошлись → `is_correct=None`: вердикта ещё нет, работа ждёт
            преподавателя в обязательной очереди;
          - не сошлись → `is_correct=False`: это законченный авто-вердикт,
            ученик пересдаёт сам, преподавателя не тревожим (решение оператора).
          - `details` не заполняется: `matched_short_answer` вернул бы ученику
            эталон, а `CheckResult` эхо-возвращается ему на сдаче (tsk-302,
            видимость полей — отдельный слой, tsk-460).

        :param matched: Совпала ли формализуемая часть ответа с эталоном.
        :param max_score: Полный балл задания (для контракта CheckResult).
        :returns: Вердикт гибридного режима.
        """
        if matched:
            general = (
                "Числовая часть сошлась с эталоном. Задание отправлено "
                "преподавателю — он проверит построение диаграммы и выставит балл."
            )
        else:
            general = (
                "Числовая часть не сошлась с эталоном. Проверьте расчёты в таблице "
                "и отправьте ответ ещё раз — преподавателю работа пока не уходит."
            )
        return CheckResult(
            is_correct=None if matched else False,
            score=0,
            max_score=max_score,
            details=None,
            feedback=CheckFeedback(general=general),
        )

    # ---------- Проверка SA / SA_COM ----------

    def _check_short_answer(
        self,
        task_content: TaskContent,
        solution_rules: SolutionRules,
        answer: StudentAnswer,
    ) -> CheckResult:
        """
        Проверка короткого ответа (SA/SA_COM).

        В расчёте баллов участвует только response.value.
        Поле response.comment не используется для scoring и только сохраняется в answer_json.
        """
        # Проверяем наличие ответа (comment не влияет на проверку)
        value_raw = answer.response.value or ""
        missing_answer = not value_raw or value_raw.strip() == ""

        # tsk-230: manual_review_required — единый флаг обязательной ручной проверки.
        # Если задание помечено (по умолчанию False для SA/SA_COM) — НЕ выставляем
        # авто-вердикт: ответ уходит в очередь преподавателя (is_correct=None), как TA.
        # score=0 намеренно — иначе оптимистичный авто-пасс (score/max_score ratio,
        # Y-6) зачёл бы студента до ручной оценки. Балл проставит преподаватель.
        #
        # tsk-396: исключение — гибридный режим. Там часть ответа формализуема
        # (числа ОГЭ-14), и авто-сверку надо ВЫПОЛНИТЬ и показать ученику сразу,
        # не выдавая балл. Ветка ниже, а не здесь, потому что ей нужны правила
        # `short_answer` — из-за этого короткого замыкания их и не читали.
        if solution_rules.manual_review_required and not solution_rules.partial_auto_check:
            return CheckResult(
                is_correct=None,
                score=0,
                max_score=solution_rules.max_score,
                details=None,
                feedback=None,
            )

        rules: Optional[ShortAnswerRules] = solution_rules.short_answer

        # tsk-636: «эталона нет» — это НЕ только `short_answer is None`. Блок правил
        # может существовать и быть пустым (ни одного accepted_answers, regex не задан
        # или выключен) — так выглядит импортированное задание, которому ответ ещё не
        # завели. Прежнее условие `if not rules` эту форму не ловило: пустая модель
        # правил — обычный объект, то есть истинный, и ответ проваливался в сравнение
        # с пустым списком, получая авто-НЕЗАЧЁТ вместо ухода к преподавателю. Ученик
        # при этом отвечал верно и никакого способа это узнать не имел.
        #
        # Тем же предикатом ту же ситуацию уже разбирает `_check_table_answer` (TBL_COM)
        # и UX-сигнал клиенту (`TaskStateResponse.has_reference_answer`, tsk-547) — общее
        # условие вызывается функцией, а не переписывается на месте, иначе близнецы-типы
        # разъезжаются (tsk-247, tsk-372).
        #
        # Направление правки безопасно: балл здесь и раньше был 0, а `is_correct` меняется
        # False → None. Ложного зачёта это дать не может — PASS-гейт движка считает по
        # `score/max_score`, а не по `is_correct` (см. `_shape_partial_auto_check`).
        if rules is None or not solution_rules.has_reference_answer():
            # Нечем проверять — считаем, что нужна ручная проверка.
            penalty = solution_rules.penalties.missing_answer if missing_answer else 0
            final_score = max(0, 0 - penalty)

            return CheckResult(
                is_correct=None,
                score=final_score,
                max_score=solution_rules.max_score,
                details=None,
                feedback=None,
            )

        if missing_answer:
            # tsk-396: в гибридном режиме пустой ответ — это «числа не введены»,
            # то есть несошедшаяся формализуемая часть. К преподавателю не идёт.
            if solution_rules.partial_auto_check:
                return self._shape_partial_auto_check(
                    matched=False, max_score=solution_rules.max_score
                )

            # Если ответ отсутствует, применяем штраф и возвращаем результат
            penalty = solution_rules.penalties.missing_answer
            final_score = max(0, 0 - penalty)

            details = CheckResultDetails(
                correct_options=None,
                user_options=None,
                matched_short_answer=None,
            )
            
            feedback = self._generate_feedback_sa(
                is_correct=False,
                base_score=0,
                max_score=solution_rules.max_score,
            )
            
            return CheckResult(
                is_correct=False,
                score=final_score,
                max_score=solution_rules.max_score,
                details=details,
                feedback=feedback,
            )

        value_norm = self._normalize_text(value_raw, rules.normalization)

        matched_value: Optional[str] = None
        base_score = 0

        # Если включён regex — пробуем сперва его
        if rules.use_regex and rules.regex:
            import re

            try:
                pattern = re.compile(rules.regex)
                if pattern.fullmatch(value_norm):
                    base_score = solution_rules.max_score
                    matched_value = value_raw
            except re.error:
                # Невалидное регулярное выражение — игнорируем regex,
                # оставляем только accepted_answers.
                pass

        # Если regex не дал полного балла — проверяем accepted_answers
        if base_score < solution_rules.max_score:
            for accepted in rules.accepted_answers:
                if self._matches_short_answer(
                    value_raw,
                    accepted.value,
                    rules.normalization,
                ):
                    # Берём максимальный из найденных вариантов (на случай нескольких правил)
                    if accepted.score > base_score:
                        base_score = accepted.score
                        matched_value = accepted.value

        is_correct = base_score == solution_rules.max_score if base_score > 0 else False

        # tsk-396: гибридный режим — сверка выполнена, балл не начисляем.
        if solution_rules.partial_auto_check:
            return self._shape_partial_auto_check(
                matched=is_correct, max_score=solution_rules.max_score
            )

        # Применение штрафов
        penalty = 0
        if solution_rules.penalties:
            if not is_correct and base_score == 0:
                penalty += solution_rules.penalties.wrong_answer
        
        final_score = max(0, base_score - penalty)

        details = CheckResultDetails(
            correct_options=None,
            user_options=None,
            matched_short_answer=matched_value,
        )

        # Генерация обратной связи
        feedback = self._generate_feedback_sa(
            is_correct=is_correct,
            base_score=base_score,
            max_score=solution_rules.max_score,
            value_raw=value_raw,
            expected=[a.value for a in rules.accepted_answers] if rules else None,
        )

        return CheckResult(
            is_correct=is_correct,
            score=final_score,
            max_score=solution_rules.max_score,
            details=details,
            feedback=feedback,
        )

    # ---------- Проверка turtle_sim (tsk-412) ----------

    def _check_turtle_sim(
        self,
        solution_rules: SolutionRules,
        answer: StudentAnswer,
    ) -> CheckResult:
        """
        Проверка «нарисуй фигуру черепахой» (tsk-412, курс 165).

        В отличие от `_check_short_answer` (сравнение ТЕКСТА ответа/кода),
        здесь код ученика (response.value) исполняется в песочнице
        (`app.services.turtle_sandbox`), а сравнивается получившаяся трасса
        (координаты, цвета, финальное состояние) с эталонной трассой,
        вычисленной офлайн при авторинге задания. response.comment не
        используется (как и у обычного SA) — доказательством служит сам факт
        совпадения рисунка.
        """
        from app.services.turtle_sandbox.comparator import compare_traces
        from app.services.turtle_sandbox.executor import run_student_code

        rules = solution_rules.turtle_sim
        if rules is None:
            raise DomainError(
                detail="turtle_sim не задан, хотя проверка была выбрана как turtle_sim.",
                status_code=500,
            )

        value_raw = answer.response.value or ""
        if not value_raw.strip():
            return CheckResult(
                is_correct=False,
                score=0,
                max_score=solution_rules.max_score,
                details=None,
                feedback=CheckFeedback(general="Ответ пуст. Введите программу на Python."),
            )

        result = run_student_code(
            value_raw,
            random_seed=rules.random_seed,
            synthetic_clicks=rules.synthetic_clicks,
            max_steps=rules.max_steps,
            timeout_sec=rules.timeout_sec,
        )

        if not result.ok:
            logger.info(
                "turtle_sim: код ученика не выполнен (error=%s): %s",
                result.error, result.message,
            )
            feedback_by_error = {
                "syntax_error": "В программе синтаксическая ошибка. Проверьте код.",
                "forbidden_construct": (
                    "В программе есть запрещённые конструкции (импорт непредусмотренных "
                    "модулей, обращение к служебным атрибутам)."
                ),
                "timeout": "Программа выполнялась слишком долго — проверьте условие выхода из цикла.",
                "step_limit_exceeded": "Черепаха рисует слишком долго — проверьте условие выхода из цикла.",
                "runtime_error": "Программа завершилась с ошибкой при выполнении.",
                "turtle_usage_error": "Некорректное использование команд черепахи.",
                "sandbox_busy": "Песочница перегружена — попробуйте отправить ответ ещё раз через несколько секунд.",
            }
            general = feedback_by_error.get(result.error or "", "Не удалось выполнить программу.")
            return CheckResult(
                is_correct=False,
                score=0,
                max_score=solution_rules.max_score,
                details=None,
                feedback=CheckFeedback(general=general),
            )

        matches, reason = compare_traces(
            rules.expected_trace.model_dump(mode="python"),
            result.trace or {},
            tolerance_px=rules.tolerance_px,
        )
        if reason:
            logger.info("turtle_sim: расхождение трассы: %s", reason)

        return CheckResult(
            is_correct=matches,
            score=solution_rules.max_score if matches else 0,
            max_score=solution_rules.max_score,
            details=None,
            feedback=CheckFeedback(
                general=(
                    "Отлично! Рисунок совпадает с эталоном." if matches
                    else "Рисунок не совпадает с ожидаемым результатом. "
                         "Проверьте координаты, углы поворота и порядок команд."
                )
            ),
        )

    # ---------- Проверка io_tests (tsk-953) ----------

    #: Сообщения ученику по категории ошибки песочницы. Без вывода самой
    #: программы (решение оператора 2026-09-15): ученик может запустить её у
    #: себя, а песочница не должна быть каналом вывода чего-либо с сервера.
    _IO_ERROR_FEEDBACK: Dict[str, str] = {
        "syntax_error": "В программе синтаксическая ошибка. Проверьте код.",
        "forbidden_construct": (
            "В программе есть конструкции, которые здесь не поддерживаются "
            "(импорт непредусмотренных модулей, try/with, обращение к служебным атрибутам)."
        ),
        "timeout": "Программа выполнялась слишком долго — проверьте условие выхода из цикла.",
        "input_exhausted": (
            "Программа запросила ввод, когда данные уже закончились. Проверьте, сколько "
            "чисел читает программа: столько ли, сколько сказано в условии."
        ),
        "output_limit_exceeded": "Программа печатает слишком много — похоже на бесконечный цикл.",
        "runtime_error": "Программа завершилась с ошибкой при выполнении.",
        "sandbox_busy": "Песочница перегружена — попробуйте отправить ответ ещё раз через несколько секунд.",
    }

    def _check_io_tests(
        self,
        solution_rules: SolutionRules,
        answer: StudentAnswer,
    ) -> CheckResult:
        """
        Проверка «напишите программу» прогоном на тестах ввода/вывода (tsk-953).

        Программа ученика берётся из `response.value`, но если там нет кода —
        сервис сам достаёт его из `response.comment` (tsk-1611). Штатно
        вызывающий эндпоинт (`attempts.py`) заранее кладёт в `value` код с того
        места, где его на самом деле написал ученик (value → comment →
        вложение, см. `pick_program_for_io_tests`), — но не все вызовы
        `check_task` проходят через него (экзамен, гостевые потоки,
        пересчёт разбора в истории), и там сырой ответ с кодом в `comment`
        превращался в незачёт (код на проде: работы 44389/44509/44522/44594,
        задание 5640). Вложения здесь не читаются — у сервиса нет хранилища;
        файл остаётся на вызывающем эндпоинте. Каждый тест — отдельный процесс
        песочницы; идём по порядку и останавливаемся на первом непройденном:
        ученику сообщается номер теста, ввод и ожидаемый вывод. Балл — всё или
        ничего: программа либо решает задачу на всех тестах, либо нет (как на
        ОГЭ).
        """
        from app.services.code_review_service import pick_program_for_io_tests
        from app.services.turtle_sandbox.comparator import compare_stdout
        from app.services.turtle_sandbox.executor import run_student_program_stdio

        rules = solution_rules.io_tests
        if rules is None:
            raise DomainError(
                detail="io_tests не задан, хотя проверка была выбрана как io_tests.",
                status_code=500,
            )

        # tsk-1611: value может содержать вывод программы («1.0») или одну
        # строку кода, а сама программа — лежать в comment. Повторный выбор
        # безвреден: если value уже код, резолвер вернёт его же.
        code = pick_program_for_io_tests(
            answer.response.value,
            answer.response.comment,
            None,
            attempt_id=None,
            task_id=None,
        ) or ""
        if not code.strip():
            return CheckResult(
                is_correct=False,
                score=0,
                max_score=solution_rules.max_score,
                details=None,
                feedback=CheckFeedback(general="Программа не найдена. Вставьте код на Python."),
            )

        total = len(rules.tests)
        for index, test in enumerate(rules.tests, start=1):
            result = run_student_program_stdio(
                code,
                stdin=test.stdin,
                timeout_sec=rules.timeout_sec,
                max_output_chars=rules.max_output_chars,
            )
            if not result.ok:
                logger.info(
                    "io_tests: тест %s/%s не выполнен (error=%s): %s",
                    index, total, result.error, result.message,
                )
                # Сбой самой песочницы (не программы ученика) — не незачёт, а
                # «сверить не удалось»: ответ принимается, вердикта нет, работа
                # уходит преподавателю, как SA_COM без эталона. Иначе авария на
                # сервере превратилась бы в «неверно» и сожгла попытку.
                if result.error in ("sandbox_error", "sandbox_killed", "bad_output", "unknown"):
                    logger.warning("io_tests: сбой песочницы, вердикт не вынесен: %s", result.message)
                    return CheckResult(
                        is_correct=None,
                        score=0,
                        max_score=solution_rules.max_score,
                        details=None,
                        feedback=CheckFeedback(
                            general="Не удалось проверить программу автоматически — "
                                    "ответ принят и передан преподавателю."
                        ),
                    )
                general = self._IO_ERROR_FEEDBACK.get(
                    result.error or "", "Не удалось выполнить программу."
                )
                if result.error != "sandbox_busy":
                    general = f"{general} {self._io_test_hint(index, total, test)}"
                return CheckResult(
                    is_correct=False,
                    score=0,
                    max_score=solution_rules.max_score,
                    details=None,
                    feedback=CheckFeedback(general=general),
                )

            matches, reason = compare_stdout(
                test.expected_stdout,
                result.stdout or "",
                mode=rules.compare,
                float_tolerance=rules.float_tolerance,
            )
            if not matches:
                logger.info("io_tests: тест %s/%s не пройден: %s", index, total, reason)
                return CheckResult(
                    is_correct=False,
                    score=0,
                    max_score=solution_rules.max_score,
                    details=None,
                    feedback=CheckFeedback(
                        general=f"Вывод программы не совпал с ожидаемым. "
                                f"{self._io_test_hint(index, total, test)}"
                    ),
                )

        return CheckResult(
            is_correct=True,
            score=solution_rules.max_score,
            max_score=solution_rules.max_score,
            details=None,
            feedback=CheckFeedback(
                general=f"Отлично! Программа прошла все тесты ({total} из {total})."
            ),
        )

    @staticmethod
    def _io_test_hint(index: int, total: int, test: IoTestCase) -> str:
        """«Тест N из M не пройден. Ввод: … Ожидаемый вывод: …» — для ученика.

        Ввод и ожидаемый вывод показываются значениями через пробел (в условии
        каждое число — с новой строки), длинный ввод обрезается.
        """
        def _flat(text: str, limit: int = 200) -> str:
            flat = " ".join(text.split())
            return flat if len(flat) <= limit else flat[:limit] + "…"

        stdin_view = _flat(test.stdin) or "(пусто)"
        return (
            f"Тест {index} из {total} не пройден. "
            f"Ввод (по одному значению в строке): {stdin_view}. "
            f"Ожидаемый вывод: {_flat(test.expected_stdout)}."
        )

    # ---------- Проверка TBL_COM (табличный ответ) ----------

    def _check_table_answer(
        self,
        task_content: TaskContent,
        solution_rules: SolutionRules,
        answer: StudentAnswer,
    ) -> CheckResult:
        """
        Проверка табличного ответа (TBL_COM, tsk-366).

        Ответ ученика и эталон разбираются на ЯЧЕЙКИ по пробельным символам, и
        сравниваются ячейка с ячейкой. Благодаря этому «10 2786», «10  2786» и
        «10\\n2786» — один и тот же ответ: ученику больше не нужно угадывать
        разделитель, ради чего тип и заведён.

        Правила берутся из того же блока `short_answer`, что у SA/SA_COM: эталон
        в `accepted_answers`, шаги нормализации применяются к каждой ячейке
        отдельно. Поэтому перевод существующего задания из SA_COM в TBL_COM —
        смена типа без правки правил, и проверка от этого может только
        расшириться, но не сузиться (см. тест-инвариант в
        tests/test_checking_table_tbl_com_tsk366.py).

        Настройки: `solution_rules.table.row_order_matters` (по умолчанию True —
        порядок рядов важен) и общий `solution_rules.scoring_mode`
        (`all_or_nothing` по умолчанию — как на ЕГЭ; `partial` даёт балл
        пропорционально числу верных рядов).
        """
        value_raw = answer.response.value or ""
        missing_answer = not value_raw.strip()

        # Паритет с SA_COM (tsk-230): обязательная ручная проверка — без авто-вердикта.
        # tsk-396: тот же паритет и по гибридному режиму — сверка выполняется ниже.
        if solution_rules.manual_review_required and not solution_rules.partial_auto_check:
            return CheckResult(
                is_correct=None,
                score=0,
                max_score=solution_rules.max_score,
                details=None,
                feedback=None,
            )

        rules: Optional[ShortAnswerRules] = solution_rules.short_answer

        if not solution_rules.has_reference_answer():
            # Эталона нет — сверять нечем, ведём себя как SA_COM без правил.
            # Предикат вынесен в SolutionRules (tsk-547): тем же вопросом
            # «эталон есть?» отвечает UX-сигнал клиенту, и разъехаться они
            # не должны.
            penalty = solution_rules.penalties.missing_answer if missing_answer else 0
            return CheckResult(
                is_correct=None,
                score=max(0, 0 - penalty),
                max_score=solution_rules.max_score,
                details=None,
                feedback=None,
            )

        if missing_answer:
            # tsk-396: пустая таблица — несошедшаяся формализуемая часть (см. SA_COM).
            if solution_rules.partial_auto_check:
                return self._shape_partial_auto_check(
                    matched=False, max_score=solution_rules.max_score
                )
            final_score = max(0, 0 - solution_rules.penalties.missing_answer)
            return CheckResult(
                is_correct=False,
                score=final_score,
                max_score=solution_rules.max_score,
                details=CheckResultDetails(matched_short_answer=None),
                feedback=self._generate_feedback_table(
                    is_correct=False,
                    base_score=0,
                    max_score=solution_rules.max_score,
                    cells_given=0,
                    columns=self._table_columns(task_content),
                ),
            )

        columns = self._table_columns(task_content)
        order_matters = (
            solution_rules.table.row_order_matters if solution_rules.table else True
        )
        cells = self._table_cells(value_raw, rules.normalization, columns)

        base_score = 0
        matched_value: Optional[str] = None
        # tsk-822: лучшая пара (совпало рядов, всего рядов) — для обратной связи.
        # Считается по тем же разборам, что и балл, и по тому эталону, к которому
        # ответ ближе всего: эталонов может быть несколько и они разной длины.
        best_rows: tuple[int, int] = (0, 0)

        # Регулярное выражение — паритет с SA: применяется к ответу, сведённому
        # к канонической однострочной записи (ячейки через один пробел).
        if rules.use_regex and rules.regex:
            try:
                if re.compile(rules.regex).fullmatch(" ".join(cells)):
                    base_score = solution_rules.max_score
                    matched_value = value_raw
            except re.error:
                pass

        if base_score < solution_rules.max_score:
            for accepted in rules.accepted_answers:
                expected = self._table_cells(accepted.value, rules.normalization, columns)
                score = self._score_table(
                    cells=cells,
                    expected=expected,
                    full_score=accepted.score,
                    columns=columns,
                    order_matters=order_matters,
                    partial=solution_rules.scoring_mode == "partial",
                )
                best_rows = self._better_rows(
                    best_rows,
                    self._count_matching_rows(
                        cells=cells,
                        expected=expected,
                        columns=columns,
                        order_matters=order_matters,
                    ),
                )
                # tsk-752: разбивка строк не решает судьбу зачёта там, где она
                # ничего не разделяет. Ответ на объединённое задание 19-21 ученик
                # пишет по строке НА ВОПРОС («244 / 247 248 / 252»), а эталон
                # хранится по строке НА ЗНАЧЕНИЕ — значения и порядок те же, но
                # построчный разбор их не сводил, и верный ответ шёл в незачёт.
                # Тот же ответ ОДНОЙ строкой при этом засчитывался, потому что
                # резался по пробелам — расхождение лечим здесь.
                # Путь дополнительный (как code_ast): включается, только если
                # обычный разбор не дал полного балла, и только для эталона из
                # атомарных ячеек — фразовые задания tsk-383 не затрагивает.
                # columns > 1 сюда не попадает намеренно: там обе стороны и так
                # режутся по любым пробелам, и разбивка строк уже несущественна.
                if (
                    score < accepted.score
                    and columns == 1
                    and not self._line_split_is_significant(expected)
                ):
                    flat = self._flat_cells(value_raw, rules.normalization)
                    score = max(
                        score,
                        self._score_table(
                            cells=flat,
                            expected=expected,
                            full_score=accepted.score,
                            columns=columns,
                            order_matters=order_matters,
                            partial=solution_rules.scoring_mode == "partial",
                        ),
                    )
                    # tsk-822: ответ, разобранный этим путём, для обратной связи
                    # тоже учитываем — иначе «совпало 0 из 4» встретило бы ученика,
                    # который написал всё верно одной строкой и получил незачёт
                    # по другой причине.
                    best_rows = self._better_rows(
                        best_rows,
                        self._count_matching_rows(
                            cells=flat,
                            expected=expected,
                            columns=columns,
                            order_matters=order_matters,
                        ),
                    )
                # tsk-383: TBL_COM не строже SA_COM на том же правиле — тот же
                # инвариант, что зафиксирован в tsk-366
                # (test_инвариант_tbl_com_засчитывает_всё_что_засчитывал_sa_com).
                # Ответ, набранный ОДНОЙ строкой (старая привычка ученика,
                # копипаст, отправка через TG-бота без сетки полей), не разберётся
                # на правильные ряды/фразы построчным разбором — сверяем его ещё
                # и как SA_COM: весь ответ целиком против всего эталона целиком, с
                # той же нормализацией (она схлопывает переводы строк в пробелы).
                if score < accepted.score and self._matches_short_answer(
                    value_raw, accepted.value, rules.normalization
                ):
                    score = accepted.score
                if score > base_score:
                    base_score = score
                    matched_value = accepted.value

        is_correct = base_score == solution_rules.max_score if base_score > 0 else False

        # tsk-396: гибридный режим — сверка выполнена, балл не начисляем.
        if solution_rules.partial_auto_check:
            return self._shape_partial_auto_check(
                matched=is_correct, max_score=solution_rules.max_score
            )

        penalty = 0
        if solution_rules.penalties and base_score == 0:
            penalty += solution_rules.penalties.wrong_answer
        final_score = max(0, base_score - penalty)

        return CheckResult(
            is_correct=is_correct,
            score=final_score,
            max_score=solution_rules.max_score,
            details=CheckResultDetails(matched_short_answer=matched_value),
            feedback=self._generate_feedback_table(
                is_correct=is_correct,
                base_score=base_score,
                max_score=solution_rules.max_score,
                cells_given=len(cells),
                columns=columns,
                rows_matched=best_rows[0],
                rows_total=best_rows[1],
            ),
        )

    @staticmethod
    def _table_columns(task_content: TaskContent) -> int:
        """Число столбцов в ряду: из раскладки задания, по умолчанию 2."""
        if task_content.table and task_content.table.columns > 0:
            return task_content.table.columns
        return 2

    @classmethod
    def _table_cells(cls, value: str, steps: List[str], columns: int = 2) -> List[str]:
        """
        Разбирает табличный ответ на нормализованные ячейки.

        Разделитель по умолчанию — ЛЮБАЯ последовательность пробельных
        символов, поэтому пробел, несколько пробелов, табуляция и перевод
        строки равнозначны. Шаги нормализации применяются к каждой ячейке
        отдельно.

        Пустые после нормализации ячейки отбрасываются. Это не косметика: при
        `strip_punctuation` одиноко стоящая запятая («1 , 2») превращается в
        пустую ячейку и сдвинула бы всю таблицу — ответ, который SA_COM засчитал
        бы, стал бы неверным. Отбрасывание держит обещание «проверка TBL_COM не
        строже проверки SA_COM на тех же правилах».

        tsk-383: при `columns=1` и МНОГОСТРОЧНОМ ответе строка не режется по
        пробелу — каждая непустая строка становится ОДНОЙ ячейкой целиком, с
        сохранением внутренних пробелов. Это нужно мини-тестам Python вида
        «Запустите программу 3 раза... вывод каждого запуска с новой строки»:
        один запуск может выводить фразу («Первое число больше»), и порезка по
        пробелу вместо переноса строки раздробила бы её на отдельные слова.
        Однострочный ответ (в т.ч. уже мигрированные tsk-366 задания, где
        значения разделены только пробелом) режется по-старому — иначе
        перестанут засчитываться существующие ответы.
        """
        if columns == 1:
            lines = [ln.strip() for ln in re.split(r"\r?\n", value)]
            lines = [ln for ln in lines if ln]
            if len(lines) > 1:
                cells = [cls._normalize_text(ln, steps) for ln in lines]
                return [cell for cell in cells if cell != ""]

        return cls._flat_cells(value, steps)

    @classmethod
    def _flat_cells(cls, value: str, steps: List[str]) -> List[str]:
        """
        Разбирает ответ БЕЗ учёта разбивки строк: разделитель — любой пробельный
        символ, поэтому пробел, табуляция и перевод строки равнозначны.

        Пустые после нормализации ячейки отбрасываются — как и в `_table_cells`.
        """
        cells = [cls._normalize_text(cell, steps) for cell in value.split()]
        return [cell for cell in cells if cell != ""]

    @staticmethod
    def _line_split_is_significant(expected: List[str]) -> bool:
        """
        Решает, несёт ли смысл ГРАНИЦА СТРОКИ в ответе на это задание.

        Смысл она несёт там, где ячейка эталона — фраза с пробелами внутри
        («Первое число больше»): только перевод строки отделяет один вывод
        программы от другого, и склеить их в общий поток токенов нельзя
        (инвариант tsk-383).

        Если же КАЖДАЯ ячейка эталона атомарна (число, слово, True/False), то
        границе строки нечего разделять: набор и порядок значений от неё не
        зависят. Ученик, записавший ответ по строке на вопрос вместо строки на
        значение, отвечает то же самое.

        Args:
            expected: Ячейки эталона после нормализации.

        Returns:
            True, если разбивку строк надо считать значимой (фразовое задание).
        """
        return any(" " in cell for cell in expected)

    @staticmethod
    def _score_table(
        cells: List[str],
        expected: List[str],
        full_score: int,
        columns: int,
        order_matters: bool,
        partial: bool,
    ) -> int:
        """
        Считает балл за таблицу относительно одного эталона.

        Args:
            cells: Ячейки ответа ученика (нормализованные).
            expected: Ячейки эталона (нормализованные).
            full_score: Балл за полное совпадение с этим эталоном.
            columns: Число столбцов в ряду (нужно, когда порядок рядов не важен
                или считается частичный балл).
            order_matters: Важен ли порядок рядов.
            partial: Режим частичного балла (`scoring_mode='partial'`).

        Returns:
            Начисленный балл (0..full_score).
        """
        if not expected:
            return 0

        if order_matters:
            exact = cells == expected
        else:
            exact = Counter(CheckingService._table_rows(cells, columns)) == Counter(
                CheckingService._table_rows(expected, columns)
            )

        if exact:
            return full_score
        if not partial:
            return 0

        # Частичный балл: доля совпавших рядов эталона.
        hit, total = CheckingService._count_matching_rows(
            cells=cells, expected=expected, columns=columns, order_matters=order_matters
        )
        return int(full_score * hit / total) if total else 0

    @staticmethod
    def _better_rows(
        current: tuple[int, int],
        candidate: tuple[int, int],
    ) -> tuple[int, int]:
        """
        Выбрать пару (совпало, всего), которая ближе к полному ответу.

        Эталонов у задания может быть несколько, и они бывают разной длины,
        поэтому сравниваем ДОЛЮ совпавших рядов, а не их число: «2 из 3» ближе,
        чем «2 из 6». При равной доле берём пару с бо́льшим числом совпадений.

        Начальное `(0, 0)` — «эталон ещё не смотрели», а не «ноль совпадений из
        нуля»: без этой оговорки ответ, не совпавший НИ ОДНИМ рядом, терял и
        число рядов эталона, и ученик не получал даже «ни одно значение не
        совпало» — то есть ровно тот случай, ради которого правка и делалась.
        """
        if not current[1]:
            return candidate

        def key(pair: tuple[int, int]) -> tuple[float, int]:
            hit, total = pair
            return (hit / total if total else 0.0, hit)

        return candidate if key(candidate) > key(current) else current

    @staticmethod
    def _table_rows(flat: List[str], columns: int) -> List[tuple[str, ...]]:
        """Плоский список ячеек -> ряды по `columns` ячеек."""
        step = max(1, columns)
        return [tuple(flat[i:i + step]) for i in range(0, len(flat), step)]

    @staticmethod
    def _count_matching_rows(
        cells: List[str],
        expected: List[str],
        columns: int,
        order_matters: bool,
    ) -> tuple[int, int]:
        """
        Сколько рядов эталона совпало с ответом.

        Тот же счёт, что стоит за частичным баллом (`_score_table`), — вынесен
        отдельно, потому что нужен ещё и обратной связи при `all_or_nothing`
        (tsk-822): балл там не начисляется, а число совпавших рядов ученику
        сообщается. Один источник счёта на оба применения, чтобы «совпало 3 из 4»
        не разошлось с баллом, если режим оценивания когда-нибудь сменят.

        Returns:
            Пара (совпало рядов, всего рядов в эталоне).
        """
        expected_rows = CheckingService._table_rows(expected, columns)
        if not expected_rows:
            return 0, 0
        student_rows = CheckingService._table_rows(cells, columns)
        if order_matters:
            hit = sum(
                1
                for i, row in enumerate(expected_rows)
                if i < len(student_rows) and student_rows[i] == row
            )
        else:
            hit = sum((Counter(student_rows) & Counter(expected_rows)).values())
        return hit, len(expected_rows)

    def _generate_feedback_table(
        self,
        is_correct: bool,
        base_score: int,
        max_score: int,
        cells_given: int,
        columns: int,
        rows_matched: Optional[int] = None,
        rows_total: Optional[int] = None,
    ) -> Optional[CheckFeedback]:
        """
        Обратная связь по табличному ответу.

        При неверном ответе дополнительно сообщаем, сколько значений система
        разобрала. Ученику это нужно, чтобы отличить ошибку в вычислениях от
        ошибки ввода — раньше он не видел ни того, ни другого.

        tsk-822: при `all_or_nothing` (а это все 306 активных TBL_COM) несколько
        ответов оцениваются как один, и ученик не знал, ошибся он в одном месте
        или во всех. Улика — tsk-800: ученик с третьей попытки начал перебирать
        ряд, который с самого начала был верным, потому что вердикт «неверно»
        накрывал всю таблицу целиком. Поэтому сообщаем **число** совпавших рядов
        (`rows_matched` из `rows_total`), но НЕ какие именно: номер неверной
        строки при трёх попытках позволял бы добить ответ перебором, не решая
        задачу. Оценивание при этом не трогается — зачёт по-прежнему только за
        полный ответ (решение оператора 08.09).

        Частичный балл вместо этого не годится по арифметике: при `max_score = 1`
        (а он такой у всех 306 активных TBL_COM) `partial` даёт `int(1 * 3/4) = 0`,
        а если поднять `max_score` до числа рядов — включается
        `PASSED при score/max_score >= 0.5` (`learning_engine_service`), то есть
        зачёт по заданию ЕГЭ за половину верных строк.

        Куда это сообщение НЕ доходит: TBL_COM входит в `COMMENT_TASK_TYPES`, и
        гейт 2.3f роутера (`attempts.py`, tsk-419) затирает результат целиком,
        если ученик сдал без комментария и без файла. Так и задумано — такой
        ответ вообще не оценивается, и причина важнее подсчёта; зафиксировано
        в `tests/test_table_feedback_router_tsk822.py`.
        """
        if is_correct:
            general = "Отлично! Ваш ответ правильный."
        elif base_score > 0:
            general = (
                f"Ваш ответ частично правильный. Набрано {base_score} из {max_score} баллов."
            )
        elif cells_given == 0:
            general = "Ответ пуст. Введите значения таблицы."
        else:
            rows_hint = ""
            if columns > 1 and cells_given % columns != 0:
                rows_hint = (
                    f" В ряду должно быть {columns} значения, а всего значений "
                    f"{cells_given} — ряды заполнены не до конца."
                )
            general = (
                f"Ответ неверен. Система разобрала "
                f"{self._plural(cells_given, 'значение', 'значения', 'значений')}."
                f"{self._matched_rows_hint(rows_matched, rows_total, columns)}{rows_hint}"
            )

        return CheckFeedback(general=general, by_option=None)

    @staticmethod
    def _plural(number: int, one: str, few: str, many: str) -> str:
        """«1 значение», «3 значения», «5 значений» — число вместе со словом."""
        tail_100 = number % 100
        tail_10 = number % 10
        if 11 <= tail_100 <= 14:
            word = many
        elif tail_10 == 1:
            word = one
        elif 2 <= tail_10 <= 4:
            word = few
        else:
            word = many
        return f"{number} {word}"

    @classmethod
    def _matched_rows_hint(
        cls,
        rows_matched: Optional[int],
        rows_total: Optional[int],
        columns: int,
    ) -> str:
        """
        Фраза «совпало N из M» для неверного табличного ответа.

        Молчим там, где фраза ничего не добавляет: эталон из одного ряда (там
        «0 из 1» — то же самое, что «неверно»), совпали все ряды (ответ неверен
        по другой причине — например, рядов больше, чем нужно) и неизвестное
        число рядов (регексный путь, отсутствие эталона).
        """
        if rows_matched is None or not rows_total or rows_total < 2:
            return ""
        if rows_matched >= rows_total:
            return ""
        if columns > 1:
            unit = ("строка", "строки", "строк")
            nothing = " Ни одна строка не совпала с эталоном."
        else:
            unit = ("значение", "значения", "значений")
            nothing = " Ни одно значение не совпало с эталоном."
        if rows_matched == 0:
            return nothing
        return f" Совпало {cls._plural(rows_matched, *unit)} из {rows_total}."

    @classmethod
    def _matches_short_answer(
        cls,
        value: str,
        accepted: str,
        steps: List[str],
    ) -> bool:
        """
        Сравнивает ответ ученика с одним эталоном по правилам нормализации.

        Если задание объявило шаг 'code_ast' — ответ сначала сравнивается как
        ПРОГРАММА: обе строки приводятся к каноническому виду через разбор в AST.
        Это делает несущественное несущественным (кавычки, пробелы вокруг
        синтаксиса, комментарии) и оставляет существенное существенным
        (регистр имён: print(I) ≠ print(i)).

        AST — дополнительный путь к зачёту, а не замена текстовому. Если хотя бы
        одна сторона не разбирается как Python (фрагмент вроде 'for i in range(10):',
        ответ не на Python вроде '.env', опечатка ученика, ЛЮБОЙ C-подобный код —
        Arduino/C++) — сравнение падает на текстовую нормализацию, но с
        операторами сравнения/логики (`<`/`>`/`==`/`!=`/`&&`/`||`), защищёнными
        от `strip_punctuation` (tsk-899): без защиты они стирались как
        пунктуация, и `x > 90` было неотличимо от `x < 90` — код с обратной
        логикой засчитывался как верный. Это ЕДИНСТВЕННОЕ направление, в
        котором режим ужесточает (не ослабляет) проверку по сравнению с чистым
        `_normalize_text`.

        Args:
            value: Сырой ответ ученика.
            accepted: Сырой эталон из accepted_answers.
            steps: Шаги нормализации из ShortAnswerRules.normalization.

        Returns:
            True, если ответ засчитывается за этот эталон.
        """
        in_text_verdict: Optional[bool] = None
        if "strip_punctuation" in steps:
            numeric_verdict = cls._compare_decimal_numbers(value, accepted)
            if numeric_verdict is not None:
                return numeric_verdict
            # tsk-1136: скелеты совпали, а дробные числа по значению нет —
            # вердикт окончательный. Иначе strip_punctuation склеит «1.0» в «10»
            # и текстовый путь засчитает «C: 10» за эталон «C: 1.0».
            # В code_ast отказ — только после разбора: `x = .5` и `x = 0.5` одна программа.
            in_text_verdict = cls._compare_numbers_in_text(value, accepted, steps)
            if in_text_verdict is False and "code_ast" not in steps:
                return False
        if "code_ast" in steps:
            canon_value = cls._canon_code(value)
            if canon_value is not None:
                canon_accepted = cls._canon_code(accepted)
                if canon_accepted is not None and canon_value == canon_accepted:
                    return True
            # tsk-899: AST не разобрал хотя бы одну сторону как Python — почти
            # всегда значит C-подобный код (Arduino/C++). Откат на обычный
            # _normalize_text здесь ЗАПРЕЩЁН: strip_punctuation стирает `<`/`>`/
            # `==` как пунктуацию, и код с обратной логикой сравнения проходит
            # как верный (см. тело задачи). Операторы защищены плейсхолдерами
            # ДО strip_punctuation — для остальных 2000+ заданий без code_ast
            # это ветвление не выполняется вовсе, их поведение не меняется.
            if in_text_verdict is False:
                return False
            protected_value = cls._protect_code_operators(value)
            protected_accepted = cls._protect_code_operators(accepted)
            if cls._normalize_text(protected_value, steps) == cls._normalize_text(
                protected_accepted, steps
            ):
                return True
            return cls._matches_spaced_number(value, accepted)
        if cls._normalize_text(value, steps) == cls._normalize_text(accepted, steps):
            return True
        if in_text_verdict:
            return True
        return cls._matches_spaced_number(value, accepted)

    #: Метка на месте числа в «скелете» ответа: только буквы, чтобы
    #: `_strip_punctuation` видел кусок как слово и не склеивал соседей.
    _NUMBER_MARK = " qnumq "
    #: Цифры, склеенные двумя и более знаками: IP, дата, версия, список без пробелов.
    _NUMBER_CHAIN_RE = re.compile(r"\d[.,]\d+[.,/:]\d|\d[/:]\d+[.,]\d")

    @classmethod
    def _compare_numbers_in_text(
        cls, value: str, accepted: str, steps: List[str]
    ) -> Optional[bool]:
        """Дробные числа внутри ответа из нескольких токенов — по значению (tsk-1131).

        `_compare_decimal_numbers` работает, только когда ВЕСЬ ответ — одно число.
        В ответе «A: 2.33 / C: 1.00» против эталона «… C: 1.0» `strip_punctuation`
        склеивал «100» и «10», и верный ответ отвергался. Здесь числа вынимаются из
        обеих сторон, на их место ставится метка, и «скелеты» сравниваются прежней
        нормализацией; числа — попарно, в том же порядке и количестве.

        Путь только добавляет зачёты (вызывается после провала текстового
        сравнения) и включается, лишь если хоть одно число дробное. Целые пары
        сравниваются как текст: «0101» ≠ «101» (двоичная запись). Знаков после
        разделителя у ученика должно быть не меньше, чем у эталона: «1.00» за
        «1.0» — зачёт, «89.9» за «89.90» — нет.

        tsk-1136: вердикт трёхзначный. None — путь неприменим (цепочки IP/дат,
        разное число чисел, нет дробных, скелеты разошлись), решает прежняя
        логика. True/False — окончательно: «C: 10» ≠ «C: 1.0».
        """
        raw_value = unicodedata.normalize("NFKC", value or "")
        raw_accepted = unicodedata.normalize("NFKC", accepted or "")
        # IP, даты, версии, «1,2,3» без пробелов — не дроби: «192.168.1.10»
        # распалось бы на «192.168» и «1.10» и сравнилось по значению с «1.1».
        if cls._NUMBER_CHAIN_RE.search(raw_value) or cls._NUMBER_CHAIN_RE.search(
            raw_accepted
        ):
            return None
        nums_value = cls._DECIMAL_NUMBER_RE.findall(raw_value)
        nums_accepted = cls._DECIMAL_NUMBER_RE.findall(raw_accepted)
        if not nums_value or len(nums_value) != len(nums_accepted):
            return None
        if not any(sep in "".join(nums_value + nums_accepted) for sep in ".,"):
            return None
        skeleton_value = cls._DECIMAL_NUMBER_RE.sub(cls._NUMBER_MARK, raw_value)
        skeleton_accepted = cls._DECIMAL_NUMBER_RE.sub(cls._NUMBER_MARK, raw_accepted)
        if cls._normalize_text(skeleton_value, steps) != cls._normalize_text(
            skeleton_accepted, steps
        ):
            return None
        for left, right in zip(nums_value, nums_accepted):
            if not any(sep in left + right for sep in ".,"):
                if left != right:
                    return False
                continue
            # Ученик не может быть МЕНЕЕ точен, чем эталон: в заданиях на
            # форматирование «89.9» против «89.90» — ошибка (id-10378).
            if cls._fraction_digits(left) < cls._fraction_digits(right):
                return False
            try:
                if Decimal(left.replace(",", ".")) != Decimal(right.replace(",", ".")):
                    return False
            except InvalidOperation:
                logger.warning("Не разобрано как число: %r / %r", left, right)
                return None
        return True

    @classmethod
    def _protect_code_operators(cls, value: str) -> str:
        """
        Заменяет операторы сравнения/логики C-подобного кода на именованные
        плейсхолдеры (`opCMPGT` и т.п.), состоящие только из букв — они
        переживают `strip_punctuation` невредимыми, в отличие от исходных
        символов `<`, `>`, `=`. Используется ТОЛЬКО в откате `code_ast` на
        текстовое сравнение (tsk-899); достаточно, чтобы один и тот же оператор
        на обеих сторонах сравнения давал один и тот же плейсхолдер — сам текст
        плейсхолдера не имеет значения, важно только различие operator1 != operator2.

        Args:
            value: Сырой текст (ответ ученика или эталон).

        Returns:
            Текст с операторами, замененными на защищённые плейсхолдеры.
        """
        return _CODE_OPERATOR_RE.sub(
            lambda m: _CODE_OPERATOR_PLACEHOLDERS[m.group(0)], value or ""
        )

    #: Одно число целиком, возможно с дробной частью через точку или запятую.
    _DECIMAL_NUMBER_RE = re.compile(r"-?\d+(?:[.,]\d+)?")

    @classmethod
    def _compare_decimal_numbers(cls, value: str, accepted: str) -> Optional[bool]:
        """Сравнивает ответ и эталон как числа, если среди них есть дробное (tsk-1119).

        `strip_punctuation` склеивает цифры вокруг знака внутри числа, поэтому «2.2»
        и «22» после нормализации совпадали — ложный зачёт. Здесь, если ОБЕ стороны —
        одно число, а хотя бы у одной есть дробная часть, вердикт выносится по
        значению: «2.2» = «2,2» = «2.20», «5» = «5.0», но «22» ≠ «2.2».

        Целые без дробной части с обеих сторон сюда не попадают: «0101» и «101» —
        разные ответы (двоичная запись), их судит прежняя текстовая логика.

        Returns:
            True/False — окончательный вердикт; None — не числа, решает прежняя логика.
        """
        raw_value = unicodedata.normalize("NFKC", value or "").strip()
        raw_accepted = unicodedata.normalize("NFKC", accepted or "").strip()
        if not (
            cls._DECIMAL_NUMBER_RE.fullmatch(raw_value)
            and cls._DECIMAL_NUMBER_RE.fullmatch(raw_accepted)
        ):
            return None
        if not any(sep in raw_value + raw_accepted for sep in ".,"):
            return None
        try:
            return Decimal(raw_value.replace(",", ".")) == Decimal(
                raw_accepted.replace(",", ".")
            )
        except InvalidOperation:
            logger.warning("Не разобрано как число: %r / %r", raw_value, raw_accepted)
            return None

    @staticmethod
    def _fraction_digits(number: str) -> int:
        """Количество цифр после десятичного разделителя («1.00» → 2, «5» → 0)."""
        for sep in ".,":
            if sep in number:
                return len(number.split(sep, 1)[1])
        return 0

    #: Одно целое число целиком (эталон, к которому применимо послабление ниже).
    _WHOLE_NUMBER_RE = re.compile(r"\d+")
    #: Пробельные разделители разрядов, включая неразрывный и узкий.
    _SPACE_RE = re.compile(r"[\s   ]+")

    @classmethod
    def _matches_spaced_number(cls, value: str, accepted: str) -> bool:
        """Число, записанное учеником с разрядными пробелами: «2 102 556 498».

        Работает ТОЛЬКО в одну сторону: эталон — одно целое число без пробелов, а
        ответ — то же число, разбитое пробелами (обычными, неразрывными, узкими —
        их вставляет копирование из калькулятора и Excel).

        Обратный случай (эталон «1 2 3 4 5», ответ «12345») намеренно НЕ
        засчитывается, хотя тоже встречается на проде: там пробел разделяет РАЗНЫЕ
        значения, и снятие пробелов засчитало бы «37» за ответ «3 7» — а таких
        эталонов-наборов в базе 311. Односторонность и делает послабление
        безопасным: эталон из одного числа не может распасться на несколько.
        """
        etalon = (accepted or "").strip()
        if not cls._WHOLE_NUMBER_RE.fullmatch(etalon):
            return False
        raw = unicodedata.normalize("NFKC", value or "").strip()
        if not cls._SPACE_RE.search(raw):
            return False
        return cls._SPACE_RE.sub("", raw) == etalon

    @staticmethod
    def _canon_code(value: str) -> Optional[str]:
        """
        Канонический вид программы через разбор в AST и обратную сборку.

        Args:
            value: Исходный текст ответа.

        Returns:
            Канонический текст программы или None, если строка не разбирается
            как самостоятельный Python-код (фрагмент, другой язык, синтаксическая
            ошибка). None — сигнал вызывающему коду откатиться на текстовое сравнение.

        tsk-1331: аргументы вызова `input(...)` заменяются пустой строкой —
        подсказка ввода не влияет на решение («Введите температуру:» и
        «Температура: » одна программа). Остальные литералы сравниваются как есть.
        """
        try:
            tree = ast.parse(value.strip())
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "input"
                ):
                    node.args = [ast.Constant(value="")]
                    node.keywords = []
            return ast.unparse(tree)
        except (SyntaxError, ValueError, MemoryError, RecursionError):
            return None

    @staticmethod
    def _strip_punctuation(value: str) -> str:
        """
        Шаг `strip_punctuation`: знак препинания становится ПРОБЕЛОМ, а не исчезает.

        Почему пробел, а не удаление (tsk-694). Удаление делало пробел вокруг знака
        значимым — ровно наоборот назначению шага. Ответ `urovenj=map(syroe,0,50);`
        давал `urovenjmapsyroe0050`, а эталон `urovenj = map(syroe, 0, 50);` —
        `urovenj mapsyroe 0 50`: строки расходились, и верный ответ заворачивался.
        Больнее всего это било по заданиям с кодом, где `code_ast` не спасает
        (разбирается только Python, на C-подобном коде он откатывается к тексту).

        Два исключения, где знак НЕ разделитель, а часть значения:

        1. Знак внутри чисто числового куска (нет ни одной буквы): `2.5`, `2,5`,
           `25/12/2024`, `192.168.1.0`. Там знак склеивает число, и превращение его
           в пробел засчитало бы «2 5» за «2.5».
        2. Дефис и апостроф внутри слова: `кто-то`, `don't`. Иначе «кто то» стало бы
           засчитываться за «кто-то».

        Кусок берётся по пробелам: `map(syroe,0,50)` — с буквами, значит знаки внутри
        разделители; соседний `0,50` без букв — значит одно число.

        Шаг сам схлопывает пробелы и обрезает края: без этого задание, не объявившее
        `collapse_spaces`, получило бы рваные двойные пробелы на месте знаков.

        Args:
            value: Текст после trim/lower.

        Returns:
            Текст без знаков препинания, с пробелами на их месте.
        """
        pieces: List[str] = []
        for piece in value.split():
            if _LETTER_RE.search(piece):
                piece = _INWORD_RE.sub("", piece)
            else:
                # Соседние совпадения перекрываются («1.2.3»), поэтому до стабилизации.
                previous: Optional[str] = None
                while previous != piece:
                    previous = piece
                    piece = _BETWEEN_DIGITS_RE.sub("", piece)
            pieces.append(_PUNCT_RE.sub(" ", piece))
        return " ".join(" ".join(pieces).split())

    _BRACKETS_COMMA_RE = re.compile(r"[\[\],]")
    _DECIMAL_COMMA_RE = re.compile(r"^([-+]?\d+),(\d+)$")

    @staticmethod
    def _decimal_comma(value: str) -> str:
        """
        Шаг `decimal_comma`: «0,5» → «0.5» (tsk-1391).

        Русский десятичный разделитель — запятая, эталоны пишутся через точку.
        Без шага запятую побочно снимал `strip_punctuation`, но он удаляет знак,
        а не заменяет: «05» засчитывался за «0.5».

        Замена срабатывает, только если ВСЯ строка (без краевых пробелов) —
        одно число с одной запятой. Списки «1,2,3», «1, 2» и текст не трогаются,
        поэтому случайное включение шага не ломает списковые ответы. Подключать
        заданиям с одиночным числовым ответом.

        Args:
            value: Текст после trim/lower.

        Returns:
            Текст с точкой вместо десятичной запятой либо исходный текст.
        """
        stripped = value.strip()
        match = CheckingService._DECIMAL_COMMA_RE.match(stripped)
        if match is None:
            return value
        return f"{match.group(1)}.{match.group(2)}"

    @staticmethod
    def _strip_brackets_commas(value: str) -> str:
        """
        Шаг `strip_brackets_commas`: `[`, `]`, `,` становятся ПРОБЕЛОМ (tsk-977).

        Узкий шаг для заданий, где ученик пишет программу и естественно
        получает вывод `print(list)` в виде `[0, 1, 0, ...]` вместо требуемых
        условием «чисел через пробел» (`0 1 0 ...`) — эталон при этом сам НЕ
        содержит `[`, `]`, `,` (tsk-974/id-10367). Задание подключает шаг явно
        через `normalization`; ни на одно задание по умолчанию не влияет.

        Специально НЕ переиспользует `_strip_punctuation`: та логика (пунктуация
        между двумя цифрами склеивается, а не становится пробелом — нужно для
        десятичных разделителей вроде `2,5`) заодно съедает одиночный минус
        перед числом без соседних цифр (`_PUNCT_RE` матчит любую пунктуацию,
        включая `-`), а `-1` — как раз значимая часть эталона в задачах этого
        класса (доска, координаты). Здесь список символов — явный и короткий,
        минус и любая другая пунктуация не затрагиваются.

        **Подключать только заданиям с целочисленным эталоном** (боевой прогон
        tsk-977, 988 реальных сдач): на заданиях, где эталон — дробное число
        с точкой (`62.11`) при включённом `strip_punctuation`, шаг рвёт то,
        что тот склеивает как десятичный разделитель — 5 боевых регрессий
        (было верно `62,11`, стало бы неверно). На заданиях, где эталон сам
        содержит `[`/`]` («Создайте список...»), шаг даёт ложный зачёт
        (боевой пример: эталон `[4, 8]`, ответ `4,8`). См.
        `ShortAnswerRules.normalization` за полным описанием обеих ловушек.

        Args:
            value: Текст после trim/lower.

        Returns:
            Текст без `[`, `]`, `,`, с пробелами на их месте, пробелы схлопнуты.
        """
        return " ".join(CheckingService._BRACKETS_COMMA_RE.sub(" ", value).split())

    @staticmethod
    def _normalize_text(value: str, steps: List[str]) -> str:
        """
        Простейшая нормализация строки по списку шагов из ShortAnswerRules.normalization.

        Поддерживаемые шаги (применяются в фиксированном порядке независимо
        от порядка в steps):
        - 'trim'                  → обрезка пробелов по краям;
        - 'lower'                 → приведение к нижнему регистру;
        - 'decimal_comma'         → одиночное число с десятичной запятой
                                    («0,5») пишется через точку (tsk-1391,
                                    см. `_decimal_comma`);
        - 'strip_brackets_commas' → `[`, `]`, `,` становятся ПРОБЕЛОМ, минус и
                                    прочая пунктуация не трогаются (tsk-977,
                                    см. `_strip_brackets_commas`);
        - 'strip_punctuation'     → знаки препинания становятся ПРОБЕЛОМ, кроме
                                    знаков внутри числа и внутри слова (см.
                                    `_strip_punctuation`);
        - 'collapse_spaces'       → схлопывание подряд идущих пробелов в один.

        Порядок: trim → lower → decimal_comma → strip_brackets_commas →
        strip_punctuation → collapse_spaces. decimal_comma — первым из
        знаковых шагов: иначе strip_punctuation склеил бы «0,5» в «05». strip_brackets_commas — ДО strip_punctuation, чтобы к
        моменту его работы скобок/запятых уже не было и не пересекался с
        логикой «между цифрами» в `_strip_punctuation` (та бережёт `2,5` как
        одно число ценой того, что одиночный минус перед числом без соседних
        цифр становится пробелом — tsk-977). strip_punctuation — ДО
        collapse_spaces, чтобы пробелы, оставшиеся на месте пунктуации, были
        схлопнуты.

        Шаг 'code_ast' здесь не обрабатывается (это не построчное преобразование,
        а способ сравнения) — он живёт в _matches_short_answer.

        tsk-829: «ё» приводится к «е» ВСЕГДА, до всех шагов и независимо от них.
        Ученик не обязан различать эти буквы на письме, а мы теряли на этом верные
        ответы («небоскрёб» против эталона «небоскреб»). Применяется к обеим
        сторонам сравнения, поэтому послабление симметрично и проверку не
        ужесточает. Безопасность проверена по базе: заданий, где ответ — сама буква
        «ё» или «е», ноль, так что различить их нам нигде не требуется.
        """
        result = (value or "").replace("ё", "е").replace("Ё", "Е")
        if "trim" in steps:
            result = result.strip()
        if "lower" in steps:
            result = result.lower()
        if "decimal_comma" in steps:
            result = CheckingService._decimal_comma(result)
        if "strip_brackets_commas" in steps:
            result = CheckingService._strip_brackets_commas(result)
        if "strip_punctuation" in steps:
            result = CheckingService._strip_punctuation(result)
        if "collapse_spaces" in steps:
            result = " ".join(result.split())
        return result

    # ---------- Генерация обратной связи ----------

    def _generate_feedback_sc(
        self,
        task_content: TaskContent,
        is_correct: bool,
        user_set: Set[str],
        correct_set: Set[str],
    ) -> Optional[CheckFeedback]:
        """
        Генерирует обратную связь для задач типа SC.
        """
        if not task_content.options:
            return None

        by_option: Dict[str, str] = {}
        general: Optional[str] = None

        # Обратная связь по выбранным вариантам
        for option in task_content.options:
            if option.id in user_set:
                if option.id in correct_set:
                    # Правильный вариант
                    if option.explanation:
                        by_option[option.id] = option.explanation
                    else:
                        by_option[option.id] = "Правильный вариант!"
                else:
                    # Неправильный вариант
                    if option.explanation:
                        by_option[option.id] = option.explanation
                    else:
                        by_option[option.id] = "Этот вариант неверен."

        # Общая обратная связь
        if is_correct:
            general = "Отлично! Вы выбрали правильный ответ."
        else:
            general = "Ответ неверен. Обратите внимание на объяснения к вариантам."

        return CheckFeedback(
            general=general if by_option or general else None,
            by_option=by_option if by_option else None,
        )

    def _generate_feedback_mc(
        self,
        task_content: TaskContent,
        is_correct: bool,
        user_set: Set[str],
        correct_set: Set[str],
    ) -> Optional[CheckFeedback]:
        """
        Генерирует обратную связь для задач типа MC.
        """
        if not task_content.options:
            return None

        by_option: Dict[str, str] = {}
        general: Optional[str] = None

        # Обратная связь по всем вариантам, которые выбрал пользователь
        for option in task_content.options:
            if option.id in user_set:
                if option.id in correct_set:
                    # Правильный вариант
                    if option.explanation:
                        by_option[option.id] = option.explanation
                    else:
                        by_option[option.id] = "Правильный вариант!"
                else:
                    # Неправильный вариант
                    if option.explanation:
                        by_option[option.id] = option.explanation
                    else:
                        by_option[option.id] = "Этот вариант неверен."

        # Общая обратная связь
        if is_correct:
            general = "Отлично! Вы выбрали все правильные варианты."
        else:
            correct_count = len(correct_set & user_set)
            total_correct = len(correct_set)
            if correct_count > 0:
                general = f"Вы выбрали {correct_count} из {total_correct} правильных вариантов."
            else:
                general = "Ответ неверен. Обратите внимание на объяснения к вариантам."

        return CheckFeedback(
            general=general if by_option or general else None,
            by_option=by_option if by_option else None,
        )

    def _generate_feedback_sa(
        self,
        is_correct: bool,
        base_score: int,
        max_score: int,
        value_raw: Optional[str] = None,
        expected: Optional[List[str]] = None,
    ) -> Optional[CheckFeedback]:
        """
        Генерирует обратную связь для задач типа SA/SA_COM.

        tsk-828: к «Ответ неверен» добавляется разбор — по тому же принципу, что у
        табличных заданий (tsk-822): говорим о ФОРМЕ ответа, но никогда о его
        значении. Подсказки выведены из 845 незачётных работ прода, а не придуманы:

        * ожидается число, прислано не число — 40 работ (4.7%);
        * эталон из нескольких значений, прислано другое количество — 39 (4.6%);
        * ответ совпадает с эталоном, если не считать оформления (пробелы, регистр,
          ё/е, запятая против точки) — 8 (0.9%). Здесь ученик решил ВЕРНО и потерял
          балл на записи, так что подсказка ему не помощь, а извинение.

        Остальным 89.7% сказать по-честному нечего: ответ просто другой, и любая
        «подсказка» тут была бы разглашением. Такой ответ получает прежний текст.
        """
        if is_correct:
            general = "Отлично! Ваш ответ правильный."
        elif base_score > 0:
            general = f"Ваш ответ частично правильный. Набрано {base_score} из {max_score} баллов."
        else:
            general = f"Ответ неверен.{self._short_answer_hint(value_raw, expected)}"

        return CheckFeedback(
            general=general,
            by_option=None,
        )

    #: Ответ целиком — число (в т.ч. дробное через точку или запятую).
    _NUMBER_RE = re.compile(r"-?\d+(?:[.,]\d+)?")
    #: Атомарное значение-слово: буквы без пробелов и знаков.
    _WORD_RE = re.compile(r"[^\W\d_]+", re.UNICODE)

    @classmethod
    def _loose_key(cls, text: str) -> str:
        """Ключ «без оформления»: пробелы, ё/е, десятичный разделитель.

        Регистр здесь НЕ снимается намеренно. Если задание регистр игнорирует, в его
        нормализации уже стоит ``lower`` — и до этой ветки ответ бы не дошёл. А если
        не стоит, регистр значим: у код-заданий `print(I)` и `print(i)` — разные
        переменные, и сказать про такой ответ «дело в записи, а не в решении» значит
        соврать. Найдено прогоном по живым работам (задание 5500).
        """
        out = unicodedata.normalize("NFKC", text or "").strip().replace("ё", "е").replace("Ё", "Е")
        return re.sub(r"\s+", "", out.replace(",", "."))

    @classmethod
    def _values_of(cls, text: str) -> List[str]:
        return [part for part in re.split(r"\s+", (text or "").strip()) if part]

    @classmethod
    def _is_number(cls, text: str) -> bool:
        return bool(cls._NUMBER_RE.fullmatch((text or "").strip()))

    @classmethod
    def _is_value_set(cls, etalon: str) -> bool:
        """Эталон — НАБОР значений, а не фраза и не код.

        Набором считаем только последовательность ЧИСЕЛ («10 164», «2 5 7»). Слова
        сюда не входят, хотя поначалу входили: на живых работах это дало «в ответе
        ожидается 2 значения» для эталона-фразы «подключить модуль» (задание 5468) —
        подсказка, которая сбивает с толку, а не помогает. Пробел между словами
        разделяет слова одной фразы, а не значения.
        """
        parts = cls._values_of(etalon)
        if len(parts) < 2:
            return False
        return all(cls._is_number(p) for p in parts)

    @classmethod
    def _short_answer_hint(
        cls, value_raw: Optional[str], expected: Optional[List[str]]
    ) -> str:
        """Подсказка о ФОРМЕ ответа. Пустая строка — сказать нечего (так чаще всего)."""
        value = (value_raw or "").strip()
        etalons = [e for e in (expected or []) if e]
        if not value or not etalons:
            return " Попробуйте еще раз."

        # Ученик прав по существу — расходится только запись.
        if any(cls._loose_key(value) == cls._loose_key(e) for e in etalons):
            # Регистр здесь не называем: он не снимается (см. `_loose_key`), и
            # советовать проверить то, что мы и не игнорировали, — ложный след.
            return (
                " Похоже, дело в записи ответа, а не в решении: проверьте пробелы, "
                "букву «ё» и разделитель дробной части."
            )

        # Число, записанное с разрядными пробелами, — тоже число: движок его теперь
        # засчитывает (tsk-829), и советовать «ожидается число» автору «2 102 556 499»
        # было бы ложным следом — он ошибся в самом числе, а не в его записи.
        digits_only = cls._SPACE_RE.sub("", unicodedata.normalize("NFKC", value))
        looks_numeric = cls._is_number(value) or (
            bool(cls._SPACE_RE.search(value)) and cls._WHOLE_NUMBER_RE.fullmatch(digits_only)
        )
        if all(cls._is_number(e) for e in etalons) and not looks_numeric:
            return " В ответе ожидается число."

        expected_counts = {
            len(cls._values_of(e)) for e in etalons if cls._is_value_set(e)
        }
        if expected_counts:
            got = len(cls._values_of(value))
            if got not in expected_counts:
                counts = sorted(expected_counts)
                # «2 или 3 значения», а не «2 значения, 3 значения»: у задания может
                # быть несколько эталонов разной длины, и слово склоняем один раз —
                # по последнему числу.
                head = " или ".join(str(n) for n in counts)
                want = cls._plural(counts[-1], "значение", "значения", "значений")
                want = want.replace(str(counts[-1]), head, 1)
                return (
                    f" В ответе ожидается {want}, "
                    f"а получено {cls._plural(got, 'значение', 'значения', 'значений')}."
                )

        return " Попробуйте еще раз."

    def _generate_feedback_ta(
        self,
        task_content: TaskContent,
        solution_rules: SolutionRules,
    ) -> Optional[CheckFeedback]:
        """
        Генерирует обратную связь для задач типа TA.
        """
        general = "Ваш ответ будет проверен вручную."
        
        # Добавляем информацию о рубриках, если они есть
        if solution_rules.text_answer and solution_rules.text_answer.rubric:
            rubric_info = ", ".join([r.title for r in solution_rules.text_answer.rubric])
            general += f" Критерии оценивания: {rubric_info}."

        return CheckFeedback(
            general=general,
            by_option=None,
        )

    # ---------- Проверка TA ----------

    def _check_text_answer(
        self,
        task_content: TaskContent,
        solution_rules: SolutionRules,
        answer: StudentAnswer,
    ) -> CheckResult:
        # Проверяем наличие ответа
        text = answer.response.text or ""
        missing_answer = not text or text.strip() == ""

        # Сейчас автопроверку сочинений/эссе не делаем.
        # Возвращаем шаблон, который фронт/методист смогут дооценить вручную.
        
        # Применение штрафов за отсутствие ответа
        penalty = 0
        if solution_rules.penalties and missing_answer:
            penalty = solution_rules.penalties.missing_answer
        
        base_score = 0
        final_score = max(0, base_score - penalty)
        
        details = CheckResultDetails(
            rubric_scores=None,
        )

        # Генерация обратной связи
        feedback = self._generate_feedback_ta(
            task_content=task_content,
            solution_rules=solution_rules,
        )

        return CheckResult(
            is_correct=None,
            score=final_score,
            max_score=solution_rules.max_score,
            details=details,
            feedback=feedback,
        )
