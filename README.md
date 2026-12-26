# OpenCode Portable for Windows

Сборщик **портативного Windows x64 Electron desktop OpenCode**. Распакуйте ZIP
целиком в доступную для записи папку и запустите `run.bat`. Установка не
выполняется; настройки, сессии, база данных и кэш находятся рядом с приложением.
Сборка использует официальный релиз [anomalyco/opencode](https://github.com/anomalyco/opencode)
из `VERSION`/`packaging/upstream-lock.json` (на момент этого изменения —
**v2.4.5**). Другие ОС, архитектуры и browser-only пакеты не собираются.

## Автообновление

Обновления следуют за официальными релизами `anomalyco/opencode` на двух уровнях:

1. **Уже скачанная портативная копия обновляет сама себя.** Лаунчер `run.bat`
   перед запуском (для desktop и голого `--cli`, не чаще раза в
   `UPDATE_CHECK_INTERVAL_HOURS` из `portable.ini`, по умолчанию 24 часа) проверяет
   последний релиз этого репозитория и, если портативная сборка новее (выше
   версия upstream или тот же upstream с номером сборки больше в теге
   `portable-vX.Y.Z-rN-aM`), скачивает
   ZIP и его `.sha256`, сверяет контрольную сумму, digest и размер ассета в
   GitHub API, после чего заменяет на месте только программные файлы
   (с откатом из бэкапа при сбое обмена). Каталоги
   `data/config/cache/state/desktop/session/tmp/workspace` и `portable.ini`
   не трогаются, поэтому сессии, настройки и выбранные параметры сохраняются.
   Отключение: `AUTOUPDATE=0` в `portable.ini`, `--no-update` для одного запуска
   или `OPENCODE_PORTABLE_NO_AUTOUPDATE=1`; принудительная проверка —
   `run.bat --update` или `update.bat` (без запуска приложения). Скриптовые
   вызовы CLI с аргументами и `--serve` фоновую проверку не запускают, а
   недоступность сети не мешает запуску текущей версии. Собственный updater
   Electron по-прежнему отключён; портативный пакет обновляет `update.ps1`.
   Копии, скачанные до появления этого механизма, имеют старый лаунчер без
   обновляльщика: их нужно один раз скачать заново, дальше каждый релиз
   обновляется сам (см. «сообщение о переходе» в примечаниях к новому релизу).
2. **Релизы портативной сборки собираются автоматически вслед за официальными.** Workflow
   [`.github/workflows/auto-update.yml`](.github/workflows/auto-update.yml)
   каждые 6 часов (и вручную через `workflow_dispatch` с `dry_run`) запускает
   `scripts/check-upstream.py`: он берёт latest stable релиз
   `anomalyco/opencode`, проверяет ассет `opencode-desktop-win-x64.exe` и его
   sha256 digest из API и, если версия новее закреплённой, обновляет
   `VERSION` + `packaging/upstream-lock.json`, коммитит это ботом в `main` и
   запускает обычный проверенный `build-portable.yml`, который собирает,
   тестирует и публикует новый портативный релиз. Всё fail-closed: draft/
   prerelease, потерявшийся ассет, неожиданный URL, отсутствие digest или
   смена хеша той же версии останавливают процесс без изменения пина, а если
   новый upstream-бандл не подойдёт под portable-патчи, сборка упадёт и
   предыдущий портативный релиз останется последним.

## Сборка

На машине сборки нужны Python 3.10+, Node.js 22.12+, npm и 7-Zip.
Установщик OpenCode **не запускается**: 7-Zip только извлекает NSIS payload.

В PowerShell из корня репозитория:

```powershell
npm ci --ignore-scripts
powershell -NoProfile -ExecutionPolicy Bypass -File packaging\build-portable.ps1
```

Или напрямую:

```powershell
python packaging\build-portable.py
```

Итог: `dist/opencode-portable-windows-x64/`, архив
`dist/opencode-portable-windows-x64.zip` и контрольная сумма `.sha256`.
Существующий результат никогда не перезаписывается; для новой сборки укажите
другой каталог через `-Output` в PowerShell или `--output` в Python.

Для offline-сборки поместите официальный `opencode-desktop-win-x64.exe` в
отдельную папку и передайте её сборщику. Контрольная сумма проверяется и для
скачанного, и для кешированного файла:

```powershell
python packaging\build-portable.py --downloads C:\release-assets --offline
```

Хеш и URL закреплены в `packaging/upstream-lock.json`. Если загрузка с GitHub
недоступна, сборка остановится с ошибкой, а не создаст неполный или другой тип
пакета. Вручную поднять пин до последнего официального релиза можно командой
`python scripts/check-upstream.py --apply` и коммитом обоих файлов (обычно это
делает бот из `auto-update.yml`); без `--apply` скрипт только сообщает, новее
ли upstream.

## Запуск

```powershell
run.bat                         # Electron desktop (с фоновой проверкой обновления)
run.bat --cli                   # CLI/TUI в текущей рабочей папке
run.bat --cli --version
run.bat --cli debug paths
run.bat --serve                 # явно запустить локальный web-сервер
run.bat --update                # проверить обновление сейчас, затем запустить
run.bat --no-update             # пропустить проверку обновления в этом запуске
update.bat                      # проверить/применить обновление без запуска
```

Также можно запустить `run.ps1`. Для AI-функций настройте провайдера и
авторизацию; нужен доступ к сети. Git, SSH, shell и инструменты проектов
используются с хост-машины.

Портативная папка не является sandbox: внешние программы и проекты не
виртуализируются. Windows DPAPI может привязать часть учетных данных к аккаунту
или компьютеру; после переноса может потребоваться повторный вход.

## Состав сборки и проверки

Сборщик извлекает официальный Windows x64 Electron payload, проверяет fuse
целостности ASAR, применяет AST-патчи portable-переменных окружения, заменяет
устаревший positional `console-message` listener Electron на объект события и
отключает регистрацию системного протокола `opencode:`. Updater feed Electron
удаляется (вместо него работает самообновляльщик лаунчера `update.ps1`, см.
«Автообновление»). Неизменённые файлы ASAR, native modules и остальной runtime
сохраняются. Каждый пакет содержит `BUILD.json` с версией, источником, хешем,
отчётом о патчах и параметрами автообновления, лицензию и отдельные каталоги
для пользовательских данных.

```powershell
npm test
python scripts/verify-portable.py dist\opencode-portable-windows-x64 --desktop
```

CI выполняет тесты на Windows, распаковывает готовый ZIP и запускает настоящий
CLI и Electron для проверки профиля. Публикуется только Windows x64 ZIP с
проверенной контрольной суммой. Бинарные файлы и пользовательские данные в Git
не коммитятся.
