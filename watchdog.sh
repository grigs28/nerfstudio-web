#!/bin/sh
# 容器内 GPU 看门狗：NVML 连续 3 次失败就退出，交给 systemd 重建容器（重新绑定 /dev/nvidia*）
fails=0
while true; do
  if nvidia-smi -L >/dev/null 2>&1; then
    fails=0
  else
    fails=$((fails+1))
  fi
  if [ "$fails" -ge 3 ]; then
    echo "GPU_LOST: nvidia-smi 连续失败，退出让 systemd 重启容器"
    exit 1
  fi
  sleep 60
done
