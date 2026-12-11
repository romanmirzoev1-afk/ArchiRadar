"""Выбор штатного режима и аргументов в терминале."""

PZK_SOURCES = (
    ("Фабрикант", "fabrikant"),
    ("S.Tender «Самолёта»", "samolet"),
    ("ЕИС", "eis"),
    ("РТС-тендер", "rts"),
)


def choose(title, options, *, exit_label="Назад"):
    print(f"\n{title}")
    choices = {}
    for number, (label, value) in enumerate(options, start=1):
        print(f"  {number}. {label}")
        choices[str(number)] = value
    print(f"  0. {exit_label}")
    while True:
        answer = input("Номер пункта: ").strip()
        if answer == "0":
            return None
        if answer in choices:
            return choices[answer]
        print("Выберите номер из списка.")


def pzk_args():
    print("\nПлощадки для поиска ПЗК")
    choices = {}
    for number, (label, source) in enumerate(PZK_SOURCES, start=1):
        print(f"  {number}. {label}")
        choices[str(number)] = source
    print("  Enter — все площадки")
    print("  0. Назад")
    while True:
        answer = input("Номера через пробел или запятую: ").strip()
        if not answer:
            return ["pzk"]
        if answer == "0":
            return None
        numbers = answer.replace(",", " ").split()
        if numbers and all(number in choices for number in numbers):
            args = ["pzk"]
            for number in dict.fromkeys(numbers):
                args.extend(["--source", choices[number]])
            return args
        print("Выберите один или несколько номеров из списка.")


def tender_args():
    source = choose("Итоги закупок по освещению", (
        ("Фабрикант", "fabrikant"),
        ("Российский аукционный дом (РАД)", "rad"),
    ))
    if source is None:
        return None
    args = ["tenders", "--source", source]
    if source == "fabrikant":
        return args
    flag = choose("Данные для проверки на РАД", (
        ("Ссылка на публичный лот", "--lot-url"),
        ("Сохранённая выдача HTML", "--search-html"),
    ))
    if flag is not None:
        prompt = "Ссылка на лот" if flag == "--lot-url" else "Путь к файлу HTML"
        value = input(f"{prompt} (Enter — назад): ").strip().strip('"')
        if value:
            return [*args, flag, value]


def site_args():
    flag = choose("Сбор с сайтов компаний", (
        ("Один сайт", "--url"),
        ("Список сайтов в CSV", "--csv"),
        ("Отчёт Excel по сохранённым данным", "--report"),
    ))
    if flag is not None:
        prompt = "Адрес сайта" if flag == "--url" else "Путь к файлу CSV"
        value = input(f"{prompt} (Enter — назад): ").strip().strip('"')
        if value:
            return [flag, value]


def contract_args():
    print("\nКонтракты ЕИС по 44-ФЗ. Пустое поле оставляет значение по умолчанию.")
    args = ["contracts"]
    for flag, prompt in (
        ("--query", "Ключевые слова"),
        ("--from", "Дата заключения с (ГГГГ-ММ-ДД)"),
        ("--to", "Дата заключения по (ГГГГ-ММ-ДД)"),
        ("--region", "Код региона заказчика из формы ЕИС"),
        ("--min-price", "Минимальная цена, руб."),
        ("--max-price", "Максимальная цена, руб."),
        ("--stage", "Статус ЕИС (Исполнение / Исполнение завершено / Исполнение прекращено / Аннулировано)"),
        ("--number", "Номер контракта"),
        ("--limit", "Сколько контрактов показать (по умолчанию 20)"),
    ):
        value = input(f"{prompt}: ").strip()
        if value:
            args.extend([flag, value])
    return args


def select_args():
    while True:
        mode = choose("ArchiRadar — меню парсера", (
            ("Открытые закупки ПЗК в Москве и МО", pzk_args),
            ("Итоги закупок по освещению", tender_args),
            ("Сбор с сайтов компаний", site_args),
            ("Заключённые контракты ЕИС (44-ФЗ)", contract_args),
        ), exit_label="Выход")
        if mode is None:
            return None
        args = mode()
        if args is not None:
            return args
