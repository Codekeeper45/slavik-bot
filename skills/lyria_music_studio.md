# Google Lyria 4 Music Studio — Генерация и студийное редактирование песен (`generate_music`)

Тул `generate_music` работает через `openrouter/google/lyria-4` (48 кГц стерео, ~45 с – 5 мин, MP3 192 kbps или несжатый 48 кГц PCM WAV; цена $0.10/запрос, включая каждый шаг правки). У каждого участника чата **отдельный дневной лимит песен (по умолчанию 1 песня/день)**, не зависящий от сообщений и артов — поэтому перед написанием текста и подбором жанра обязательно читай в паре **`read_skill('songwriting_and_genres')`**. Вся история треков и их криптографические `thought_signature` (`reasoning_details`) автоматически сохраняются в БД чата (`music_tracks`), поэтому любую сгенерированную песню можно дорабатывать сколько угодно ходов подряд.

> **Когда `generate_music`, а когда `send_voice`?**
> - Полноценный студийный трек, песня с музыкой/аранжировкой, инструментал, ремикс, кавер, правка стемов или перевод песни с сохранением вокала → **`generate_music`** (`google/lyria-4`).
> - Короткое голосовое сообщение, озвучка голосом персонажа Fish Audio / Gemini TTS или быстрый напев голосом Славика → **`send_voice`**.

---

## 1. Все 6 режимов (`action`)

1. **`generate`** — новая песня с нуля (~45 с – 5 мин).
   - Передай `prompt` (жанр/гибрид, эпоха, настроение, инструменты, динамика, эффекты), опционально `lyrics`, `instrumental=True`, `language`, `vocal_style`, `duration_sec` (45..300), `bpm`, `musical_key`, `structure`.
2. **`style_reference`** — новая композиция, вдохновлённая стилем, грувом и палитрой загруженного **чисто инструментального** аудио-рефа (структура свободная, сэмплируется ~30-секундное окно стиля).
   - Источник: `ref_message_id` (или реплай на аудио/видео в чате), `ref_media_id`, `ref_workspace_path`, либо `ref_track_id`.
3. **`direct_arrange`** — прямая аранжировка / ремикс / добавление вокала / замена инструментов **строго по таймлайну** загруженного **чисто инструментального** клипа (от 3 с до ~5 мин / 307 с).
   - **Важное ограничение безопасности Lyria 4:** сырой загружаемый аудио-референс (`style_reference` / `direct_arrange`) обязан быть **чисто инструментальным** — без пения, речи и напевания (иначе Google вернёт `prohibited_content`). Если нужно поправить песню *с вокалом*, которую уже сгенерировала Lyria 4 — используй `action="edit"` по `track_id` / `edit_msg_id`!
4. **`edit`** — многоходовое студийное редактирование уже созданного трека Lyria 4 (`track_id`, `edit_msg_id` или `'last'`; если собеседник реплайнул на твою песню — трек подхватится автоматически!).
   - **`edit_kind="inpaint"`** + `time_range="1:15 - 1:45"` — точечная переделка участка без изменения остального трека.
   - **`edit_kind="extend"`** + `duration_sec=25` — достроить концовку / бридж / соло (right-edge outpainting).
   - **`edit_kind="prepend"`** + `duration_sec=15` — дописать новое интро до `0:00` (left-edge outpainting).
   - **`edit_kind="insert"`** + `time_range="0:50"` — вставить новую секцию внутрь трека.
   - **Стемы (1 стем за один вызов!):**
     - `edit_kind="stem_isolate"`, `stem="drums"` — оставить только ударные/нужный инструмент.
     - `edit_kind="stem_remove"`, `stem="lead guitar"` — убрать конкретный инструмент (опционально в `time_range`).
     - `edit_kind="stem_add"`, `stem="warm cello counter-melody"` — добавить слой (напр. с куплета 2 до финала).
     - `edit_kind="stem_swap"`, `stem="synth bass"` + `prompt="replace with warm fingerpicked Motown electric bass"` — заменить один инструмент на другой.
     - *Нужно изменить 2+ стема?* Делай цепочкой: на 1-м шаге ставь `send_to_chat=False`, получи новый `track_id`, и сразу делай 2-й шаг `edit` от этого `track_id` с `send_to_chat=True` — в чат уйдёт чистый финал!
   - **`edit_kind="cover"`** — сменить жанр всей песни (напр. из синт-попа в медленный lo-fi hip-hop или акустическую балладу), сохранив мелодию и хуки.
   - **`edit_kind="lyrics_edit"`** — поправить строки текста, сохранив голос, мелодию и аранжировку.
   - **`edit_kind="translate_lyrics"`** + `language="en"` — перевести текст на другой язык с сохранением тембра певца, мелодии и ритма.
