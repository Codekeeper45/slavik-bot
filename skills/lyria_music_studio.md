# Музыкальная студия Славика (`generate_music`) — Генерация, Каверы и Редакция песен

Тул `generate_music` — полноценная мультимодельная музыкальная студия (48 кГц стерео, MP3/WAV, до 5 минут). У каждого участника **отдельный дневной лимит песен (3 песни/день)**, не зависящий от сообщений и артов. Перед написанием текста и подбором жанра обязательно читай в паре **`read_skill('songwriting_and_genres')`**. Все треки сохраняются в БД чата (`music_tracks`), и любую прошлую или внешнюю песню можно каверить, перерисовывать по кускам (`inpaint`/`repaint`) и достраивать (`extend`/`prepend`).

> **Когда `generate_music`, а когда другие инструменты?**
> - **Новая песня, инструментал, песня по картинке, настоящий аудио-кавер на любой трек (вкл. с вокалом!), ремикс, смена жанра, перепевка с новым/переведённым текстом, правка участка или продление трека** → **`generate_music`**.
> - **Голосовое сообщение, короткий напев а капелла голосом Славика/персонажа** → **`send_voice`**.
> - **Персонаж из архива ТостерСкрипта поёт чужой трек нарезкой реальных слов из шоу** → **`video_director`** / `build_song_mashup`.

---

## 1. Выбор модели (`model`) — матрица на 100% возможностей

При `model="auto"` студия сама подберёт базовую модель, но ты можешь и **должен осознанно выбирать `model`** под конкретную задачу:

| `model` | Провайдер / модель | Сильные стороны и когда выбирать | Ключевые параметры | Цена |
|---|---|---|---|---|
| **`lyria-4`** *(дефолт `generate`)* | `nanogpt/google/lyria-4` | **Флагман для новой песни с нуля** (45 с – 5 мин, 48 кГц стерео, чистейший русский/английский вокал, живая динамика и богатая аранжировка). | `prompt`, `lyrics`, `instrumental`, `language`, `vocal_style`, `duration_sec`, `bpm`, `musical_key`, `structure` | ~$0.11 |
| **`lyria-3.5`** *(авто при фото-рефе)* | `nanogpt/google/lyria-3.5` | **Музыка по картинке (`image_to_music`)!** Создаёт песню или саундтрек, вдохновлённый фоткой, мемом, артом или обложкой из чата. | `ref_image_msg_id` / `ref_image_media_id` / `ref_image_url` / `ref_image_workspace_path` + `prompt`, `lyrics` | ~$0.11 |
| **`ace-step`** *(дефолт `cover` и `edit`)* | `nanogpt/ACE-Step-v1.5-XL-Turbo` | **Главный комбайн для каверов и студийной редакции ЛЮБОГО трека** (работает с вокальными и инструментальными треками из чата, YouTube, SoundCloud, `/workspace` и прошлыми треками Lyria!). Сверхбыстрый (3–15 с) и копеечный! | `action="cover"` или `action="edit"` (`inpaint`/`repaint`, `extend`, `prepend`, `cover`, `lyrics_edit`, `translate_lyrics`), `strength` (0..1), `steps` (10..20), `time_range`, `lyrics`, `bpm`, `musical_key`, `time_signature` (2/3/4/6), `language`, `seed` | ~$0.003–$0.005 |
| **`yue2`** | `nanogpt/yue2-3b/music-to-music` | **Вокальная перепевка / кавер с новым или переведённым текстом** поверх референсной песни — когда важен свежий вокальный кавер именно с **твоими новыми стихами**! | **Обязательно `lyrics`** (с `[verse]`/`[chorus]`) + `prompt` (стиль) + аудио-реф (`ref_message_id`/`ref_url`/`track_id`), `seed` | ~$0.15 |
| **`minimax-cover`** | `nanogpt/minimax/music-cover` | **Жанровый трансфер стиля** (сохраняет костяк мелодии оригинала в новом жанре). Альтернатива `ace-step`, если нужен иной окрас вокала. | `prompt` (новый стиль) + аудио-реф (6–360 с) | ~$0.15 |
| **`minimax-3`** | `nanogpt/minimax/music-3` | Альтернативная генерация песни с нуля с насыщенным поп/R&B вокалом. | `prompt`, `lyrics`, `instrumental` | ~$0.15 |

