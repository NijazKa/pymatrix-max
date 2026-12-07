# Публикация релиза

Исходники и изменения сначала фиксируются в `main`. Раздел GitHub Releases
обновляется отдельно: для него нужны новый тег и запись релиза. Push в `main`
сам по себе не меняет последний опубликованный релиз.

Перед публикацией проверьте, что версия совпадает в `pyproject.toml`,
`mautrix_max/__init__.py`, `CHANGELOG.md` и заметках `docs/releases/`.

```bash
python tools/check_release.py
python tools/check_pymax250.py
python tools/check_heic.py
python tools/check_reactions.py
python tools/check_media_tls.py
git status --short
```

После успешного CI создайте тег на коммите релиза и отправьте его:

```bash
git tag -a v0.13.2 -m "pymatrix-max v0.13.2"
git push origin main
git push origin v0.13.2
```

Тег запускает сборку Docker-образа в GHCR по workflow
`.github/workflows/docker-publish.yml`. Создайте GitHub Release из тега
`v0.13.2`, вставив текст `docs/releases/v0.13.2.md`, или используйте GitHub CLI:

```bash
gh release create v0.13.2 \
  --title "pymatrix-max v0.13.2" \
  --notes-file docs/releases/v0.13.2.md
```

Исходный архив GitHub создаёт из тега автоматически. Каталог `data/`, токены,
сессии MAX, резервные копии и полные диагностические логи не публикуются.
