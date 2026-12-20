# Аудит старых ghost-пользователей в relay-режиме

В обычном режиме мост намеренно создаёт `@max_*` для авторов групповых сообщений,
поэтому такие аккаунты нельзя считать неиспользуемыми. Этот инструмент относится
к явному relay-режиму (`bridge.group_messages_via_bot: true`): в нём новые
участники групп не регистрируются, а старые ghost-аккаунты могут остаться от
предыдущих версий. Не запускайте массовую деактивацию при обычном режиме.

Инструмент `tools/max_ghost_cleanup.py` по умолчанию выполняет только dry-run.

В Docker:

```bash
docker exec -i mautrix-max python - \
  < tools/max_ghost_cleanup.py
```

Для проверки через Synapse Admin API передайте admin token через переменную среды:

```bash
docker exec \
  -e SYNAPSE_ADMIN_TOKEN='SECRET' \
  -i mautrix-max \
  python - \
  < tools/max_ghost_cleanup.py
```

Деактивировать конкретный проверенный MAX ID:

```bash
docker exec \
  -e SYNAPSE_ADMIN_TOKEN='SECRET' \
  -i mautrix-max \
  python - --max-id 123456789 --deactivate --yes \
  < tools/max_ghost_cleanup.py
```

Инструмент не изменяет SQL-базу Synapse напрямую. Он проверяет `appservice_id`,
наличие личного portal и memberships через Admin API. Исторические Matrix-события
после деактивации не удаляются.
