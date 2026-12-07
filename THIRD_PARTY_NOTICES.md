# Сторонние компоненты

## PyMax

Каталог `vendor/pymax` содержит PyMax (`maxapi-python`) версии 2.5.0.

- исходный проект: https://github.com/MaxApiTeam/PyMax
- авторское право: Copyright (c) 2025 ink-developer
- лицензия: MIT, полный текст в `vendor/pymax/LICENSE`

Vendored-копия включается в wheel `pymatrix-max`. Три локальных изменения описаны
в [`vendor/pymax/BRIDGE_PATCHES.md`](vendor/pymax/BRIDGE_PATCHES.md):

- резервный разбор динамического CDN-хоста и относительного URL видео;
- приём ссылок на ответы и пересылку, содержащих только ID сообщения;
- обработка событий с `Command.EVENT` наряду с `Command.REQUEST`.

Исправления контактов без ID, форматов загрузки фото, числовых ID реакций и
механизма авторизации входят в upstream PyMax 2.5.0.

При обновлении PyMax эти изменения необходимо переносить и повторно тестировать.

## mautrix-python

Мост использует `mautrix-python` как внешний пакет. Проект распространяется по
MPL-2.0; условия лицензии и авторство см. в репозитории:
https://github.com/mautrix/python.

## FFmpeg

Docker-образ устанавливает FFmpeg из системного репозитория Debian. Лицензирование
конкретной сборки зависит от включённых компонентов дистрибутива Debian.
