# 1С:БСП Skill

Скил для AI-агента, который помогает применять 1С:БСП 3.1.11 в прикладной
разработке: выбирать реальные общие модули и методы, учитывать контекст
исполнения, отличать стабильный API от служебного и не выдумывать интерфейсы.

## Установка и обновление

Одна и та же команда подходит и для первой установки, и для обновления. По
умолчанию скил устанавливается для Claude Code в `~/.claude/skills/bsp`.

### Linux и macOS

```bash
curl -fsSL https://raw.githubusercontent.com/brake71/1c-ssl-skills/main/install.sh | bash
```

Для других агентов:

```bash
# Codex: ~/.agents/skills/bsp
curl -fsSL https://raw.githubusercontent.com/brake71/1c-ssl-skills/main/install.sh | bash -s -- --agent codex

# OpenCode: ~/.config/opencode/skills/bsp
curl -fsSL https://raw.githubusercontent.com/brake71/1c-ssl-skills/main/install.sh | bash -s -- --agent opencode

# Произвольный каталог skills
curl -fsSL https://raw.githubusercontent.com/brake71/1c-ssl-skills/main/install.sh | bash -s -- --target /path/to/skills
```

Чтобы установить конкретный тег или коммит, передайте `--ref`:

```bash
curl -fsSL https://raw.githubusercontent.com/brake71/1c-ssl-skills/main/install.sh | bash -s -- --ref v0.17
```

Если не хочется выполнять загруженный код через pipe, сначала сохраните и
просмотрите установщик:

```bash
curl -fsSLO https://raw.githubusercontent.com/brake71/1c-ssl-skills/main/install.sh
less install.sh
bash install.sh --agent codex
```

### Windows PowerShell

Для Claude Code:

```powershell
irm https://raw.githubusercontent.com/brake71/1c-ssl-skills/main/install.ps1 | iex
```

Для Codex, OpenCode или произвольного каталога параметры удобнее передать
сохранённому скрипту:

```powershell
irm https://raw.githubusercontent.com/brake71/1c-ssl-skills/main/install.ps1 -OutFile install.ps1
.\install.ps1 -Agent Codex
.\install.ps1 -Agent OpenCode
.\install.ps1 -Target C:\path\to\skills
.\install.ps1 -Agent Codex -Ref v0.17
Remove-Item .\install.ps1
```

В pipe-варианте параметры задаются переменными окружения:

```powershell
$env:SKILLS_AGENT = 'Codex'
irm https://raw.githubusercontent.com/brake71/1c-ssl-skills/main/install.ps1 | iex
Remove-Item Env:SKILLS_AGENT
```

Установщики загружают указанный git ref, проверяют наличие `SKILL.md` и
атомарно заменяют только каталог `bsp`. Остальные пользовательские скилы не
затрагиваются.

### Из релиза или клона

GitHub Release содержит архивы `bsp-skill-vX.Y.zip` и
`bsp-skill-vX.Y.tar.gz`. Внутри — `skills/bsp/`, `install.sh` и `install.ps1`.
Каталог `skills/bsp` можно вручную скопировать в каталог скилов агента;
установщики поддерживают локальный источник без обращения к сети:

```bash
bash install.sh --source . --agent codex
```

```powershell
.\install.ps1 -SourceDirectory . -Agent Codex
```

Из клона:

```bash
git clone https://github.com/brake71/1c-ssl-skills.git
cp -r 1c-ssl-skills/skills/bsp ~/.claude/skills/
```

## Состав

Репозиторий поставляет один umbrella-скил `skills/bsp/`:

- `SKILL.md` — маршрутизатор по задачам в UTF-8;
- `references/` — 33 тематических справочника со сценариями, сигнатурами,
  примерами и антипаттернами;
- `scripts/bsp_api.py` — проверка методов, регионов и диапазонов строк по XML-выгрузке
  конфигурации БСП.

Reference-файлы не являются отдельными скилами. Агент сначала загружает
`bsp/SKILL.md`, затем выбирает основной reference, а для сквозной задачи читает и нужные
связанные разделы. Скил рассчитан на
БСП 3.1.11; для другой версии сигнатуры и стабильность API нужно перепроверять
по исходникам соответствующей поставки.

