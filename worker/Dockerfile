# playalong.cz – RunPod Serverless worker (Demucs + WhisperX + doby/akordy + části písně)
FROM runpod/pytorch:2.4.0-py3.11-cuda12.4.1-devel-ubuntu22.04

ENV DEBIAN_FRONTEND=noninteractive PYTHONUNBUFFERED=1 HF_HOME=/models/hf TORCH_HOME=/models/torch
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir -U whisperx demucs runpod numpy
# Beat This (doby neuronkou) – bez závislostí, ať nepřepíše torch
RUN pip install --no-cache-dir einops rotary-embedding-torch soxr && pip install --no-cache-dir --no-deps beat-this

# modely předem do image (rychlejší studený start): Demucs, česky align model, Whisper large-v3
RUN python -c "from demucs.pretrained import get_model; get_model('htdemucs')" \
 && python -c "import whisperx; whisperx.load_align_model(language_code='cs', device='cpu')" \
 && python -c "from faster_whisper.utils import download_model; download_model('large-v3')" \
 && python -c "from beat_this.inference import load_model; load_model('final0', 'cpu')"

# SongFormer (části písně z nahrávky: intro/sloka/refrén/bridge/mezihra/outro; CC BY 4.0, github.com/ASLP-lab/SongFormer)
# vlastní venv nad systémovým torchem, ať jeho verze knihoven nerozbijí WhisperX
RUN git clone https://github.com/ASLP-lab/SongFormer.git /opt/SongFormer && cd /opt/SongFormer \
 && git checkout 139b2aa3b14bd1c6d961d0994e9fc975f1ef7fd5 && git submodule update --init src/third_party/musicfm \
 && sed -i 's/S = torch.load(model_path)\["state_dict"\]/S = torch.load(model_path, weights_only=False)["state_dict"]/' src/third_party/musicfm/model/musicfm_25hz.py \
 && grep -q 'weights_only=False' src/third_party/musicfm/model/musicfm_25hz.py \
 && grep -viE '^(torch|torchaudio|triton|gradio|wandb|tensorboard|modelscope|gpustat|pesq)(==|$)' requirements.txt > /tmp/sf-req.txt \
 && pip install --no-cache-dir virtualenv && virtualenv --system-site-packages /opt/sfenv \
 && /opt/sfenv/bin/pip install --no-cache-dir -r /tmp/sf-req.txt
RUN cd /opt/SongFormer/src/SongFormer && /opt/sfenv/bin/python utils/fetch_pretrained.py \
 && /opt/sfenv/bin/python -c "from muq import MuQ; MuQ.from_pretrained('OpenMuQ/MuQ-large-msd-iter')" \
 && /opt/sfenv/bin/python -c "import torch; print('sfenv torch', torch.__version__)"

WORKDIR /app
COPY pipeline.py handler.py ./
CMD ["python", "-u", "handler.py"]
