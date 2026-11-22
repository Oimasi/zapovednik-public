# Распознавание лошадей Пржевальского по фото

Фото → детекция и сегментация лошадей → выбор нужной лошади на групповом фото → поиск по архиву
(несколько re-ID-дескрипторов + локальное сопоставление ключевых точек) → топ-5 кандидатов с
эталонными фото и калиброванной вероятностью → специалист подтверждает или исправляет → фото
пополняет архив.

## Сегодня вечером (до 9:00)

```bash
python -m venv .venv && source .venv/bin/activate
pip install torch torchvision --index-url https://download.pytorch.org/whl/cu121   # под свою CUDA
pip install -r requirements.txt
huggingface-cli login            # и запросить доступ к facebook/dinov3-vitl16-pretrain-lvd1689m
python scripts/00_check_env.py   # скачает все веса и проверит, что всё запускается
python tests/test_offline.py     # проверка логики оценки (без GPU)
```

## Завтра, когда выдадут данные

```bash
# 1. Кропы (структура папка-на-лошадь или CSV с разметкой)
python scripts/01_prepare.py --data DATA_DIR --work work            # [--labels labels.csv]
# 2. Эмбеддинги (GPU ~ минуты; CPU — оставьте 1–2 бэкбона)
python scripts/02_embed.py --work work --backbones miewid mega dinov2 --variants masked raw
# 3. Честная оценка + выбор весов фьюжна + калибровка + HTML-отчёт с ошибками
python scripts/03_evaluate.py --work work --ablation
python scripts/03_evaluate.py --work work --use miewid_masked mega_masked dinov2_masked --local
# 4. Демо
streamlit run app.py -- --work work
```

Необязательно: `scripts/04_finetune.py` — дообучение ArcFace на своих лошадях с честным
разбиением по сериям съёмки. Печатает точность до и после на одном и том же разбиении.

## Протокол оценки
Каждое размеченное фото по очереди становится запросом. Сравнивается оно только с фото из
**других** серий съёмки: исключаются кадры той же серии (разрыв < 30 мин по EXIF), почти-дубликаты
(косинус > 0.95) и другие лошади с того же снимка. Если у особи всего одна серия, правильный ответ —
«нет в архиве»: такие запросы проверяют порог «возможно, новая особь». Веса фьюжна и калибратор
подбираются кросс-валидацией в 2 фолда по сериям.

`tests/test_offline.py` показывает, зачем всё это: без исключения серий top-1 = 100%, честный — 68%.

## Файлы
- `reid/data.py` — загрузка датасета, EXIF, сезоны, серии
- `reid/detect.py` — YOLO11-seg: лошади (+ классы cow/sheep/zebra), кропы с фоном и без
- `reid/backbones.py` — MiewID-msv3, MegaDescriptor-L-384, DINOv2-L, DINOv3-L
- `reid/matching.py` — скоры по особям, z-фьюжн, калибровка (логрегрессия), open-set порог
- `reid/local.py` — ALIKED + LightGlue, визуализация совпадений
- `reid/evaluation.py` — протокол, разбивки (сезон / размер / групповые), HTML-отчёт
- `reid/engine.py` — инференс + пополнение архива (human-in-the-loop)
- `app.py` — Streamlit: распознавание, пакетная обработка, архив