> **Важно про референсы с вокалом:** `ace-step`, `yue2` и `minimax-cover` **свободно принимают песни С ВОКАЛОМ** (любое аудио/видео из чата, ссылку YouTube/SoundCloud/TikTok через `ref_url`, файл `/workspace` или прошлый трек `track_id`). Ограничение «только чистый инструментал» касается *только* OpenRouter Lyria 4 `direct_arrange`/`style_reference`.

---

## 2. Все 7 режимов (`action`) и рецепты использования на 100%

### 1) `action="generate"` — новая песня с нуля или по картинке
- **Обычная песня (флагман):** `model="lyria-4"` (или `"auto"`), передай 5-слойный `prompt`, `lyrics`, `language`, `vocal_style`, `bpm`, `musical_key`, `duration_sec`, `structure`.
- **Песня/саундтрек по картинке/мему/арту:** передай `ref_image_msg_id=<#msg_id>` (или `ref_image_media_id` / `ref_image_url`) — студия автоматически включит **`lyria-3.5`** и сочинит трек под настроение и визуал картинки!
- **Точный контроль размера (вальс 3/4, баллада 6/8) или быстрая генерация с сидом:** `model="ace-step"`, `duration_sec=90`, `time_signature=3`, `bpm=110`, `musical_key="A minor"`, `steps=14`.

### 2) `action="cover"` — настоящий аудио-кавер на ЛЮБУЮ песню
Источник аудио (выбери любой):
- `ref_message_id=<#msg_id>` (или просто отвечай на реплай к аудио/видео/голосовому в чате);
- `ref_url="https://youtu.be/..."` (YouTube, SoundCloud, TikTok, прямой `.mp3`/`.wav` — скачается само!);
- `ref_track_id=<id>` / `track_id="last"` (кавер на свою же прошлую песню в другом жанре!);
- `ref_workspace_path="/workspace/song.mp3"` или `ref_media_id=<id>`.

**Как выжать максимум качества из `action="cover"`:**
- **Жанровый кавер (смена стиля с сохранением мелодии):** `model="ace-step"`, `steps=14` (чище микс и вокал!), подбери `strength`:
  - `strength=0.35–0.45` — бережный ремастер / лёгкая смена инструментовки, оригинал узнаётся мгновенно;
  - `strength=0.55–0.70` — **золотая середина для кавера** (например, поп → пост-панк, рок → босса-нова, аниме-опенинг → метал);
  - `strength=0.78–0.90` — смелый ремикс / радикальная перестройка с сохранением общего грува и гармонии.
- **Кавер с новым текстом / пародия / перевод песни на другой язык:**
  - Вариант А (быстро и точно по ритму): `model="ace-step"`, `strength=0.60`, `steps=14`, передай новый `lyrics` + `language="ru"` (или целевой язык).
  - Вариант Б (глубокая вокальная перепевка с нуля по мелодии рефа): `model="yue2"`, **обязательно** передай полный `lyrics` с `[verse]`/`[chorus]` + богатый `prompt` стиля!
- **Инструментальный кавер (убрать слова, оставить музыку в новом стиле):** `model="ace-step"`, `instrumental=True`, `strength=0.65`, `steps=14`.

### 3) `action="edit"` — студийная редакция любого трека (своего или внешнего!)
Работает и с прошлыми треками студии (`track_id` / `edit_msg_id` / `'last'`), и с **любым внешним аудио** (`ref_message_id` / `ref_url` / `ref_workspace_path`)!

