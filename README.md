# bitgn-challenge

Решение для соревнования **BITGN PAC (Prompted Agent Challenge)** — попало в **топ-10** из всех присланных решений.

Репозиторий содержит:

- `my-agent/` — основной агент (первая версия).
- `my-agent-v2/` — улучшенная версия агента, на которой получен топ-10 результат.
- `sample-agents/` — стартовые шаблоны / образцы агентов от организаторов.
- `challenges/` — описание задач, правила соревнования, рубрики оценки и handbook.
- `presentation.html`, `presentation-speech.md`, `slides-cheatsheet.md` — материалы публичной презентации решения.
- `community-stream-script.md` — сценарий community-стрима про решение.
- `plan-review-corrections.md`, `pac1-py-async-run-session-brief.md` — рабочие заметки по ходу разработки.

## Запуск

В `my-agent/` и `my-agent-v2/` есть `run.sh`, `Makefile` и `pyproject.toml` (управление зависимостями через `uv`).

Перед запуском нужно создать `.env` рядом с `run.sh` со своими ключами:

```
BITGN_API_KEY_1=...
OPENAI_API_KEY_1=...
```

(`.env` намеренно не закоммичен — см. `.gitignore`.)
