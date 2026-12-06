# M3: запуск, проверки и демонстрация

## Чистый запуск

Нужны Git, Docker Desktop с Linux Engine и Compose v2. Откройте PowerShell
в чистой копии кандидата `ek3`. Порты по умолчанию: `127.0.0.1:8000` и `127.0.0.1:5433`.

```powershell
git clone --branch ek3 https://github.com/RealSigma1/Team-0607.git DrivePoint-EK3
cd DrivePoint-EK3
```

Создайте `.env` один раз средствами PowerShell (Python на хосте для этого не нужен):

```powershell
if (Test-Path -LiteralPath .env) { throw 'Сохраните существующий .env' }
$m3Rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
$m3Bytes = New-Object byte[] 48
$m3Rng.GetBytes($m3Bytes)
$m3Secret = [Convert]::ToBase64String($m3Bytes)
$m3Rng.GetBytes($m3Bytes)
$m3Password = [Convert]::ToBase64String($m3Bytes)
$m3Rng.Dispose()
[IO.File]::WriteAllText((Join-Path $PWD '.env'), "DJANGO_SECRET_KEY=$m3Secret`nDB_PASSWORD=$m3Password`n", [Text.UTF8Encoding]::new($false))
docker compose -p drivepoint up --build -d --wait
docker compose -p drivepoint exec app python manage.py seed_m3_demo
```

Введите новый учебный пароль в терминале. Команда выводит логины двух клиентов,
диспетчера и ID текущей брони, но не пароль. `/health/` должен вернуть 200 и
`status=ok`; `/` — каталог. Сохраните исходный `.env`: смена файла не меняет
пароль уже инициализированного PostgreSQL volume.

Для инструментов M3 на хосте требуется Python 3.12+ со стандартной библиотекой.
Не устанавливайте Django на хост только ради запуска контейнерного стенда.
Команды `python scripts/...` используют Python на хосте со стандартной библиотекой.

Если порты заняты, перед запуском задайте `DRIVEPOINT_HTTP_PORT` и
`DRIVEPOINT_DB_PORT` в окружении. DAST обращается к `app:8000` внутри сети Compose.
Публичное размещение этого учебного `runserver` не предусмотрено.

## Показ за две минуты

1. Откройте `http://127.0.0.1:8000/login/`, войдите как `client_a` из вывода.
2. Личный кабинет → «Мои бронирования» → «Начать аренду» → подтвердить POST.
3. В аренде выберите «Завершить аренду». Значение 999 отклоняется; значение
   1050 переводит машину на осмотр (начальный одометр учебной машины — 1000).
4. Выйдите. Войдите диспетчером → раздел диспетчера → подтверждение возврата.
   Укажите 1050, доступность и описание осмотра. Аренда завершена.
5. Во втором браузере под `client_b` покажите 404 при обращении к чужой аренде
   и 403 при попытке подтверждения возврата. Повтор перехода даёт 409.

Это короткий показ аренды на учебной фикстуре. Полный сценарий начинается
с поиска и создания брони через личный кабинет: [инструкция M2](M2.md).
Будущий интервал указывается в UTC; начать аренду можно после его наступления.

## Автоматические проверки

```powershell
docker compose -p drivepoint exec -T app python manage.py check
docker compose -p drivepoint exec -T app python manage.py makemigrations --check --dry-run
docker compose -p drivepoint exec -T app python manage.py test fleet -v 2
python scripts/verify_m3.py --project drivepoint --output reports/m3/verification.json
python scripts/verify_m3.py --clean --output reports/m3/clean-stand.json
python scripts/dast.py --project drivepoint --output reports/m3/dast-after
```

`--clean` проверяет **зафиксированный HEAD** из Git-архива, создаёт отдельные
сеть и пустую БД, использует порты 18083/15433, выполняет тесты и HTTP-путь
обеих ролей, затем удаляет только свой временный стенд. Незакоммиченные правки
в архив не входят. Обычный стенд `drivepoint` сохраняется.

DAST запускает закреплённый по digest ZAP, явно заданные HTTP-запросы через
прокси и пассивные правила. API опубликован только на loopback:18090 на время
прогона. Пароли генерируются на запуск, передаются через stdin, cookie удаляются
из сохраняемого отчёта. Конфигурация: [scope](../zap/scope.json).
Для занятого порта используйте `--port 18091`.

Отчёт содержит commit, состояние дерева, SHA256 исходных файлов (LF), образ,
версию и правила ZAP, подтверждение прохождения запросов через прокси,
роли/методы/маршруты/HTTP-результаты. Код завершения 0 означает выполнение
заявленных проверок, а не отсутствие остаточных рисков или допуск всего продукта.

## Ограничения и завершение

Нельзя переносить этот DAST на чужие адреса. Не выполняются активное
сканирование, фаззинг и оценка внешнего TLS. Поиск, создание и отмена M2, а также форма
состояния машины включены в явную область проверки. Обнаруженные пробелы сохраняются в [реестре](../FINDINGS.md).

```powershell
docker compose -p drivepoint stop
```

Актуальный кандидат, образ и результаты всех классов проверок указаны
в [решении о выпуске](../RELEASE_DECISION.md).
