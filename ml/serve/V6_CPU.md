# Запуск модели CUshki v6 на CPU

Это тот же ансамбль из трёх DINOv2‑L с классификатором v6. Обучение и исходный датасет не нужны. На Xeon с четырьмя vCPU и 16 ГБ RAM одиночные запросы распознавались примерно за 21–26 секунд суммарно по двум этапам; точность CPU на исходном финальном тесте не перемерялась.

Подготовьте Ubuntu 24.04, Python 3.12 и примерно 12 ГБ свободного места для модели, архивов и окружения. Команды ниже выполняются в Bash из корня публичного репозитория.

```bash
sudo apt-get install -y python3-venv libgl1 libglib2.0-0t64
repo="$PWD"
mkdir -p "$HOME/cushki-v6"
cd "$HOME/cushki-v6"
python3 -m venv .venv
.venv/bin/python -m pip install --index-url https://download.pytorch.org/whl/cpu torch==2.7.1 torchvision==0.22.1
.venv/bin/python -m pip install -r "$repo/ml/serve/requirements-v6-cpu.txt"

for file in cushki-v6-weights.tar cushki-v6-support.tar.gz; do
  curl -fLO "https://cushki.online/model/$file"
  curl -fLO "https://cushki.online/model/$file.sha256"
  sha256sum -c "$file.sha256" || exit 1
  tar -xf "$file" || exit 1
done
curl -fLo yolo11x-seg.pt https://github.com/ultralytics/assets/releases/download/v8.4.0/yolo11x-seg.pt
printf '%s\n' '4e53a5f5fd3ee2ae3361c62169c6bb3ed4ae251dd0e57606e230955aa52d919c  yolo11x-seg.pt' | sha256sum -c - || exit 1
export MODEL_TOKEN="$(.venv/bin/python -c 'import secrets; print(secrets.token_hex(32))')"
OMP_NUM_THREADS=4 MKL_NUM_THREADS=4 OPENBLAS_NUM_THREADS=1 HF_HUB_OFFLINE=1 \
  .venv/bin/python "$repo/ml/serve/v6_cpu.py" --bundle bundles/v6-rel-ens3 --catalog catalog-ids.json
```

Сервис слушает `127.0.0.1:18702`. Из второго терминала `curl -fsS http://127.0.0.1:18702/health` должен вернуть `status: ok` и версию `dinov2L-ens3-raw+masked-logreg-train+val-20261122T1300Z`. Для распознавания произвольного снимка см. запросы `/detect` и `/identify` в [контракте API](../../docs/API_CONTRACT.md). Используйте свой `MODEL_TOKEN`, не публикуйте его и не открывайте порт модели наружу.

`gallery.npz` содержит признаки и клички, `catalog-ids.json` — сопоставление имён и ID. Фото, SQLite, исходный датасет и разметка теста не входят в архивы. Для интерфейса с эталонами подготовьте отдельный каталог разрешённых фото по [инструкции backend](../../backend/README.md).

Базовая архитектура: [Meta DINOv2‑L](https://huggingface.co/facebook/dinov2-large), Apache 2.0; дообученные чекпойнты загружаются полностью, базовые веса повторно не скачиваются. YOLO11x-seg скачивается у [Ultralytics](https://docs.ultralytics.com/models/yolo11/); применяются условия его лицензии, см. [AGPL‑3.0 и Enterprise](https://www.ultralytics.com/license).
