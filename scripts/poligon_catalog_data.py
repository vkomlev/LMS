"""Снимок каталога курсов платформы (прод, read-only) для учебного полигона.

Снят 2026-12-24 с прода (tsk-1643): корневые курсы (без родителя в
course_parents, is_active, не is_service, не индивидуальные) и их прямые
подкурсы с order_number/is_transparent. Контент НЕ копируется — только
структура каталога: курсы-заглушки сеются скриптом poligon_seed.py.

uid в сиде префиксуется "poligon-cat:" (полигонные копии, чтобы не
пересекаться с реальными prod-uid при любых синках).

Формат: (prod_uid, title, [(child_uid, child_title, order, transparent), ...])
"""

CATALOG = [
    ('poligon-cat:wp:ege-informatika', 'ЕГЭ по информатике', [
        ('poligon-cat:wp:zadanie-1-ege-po-informatike-informatsionnye-modeli', 'Задание 1 ЕГЭ по информатике. Информационные модели', 2, False),
        ('poligon-cat:wp:zadanie-2-ege-po-informatike-tablitsy-istinnosti', 'Задание 2 ЕГЭ по информатике. Таблицы истинности', 3, False),
        ('poligon-cat:wp:ege-po-informatike-zadanie-3-bazy-dannyh-v-excel', 'ЕГЭ по информатике. Задание №3. Базы данных в Excel', 4, False),
        ('poligon-cat:wp:zadanie-4-ege-po-informatike-neravnomernoe-kodirovanie-i-uslovie-fano', 'Задание 4 ЕГЭ по информатике. Неравномерное кодирование и условие Фано', 5, False),
        ('poligon-cat:wp:zadanie-5-ege-analiz-algoritmov-dlya-ispolnitelej', 'Задание 5 ЕГЭ. Анализ алгоритмов для исполнителей', 6, False),
        ('poligon-cat:wp:zadanie-6-ege-po-informatike-ispolnitel-cherepaha', 'Задание 6 ЕГЭ по информатике. Исполнитель Черепаха.', 7, False),
        ('poligon-cat:wp:zadanie-7-ege-kodirovanie-razlichnyh-vidov-informatsii-peredacha-informatsii', 'Задание 7 ЕГЭ. Кодирование различных видов информации. Передача информации.', 8, False),
        ('poligon-cat:wp:zadanie-8-ege-po-informatike-kombinatorika', 'Задание 8 ЕГЭ по информатике. Комбинаторика', 9, False),
        ('poligon-cat:wp:zadanie-9-ege-po-informatike-agregatnye-funktsii-i-vychisleniya-v-elektronnyh-tablitsah', 'Задание 9 ЕГЭ по информатике. Агрегатные функции и вычисления в электронных таблицах', 10, False),
        ('poligon-cat:wp:zadanie-10-ege-po-informatike-poisk-informatsii-v-dokumentah', 'Задание 10 ЕГЭ по информатике. Поиск информации в документах', 11, False),
        ('poligon-cat:wp:zadanie-11-ege-po-informatike-vychislenie-obema-informatsii', 'Задание 11 ЕГЭ по информатике. Вычисление объема информации', 12, False),
        ('poligon-cat:wp:zadanie-12-ege-po-informatike-mashina-tyuringa', 'Задание 12 ЕГЭ по информатике. Машина Тьюринга', 13, False),
        ('poligon-cat:wp:reshenie-zadanij-13-ege-organizatsiya-kompyuternyh-setej-i-adresatsiya', 'Задание 13 ЕГЭ по информатике. Организация компьютерных сетей и адресация', 14, False),
        ('poligon-cat:wp:zadanie-14-ege-po-informatike-pozitsionnye-sistemy-schisleniya', 'Задание 14 ЕГЭ по информатике. Позиционные системы счисления.', 15, False),
        ('poligon-cat:wp:zadanie-15-ege-po-informatike-logicheskie-operatsii', 'Задание 15 ЕГЭ по информатике. Логические операции', 16, False),
        ('poligon-cat:wp:zadanie-16-ege-po-informatike-rekursivnye-funktsii', 'Задание 16 ЕГЭ по информатике. Рекурсивные функции', 17, False),
        ('poligon-cat:wp:zadanie-17-ege-po-informatike-obrabotka-chislovyh-posledovatelnostej', 'Задание 17 ЕГЭ по информатике. Обработка числовых последовательностей', 18, False),
        ('poligon-cat:wp:zadanie-18-ege-po-informatike-zhadnye-algoritmy', 'Задание 18 ЕГЭ по информатике. Жадные алгоритмы', 19, False),
        ('poligon-cat:wp:zadanie-19-21-ege-po-informatike-teoriya-igr', 'Задание 19-21 ЕГЭ по информатике. Теория игр', 20, False),
        ('poligon-cat:wp:zadanie-22-ege-po-informatike-parallelnye-protsessy', 'Задание 22 ЕГЭ по информатике. Параллельные процессы', 21, False),
        ('poligon-cat:wp:zadanie-23-ege-po-informatike-rekursivnyj-obhod-dereva-2', 'Задание 23 ЕГЭ по информатике. Подсчёт количества программ', 22, False),
        ('poligon-cat:wp:zadanie-24-ege-po-informatike-obrabotka-teksta', 'Задание 24 ЕГЭ по информатике. Обработка текста', 23, False),
        ('poligon-cat:wp:zadanie-25-ege-po-informatike-obrabotka-chislovyh-dannyh', 'Задание 25 ЕГЭ по информатике. Обработка числовых данных', 24, False),
        ('poligon-cat:wp:zadanie-26-ege-po-informatike-obrabotka-dannyh', 'Задание 26 ЕГЭ по информатике. Обработка данных', 25, False),
        ('poligon-cat:wp:zadanie-27-ege-po-informatike-analiz-dannyh', 'Задание 27 ЕГЭ по информатике. Анализ данных', 26, False),
        ('poligon-cat:lms:tsk347:hard:root', 'Сложные задания', 27, False),
        ('poligon-cat:lms:tsk740:legacy:root', 'Старые задания ЕГЭ', 28, False),
    ]),
    ('poligon-cat:wp:it-shkola-probnoe', 'Пробное занятие IT-школы (6-9 класс)', [
    ]),
    ('poligon-cat:wp:vvodnaya-informatika', 'Вводная информатика', [
    ]),
    ('poligon-cat:wp:vvodnyy-python', 'Вводный Python', [
    ]),
    ('poligon-cat:wp:povtorenie-python', 'Повторение: первые шаги в Python', [
    ]),
    ('poligon-cat:wp:povtorenie-informatika', 'Повторение: основы логики', [
    ]),
    ('poligon-cat:wp:python-podrostki-11-14', 'Python для подростков (11-14)', [
        ('poligon-cat:wp:python-podrostki-tema-0-start', 'Старт: песочница и первая программа', 1, False),
        ('poligon-cat:wp:python-podrostki-tema-1-vyvod-peremennye', 'Вывод и переменные', 2, False),
        ('poligon-cat:wp:python-podrostki-tema-2-vvod-chisla', 'Ввод и числа', 3, False),
        ('poligon-cat:wp:python-podrostki-tema-3-stroki', 'Строки', 4, False),
        ('poligon-cat:wp:python-podrostki-tema-4-usloviya', 'Условия', 5, False),
        ('poligon-cat:wp:python-podrostki-tema-5-sluchaynost', 'Случайность и игра «Угадай число»', 6, False),
        ('poligon-cat:wp:python-podrostki-tema-6-cikly', 'Циклы', 7, False),
        ('poligon-cat:wp:python-podrostki-tema-7-spiski', 'Списки', 9, False),
        ('poligon-cat:wp:python-podrostki-tema-8-funkcii', 'Функции', 10, False),
        ('poligon-cat:wp:python-podrostki-tema-9-turtle', 'Черепашья графика', 11, False),
        ('poligon-cat:wp:python-podrostki-tema-10-turtle-anim', 'Графика с циклами', 12, False),
        ('poligon-cat:wp:python-podrostki-tema-11-final', 'Финальный проект', 13, False),
        ('poligon-cat:wp:python-podrostki-tema-12-chto-dalshe', 'Что дальше', 16, False),
    ]),
    ('poligon-cat:wp:informatika-5-11', 'Информатика 5-11', [
    ]),
    ('poligon-cat:wp:inf-7', 'Информатика. 7 класс', [
        ('poligon-cat:wp:inf-7-g1', 'Информация и информационные процессы', 1, False),
        ('poligon-cat:wp:inf-7-g2', 'Компьютер — универсальное устройство для работы с информацией', 2, False),
        ('poligon-cat:wp:inf-7-g3', 'Обработка текстовой информации', 3, False),
        ('poligon-cat:wp:inf-7-g4', 'Обработка графической информации', 4, False),
        ('poligon-cat:wp:inf-7-g5', 'Мультимедиа', 6, False),
    ]),
    ('poligon-cat:wp:digital-skills-mehatronika', 'Цифровой старт мехатроника: Python и алгоритмы', [
        ('poligon-cat:wp:dsm-tema-1-vyvod-peremennye', 'Среда, вывод, переменные, типы', 1, False),
        ('poligon-cat:wp:dsm-tema-2-vvod-vychisleniya', 'Ввод и вычисления', 2, False),
        ('poligon-cat:wp:dsm-tema-3-vetvlenie', 'Ветвление (условия)', 3, False),
        ('poligon-cat:wp:dsm-tema-4-cikly', 'Циклы', 4, False),
        ('poligon-cat:wp:dsm-tema-5-spiski', 'Списки и обработка измерений', 5, False),
        ('poligon-cat:wp:dsm-tema-6-stroki', 'Строки и разбор данных', 6, False),
        ('poligon-cat:wp:dsm-tema-7-funkcii', 'Функции и модули', 7, False),
        ('poligon-cat:wp:dsm-tema-8-proekt', 'Итоговый проект и ЕГЭ-алгоритмика', 8, False),
    ]),
    ('poligon-cat:wp:inf-5', 'Информатика. 5 класс', [
        ('poligon-cat:wp:inf-5-r1', 'Информация и компьютер', 1, False),
        ('poligon-cat:wp:inf-5-r2', 'Информационные процессы', 2, False),
        ('poligon-cat:wp:inf-5-r3', 'Информация в разных формах', 3, False),
        ('poligon-cat:wp:inf-5-r4', 'Алгоритмы и проекты', 4, False),
    ]),
    ('poligon-cat:wp:inf-6', 'Информатика. 6 класс', [
        ('poligon-cat:wp:inf-6-r1', 'Объекты и системы', 1, False),
        ('poligon-cat:wp:inf-6-r2', 'Человек, познание и модели', 2, False),
        ('poligon-cat:wp:inf-6-r3', 'Алгоритмика и программирование', 5, False),
    ]),
    ('poligon-cat:wp:chat-boty-tg-vk-max', 'Создание чат-ботов', [
        ('poligon-cat:wp:chat-boty-tg-vk-max:tema-0', 'Онбординг: с чего начать', 1, False),
        ('poligon-cat:wp:chat-boty-tg-vk-max:tema-1', 'Бот оживает', 3, False),
        ('poligon-cat:wp:chat-boty-tg-vk-max:tema-2', 'Бот с кнопками', 4, False),
        ('poligon-cat:wp:chat-boty-tg-vk-max:tema-3', 'Бот-игра', 6, False),
        ('poligon-cat:wp:chat-boty-tg-vk-max:tema-4', 'Бот-викторина', 7, False),
        ('poligon-cat:wp:chat-boty-tg-vk-max:tema-5', 'Бот, который помнит', 8, False),
        ('poligon-cat:wp:chat-boty-tg-vk-max:tema-6', 'Данные из интернета', 9, False),
        ('poligon-cat:wp:chat-boty-tg-vk-max:tema-7', 'Бот-напоминалка', 10, False),
        ('poligon-cat:wp:chat-boty-tg-vk-max:tema-8', 'Бот для ВКонтакте', 11, False),
        ('poligon-cat:wp:chat-boty-tg-vk-max:tema-9', 'Бот в Max (бонус)', 12, False),
        ('poligon-cat:wp:chat-boty-tg-vk-max:tema-10', 'Мой бот-проект', 13, False),
    ]),
    ('poligon-cat:wp:inf-8', 'Информатика. 8 класс', [
        ('poligon-cat:wp:inf-8-g1', 'Математические основы информатики', 1, False),
        ('poligon-cat:wp:inf-8-g2', 'Основы алгебры логики', 2, False),
        ('poligon-cat:wp:inf-8-g3', 'Основы алгоритмизации', 3, False),
        ('poligon-cat:wp:inf-8-g4', 'Начала программирования (Python)', 4, False),
    ]),
    ('poligon-cat:wp:inf-9', 'Информатика. 9 класс', [
        ('poligon-cat:wp:inf-9-g1', 'Алгоритмизация и программирование', 1, False),
        ('poligon-cat:wp:inf-9-g2', 'Моделирование и формализация', 2, False),
        ('poligon-cat:wp:inf-9-g3', 'Обработка числовой информации в таблицах', 3, False),
        ('poligon-cat:wp:inf-9-g4', 'Коммуникационные технологии', 4, False),
    ]),
    ('poligon-cat:wp:inf-10', 'Информатика. 10 класс', [
        ('poligon-cat:wp:inf-10-g1', 'Информация и информационные процессы', 1, False),
        ('poligon-cat:wp:inf-10-g2', 'Компьютер и его программное обеспечение', 2, False),
        ('poligon-cat:wp:inf-10-g3', 'Представление информации в компьютере', 3, False),
        ('poligon-cat:wp:inf-10-g4', 'Элементы теории множеств и алгебры логики', 4, False),
        ('poligon-cat:wp:inf-10-g5', 'Современные технологии обработки информации', 5, False),
    ]),
    ('poligon-cat:wp:inf-11', 'Информатика. 11 класс', [
        ('poligon-cat:wp:inf-11-g1', 'Обработка информации в электронных таблицах', 1, False),
        ('poligon-cat:wp:inf-11-g2', 'Алгоритмы и элементы программирования', 2, False),
        ('poligon-cat:wp:inf-11-g3', 'Информационное моделирование', 3, False),
        ('poligon-cat:wp:inf-11-g4', 'Сетевые информационные технологии', 4, False),
        ('poligon-cat:wp:inf-11-g5', 'Основы социальной информатики', 5, False),
    ]),
    ('poligon-cat:wp:ai-predprinimatel', 'Трек 1. Создание IT-продуктов', [
        ('poligon-cat:wp:trek-1-tema-1-onbording', 'Трек 1. Раздел 0. Старт: роль, карта трека, подготовка', 1, False),
        ('poligon-cat:wp:trek-1-tema-2-fundament-claude', 'Трек 1. Раздел 1. Фундамент Kimi', 2, False),
        ('poligon-cat:wp:trek-1-tema-3-telegram-bot', 'Трек 1. Раздел 2. Паттерн 1: Telegram-бот заявок', 3, False),
        ('poligon-cat:wp:trek-1-tema-4-integracii', 'Трек 1. Раздел 3. Паттерн 2: Интеграции', 4, False),
        ('poligon-cat:wp:trek-1-tema-5-parsing', 'Трек 1. Раздел 4. Паттерн 3: Мониторинг с AI-разбором', 5, False),
        ('poligon-cat:wp:trek-1-tema-6-crm', 'Трек 1. Раздел 5. Паттерн 4: Мини-CRM', 6, False),
        ('poligon-cat:wp:trek-1-tema-7-dashbordy', 'Трек 1. Раздел 6. Паттерн 5: Дашборд с AI-выводами', 7, False),
        ('poligon-cat:wp:trek-1-tema-8-mvp', 'Трек 1. Раздел 7. Паттерн 6: MVP и мини-SaaS', 8, False),
        ('poligon-cat:wp:trek-1-tema-9-ai-produkt', 'Трек 1. Раздел 8. Паттерн 7: AI-ассистент', 9, False),
        ('poligon-cat:wp:trek-1-tema-10-final', 'Трек 1. Раздел 9. Финал: недели вживую, портфолио, разговор', 10, False),
    ]),
    ('poligon-cat:wp:oge-informatika', 'ОГЭ по информатике', [
        ('poligon-cat:wp:oge-z1', 'Задание 1. Измерение информации и кодировки текста', 1, False),
        ('poligon-cat:wp:oge-z2', 'Задание 2. Кодирование и декодирование, условие Фано', 2, False),
        ('poligon-cat:wp:oge-z3', 'Задание 3. Значение логического выражения', 3, False),
        ('poligon-cat:wp:oge-z4', 'Задание 4. Кратчайший путь по таблице дорог', 4, False),
        ('poligon-cat:wp:oge-z5', 'Задание 5. Формальный исполнитель', 5, False),
        ('poligon-cat:wp:oge-z6', 'Задание 6. Программа с условным оператором', 6, False),
        ('poligon-cat:wp:oge-z7', 'Задание 7. Сетевые адреса: IP, e-mail, URL', 7, False),
        ('poligon-cat:wp:oge-z8', 'Задание 8. Поисковые запросы, логика И/ИЛИ', 8, False),
        ('poligon-cat:wp:oge-z9', 'Задание 9. Пути в ориентированном графе', 9, False),
        ('poligon-cat:wp:oge-z10', 'Задание 10. Системы счисления', 10, False),
        ('poligon-cat:wp:oge-z11', 'Задание 11. Поиск файла по содержимому', 11, False),
        ('poligon-cat:wp:oge-z12', 'Задание 12. Поиск файлов по маске', 12, False),
        ('poligon-cat:wp:oge-z13', 'Задание 13. Презентация или текстовый документ', 13, False),
        ('poligon-cat:wp:oge-z14', 'Задание 14. Обработка данных в электронной таблице', 14, False),
        ('poligon-cat:wp:oge-z15', 'Задание 15. Короткий алгоритм: Робот в среде КуМир', 15, False),
        ('poligon-cat:lms:tsk388:python-oge', 'Python для ОГЭ', 16, False),
        ('poligon-cat:wp:oge-z16', 'Задание 16. Программа на анализ последовательности чисел', 17, False),
        ('poligon-cat:wp:oge-informatika:kod-python', 'Решение кодом (Python)', 18, False),
    ]),
    ('poligon-cat:wp:trek-1-ustanovka-claude-code', 'Установка Claude Code: дорожка Pro и дорожка «без подписки»', [
    ]),
    ('poligon-cat:wp:trek-2', 'Трек 2. AI-ассистенты для руководителей', [
        ('poligon-cat:wp:trek-2-tema-0-start', 'Трек 2. Раздел 0. Старт: что получится и что подготовить', 1, False),
        ('poligon-cat:wp:trek-2-tema-1-zachem', 'Трек 2. Раздел 1. Зачем: где теряется время и окупится ли ассистент', 2, False),
        ('poligon-cat:wp:trek-2-tema-2-razvertyvanie', 'Трек 2. Раздел 2. Развёртывание: первый ассистент в Telegram', 3, False),
        ('poligon-cat:wp:trek-2-tema-3-integracii', 'Трек 2. Раздел 3. Подключаем к жизни бизнеса: почта, календарь, задачи', 4, False),
        ('poligon-cat:wp:trek-2-tema-4-scenarii', 'Трек 2. Раздел 4. Сценарии под ваш бизнес', 5, False),
        ('poligon-cat:wp:trek-2-tema-5-v-rabote', 'Трек 2. Раздел 5. Ассистент в работе', 6, False),
        ('poligon-cat:wp:trek-2-tema-5-prodazha', 'Необязательная ветка «Как услуга»', 7, False),
    ]),
    ('poligon-cat:wp:trek-2-vybor-puti', 'Выбор пути: для себя или как услуга', [
    ]),
    ('poligon-cat:wp:trek-2-arhitektura-integraciy', 'Архитектура интеграций: что к чему подключать', [
    ]),
    ('poligon-cat:wp:trek-2-pochta-rezyume', 'Почта: резюме входящих по важности', [
    ]),
    ('poligon-cat:wp:trek-2-zadachi-crm', 'Задачи и CRM: контроль горящего', [
    ]),
    ('poligon-cat:wp:trek-2-den-rukovoditelya', 'Сценарий «День руководителя»: всё вместе', [
    ]),
    ('poligon-cat:wp:trek-2-tema-4-kastomizaciya', 'Трек 2. Раздел 4. Кастомизация и сценарии', [
    ]),
    ('poligon-cat:wp:trek-2-promt-inzheneriya', 'Промпт-инженерия без кода', [
    ]),
    ('poligon-cat:wp:trek-2-scenariy-kvalifikaciya', 'Сценарий: квалификация клиентов', [
    ]),
    ('poligon-cat:wp:trek-2-scenariy-komanda', 'Сценарий: AI-помощник для команды', [
    ]),
    ('poligon-cat:wp:trek-2-scenariy-otchet', 'Сценарий: еженедельный отчёт собственнику', [
    ]),
    ('poligon-cat:wp:trek-2-final-treka', 'Финал Трека 2: что у вас теперь есть', [
    ]),
    ('poligon-cat:wp:trek-3-vybor-puti', 'Выбор пути: для себя vs как услуга', [
    ]),
    ('poligon-cat:wp:trek-3-chto-takoe-api', 'Что такое API — на пальцах для маркетолога', [
    ]),
    ('poligon-cat:wp:trek-3-klyuch-pervyy-zapros', 'Ключ Anthropic и первый запрос', [
    ]),
    ('poligon-cat:wp:trek-3-agent-kopirayter', 'Агент-копирайтер: посты для соцсетей', [
    ]),
    ('poligon-cat:wp:trek-3-agent-redaktor', 'Агент-редактор: проверка качества', [
    ]),
    ('poligon-cat:wp:trek-3-chto-takoe-payplayn', 'Что такое пайплайн и зачем он нужен', [
    ]),
    ('poligon-cat:wp:trek-3-sborka-n8n', 'Сборка контент-конвейера в n8n', [
    ]),
    ('poligon-cat:wp:trek-3-triggery', 'Расписание и триггеры событий', [
    ]),
    ('poligon-cat:wp:trek-3-recepty', 'Готовые пайплайны: рецепты', [
    ]),
    ('poligon-cat:wp:trek-3-praktika-m6', 'Практика: продукт, кейс, оффер, план роста', [
    ]),
    ('poligon-cat:wp:trek-3', 'Трек 3. AI-агенты для маркетологов', [
        ('poligon-cat:wp:trek-3-tema-0-start', 'Трек 3. Раздел 0. Старт: что будет работать через 8 недель', 1, False),
        ('poligon-cat:wp:trek-3-tema-1-zachem', 'Трек 3. Раздел 1. Зачем: где теряется время и окупится ли', 2, False),
        ('poligon-cat:wp:trek-3-tema-2-api', 'Трек 3. Раздел 2. Первый агент в n8n', 3, False),
        ('poligon-cat:wp:trek-3-tema-3-kontent', 'Трек 3. Раздел 3. Контент-конвейер', 4, False),
        ('poligon-cat:wp:trek-3-tema-4-analitika', 'Трек 3. Раздел 4. Аналитика без программирования', 5, False),
        ('poligon-cat:wp:trek-3-tema-5-pipelines', 'Трек 3. Раздел 5. Надёжность и масштаб', 6, False),
        ('poligon-cat:wp:trek-3-tema-6-itog', 'Трек 3. Раздел 6. Итог: кейс и финальная миссия', 7, False),
        ('poligon-cat:wp:trek-3-tema-6-prodazha', 'Необязательная ветка «Как услуга»', 8, False),
    ]),
    ('poligon-cat:wp:vstupitelnye-it-vuz', 'Вступительное испытание в вуз: ИТ в профессиональной деятельности', [
        ('poligon-cat:wp:vst-it-r1', 'Аппаратное обеспечение персонального компьютера', 1, False),
        ('poligon-cat:wp:vst-it-r2', 'Системные и прикладные программы. Базы данных', 2, False),
        ('poligon-cat:wp:vst-it-r3', 'Microsoft Word при решении профессиональных задач', 3, False),
        ('poligon-cat:wp:vst-it-r4', 'Microsoft Excel при решении профессиональных задач', 4, False),
        ('poligon-cat:wp:vst-it-r5', 'Компьютерные сети', 5, False),
        ('poligon-cat:wp:vst-it-probniki', 'Пробные тесты', 6, False),
    ]),
    ('poligon-cat:wp:ruchnoe-testirovanie', 'Тестировщик ПО (ручное тестирование)', [
        ('poligon-cat:wp:qa-manual-g1', 'Основы тестирования', 1, False),
        ('poligon-cat:wp:qa-manual-g2', 'Тестирование в жизненном цикле разработки', 2, False),
        ('poligon-cat:wp:qa-manual-g3', 'Как устроено ПО, которое мы тестируем', 3, False),
        ('poligon-cat:wp:qa-manual-g4', 'Требования и тест-анализ', 4, False),
        ('poligon-cat:wp:qa-manual-g5', 'Тест-дизайн', 5, False),
        ('poligon-cat:wp:qa-manual-g6', 'Тестовая документация и баг-репорты', 6, False),
        ('poligon-cat:wp:qa-manual-g7', 'Веб-тестирование, DevTools и юзабилити', 7, False),
        ('poligon-cat:wp:qa-manual-g8', 'API и Postman', 8, False),
        ('poligon-cat:wp:qa-manual-g9', 'SQL и данные для тестировщика', 9, False),
        ('poligon-cat:wp:qa-manual-g10', 'Исследовательское тестирование', 10, False),
        ('poligon-cat:wp:qa-manual-g11', 'Мобильное тестирование', 11, False),
        ('poligon-cat:wp:qa-manual-g12', 'Безопасность и производительность', 12, False),
        ('poligon-cat:wp:qa-manual-g13', 'Управление тестовой деятельностью', 13, False),
        ('poligon-cat:wp:qa-manual-g14', 'ИИ-помощник тестировщика', 14, False),
        ('poligon-cat:wp:qa-manual-g15', 'Автоматизация: обзор и мост', 15, False),
        ('poligon-cat:wp:qa-manual-g16', 'Сквозной проект и портфолио', 16, False),
        ('poligon-cat:wp:qa-manual-g17', 'Трудоустройство', 17, False),
    ]),
    ('poligon-cat:wp:mehatronika-arduino-monitoring', 'Мехатроника: от Python к Arduino', [
        ('poligon-cat:wp:mam-tema-1-start', 'Arduino C++, Wokwi, цифровой выход', 1, False),
        ('poligon-cat:wp:mam-tema-2-cifrovoy-vhod', 'Цифровой вход: кнопка и события', 2, False),
        ('poligon-cat:wp:mam-tema-3-analogovyy-vhod', 'Аналоговый вход: датчик и map()', 3, False),
        ('poligon-cat:wp:mam-tema-4-porogovaya-logika', 'Пороговая логика: сигнализация по показанию', 4, False),
        ('poligon-cat:wp:mam-tema-5-neblokiruyushee-vremya', 'Неблокирующее время: millis() вместо delay()', 5, False),
        ('poligon-cat:wp:mam-tema-6-dht-datchik', 'Библиотеки и реальный датчик DHT22', 6, False),
        ('poligon-cat:wp:mam-tema-7-massivy-agregaciya', 'Массивы, скользящее среднее, фильтр выбросов', 7, False),
        ('poligon-cat:wp:mam-tema-8-funkcii-dashboard', 'Функции и структурированный дашборд', 8, False),
        ('poligon-cat:wp:mam-tema-9-otladka', 'Отладка C++: перенос навыка на новый язык', 9, False),
        ('poligon-cat:wp:mam-tema-10-proekt-chast1', 'Итоговый проект, часть 1: сборка датчиковой части', 10, False),
        ('poligon-cat:wp:mam-tema-11-proekt-chast2', 'Итоговый проект, часть 2: сигнализация и защита', 11, False),
    ]),
    ('poligon-cat:wp:excel', 'Excel — от основ до автоматизации', [
        ('poligon-cat:wp:excel:gl1', 'Основы', 1, False),
        ('poligon-cat:wp:excel:gl2', 'Формулы и функции', 2, False),
        ('poligon-cat:wp:excel:gl3', 'Работа с данными', 3, False),
        ('poligon-cat:wp:excel:gl4', 'Сводные таблицы и визуализация', 4, False),
        ('poligon-cat:wp:excel:gl5', 'Автоматизация VBA', 5, False),
        ('poligon-cat:wp:excel:gl6', 'Продвинутая аналитика', 6, False),
    ]),
    ('poligon-cat:lms:mini:range-vyvod', 'Мини-курс: точный диапазон и аккуратный вывод', [
    ]),
    ('poligon-cat:lms:mini:inf8-povtorenie', 'Повторение: логика, алгоритмы и первые программы (8 класс)', [
        ('poligon-cat:lms:mini:inf8-povtorenie:logika', 'Повторение. Алгебра логики', 1, False),
        ('poligon-cat:lms:mini:inf8-povtorenie:algoritmy', 'Повторение. Основы алгоритмизации', 2, False),
        ('poligon-cat:lms:mini:inf8-povtorenie:python', 'Повторение. Начала программирования на Python', 3, False),
    ]),
    ('poligon-cat:wp:kviz-podbor-kursa', 'Какой курс мне подходит', [
    ]),
    ('poligon-cat:wp:backend-gotovnost', 'Готов ли ты к Backend?', [
    ]),
    ('poligon-cat:wp:veb-skrejping', 'Веб-скрейпинг на Python', [
        ('poligon-cat:wp:veb-skrejping:g1', 'Как устроен веб', 1, False),
        ('poligon-cat:wp:veb-skrejping:g2', 'Первый скрейпер', 2, False),
        ('poligon-cat:wp:veb-skrejping:g3', 'Формы и скрытые API', 3, False),
        ('poligon-cat:wp:veb-skrejping:g4', 'Сайты на JavaScript', 4, False),
        ('poligon-cat:wp:veb-skrejping:g5', 'Документы и изображения', 5, False),
        ('poligon-cat:wp:veb-skrejping:g6', 'Очистка и хранение', 6, False),
        ('poligon-cat:wp:veb-skrejping:g7', 'Пауки: обход сайта целиком', 7, False),
        ('poligon-cat:wp:veb-skrejping:g8', 'Масштаб, ловушки и прокси', 8, False),
        ('poligon-cat:wp:veb-skrejping:g9', 'Право и проверка своей работы', 9, False),
        ('poligon-cat:wp:veb-skrejping:g10', 'Что делать с собранным текстом', 10, False),
        ('poligon-cat:wp:veb-skrejping:g11', 'Проект', 11, False),
    ]),
    ('poligon-cat:wp:kai-it-trenazher', 'Тренажёр к вступительному испытанию по ИТ (КНИТУ-КАИ)', [
        ('poligon-cat:wp:kai-1-informaciya', 'Тип 1. Измерение информации: формула Хартли', 1, False),
        ('poligon-cat:wp:kai-2-sistemy-schisleniya', 'Тип 2. Системы счисления', 2, False),
        ('poligon-cat:wp:kai-3-apparatnoe', 'Тип 3. Аппаратное обеспечение', 3, False),
        ('poligon-cat:wp:kai-4-programmnoe', 'Тип 4. Программное обеспечение', 4, False),
        ('poligon-cat:wp:kai-5-tablicy', 'Тип 5. Электронные таблицы', 5, False),
        ('poligon-cat:wp:kai-6-logika-algoritmy', 'Тип 6. Логика и алгоритмы', 6, False),
    ]),
    ('poligon-cat:wp:kolledzh-informatika-bpla', 'Информатика для первокурсника колледжа (беспилотные авиационные системы)', [
        ('poligon-cat:wp:kib-g1', 'Компьютер: из чего состоит и как выбрать', 1, False),
        ('poligon-cat:wp:kib-g2', 'Программы, файлы, аккаунты', 2, False),
        ('poligon-cat:wp:kib-g3', 'Информация: измерение и кодирование', 3, False),
        ('poligon-cat:wp:kib-g4', 'Документы и презентации', 4, False),
        ('poligon-cat:wp:kib-g5', 'Таблицы, сети, итог', 5, False),
    ]),
    ('poligon-cat:wp:kolledzh-oaip-pascal', 'Основы алгоритмизации и программирования (колледж, 1 семестр)', [
        ('poligon-cat:wp:oaip-g1', 'Логические основы алгоритмизации', 1, False),
        ('poligon-cat:wp:oaip-g2', 'Алгоритмы и блок-схемы', 2, False),
        ('poligon-cat:wp:oaip-g3', 'Паскаль: старт', 3, False),
    ]),
    ('poligon-cat:wp:analitik-dannyh', 'Аналитик данных', [
        ('poligon-cat:wp:analitik-dannyh:g1', 'Профессия и данные', 1, False),
        ('poligon-cat:wp:analitik-dannyh:g2', 'Excel и Google Таблицы', 2, False),
        ('poligon-cat:wp:analitik-dannyh:g3', 'Python для аналитика: основы', 3, False),
        ('poligon-cat:wp:analitik-dannyh:g7', 'SQL для аналитика', 4, False),
        ('poligon-cat:wp:analitik-dannyh:g4', 'Pandas и NumPy', 6, False),
        ('poligon-cat:wp:analitik-dannyh:g5', 'Сбор данных: API и скрейпинг', 7, False),
        ('poligon-cat:wp:analitik-dannyh:g6', 'Статистика для аналитика', 8, False),
        ('poligon-cat:wp:analitik-dannyh:g8', 'Визуализация и сторителлинг', 9, False),
        ('poligon-cat:wp:analitik-dannyh:g9', 'Исследовательский анализ (EDA)', 10, False),
        ('poligon-cat:wp:analitik-dannyh:g10', 'Метрики и продуктовая аналитика', 11, False),
        ('poligon-cat:wp:analitik-dannyh:g11', 'A/B-тесты', 12, False),
        ('poligon-cat:wp:analitik-dannyh:g12', 'BI и дашборды', 13, False),
        ('poligon-cat:wp:analitik-dannyh:g13', 'ИИ-ассистент аналитика', 14, False),
        ('poligon-cat:wp:analitik-dannyh:g14', 'Итоговый проект', 15, False),
    ]),
    ('poligon-cat:wp:osnovy-sql', 'Основы SQL', [
        ('poligon-cat:wp:qa-manual-g9-l1', 'Зачем тестировщику SQL. Таблицы, ключи, связи, типы данных', 1, False),
        ('poligon-cat:wp:osnovy-sql-p1', 'Практикум: Таблицы, ключи, связи, типы данных', 2, False),
        ('poligon-cat:wp:qa-manual-g9-l2', 'SELECT, WHERE, LIKE, ORDER BY, LIMIT — первые настоящие запросы', 3, False),
        ('poligon-cat:wp:osnovy-sql-p2', 'Практикум: SELECT, WHERE, LIKE, ORDER BY, LIMIT', 4, False),
        ('poligon-cat:wp:qa-manual-g9-l3', 'Функции строк и работа с датами', 5, False),
        ('poligon-cat:wp:osnovy-sql-p3', 'Практикум: Функции строк и даты', 6, False),
        ('poligon-cat:wp:osnovy-sql-t1', 'Учебная база «Магазин»: IN, BETWEEN, NULL, CASE, числа', 7, False),
        ('poligon-cat:wp:qa-manual-g9-l5', 'GROUP BY и агрегаты — считаем и проверяем цифры продукта', 8, False),
        ('poligon-cat:wp:osnovy-sql-p4', 'Практикум: GROUP BY и агрегаты', 9, False),
        ('poligon-cat:wp:osnovy-sql-t2', 'HAVING, DISTINCT и отчёты по группам', 10, False),
        ('poligon-cat:wp:qa-manual-g9-l4', 'JOIN: проверка связей между таблицами', 11, False),
        ('poligon-cat:wp:osnovy-sql-p5', 'Практикум: JOIN: INNER и LEFT', 12, False),
        ('poligon-cat:wp:osnovy-sql-t3', 'JOIN глубже: несколько таблиц, RIGHT, FULL, самосоединение', 13, False),
        ('poligon-cat:wp:qa-manual-g9-l6', 'Подзапросы обзорно — когда запрос удобнее вложить внутрь запроса', 14, False),
        ('poligon-cat:wp:osnovy-sql-p6', 'Практикум: Подзапросы', 15, False),
        ('poligon-cat:wp:osnovy-sql-t4', 'Подзапросы: коррелированные, в FROM, EXISTS', 16, False),
        ('poligon-cat:wp:osnovy-sql-t5', 'CTE (WITH) и временные таблицы', 17, False),
        ('poligon-cat:wp:osnovy-sql-t6', 'Оконные функции: ранги, LAG/LEAD, накопительные итоги', 18, False),
        ('poligon-cat:wp:qa-manual-g9-l7', 'INSERT, UPDATE, DELETE и DDL — только в песочнице. Риски', 19, False),
        ('poligon-cat:wp:osnovy-sql-p7', 'Практикум: INSERT, UPDATE, DELETE и DDL', 20, False),
        ('poligon-cat:wp:osnovy-sql-t7', 'Транзакции: BEGIN, COMMIT, ROLLBACK, ACID', 21, False),
        ('poligon-cat:wp:osnovy-sql-t8', 'Индексы и скорость запросов: CREATE INDEX, EXPLAIN', 22, False),
        ('poligon-cat:wp:vst-it-r2-t8', 'Проектирование базы данных', 23, False),
        ('poligon-cat:wp:osnovy-sql-p8', 'Практикум: Проектирование базы данных', 24, False),
        ('poligon-cat:wp:osnovy-sql-t9', 'Нормализация и ER-диаграммы', 25, False),
        ('poligon-cat:wp:osnovy-sql-t10', 'Функции, процедуры и триггеры PostgreSQL', 26, False),
        ('poligon-cat:wp:osnovy-sql-t11', 'Итоговый проект: база данных и аналитический отчёт', 27, False),
    ]),
    ('poligon-cat:lms:tsk768:backend', 'Backend-разработчик на Python', [
        ('poligon-cat:lms:tsk1070:python-basics', 'Основы Python для новичков', 1, False),
        ('poligon-cat:lms:tsk768:backend:g1', 'Глава 1. Как устроен веб', 2, False),
        ('poligon-cat:lms:tsk768:backend:g2', 'Глава 2. Python для бэкенда', 3, False),
        ('poligon-cat:lms:tsk768:backend:g3', 'Глава 3. API: как программы разговаривают', 4, False),
        ('poligon-cat:lms:tsk768:backend:g4', 'Глава 4. Базы данных', 5, False),
        ('poligon-cat:lms:tsk768:backend:g5', 'Глава 5. FastAPI: свой API от первой строки до тестов', 6, False),
        ('poligon-cat:lms:tsk768:backend:g6', 'Глава 6. Django, Flask и выбор фреймворка', 7, False),
        ('poligon-cat:lms:tsk768:backend:g7', 'Глава 7. Запуск в прод', 8, False),
        ('poligon-cat:lms:tsk768:backend:g8', 'Глава 8. ИИ-ассистент в работе бэкендера', 9, False),
        ('poligon-cat:lms:tsk768:backend:g9', 'Глава 9. Итоговый проект', 10, False),
        ('poligon-cat:lms:tsk768:backend:g10', 'Глава 10. Карьера', 11, False),
    ]),
    ('poligon-cat:wp:kviz-razvilka', 'Подберём курс за 3 минуты', [
    ]),
    ('poligon-cat:wp:nejroseti-prepodavatel', 'Нейросети в работе преподавателя и репетитора', [
        ('poligon-cat:wp:nejroseti-prepodavatel-tema-1-rabochee-mesto', 'Рабочее место и данные учеников', 1, False),
        ('poligon-cat:wp:nejroseti-prepodavatel-tema-2-zadaniya-i-varianty', 'Задания и варианты под уровень ученика', 2, False),
        ('poligon-cat:wp:nejroseti-prepodavatel-tema-3-proverka-zadaniy', 'Проверка заданий до учеников', 3, False),
        ('poligon-cat:wp:nejroseti-prepodavatel-tema-4-obyasneniya-i-oshibki', 'Объяснения под ученика и разбор ошибок', 4, False),
        ('poligon-cat:wp:nejroseti-prepodavatel-tema-5-proverka-rabot', 'Проверка работ учеников', 5, False),
        ('poligon-cat:wp:nejroseti-prepodavatel-tema-6-materialy-uroka', 'Материалы урока', 6, False),
        ('poligon-cat:wp:nejroseti-prepodavatel-tema-7-chestnost', 'Честность: ИИ и ученики', 7, False),
        ('poligon-cat:wp:nejroseti-prepodavatel-tema-8-rutina-i-roditeli', 'Рутина и родители', 8, False),
        ('poligon-cat:wp:nejroseti-prepodavatel-tema-9-itogovyj-proekt', 'Итоговый проект', 9, False),
    ]),
    ('poligon-cat:wp:python-prodvinutyj', 'Python для своих задач', [
        ('poligon-cat:wp:glava-1-fajly-i-dannye', 'Файлы и данные', 1, False),
        ('poligon-cat:wp:glava-2-nadezhnye-programmy', 'Надёжные программы', 2, False),
        ('poligon-cat:wp:glava-3-programma-dlya-lyudej', 'Программа для людей', 3, False),
        ('poligon-cat:wp:glava-4-itogovyj-proekt', 'Итоговый проект: своя утилита', 4, False),
    ]),
    ('poligon-cat:wp:oge-z1-praktikum', 'Практикум к заданию 1 ОГЭ', [
    ]),
    ('poligon-cat:wp:oge-z2-praktikum', 'Практикум к заданию 2 ОГЭ', [
    ]),
    ('poligon-cat:wp:oge-z3-praktikum', 'Практикум к заданию 3 ОГЭ', [
    ]),
    ('poligon-cat:wp:oge-z4-praktikum', 'Практикум к заданию 4 ОГЭ', [
    ]),
    ('poligon-cat:wp:oge-z5-praktikum', 'Практикум к заданию 5 ОГЭ', [
    ]),
    ('poligon-cat:wp:oge-z6-praktikum', 'Практикум к заданию 6 ОГЭ', [
    ]),
    ('poligon-cat:wp:oge-z7-praktikum', 'Практикум к заданию 7 ОГЭ', [
    ]),
    ('poligon-cat:wp:oge-z8-praktikum', 'Практикум к заданию 8 ОГЭ', [
    ]),
    ('poligon-cat:wp:oge-z9-praktikum', 'Практикум к заданию 9 ОГЭ', [
    ]),
    ('poligon-cat:wp:oge-z10-praktikum', 'Практикум к заданию 10 ОГЭ', [
    ]),
    ('poligon-cat:lms:trainers:catalog', 'Служебный: открытые тренажёры (не назначать ученикам)', [
    ]),
]
