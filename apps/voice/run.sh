#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p .build/samples .build/llm
if ! test -f .build/env/.ready-v3; then
  python3 -m venv .build/env
  .build/env/bin/python -m pip install 'sherpa-onnx==2.0.4' 'numpy>=1.26,<3' 'requests>=2.32,<3' 'mlx-lm==0.32.2' 'soxr==1.2.0'
  touch .build/env/.ready-v3
fi
if ! test -s .build/silero_vad.onnx; then
  curl -fL --retry 2 https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx -o .build/silero_vad.onnx.part
  echo '9e2449e1087496d8d4caba907f23e0bd3f78d91fa552479bb9c23ac09cbb1fd6  .build/silero_vad.onnx.part' | shasum -a 256 -c -
  mv .build/silero_vad.onnx.part .build/silero_vad.onnx
fi
if ! test -s .build/model/tokens.txt; then
  archive=sherpa-onnx-x-asr-160ms-streaming-zipformer-transducer-zh-en-int8-2026-06-05.tar.bz2
  curl -fL --retry 2 "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/$archive" -o .build/asr.tar.bz2
  echo 'bdf2c0f2474d34bf479871b0f298c74a6f6bf15f24a492dc5401aa3041811915  .build/asr.tar.bz2' | shasum -a 256 -c -
  mkdir -p .build/model
  tar -xjf .build/asr.tar.bz2 --strip-components 1 -C .build/model
fi

# Render test inputs directly to files. No output is sent to a speaker.
i=0
for phrase in '帮我订个会议室' '明天下午三点，六个人' '一个小时，项目周会' '等一下，改成四点'; do
  wav=".build/samples/$i.wav"
  if ! test -s "$wav"; then say -v Tingting -r 185 -o "$wav" --data-format=LEI16@16000 "$phrase"; fi
  i=$((i+1))
done

# Pinned 4-bit local model. Avoid executing remote model code or downloading at inference time.
base=https://huggingface.co/mlx-community/Qwen3-1.7B-4bit/resolve/3b1b1768f8f8cf8351c712464f906e86c2b8269e
mirror=https://modelscope.cn/models/mlx-community/Qwen3-1.7B-4bit/resolve/master
while read -r hash dest; do
  if [[ -s "$dest" ]] && echo "$hash  $dest" | shasum -a 256 --quiet -c -; then
    continue
  fi
  for source in "$base" "$mirror"; do
    if curl -fL --connect-timeout 12 --speed-limit 1024 --speed-time 30 --retry 1 \
      "$source/${dest##*/}" -o "$dest.part" &&
      echo "$hash  $dest.part" | shasum -a 256 -c -; then
      mv "$dest.part" "$dest"
      continue 2
    fi
  done
  echo "模型文件下载或校验失败：$dest" >&2
  exit 1
done < model.sha256
./build.sh
if [[ "${1:-}" != "--build" ]]; then open .build/MilkBirdVoice.app --args "$@"; fi