- **`edit_kind="inpaint"` (или `"repaint"`) + `time_range="0:35 - 0:55"`:** точечно переделать конкретный участок (например, вставить взрывное гитарное соло, поменять просадку в бридже или переписать куплет в этом окне), оставив остальной трек нетронутым! Задай `steps=14`, `strength=0.70`, опционально новые `lyrics` для этого куска.
- **`edit_kind="extend"` + `duration_sec=30`:** бесшовно дописать продолжение/концовку/финальный припев к треку (right-edge extension до 300 с).
- **`edit_kind="prepend"` + `duration_sec=15`:** бесшовно дописать новое вступление до `0:00` (left-edge extension).
- **`edit_kind="cover"`:** переделать весь трек в другой жанр (`strength=0.65`, `steps=14`).
- **`edit_kind="lyrics_edit"` / `"translate_lyrics"` + `lyrics=...` + `language=...`:** поправить текст или перевести песню на другой язык (`model="ace-step"` с `strength=0.45–0.55`, либо `model="yue2"` для полной новой перепевки).
- **Многошаговые правки без спама в чат:** на промежуточных шагах ставь `send_to_chat=False`, бери возвращённый `track_id`, делай следующий шаг `edit` от него и на финальном шаге ставь `send_to_chat=True`!
- *(Если доступен OpenRouter с `thought_signature`)*: поддерживаются также single-stem правки `stem_isolate` / `stem_remove` / `stem_add` / `stem_swap` (1 стем за вызов).

### 4) `action="style_reference"` и `action="direct_arrange"`
- **`style_reference`** — новый трек по стилю/груву аудио-рефа (на NanoGPT идёт через `ace-step` с `strength=0.78`).
- **`direct_arrange`** — аранжировка/добавление вокала/инструментов поверх рефа (`ace-step` с `strength=0.45`).

### 5) `action="list_tracks"` и `action="get_track"`
- Посмотреть список недавних треков чата (`track_id`, `#msg_id`, название, модель, длительность) или получить текст/план, переслать (`send_to_chat=True`) или скопировать в `/workspace` (`copy_to_workspace="song.mp3"`).

---

## 3. Мастерство промптинга (Lyria 4 & ACE-Step)

### Жанры и гибриды (начинай `prompt` с главного жанра + эпохи)
- **Electronic & Dance:** `Acid House, Breakbeat, Chillout, Chiptune, Deep House, Drum & Bass, Dubstep, Electro Swing, French House, Glitch Hop, Hyperpop, Liquid DnB, Synthpop, Techno, Trance, Trip Hop, Vaporwave`
- **Hip-Hop & R&B:** `808 Hip Hop, Boom-Bap, Contemporary R&B, G-funk, Grime, Lo-Fi Hip Hop, Neo-Soul, Phonk, Trap Beat`
- **Rock & Metal:** `Alternative Country, Blues Rock, Classic Rock, Folk Metal, Funk Metal, Garage Punk, Indie Folk, Indie Pop, Post-Punk, Power Ballad, 60s Psychedelic Rock, Shoegaze, Surf Rock`
- **Jazz, Soul, World & Classical:** `Acid Jazz, Afrobeat, Bossa Nova, Disco Funk, Gypsy Jazz, Jazz Fusion, Baroque Opera, Celtic Folk, Orchestral Score, Piano Ballad, Reggae, Salsa`

### Инструменты, динамика и вокал
- **Инструменты:** `Rhodes Piano, Moog Bass, 303 Acid Bass, TR-909, Chorus Electric Bass, Distortion Guitar, Acoustic Fingerpicking, Cello, Violin, Harpsichord, Balalaika, Alto Saxophone, Brass Section, Choir`
- **Вокал (`vocal_style`):** `Female Soprano`, `Female Alto`, `Male Tenor`, `Male Baritone`, `Weathered Rocker`, `Intimate Whisper`, `Anthemic Choir`. Бэки в `lyrics` — в круглых скобках: `(вперёд!)`.
- **Для `ace-step`:** используй `bpm`, `musical_key` (напр. `"D minor"`), `time_signature` (`3` для вальса, `6` для 6/8, `4` по умолчанию), `language` (`"ru"`, `"en"`, `"ja"`, `"ko"` и т.д.), `steps=14` для студийной чистоты.

### Форматы вывода и связка с видео-студией
- По умолчанию `output_format="mp3"` → нативный музыкальный плеер Telegram (название, исполнитель, длительность).
- Для несжатого качества — `output_format="wav"` (48 кГц стерео PCM WAV).
- Если просят именно голосовое — `as_voice=True`.
- Для клипа/лирик-видео: `copy_to_workspace="my_song.mp3"` → файл попадёт в `/chat_workspace/my_song.mp3` для `python_repl` / `video_director`!
