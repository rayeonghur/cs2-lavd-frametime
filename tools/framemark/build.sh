#!/usr/bin/env bash
# Build libframemark.so and install its implicit-layer manifest for this user.
# The layer loads only in processes started with FRAMEMARK=1 (e.g. Steam launch options).
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
gcc -std=c11 -O2 -Wall -Wextra -fPIC -shared -fvisibility=hidden \
  -o "$DIR/libframemark.so" "$DIR/framemark.c"

# User-level implicit layers are visible inside Steam's container too (Steam's own overlay lives here).
M="${XDG_DATA_HOME:-$HOME/.local/share}/vulkan/implicit_layer.d"
mkdir -p "$M"
cat > "$M/VkLayer_framemark.json" <<JSON
{
  "file_format_version": "1.1.2",
  "layer": {
    "name": "VK_LAYER_framemark",
    "type": "GLOBAL",
    "library_path": "$DIR/libframemark.so",
    "api_version": "1.3.0",
    "implementation_version": "1",
    "description": "ftrace frame markers at vkQueuePresentKHR",
    "functions": {
      "vkNegotiateLoaderLayerInterfaceVersion": "vkNegotiateLoaderLayerInterfaceVersion",
      "vkGetInstanceProcAddr": "fm_GetInstanceProcAddr",
      "vkGetDeviceProcAddr": "fm_GetDeviceProcAddr"
    },
    "enable_environment": { "FRAMEMARK": "1" },
    "disable_environment": { "DISABLE_FRAMEMARK": "1" }
  }
}
JSON
echo "built $DIR/libframemark.so"
echo "manifest $M/VkLayer_framemark.json"
