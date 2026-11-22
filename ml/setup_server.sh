#!/usr/bin/env bash
# Полная настройка арендованного GPU-сервера (Ubuntu + драйвер NVIDIA уже стоит).
#   bash setup_server.sh
# Для RTX 5090 (Blackwell) нужен PyTorch >= 2.7 с CUDA 12.8 — ставим именно его, он подходит и для 4090/A100.
set -euo pipefail
cd "$(dirname "$0")"

nvidia-smi
sudo apt-get update -qq && sudo apt-get install -y -qq python3-venv python3-pip git unzip curl tmux libgl1 libglib2.0-0 >/dev/null

python3 -m venv ~/venv
source ~/venv/bin/activate
pip install -q -U pip
pip install -q torch torchvision --index-url https://download.pytorch.org/whl/cu128
pip install -q -U timm transformers ultralytics opencv-python-headless pandas scikit-learn tqdm streamlit \
    huggingface_hub "git+https://github.com/cvg/LightGlue.git"
python -c "import torch; print('torch', torch.__version__, 'cuda', torch.cuda.is_available(), torch.cuda.get_device_name(0))"

# данные и описание кейса
mkdir -p data
[ -s data/horses_dataset.bin ] || curl -L --fail -o data/horses_dataset.bin https://yc-hack.ru/api/datasets/horses/download
curl -sL -o case_horses.pdf https://yc-hack.ru/api/cases/horses/description || true
file data/horses_dataset.bin
case "$(file -b data/horses_dataset.bin)" in
  Zip*) unzip -q -o data/horses_dataset.bin -d data/raw ;;
  *gzip*|*tar*) mkdir -p data/raw && tar xf data/horses_dataset.bin -C data/raw ;;
  *7-zip*) sudo apt-get install -y -qq p7zip-full && 7z x -odata/raw data/horses_dataset.bin ;;
  *) echo "Неизвестный формат архива, распакуйте вручную" ;;
esac
find data/raw -maxdepth 3 | head -50
echo "Файлов: $(find data/raw -type f | wc -l)"

# веса моделей заранее
python scripts/00_check_env.py --skip dinov3 || true
echo "Готово. Дальше: source ~/venv/bin/activate && python scripts/01_prepare.py --data data/raw --work work"