5. **`list_tracks`** — список прошлых треков Lyria 4 в этом чате (`track_id`, `#msg_id`, название, длительность).
6. **`get_track`** — получить полный текст/план, путь к файлу и метаданные конкретного трека (`track_id` или `edit_msg_id`).

---

## 2. Мастерство промптинга Lyria 4 (по официальному гайду Google)

### Жанры и гибриды (начинай промпт с главного жанра)
- **Electronic & Dance:** `Acid House, Breakbeat, Chillout, Chiptune, Deep House, Drum & Bass, Dubstep, EDM, Electro Swing, Glitch Hop, Hyperpop, Minimal Techno, Psytrance, Synthpop, Techno, Trance, Trip Hop, Vaporwave`
- **Hip-Hop & R&B:** `808 Hip Hop, Boom-Bap, Contemporary R&B, G-funk, Grime, Lo-Fi Hip Hop, Neo-Soul, New Jack Swing, Trap Beat`
- **Rock & Alternative:** `Alternative Country, Blues Rock, Classic Rock, Funk Metal, Garage Rock, Indie Folk, Indie Pop, Post-Punk, 60s Psychedelic Rock, Shoegaze, Surf Rock`
- **Jazz, Soul & Funk:** `Acid Jazz, Afrobeat, Bossa Nova, Disco Funk, Funk, Jazz Fusion, Latin Jazz`
- **Folk / Classical:** `Bluegrass, Celtic Folk, Cumbia, Irish Folk, Polka, Reggae, Reggaeton, Salsa, Baroque, Orchestral Score, Piano Ballad`
- Отлично работают гибриды и эпохи: *«1980s post-punk + dark electronic drone»*, *«early 1990s boom-bap»*, *«metal + operatic vocals»*.

### Инструменты и текстуры
- **Клавиши/синты:** `Buchla Synths, Dirty Synths, Harpsichord, Mellotron, Moog Oscillations, Rhodes Piano, Smooth Pianos, Spacey Synths, Synth Pads`
- **Бас/ударные:** `303 Acid Bass, 808 Hip Hop Beat, Boomy Bass, Funk Drums, Precision Bass, TR-909 Drum Machine, Tabla`
- **Струнные/гитары:** `Balalaika, Banjo, Cello, Flamenco Guitar, Harp, Koto, Mandolin, Shamisen, Shredding Guitar, Sitar, Slide Guitar, Warm Acoustic Guitar`
- **Духовые/перкуссия:** `Alto Saxophone, Bagpipes, Harmonica, Trumpet, Hang Drum, Kalimba, Marimba, Vibraphone`

### Структура, таймкоды и динамика
- Цепочка: `[Intro] -> [Verse 1] -> [Pre-Chorus] -> [Chorus] -> [Verse 2] -> [Chorus] -> [Bridge] -> [Outro]`
- Точные таймкоды (в `structure`):
  ```
  [0:00 - 0:12] Intro: quiet solo piano with light rain texture
  [0:12 - 0:38] Verse 1: warm bass and intimate vocal enters
  [0:38 - 1:05] Chorus: explosive full band, driving drums, soaring synth hook
  [1:05 - 1:20] Outro: fade out to piano alone
  ```
- Динамика: *«build tension through pre-chorus, drop to 1-second silence before explosive chorus»*, *«a cappella chorus after bridge»*.

### Вокал, тексты и эффекты
- Профили вокала (`vocal_style`):
  - `Female Soprano` (кристальный высокий, воздушный)
  - `Female Alto` (тёплый, низкий, хрипловатый соул)
  - `Male Tenor` (яркий, пробивной, энергичный)
  - `Male Baritone` (глубокий бархатный, крунер)
  - `Weathered Rocker` (хриплый гранж/альт-рок 90-х)
- Бэк-вокал, эхо и эдлибы в `lyrics` пиши в круглых скобках: `Мы идём вперёд (вперёд!)`.
- Не-лирические фишки: винтажный радио-голос в интро, шёпот перед дропом, нарезанные vocal chops как ритм.

### Форматы вывода и связка с видео-студией
- По умолчанию `output_format="mp3"` — уходит в Telegram как красивый нативный **музыкальный трек** (название, исполнитель, длительность, плеер).
- Для студийного качества без сжатия — `output_format="wav"` (48 кГц стерео 16-bit PCM WAV).
- Если попросили именно кружочек/голосовое — `as_voice=True`.
- Чтобы сразу смонтировать клип/лирик-видео под созданную песню: передай `copy_to_workspace="my_song.mp3"` → файл появится в `/chat_workspace/my_song.mp3`, и его сразу можно отдать в `python_repl` или `video_director`!