Основные инструкции написаны по-английски, справочники и BSL-имена — по-русски;
ответ остаётся на языке пользователя. На Windows инструкции скила предлагают
native `rg` или Python с UTF-8 stdout: `Get-Content -Encoding UTF8` задаёт только
кодировку входа, но не гарантирует UTF-8 в выводе инструменту агента. Глобальные
настройки оболочки установщики не меняют.

## Проверка API по исходникам

Скрипт принимает обязательный путь к корню выгрузки конфигурации с каталогом
`CommonModules/`:

```bash
python -X utf8 skills/bsp/scripts/bsp_api.py method СообщитьПользователю --src src/cf
python -X utf8 skills/bsp/scripts/bsp_api.py module ОбщегоНазначения --src src/cf
python -X utf8 skills/bsp/scripts/bsp_api.py modules --src src/cf
```

Выгрузка `src/cf/` не распространяется с репозиторием. Без неё
reference-файлы остаются пригодны для использования, но факты нельзя
дополнительно подтвердить скриптом.

## Разработка и проверки

```bash
python3 -m unittest discover -s tests -v
python3 ci/validate_key_methods.py --coverage-only
python3 ci/validate_key_methods.py --src src/cf
python3 ci/check_critical_examples.py
python3 ci/run_skill_evals.py --dry-run --bsl-src tests/fixtures/cf
python3 ci/run_skill_evals.py --dry-run --bsl-src tests/fixtures/cf \
  --cases evals/activation-cases.json --reference-matrix evals/activation-reference-matrix.json
```

CI также проверяет компиляцию скриптов, обязательность `--src`, покрытие
references и локальные smoke-тесты обоих установщиков. Проверка
`check_critical_examples.py` отдельно контролирует код четырёх рискованных
BSL-примеров (RLS, обновление, файлы, прогресс); это проверка конкретных
контрактов, а не компиляция модулей 1С. Полная семантическая проверка API
требует локальную выгрузку БСП и поэтому выполняется перед релизом локально.

### Релизный кандидат без публикации

Сборщик читает содержимое Git-дерева, а не рабочий checkout: окончания строк
Windows, незакоммиченные изменения и Python cache не меняют архивы. Для новой
ревизии сначала сохраните изменения в локальном коммите или явно передайте
подготовленное Git-дерево через `--ref`. Тег и сеть для сборки не нужны:

```bash
python ci/build_release.py --ref HEAD --version v0.17 --output-dir .tmp/v0.17-candidate
```

Выходной каталог должен быть новым. В нём — ZIP, tar.gz, распакованный
`extracted/` и `manifest.json` с исходным деревом, хешами файлов/архивов и
fingerprint скила. Архивы содержат только `skills/bsp`, `install.sh` и
`install.ps1`; workflow выпуска использует тот же сборщик. `.gitattributes`
фиксирует LF для поставки, а fingerprint сортирует относительные POSIX-имена
одинаково на Windows и Linux.

Перед публикацией проверьте установку из `extracted/` обоими упакованными
установщиками в локальный путь с пробелами. Сверьте fingerprint и состав
`extracted/skills/bsp` со скилом, проверенным в 3× прогоне, а runner и corpora —
с отчётами; при одинаковых байтах повторять полный прогон из архива не нужно.
При изменении скила или критериев оценки понадобится новая frozen проверка.
Сборка и проверки не создают тег и не публикуют релиз.

Результаты опубликованного v0.14: [проверка скачанных архивов и релиза](reports/bsp-skills/v0.14-published-verification.md), [качество кандидата и ограничения](reports/bsp-skills/v0.14-release-candidate-readiness.md). История v0.13 — [проверка готовности](reports/bsp-skills/v0.13-release-readiness.md).

### Поведенческий RED/GREEN-тест

Статические проверки подтверждают содержимое справочников, но не активацию
скила и качество ответа агента. Для этого используются корпус
`evals/cases.json`, машинно проверяемая матрица
`evals/reference-matrix.json` (`reference → eval case IDs`) и Pi CLI.
Пустой список в матрице явно фиксирует пробел поведенческого
покрытия; dry-run проверяет точное соответствие матрицы корпусу и всем 33
reference-файлам. Это преимущественно guided-корпус. Отдельные задания для
самостоятельной активации и отрицательных границ лежат в
`evals/activation-cases.json` с собственной
`evals/activation-reference-matrix.json`; их результаты нельзя складывать с
основным gate в одну метрику.

