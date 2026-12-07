#!/usr/bin/env bash
# Converts facebook/nllb-200-distilled-600M to the CTranslate2 format (int8) and keeps the tokenizer next to it.
set -euo pipefail
OUT=/opt/energy/models/nllb-200-distilled-600M-ct2
if [ -f "$OUT/model.bin" ]; then echo "Model already converted: $OUT"; exit 0; fi
pip install torch --index-url https://download.pytorch.org/whl/cpu
ct2-transformers-converter --model facebook/nllb-200-distilled-600M --output_dir "$OUT" \
  --quantization int8 \
  --copy_files tokenizer.json sentencepiece.bpe.model tokenizer_config.json special_tokens_map.json
echo "Done: $OUT"
