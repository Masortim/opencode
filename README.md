# OpenCode Portable

Сборщик **портативного Electron desktop OpenCode**: распаковать архив и запустить
`run.bat` (Windows), `run.sh` (Linux) или `run.command` (macOS).
Приложение не устанавливается; его профиль, конфигурация, база сессий и кеш
хранятся рядом с исполняемыми файлами.

Upstream: [anomalyco/opencode](https://github.com/anomalyco/opencode), версия
**v2.4.5**, MIT. Исходный репозиторий здесь содержал только `.gitattributes`,
поэтому сборщик использует официальные release-артефакты, а не отсутствующие
исходники desktop. Бинарники не коммитятся в Git.

## Собрать desktop

На **машине сборки** нужны Python 3.10+, Node.js 22.12+ и `npm ci`.
Для Windows-пакета также нужен 7-Zip; macOS-пакет собирается на macOS с `codesign`.
На **машине запуска** Python, Node, npm и 7-Zip не нужны.

```bash
npm ci --ignore-scripts

# Linux, архитектура текущей машины
bash packaging/build-portable.sh
# либо явно:
python3 packaging/build-portable.py --os linux --arch x64

# macOS (сборка на Mac; --arch x64 или arm64)
python3 packaging/build-portable.py --os darwin --arch arm64
```

Windows, PowerShell:

```powershell
npm ci --ignore-scripts
powershell -NoProfile -ExecutionPolicy Bypass -File packaging\build-portable.ps1 -Arch x64
# ARM64: -Arch arm64
```

Результат: `dist/opencode-portable-<os>-<arch>/` и архив `.zip` (Windows)
или `.tar.gz` (Linux/macOS) с отдельным файлом `.sha256`.
Каталог должен быть доступен на запись и исполнение: не запускайте приложение
прямо из ZIP, read-only тома или файловой системы с `noexec`.

**Установщик Windows никогда не запускается**, даже с `/S`: 7-Zip извлекает
NSIS payload во время сборки. На Linux извлекается только runtime из `.deb`,
без `dpkg`, root, maintainer scripts, FUSE и регистрации desktop-файлов.
На macOS поставляется `.app` с повторной ad-hoc подписью после portable-патча;
это не исходная подпись/notarization upstream. При необходимости разрешите
доверенную сборку штатными средствами безопасности macOS.

## Запустить

```bash
./run.sh                         # Electron desktop
./run.sh --cli                   # CLI/TUI (рабочая папка вызывающего терминала)
./run.sh --cli --version
./run.sh --cli debug paths        # показать реальные пути данных
./run.sh --serve                  # явно выбранный локальный web-режим
```

На Windows те же аргументы принимает `run.bat`, на Mac — `run.command`.
`portable.ini` содержит `CLI_ONLY=0|1`; явный `--cli`, `--desktop` или `--serve`
имеет приоритет. Для AI-функций нужно настроить провайдера/авторизацию и доступ
к сети. Git, shell и другие инструменты проектов используются с хост-машины.

## Что делает сборщик

1. Проверяет каждый скачанный **и кешированный** артефакт по закреплённому
   SHA-256 из GitHub Releases; npm tarball — по SHA-512 integrity.
   Версия, URL и хеши находятся в [`packaging/upstream-lock.json`](packaging/upstream-lock.json).
2. Извлекает готовое Electron-приложение и уже включённый в него CLI.
3. Применяет два небольших AST-патча к main-process JS в `app.asar`:
   - восстанавливает `XDG_*` и временные каталоги после загрузки login-shell
     environment (upstream может их перезаписать, а на Windows удаляет `XDG_STATE_HOME`);
   - отключает автоматическую регистрацию системного протокола `opencode:`.
   Патчи не зависят от минифицированных имён. Если ожидаемые места изменились,
   сборка останавливается, а не выпускает частично портативный пакет.
4. Сохраняет ASAR offsets/integrity и исходные `app.asar.unpacked`/native modules,
   убирает `app-update.yml` (этим upstream отключает desktop updater),
   а для CLI задаёт настоящий флаг v2.4.5 `OPENCODE_DISABLE_AUTOUPDATE=1`.
5. Пишет `BUILD.json` с происхождением и отчётом о патчах, лицензии, чистые
   каталоги данных и архив. Существующий пакет **не перезаписывается**.

### Структура пакета

```text
opencode-portable-linux-x64/
├── run.sh / run.command / run.bat / run.ps1
├── portable.ini / portable.kind
├── desktop.path / cli.path       # относительные пути к бинарникам
├── VERSION / BUILD.json / LICENSE / licenses/
├── bin/app/                      # Linux/Windows runtime, resources и bundled CLI
│   ├── ai.opencode               # Linux; OpenCode.exe на Windows
│   └── resources/app.asar
├── data/                         # XDG_DATA_HOME: сессии, БД, логи
├── config/                       # XDG_CONFIG_HOME: настройки и авторизация
├── cache/                        # XDG_CACHE_HOME
├── state/                        # XDG_STATE_HOME
├── desktop/                      # Electron userData / compile-cache
├── session/                      # Electron sessionData
├── tmp/                          # временные файлы приложения
└── workspace/                    # необязательное место для проектов
```

На Mac runtime находится в `bin/OpenCode.app/`.
Лаунчеры используют `OPENCODE_DESKTOP_TEST_ROOT`, который поддерживается
packaged-сборкой v2.4.5, и не переопределяют `HOME`/`USERPROFILE`.
Не запускайте внутренний `.exe`/`.app` напрямую: без лаунчера portable-окружение
не выставляется. `XDG_RUNTIME_DIR`, DISPLAY, Wayland и DBus остаются системными.
На Linux длинный путь к папке может превысить 108-байтовый лимит Unix-сокета
Chromium. В этом случае лаунчер создаёт короткую приватную ссылку в runtime/tmp
ОС на **локальный `tmp/` пакета** и удаляет её после выхода. Сами временные
файлы и сокет остаются внутри пакета; после принудительного `kill -9` ссылка
может остаться до очистки временных файлов ОС.

**Это не sandbox и не обещание «никаких следов в ОС».** SSH/Git, плагины,
выбранные проекты, системные журналы, keychain/DPAPI и действия пользователя
могут обращаться за пределы папки. Зашифрованные cookies/секреты зависят от
учётной записи/ОС: после переноса на другой компьютер может потребоваться
повторная авторизация. Для другой ОС/архитектуры нужен соответствующий пакет.

## GitHub Actions

Workflow [Portable desktop](.github/workflows/build-portable.yml) на push/PR
и `workflow_dispatch`:

- выполняет unit/integration-тесты на Linux, Windows и macOS;
- собирает настоящий desktop: Linux x64, Windows x64, macOS Apple Silicon;
- распаковывает **готовый архив** и проверяет реальные лаунчеры, пути CLI,
  web UI/JS и авторизованный API;
- запускает Electron (Linux — под Xvfb) и проверяет локальный профиль;
- на push/ручном запуске загружает проверенные архивы и SHA-256 в **draft Release**;
- сверяет размер и SHA-256 загруженных файлов с GitHub и публикует релиз
  **только после успешных проверок всех трёх платформ**;
- после публикации удаляет предыдущие релизы/теги, созданные этим workflow
  (маркер в описании + теги `portable-v<version>-r<run>-a<attempt>`).
  Посторонние релизы не затрагиваются; при ошибке старый рабочий релиз сохраняется.

Скачать: **[Releases → Latest](https://github.com/Masortim/opencode/releases/latest)**.
Actions artifacts не используются и их квота хранения не расходуется.
PR только проверяется, без публикации. Устаревшие запуски отменяются при новом
push; незавершённый черновик при сбое удаляется, а уже опубликованная версия
не удаляется до успешной замены. Текущий статус проверок виден в Actions.

## Если GitHub Release downloads заблокированы

Для native desktop нужен доступ в том числе к
`release-assets.githubusercontent.com`. При ошибке **нет молчаливой замены
на CLI/web**. Можно собрать через GitHub Actions или скачать официальный
артефакт на другой машине и передать локальный каталог:

```bash
python3 packaging/build-portable.py --os linux --arch x64 \
  --downloads /path/to/release-assets --offline
# для linux-x64 нужен opencode-desktop-linux-amd64.deb;
# остальные имена и проверяемые хеши — в packaging/upstream-lock.json
```

Явный запасной вариант без Electron, с отдельным именем пакета:

```bash
python3 packaging/build-portable.py --source npm
# dist/opencode-web-portable-linux-x64/run.sh
```

Это **browser-only**, не desktop-сборка: сервер и данные OpenCode локальны,
но профиль браузера остаётся вне portable-папки. URL и случайный пароль
печатает сам сервер; username — `opencode`. По умолчанию слушает только
`127.0.0.1`; `Ctrl+C` завершает процесс. Для фиксированного порта задайте
`OPENCODE_PORT`, например `OPENCODE_PORT=4096 ./run.sh --serve`.

## Тесты и текущая проверка

```bash
npm test
python3 scripts/verify-portable.py dist/opencode-portable-linux-x64 --web
xvfb-run -a python3 scripts/verify-portable.py dist/opencode-portable-linux-x64 --desktop
```

Проверяющий скрипт пишет тестовые данные в проверяемую папку — используйте
распакованную копию архива, а не рабочий профиль. Тесты без скачивания проверяют
env/аргументы/exit codes, пути с пробелами и Unicode, AST-патчи, совместимость
ASAR с официальным `@electron/asar`, native unpacked files, checksum failures,
защиту от archive traversal, offline-сборку на fixture и запрет перезаписи.

В ограниченном окружении разработки доступны unit-тесты и реальный CLI/web
v2.4.5 (UI, JS, auth API, пути данных). Загрузка Electron release-артефактов
в самой песочнице заблокирована, поэтому native desktop собирается и проверяется
на GitHub-hosted runners. Успешно опубликованный Release означает, что проверки
native-пакетов прошли для всех трёх платформ; один только добавленный workflow
или успешный CLI-тест этого не подтверждает.

## Обновление

Закройте приложение, сделайте резервную копию данных. Соберите новую версию
в **новый** `--output` и перенесите только `data`, `config`, `cache`, `state`,
`desktop`, `session`; не заменяйте новые `bin`, `BUILD.json` и лаунчеры старыми.
Обновление версии требует одновременно проверить/обновить `VERSION`,
`packaging/upstream-lock.json` и совместимость portable-патчей. Встроенный updater
отключён, чтобы обновление не превратило portable-копию в обычную установку.

Лицензии: [обёртка](LICENSE), [upstream OpenCode](licenses/opencode-MIT.txt).
