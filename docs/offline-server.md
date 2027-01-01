# ELUNAVI на Ubuntu из готового архива

В комплект входят образ Linux x86-64, файл Compose и шаблон `.env`.
Распакуйте архив на сервере в отдельный каталог. Для установки с нуля
из этого каталога выполните:

```bash
sudo docker image load -i elunavi-image.tar.gz
test -e .env || install -m 600 .env.example .env
mkdir -p -m 700 data
sudo docker compose run --rm --no-deps --pull never --entrypoint python api -m backend.app.initialize
sudo docker compose up -d --no-build --pull never --wait --wait-timeout 120
```

Введите пароль первого владельца в ответ на запрос и откройте сайт.
Проверьте `curl -fsS http://127.0.0.1:18081/health`. Если меняете путь
`ELUNAVI_DATA_DIR`, создайте именно указанный в `.env` каталог. Для
запуска с подготовленной базой разместите в нём `schedule.db` и
пропустите инициализацию. Проверьте ревизию базы перед обновлением
существующей установки.

С другого компьютера можно подключиться через SSH-туннель к порту 18081.
Настройка Nginx, HTTPS и перенос SQLite описаны в
[серверной инструкции](https://github.com/zeqnmap/schedule_system/blob/main/docs/server-deploy.md).
