"""
glados_pycromanager package initialization file.
"""

# Before anything imports PyQt5: Qt's bundled C++ runtime is too old for current
# Micro-Manager device adapters and for pymmcore on uv's Python. _msvc_runtime loads
# System32's newer msvcp140*/concrt140 where they beat Qt's; win_runtime's older,
# msvcp140-only preload is then a no-op and stays as a fallback (and for its tests).
from glados_pycromanager._msvc_runtime import preload_system_msvc_runtime
from glados_pycromanager.win_runtime import preload_system_msvcp140 as _preload_system_msvcp140

preload_system_msvc_runtime()
_preload_system_msvcp140()
