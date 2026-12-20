# Диагностика

## `ModuleNotFoundError: No module named 'mautrix'`

Образ был собран с `pip install --no-deps`, но базовый образ не содержал mautrix.
Используйте штатный `Dockerfile` и не отключайте runtime-зависимости.

## Таймаут `files.pythonhosted.org`

Это сетевая ошибка, не ошибка исходного кода. Повторите `docker compose build` без
`--no-cache`. Успешные слои останутся в кэше.

## `DuplicateKeyError` в `config.yaml`

В YAML повторяется ключ, например два блока `mau:` или `bridge:`. Объедините их в
один блок.

## `FAIL_LOGIN_TOKEN`

MAX отозвал сохранённый token. Мост уведомит management-комнату. Выполните новый
`!max login`. Диагностический лог содержит только SHA-256 fingerprint token, но не
сам token.

## `chat.exit.not.active.user`

Аккаунт уже не состоит в MAX-чате. Современная версия моста считает это успешной
локальной очисткой. Проверьте, что `portal_user` для аккаунта удалён.

## Приглашение в групповую Matrix-комнату не приходит

В management-комнате конкретного пользователя:

```text
!max syncgroups <MAX chat_id>
```

или:

```text
!max syncgroups !matrixRoomId:example.org
```

## Сообщения из группы приходят от bridge bot

Проверьте в `data/config.yaml`:

```yaml
bridge:
  group_messages_via_bot: false
```

Для существующего файла можно выполнить:

```bash
docker exec mautrix-max python tools/enable_group_ghosts.py \
  --config /opt/mautrix-max/data/config.yaml
docker restart mautrix-max
```

После перезапуска новые сообщения должны приходить от `@max_<id>:домен` с именем
и аватаром автора; в логе будет `relay=False`. Уже доставленные сообщения
остаются от bridge bot. Если новые всё ещё приходят от бота, проверьте, что
контейнер пересобран из обновлённого исходника и что используется именно
смонтированный `data/config.yaml`.

## В Synapse появились тысячи `@max_*`

Это ожидаемо при обычном режиме с отдельными авторами. Если регистрация такого
количества ghost нежелательна, явно включите relay:

```yaml
bridge:
  group_messages_via_bot: true
```

Новые участники групп не будут регистрироваться как ghost, но все сообщения будут
приходить от bridge bot. Для аудита старых аккаунтов в этом режиме используйте
`tools/max_ghost_cleanup.py`. По умолчанию он работает в режиме dry-run; не
деактивируйте ghost, которые используются как авторы групп.

## Видео приходит, но не воспроизводится

Проверьте наличие FFmpeg:

```bash
docker exec mautrix-max ffmpeg -version | head -1
```

В логе должны быть `application/dash+xml` и `MAX DASH video remuxed`. Согласуйте
`bridge.media.max_size` с лимитом Synapse.

## Реакция из MAX не появляется в Matrix

Проверьте в логе `MAX reaction snapshot` и `MAX -> Matrix reaction`. Мост
обрабатывает входящие снимки MAX, включая удаление реакции. Постоянный polling
не используется.

## Файл MAX не появляется в Matrix из-за ошибки сертификата

Если в логе для `fd*.oneme.ru` есть `unable to get local issuer certificate`,
проверьте доверие внутри контейнера:

```bash
docker exec mautrix-max python tools/check_media_tls_live.py
```

Ожидается `TLS verified` для `fd2.oneme.ru` и `a.oneme.ru`. Проверка выполняет
только TLS-рукопожатия. Файлы, которые не скачались до исправления, нужно
переслать заново.

## Голосовое из Matrix приходит в MAX файлом `Voice message.ogg`

Убедитесь, что установлена сборка с `0.13.2+voice.1` или новее:

```bash
docker exec mautrix-max python -c "import mautrix_max; print(mautrix_max.__version__)"
```

При отправке голосового из Matrix в логе должно быть `Matrix voice -> MAX native`.
Если вместо этого есть предупреждение `cannot be sent as a native MAX voice`,
клиент прислал не Ogg/Opus; мост сохранил сообщение как обычный файл.

## Голосовое из MAX приходит в Matrix обычным аудиофайлом

В новом событии должны быть поля `org.matrix.msc3245.voice` и
`org.matrix.msc1767.audio`. Ранее доставленные события не изменяются — отправьте
голосовое из MAX заново. В группах с явным relay через bridge bot голосовые
намеренно остаются обычным аудио, чтобы не потерять имя автора в префиксе.
Подробности: [voice-messages.md](voice-messages.md).

## Не обновляется картинка группы или канала

Убедитесь, что установлена сборка с `0.13.2+groupavatars.1` или новее:

```bash
docker exec mautrix-max python -c "import mautrix_max; print(mautrix_max.__version__)"
```

Новый аватар устанавливается при `chat_update`, входе в MAX и первом сообщении
старой комнаты. Для ручной сверки выполните `!max syncgroups` или
`!max syncgroups <chat_id>`. Если MAX не отдал иконку, в логе будет
`Не удалось синхронизировать аватар MAX-группы`; при следующем событии мост
повторит попытку. Подробнее: [group-avatars.md](group-avatars.md).

## Не удаётся переименовать личную комнату или сменить её аватар

Владелец личной комнаты должен иметь уровень прав администратора 100. Проверьте
версию моста:

```bash
docker exec mautrix-max python -c "import mautrix_max; print(mautrix_max.__version__)"
```

В сборке `0.13.2+dmadmins.1` права новым комнатам выдаются при создании, а
старым — при запуске моста или следующем сообщении. В логе ищите
`Владелец личной Matrix-комнаты получил права администратора`. Если есть
предупреждение `Не удалось выдать права администратора`, проверьте, что ghost
контакта всё ещё состоит в комнате и имеет права администратора.
Подробнее: [dm-admins.md](dm-admins.md).

## Упоминание в MAX не вызывает уведомление в Matrix

Убедитесь, что установлена сборка с `0.13.2+mentions.1` или новее, а сообщение
отправлено после обновления заново. В Matrix у комнаты должен быть режим
**«Упоминания и ключевые слова» / Mentions only**, а не полный **Mute**
(полное отключение звука подавляет и упоминания). На Synapse должен быть
включён стандартный push rule `.m.rule.is_user_mention`.

В логе моста ищите `MAX mention mapped to Matrix users`. Если строка есть, но
уведомления нет, проверьте push rules и настройки уведомлений вашего
Matrix-клиента. Подробнее: [mentions.md](mentions.md).
