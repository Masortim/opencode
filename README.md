# OpenCode Portable for Windows

Сборщик **портативного Windows x64 Electron desktop OpenCode**. Распакуйте ZIP
целиком в доступную для записи папку и запустите `run.bat`. Установка не
выполняется; настройки, сессии, база данных и кэш находятся рядом с приложением.
Сборка использует официальный релиз [anomalyco/opencode](https://github.com/anomalyco/opencode)
**v2.4.5**. Другие ОС, архитектуры и browser-only пакеты не собираются.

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
пакета.

## Запуск

```powershell
run.bat                         # Electron desktop
run.bat --cli                   # CLI/TUI в текущей рабочей папке
run.bat --cli --version
run.bat --cli debug paths
run.bat --serve                 # явно запустить локальный web-сервер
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
отключает регистрацию системного протокола `opencode:`. Updater feed удаляется. Неизменённые
файлы ASAR, native modules и остальной runtime сохраняются. Каждый пакет содержит
`BUILD.json` с версией, источником, хешем и отчётом о патчах, лицензию и отдельные
каталоги для пользовательских данных.

```powershell
npm test
python scripts/verify-portable.py dist\opencode-portable-windows-x64 --desktop
```

CI выполняет тесты на Windows, распаковывает готовый ZIP и запускает настоящий
CLI и Electron для проверки профиля. Публикуется только Windows x64 ZIP с
проверенной контрольной суммой. Бинарные файлы и пользовательские данные в Git
не коммитятся.
