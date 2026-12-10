"""
Разовый перенос пользователей и кэша расписания из старого state.json
(репозиторий Verek0n/school-schedule-state) в базу Cloudflare D1.

Запускается вручную: вкладка Actions → «Migrate state to Cloudflare» → Run workflow.
Повторный запуск безопасен: записи просто перезапишутся теми же данными.
"""
import base64
import json
import os

import requests

STATE_REPO = "Verek0n/school-schedule-state"
STATE_URL = f"https://api.github.com/repos/{STATE_REPO}/contents/state.json"

WORKER_URL = os.environ["WORKER_URL"].rstrip("/")
API_SECRET = os.environ["API_SECRET"]
STATE_TOKEN = os.environ["STATE_TOKEN"]


def main():
    response = requests.get(
        STATE_URL,
        headers={
            "Authorization": f"Bearer {STATE_TOKEN}",
            "Accept": "application/vnd.github+json",
        },
        timeout=30,
    )
    response.raise_for_status()
    state = json.loads(base64.b64decode(response.json()["content"]).decode("utf-8"))
    print(f"Прочитан state.json: пользователей {len(state.get('users', {}))}")

    response = requests.post(
        f"{WORKER_URL}/api/import",
        headers={"Authorization": f"Bearer {API_SECRET}"},
        json=state,
        timeout=60,
    )
    print(response.status_code, response.text)
    response.raise_for_status()
    print("Перенос завершён.")


if __name__ == "__main__":
    main()
