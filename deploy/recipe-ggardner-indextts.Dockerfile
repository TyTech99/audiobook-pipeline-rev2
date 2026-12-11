# Grover Gardner voice recipe image on IndexTTS-2.5 (Bilibili).
#
# Upstream index-tts pinned at d9e41aac. torch 2.7.0+cu128: upstream's
# own requirements may allow older torch, but the RTX 50-series
# (Blackwell, sm_120) needs CUDA 12.8 kernels — same lesson as the
# CosyVoice image (#88). Python 3.11 per upstream requires-python.
FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg git build-essential \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/indextts
RUN git clone https://github.com/index-tts/index-tts.git src \
    && cd src \
    && git checkout d9e41aac89fd00b3d71497fddb287b7f24613712

# typing-extensions first, from PyPI (the cu128 index serves a wheel
# with inconsistent metadata — #88's lesson).
RUN pip install --no-cache-dir typing-extensions \
    && pip install --no-cache-dir torch==2.7.0 torchaudio==2.7.0 \
        --index-url https://download.pytorch.org/whl/cu128

# httpx is DECLARED, never transitive (#118): the annotation pass dials
# the LLM endpoint from inside this container, and a missing transport
# library fails silently as an all-neutral take without it.
# openai-whisper: the prompt-leak gate (#184) transcribes the chapter audio
# with whisper-tiny; without the package the gate fails every job closed.
# Pinned to 20250625 — 20231117 needs pkg_resources at build time and fails.
RUN pip install --no-cache-dir ./src httpx openai-whisper==20250625

ENV PYTHONPATH=/opt/recipe

# Prompt-leak gate (#184): bake whisper-tiny's weights so the gate never
# downloads at run time (an offline container would fail every job closed).
RUN python -c "import whisper; whisper.load_model('tiny', download_root='/opt/leak-gate/whisper')"
ENV LEAK_GATE_WHISPER_ROOT=/opt/leak-gate/whisper

COPY recipe/ggardner-indextts /opt/recipe/ggardner-indextts
COPY recipe/common /opt/recipe/common

ENV RECIPE_DIR=/opt/recipe/ggardner-indextts
ENTRYPOINT ["python", "/opt/recipe/ggardner-indextts/run.py"]