По [карте подсистем](skills/bsp/references/fundamentals.md#карта-подсистем)
описан хотя бы один сценарий для 64 из 70 подсистем БСП 3.1.11.
Guided-корпус содержит 45 сценариев и покрывает 33/33 references.
Activation-корпус содержит 19 сценариев и покрывает 11/33 references.
Сквозная задача может объявить `secondary_references` в дополнение к
основному `reference`: матрица должна перечислить её во всех заявленных
разделах, а GREEN должен успешно прочитать **каждый** файл. В execution
сохраняются `reference_reads` и `reference_evidence_by_file`; агрегированный
`expected_reference_read` истинный только при чтении всех ожидаемых файлов.
Успешный ответ или listing не заменяют чтения; неуспешный read не засчитывается.
Охват корпуса не доказывает качество всех 33 справочников.
`required_syntax_patterns` проверяет связанные условия на синтаксисе одного
BSL-фрагмента без комментариев и строковых литералов; в RLS-сценарии отказ
и сообщение требуются в ветке запрета. Для заявленного сценария с одним
блоком `Если` проверяемый fence допускает ровно один `Если`, без вложенных
условий и `ИначеЕсли`; обёртка процедуры, комментарии и строковые литералы
не мешают. Дополнительные условия в засчитываемом fence консервативно
отклоняются, даже если они работоспособны; это не ограничение всех fences
ответа. Это ограниченный критерий, не универсальный анализ
исполнения BSL и не доказательство отсутствия иных ошибочных эффектов.
В сквозном сценарии также отвергается наблюдаемый неверный вариант:
проверяемая ссылка передана как ключ сообщения о поле текущей формы.
Это bounded regression, не полная проверка аргументов и типов сообщения.

В сценарии классификаторов `error_handling_rule` проверяет действительную
обработку `КодОшибки` после указанного `source_call` в одном BSL-фрагменте.
Пустой код и `ОбновлениеНеТребуется` не должны приводить к исключению.
Ограниченный анализ поддерживает присваивания, aliases и ветвления
`Если`/`ИначеЕсли`/`Иначе`; он не исполняет BSL и не заменяет компилятор.
Комментарии, строки-заглушки и отдельный фрагмент с обработчиком не служат
свидетельством обработки. Неподдерживаемые условия и управляющие конструкции
не объявляются проверенными. Результат виден в `error_handling_rule_passed`
и учитывается в числе выполненных требований.

Для живого прогона нужен Pi (проверено на 1.10.0) без thinking.
Задайте локально `BSP_EVAL_MODEL` в формате `provider/model` или передайте
`--model provider/model`. Выбранный профиль фиксируется в отчёте и проверяется
по фактическим событиям Pi; dry-run не требует модели.
Запускайте из корня репозитория, но передавайте отдельный нейтральный
consumer-каталог **вне checkout**, без выгрузки и данных разработчика:

```bash
consumer=$(mktemp -d "${TMPDIR:-/tmp}/bsp-consumer.XXXXXX")
python3 ci/run_skill_evals.py --dir "$consumer" --case message-bound-to-field --runs 1
python3 ci/run_skill_evals.py --dir "$consumer" --runs 3 --jobs 6 --output .tmp/pi-guided.json
python3 ci/run_skill_evals.py --dir "$consumer" --runs 3 --jobs 6 \
  --cases evals/activation-cases.json --reference-matrix evals/activation-reference-matrix.json \
  --output .tmp/pi-activation.json
```

При инфраструктурном сбое повторите ту же команду с тем же consumer-каталогом
и `--resume`. Dry-run на тестовой выгрузке не требует ни Pi, ни сети.

Fingerprint скила вычисляется по точным байтам и относительным POSIX-именам
в едином регистрозависимом порядке на всех ОС. Отчёты со старым платформенным
порядком сортировки не переносятся автоматически на новую поставку.

При `--resume` runner проверяет модель, корпус, скил, SHA256 самого runner,
число повторов, фазы и пороги; сохраняет уже завершённые качественные результаты
и повторяет только отсутствующие, незавершённые или инфраструктурно упавшие
запуски. Исключение: Pi повторяет всю фазу, если она была прервана до
проверки целостности или не прошла её. Отчёт атомарно обновляется после
каждого `case × phase × run`.
Текущая схема отчёта — v7. Исторические релизные результаты не пересчитываются.
GREEN gate требует `false_activation_runs=0`: даже одно открытие скила
в сценарии с `should_trigger: false` проваливает проверку, независимо от большинства.
Инфраструктурные причины (лимиты, authentication, network, timeout,
недоступная модель, sandbox policy и повреждённая кодировка tool output)
отделены от ошибок качества ответа. При подтверждённом `You’ve hit your usage limit`
раннер больше не выдаёт новые слоты и не начинает следующую фазу. Уже запущенные
слоты дозаписываются, GREEN staging очищается, а отчёт остаётся неполным с
`hard_usage_limit_stop`. После сброса квоты запустите ту же команду с `--resume`.
Временный rate limit очередь не останавливает.

`--jobs` ограничивает число параллельных модельных вызовов. Профиль по
умолчанию — `pi`; он фиксирует модель, версию Pi, хеши транспорта, read-tool,
индекса API и consumer-файлов. Отчёты Pi — отдельный baseline, не продолжение
Codex/Luna. Исторический `--transport exec` и `--transport native` требуют
Codex и сохранены для воспроизведения прежних проверок.

В GREEN runner временно копирует `bsp` в `<dir>/.agents/skills/bsp` и передаёт
его Pi через `--skill`; RED скил не получает. Существующий staging не
перезаписывается. Глобальные скилы, расширения, MCP, контекстные файлы и запись
сессий отключены. Модели доступен только ограниченный `read`: README consumer
и Markdown стейджинга, без shell или записи. Активация и чтение справочников
засчитываются по успешным событиям с непустым текстом и точным путём; обычные
consumer-файлы проверяются по хешам до и после. Это изоляция на уровне
инструментов Pi, не Codex native inventory и не песочница ОС.
При `--output` отчёт и артефакты должны находиться вне consumer-каталога;
по умолчанию используется `.tmp/bsp-evals/`.

### Исторические профили Codex

В историческом `exec` runner изолирует запуск флагами `--ignore-user-config`, `--ignore-rules` и
`--sandbox read-only`. На Windows он дополнительно задаёт
`windows.sandbox="unelevated"`: без явного backend после отключения
пользовательского config Codex блокирует даже команды чтения. Такие отказы
помечаются в отчёте как `tool_policy_blocked` и считаются инфраструктурными
ошибками, даже если процесс `cdx` вернул код 0. Эти флаги не отключают
сторонние скилы и plugins хоста; их наличие может влиять на выбор модели.

Windows-запуск также отключает профиль PowerShell (`allow_login_shell=false`),
фиксирует UTF-8 для Python и передаёт одинаковые для RED/GREEN инструкции
читать UTF-8-файлы через `rg`/Python. `Get-Content -Encoding UTF8` задаёт
кодировку файла, но не stdout: OEM-вывод PowerShell может быть испорчен при
декодировании внутри Codex. Это касается и pipeline `rg | Select-String`:
PowerShell может заново закодировать результат native reader. Поэтому даже
при UTF-8-инструкции проверяется фактический вывод каждой команды.
Символы замены `U+FFFD` в выводе успешной команды
сохраняются как `tool_output_decode_errors`; запуск классифицируется как
`tool_output_encoding` и требует повторения, даже если ответ прошёл scorer.
Исключение — один символ замены непосредственно у штатного маркера обрезки
Codex `... N bytes omitted ...`: UTF-8 может разрываться на границе фрагмента.
Повреждение остальных частей вывода это исключение не скрывает.
Параметры Codex и developer-инструкция выше принадлежат runner и не входят
в поставку. Скил содержит UTF-8-метаданные и запасной способ чтения references,
но не меняет конфигурацию Codex. Результаты ассистированного RED/GREEN-прогона
не подтверждают обычное неассистированное поведение на Windows.
Кроме того, приватный каталог `TemporaryDirectory` может быть недоступен
restricted token: до прогона нужно проверить реальное чтение файлов и cwd,
а не только успешное обнаружение скила в каталоге Codex.

Основные метрики: доля прошедших сценариев, неявная активация по наблюдаемому
команде чтения staged `SKILL.md`/reference с непустым выводом в JSONL-трейсе
(не перечислению файлов и не доказательству использования всего текста),
точность методов, вызовы
служебного API и модулей `*Переопределяемый`, запрещённые антипаттерны и расход
токенов. Ненулевой код означает, что GREEN не достиг заданных порогов.

### Native runtime transport (исторический Codex-профиль)

`--transport native` выполняет модельный turn через app-server и сохраняет
native inventory **до и после turn в том же процессе**, с thread/turn IDs.
После удаления staging снимается авторизованный контрольный RED snapshot. Каталоги прочих
скилов, config, permissions и account identity должны совпадать между
реальными RED/GREEN-запусками; нарушение считается инфраструктурным отказом.
Этот opt-in профиль не объявляется эквивалентным историческому `exec`.

```bash
python ci/run_skill_evals.py --transport native --dir /path/to/consumer --case message-bound-to-field --runs 1 --model gpt-6-luna --reasoning-effort medium --output .tmp/native-smoke.json
```

Нужен отдельный Git-корень вне репозитория и существующий ChatGPT login.
По умолчанию читается `$CODEX_HOME/auth.json` (или `~/.codex/auth.json`);
`--auth-file PATH` задаёт другой источник вне consumer-корня. Credentials
копируются только в защищённый disposable home, который удаляется после
прогона; исходный auth.json и глобальные настройки/скилы не изменяются.
Parent API keys и integration tokens не передаются. Credential-free proxy
URL без userinfo/query/fragment сохраняются для сетевой маршрутизации и
входят в environment fingerprint. Plugins/apps/hooks/memories/multi-agent/goals
отключены одинаково для фаз. Поддерживается только
`--phase both`; dry-run не читает credentials и не вызывает модель.

BSL scorer и quality thresholds те же, что у `exec`. Отдельный
`isolation_gate` включён в общий gate, но не заменяет quality gate.
Resume фиксирует transport/profile, SHA256 native helpers и identity аккаунта
(не tokens); ранние notifications не теряются до RPC ack, а результаты
разных профилей не объединяются. Native trace artifacts редактируются для
удаления credentials; raw auth/config RPC не сохраняются. Холодный SQLite
bootstrap сериализован до пула: без этого параллельные app-servers могут
падать в новом home ещё до inventory. Bootstrap также проверяется gate.

Свежий native baseline: GREEN 27/27 majority, 77/81 individual, оба gate PASS,
без API/process/infra ошибок GREEN. P0 — приоритет «чистая и воспроизводимая
база сравнений» — закрыт **в части runtime inventory этого профиля**;
четыре individual quality failures остались в отчёте. `isolation_gate` не
проверяет нейтральность/неизменность обычных consumer-файлов. Ретроспективный
аудит подтвердил нейтральный текст README в наблюдаемых RED/GREEN чтениях,
но полного исторического file manifest нет: этот критерий P0 остаётся открытым.
Стандартный/исторический `exec` и native activation corpus этим baseline
не проверены. [Аудит fixture и ограничения resume](reports/bsp-skills/v0.14-0749271-review-followup.md).
[История commit/run/fix/rerun](reports/bsp-skills/p0-native-runtime-loop-after-v0.14.md).

После P2-калибровки evaluator и metadata выполнены **отдельные свежие** native
прогоны: guided **27/27 majority, 80/81 individual**, activation **5/6,
16/18**; оба gate PASS в обоих корпусах. False activation отрицательных задач
0/9; три настоящих quality failures сохранены, не объявлены исправленными.
Исторические отчёты не пересчитаны задним числом. На том этапе эти изменения
ещё не были выпущены.
[Разбор и проверки P2](reports/bsp-skills/p2-scoring-and-native-activation-after-v0.14.md).

После исправления root/reference recovery на `5a4a338`: свежий guided
**27/27 majority, 80/81 individual**, activation **5/6, 15/18**, оба gate PASS.
Hook читает reference 6/6 в targeted и полном прогонах, но targeted ответ
правилен только 2/3; false activation negatives 1/9. Individual FAIL сохранены;
чтение и majority не равны безошибочному ответу.
[Reference recovery и ограничения](reports/bsp-skills/p3-reference-recovery-after-p2.md).

При подготовке **v0.15** проверен локальный кандидат `v0.15-rc1` из `7b1abc7`:
детерминированная упаковка и оба упакованных установщика PASS. Отдельные
native-прогоны реально распакованного ZIP: smoke **1/1**, guided **27/27
majority, 78/81 individual**, activation **6/6, 18/18**; все quality/isolation
gates PASS. Guided strict reference-read **76/78**, false activation **0/3**;
activation positive/read **9/9 и 6/6**, false activation **0/9**. Три guided
individual FAIL сохранены; это не исправление исторических платформенных
ошибок и не полное activation coverage (2/24 references).
[Проверка поставки, raw FAIL и ограничения](reports/bsp-skills/7b1abc7-release-candidate-readiness.md).

Ранний локальный кандидат **v0.16** на frozen `5f9aefe`: **217 tests PASS**, API
**664/664**, semantic **0/0**; две идентичные сборки и оба упакованных
установщика PASS. На реально извлечённом ZIP: smoke/RLS **1/1** каждый,
guided **27/27 majority, 81/81 individual**, activation **10/10, 28/30**;
все итоговые quality/isolation gates PASS. Guided activation/read **78/78**,
activation positive/allrefs-read **21/21 и 18/18**, false activation **0/3
и 0/9**. Coverage самостоятельной активации расширен до **5/24**.
Одна provider-capacity попытка восстановлена в отдельной копии; 59 завершённых
outcomes, включая два quality FAIL, и исходный infrastructure FAIL сохранены.
Это историческая граница, не финальный payload релиза.
[Поставка и ограничения раннего кандидата](reports/bsp-skills/v0.16-release-candidate-readiness.md).

На более поздней границе `gpt-6-sol` / medium (`skills/bsp` fingerprint
`a531b00ada743f832e159868c669c6d68ff120f2d0c2c4f0269141fca68e51d6`):
232 unit tests PASS, API 664/664, семантика 0/0; полный native guided
**27/27 majority, 80/81 individual**, activation **11/11, 32/33**;
quality/fixture/isolation gates PASS. Два individual FAIL и ограничения
описаны в [отчёте P5](reports/bsp-skills/p5-sol-full-matrix-after-limit-recovery.md).
Для выпуска требуется сверить точные файлы Git-архива с этим fingerprint;
проверку раннего архива нельзя выдавать за проверку текущего.

### Native preflight изоляции (исторический Codex-профиль, без вызова модели)

Для отдельного потребительского **Git-корня вне этого репозитория** можно
сравнить native-каталоги RED/GREEN и проверить возврат к RED после cleanup:

```bash
python ci/probe_eval_isolation.py --dir /path/to/consumer --model gpt-6-luna --reasoning-effort medium --output .tmp/native-preflight.json
```

Требуется Codex с native `skills/list`, `config/read`, `plugin/list` и
`thread/start` (проверено на CLI 0.160.0). Путь отчёта должен быть новым и вне
consumer-корня. Существующий staged `bsp` и связанные `.agents/skills` не
перезаписываются. Посторонние проектные скилы, ошибки discovery, изменение
прочих скилов/конфигурации или неверные байты staged `bsp` дают отказ.

Аудит использует временный **credential-free `CODEX_HOME`**, отключает
plugins/apps/hooks/memories, не копирует credentials и не запускает model
turns. Передаётся только allowlist системных переменных/путей, без API keys,
provider overrides и integration tokens из parent environment.
Одинаковые user/system-скилы могут оставаться в native-каталоге;
чистый `CODEX_HOME` не означает пустой каталог. В отчёт входят metadata/content
fingerprints, но не raw config и не credentials.

**Это отдельный app-server профиль, не inventory реальных `exec`-запусков.**
PASS preflight не закрывает P0, не является behavioral gate и не усиливает
результаты прежних релизов. Inventory в процессе поведенческого turn уже
реализован в описанном выше `native-runtime-v1`; отдельный preflight его не
заменяет. [Результат и исторические ограничения пробы](reports/bsp-skills/p0-native-preflight-after-v0.14.md).

## Лицензия

[MIT](LICENSE). Copyright (c) 2026 Чекменев Дмитрий Алексеевич.
